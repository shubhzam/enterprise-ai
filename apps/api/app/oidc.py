import asyncio
import base64
import json
import os
from dataclasses import dataclass, field
from hashlib import sha256
from secrets import compare_digest
from time import monotonic, time
from urllib.parse import quote_plus, urlencode, urlsplit

import httpx
from joserfc import jwt
from joserfc.errors import JoseError
from joserfc.jwk import KeySet

from app.identity_store import Login

CACHE_TTL = 300
KEY_REFRESH_INTERVAL = 10
REQUEST_TIMEOUT = 5
MAX_RESPONSE_BYTES = 256 * 1024
CLOCK_TOLERANCE = 30
CALLBACK_PATH = "/api/auth/callback"


class ProviderUnavailable(Exception):
    pass


class InvalidIdentity(Exception):
    pass


@dataclass(frozen=True)
class IdentitySettings:
    web_origin: str
    issuer: str
    client_id: str
    client_secret: str = field(repr=False)
    loopback: bool = False

    def __post_init__(self) -> None:
        web, issuer = urlsplit(self.web_origin), urlsplit(self.issuer)
        if (
            not self.client_id or not self.client_secret or web.path
            or not self._valid_url(self.web_origin) or not self._valid_url(self.issuer)
            or issuer.path.endswith("/")
        ):
            raise ValueError("Invalid workspace identity configuration")

    @classmethod
    def from_environment(cls):
        values = [os.getenv(name) for name in (
            "IDENTITY_WEB_ORIGIN", "OIDC_ISSUER", "OIDC_CLIENT_ID", "OIDC_CLIENT_SECRET",
        )]
        if all(value is None for value in values):
            return None
        if not all(values):
            raise ValueError("Incomplete workspace identity configuration")
        return cls(*values)

    def _valid_url(self, address: str) -> bool:
        url = urlsplit(address)
        try:
            port = url.port
        except ValueError:
            return False
        if (
            not url.hostname or url.username is not None or url.password is not None
            or port == 0 or "?" in address or "#" in address
            or any(char.isspace() or char == "\\" for char in address)
        ):
            return False
        if self.loopback:
            return url.scheme == "http" and url.hostname in {"127.0.0.1", "localhost", "::1"}
        return url.scheme == "https"

    def trusts_endpoint(self, address: str) -> bool:
        if not self._valid_url(address):
            return False
        endpoint, issuer = urlsplit(address), urlsplit(self.issuer)
        return (endpoint.scheme, endpoint.hostname, endpoint.port) == (
            issuer.scheme, issuer.hostname, issuer.port,
        )

    @property
    def callback(self) -> str:
        return self.web_origin + CALLBACK_PATH

    @property
    def session_cookie(self) -> str:
        return "local_enterprise_session" if self.loopback else "__Host-enterprise-session"

    @property
    def login_cookie(self) -> str:
        return "local_enterprise_login" if self.loopback else "__Host-enterprise-login"


@dataclass(frozen=True)
class ProviderMetadata:
    authorization_endpoint: str
    token_endpoint: str
    jwks_uri: str
    sends_issuer: bool


class OidcClient:
    def __init__(self, settings: IdentitySettings, client: httpx.AsyncClient):
        self.settings = settings
        self.client = client
        self.metadata_lock = asyncio.Lock()
        self.keys_lock = asyncio.Lock()
        self.metadata: ProviderMetadata | None = None
        self.metadata_until = 0.0
        self.key_set: KeySet | None = None
        self.key_ids: set[str] = set()
        self.keys_until = 0.0
        self.last_key_request = float("-inf")

    async def request_json(self, method: str, url: str, **kwargs) -> dict:
        try:
            async with asyncio.timeout(REQUEST_TIMEOUT), self.client.stream(method, url, **kwargs) as response:
                if method == "POST" and response.status_code in (400, 401, 403):
                    raise InvalidIdentity
                response.raise_for_status()
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    if len(body) + len(chunk) > MAX_RESPONSE_BYTES:
                        raise ProviderUnavailable
                    body.extend(chunk)
            parsed = json.loads(body)
        except (httpx.HTTPError, TimeoutError, ValueError, RecursionError) as exc:
            raise ProviderUnavailable from exc
        if not isinstance(parsed, dict):
            raise ProviderUnavailable
        return parsed

    async def discover(self) -> ProviderMetadata:
        async with self.metadata_lock:
            if self.metadata is not None and monotonic() < self.metadata_until:
                return self.metadata
            document = await self.request_json(
                "GET", self.settings.issuer + "/.well-known/openid-configuration"
            )
            urls = [document.get(name) for name in ("authorization_endpoint", "token_endpoint", "jwks_uri")]
            try:
                trusted = all(isinstance(url, str) and self.settings.trusts_endpoint(url) for url in urls)
            except ValueError:
                trusted = False
            supported = document.get("id_token_signing_alg_values_supported")
            if (
                document.get("issuer") != self.settings.issuer or not trusted
                or not isinstance(supported, list) or "RS256" not in supported
            ):
                raise ProviderUnavailable
            self.metadata = ProviderMetadata(
                *urls, document.get("authorization_response_iss_parameter_supported") is True,
            )
            self.metadata_until = monotonic() + CACHE_TTL
            return self.metadata

    async def authorization_url(self, login: Login) -> str:
        metadata = await self.discover()
        challenge = base64.urlsafe_b64encode(sha256(login.verifier.encode()).digest()).rstrip(b"=")
        params = {
            "client_id": self.settings.client_id,
            "redirect_uri": self.settings.callback,
            "response_type": "code",
            "response_mode": "query",
            "scope": "openid",
            "prompt": "login",
            "state": login.state,
            "nonce": login.nonce,
            "code_challenge": challenge.decode("ascii"),
            "code_challenge_method": "S256",
        }
        return metadata.authorization_endpoint + "?" + urlencode(params)

    async def signing_keys(self, url: str, key_id: str) -> KeySet:
        async with self.keys_lock:
            now = monotonic()
            if self.key_set is not None and now < self.keys_until and key_id in self.key_ids:
                return self.key_set
            if now - self.last_key_request < KEY_REFRESH_INTERVAL:
                if self.key_set is None or now >= self.keys_until:
                    raise ProviderUnavailable
                raise InvalidIdentity
            self.last_key_request = now
            document = await self.request_json("GET", url)
            keys = document.get("keys")
            if not isinstance(keys, list):
                raise ProviderUnavailable
            eligible = [
                key for key in keys
                if isinstance(key, dict) and key.get("kty") == "RSA"
                and key.get("alg", "RS256") == "RS256" and key.get("use", "sig") == "sig"
                and isinstance(key.get("kid"), str) and key["kid"]
                and (key.get("key_ops") is None or key.get("key_ops") == ["verify"])
                and "d" not in key
            ]
            ids = {key["kid"] for key in eligible}
            if not ids or len(ids) != len(eligible):
                raise ProviderUnavailable
            try:
                self.key_set = KeySet.import_key_set({"keys": eligible})
            except (JoseError, TypeError, ValueError) as exc:
                raise ProviderUnavailable from exc
            self.key_ids, self.keys_until = ids, monotonic() + CACHE_TTL
            if key_id not in ids:
                raise InvalidIdentity
            return self.key_set

    async def verified_subject(self, code: str, login: Login, response_issuer: str | None) -> str:
        metadata = await self.discover()
        if (metadata.sends_issuer or response_issuer is not None) and response_issuer != self.settings.issuer:
            raise InvalidIdentity
        token = await self.request_json(
            "POST",
            metadata.token_endpoint,
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": self.settings.callback,
                "code_verifier": login.verifier,
            },
            auth=(quote_plus(self.settings.client_id), quote_plus(self.settings.client_secret)),
        )
        encoded = token.get("id_token")
        key_id = self.token_key_id(encoded)
        keys = await self.signing_keys(metadata.jwks_uri, key_id)
        try:
            claims = jwt.decode(encoded, keys, algorithms=["RS256"]).claims
        except (JoseError, TypeError, ValueError, RecursionError) as exc:
            raise InvalidIdentity from exc
        return self.validate_claims(claims, login.nonce)

    @staticmethod
    def token_key_id(encoded: str) -> str:
        if not isinstance(encoded, str) or len(encoded) > 16_384:
            raise InvalidIdentity
        parts = encoded.split(".")
        if len(parts) != 3:
            raise InvalidIdentity
        try:
            header = json.loads(base64.b64decode(parts[0] + "=" * (-len(parts[0]) % 4), b"-_", validate=True))
        except (ValueError, RecursionError) as exc:
            raise InvalidIdentity from exc
        if (
            not isinstance(header, dict) or header.get("alg") != "RS256"
            or not isinstance(header.get("kid"), str) or not 0 < len(header["kid"]) <= 255
        ):
            raise InvalidIdentity
        return header["kid"]

    def validate_claims(self, claims: dict, nonce: str) -> str:
        audience = self.settings.client_id
        exp, iat, nbf = claims.get("exp"), claims.get("iat"), claims.get("nbf")
        subject, returned_nonce = claims.get("sub"), claims.get("nonce")
        now = time()
        if (
            claims.get("iss") != self.settings.issuer
            or claims.get("aud") not in (audience, [audience])
            or claims.get("azp", audience) != audience
            or type(exp) is not int or exp <= now - CLOCK_TOLERANCE
            or type(iat) is not int or iat > now + CLOCK_TOLERANCE or iat >= exp
            or ("nbf" in claims and (type(nbf) is not int or nbf > now + CLOCK_TOLERANCE))
            or not isinstance(returned_nonce, str)
            or not compare_digest(returned_nonce.encode("utf-8", errors="replace"), nonce.encode())
            or not isinstance(subject, str) or not 0 < len(subject) <= 255 or not subject.isascii()
            or not subject.isprintable()
        ):
            raise InvalidIdentity
        return subject
