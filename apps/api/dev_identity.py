"""Synthetic identities and a loopback-only OIDC provider for the upload demo."""

import asyncio
import base64
import json
from hashlib import sha256
from html import escape
from http.server import BaseHTTPRequestHandler
from secrets import compare_digest
from threading import Lock
from time import time
from urllib.parse import parse_qs, urlencode, urlsplit
from uuid import UUID

from joserfc import jwt
from joserfc.jwk import RSAKey
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import create_async_engine

from app.identity_store import LOGIN_TTL, SECRET_PATTERN, actors, memberships, secret, workspaces
from app.oidc import IdentitySettings
from app.settings import DatabaseSettings

WEB_ORIGIN = "http://127.0.0.1:5173"
IDP_PORT = 8002
IDP_ORIGIN = f"http://localhost:{IDP_PORT}"
REALM = "/realms/upload-fixture"
SETTINGS = IdentitySettings(
    WEB_ORIGIN, IDP_ORIGIN + REALM, "enterprise-ai-local", "synthetic-loopback-only", loopback=True,
)
ACME = UUID("b6a22500-fbb3-4263-9101-47f1187c616d")
BETA = UUID("b6a22500-fbb3-4263-9101-47f1187c616e")
FIXTURES = {
    "alex": (UUID("d716829f-6681-4b69-b847-a59848db913d"), "Alex · Acme admin, Beta member"),
    "casey": (UUID("d716829f-6681-4b69-b847-a59848db913e"), "Casey · Acme admin"),
    "jamie": (UUID("d716829f-6681-4b69-b847-a59848db913f"), "Jamie · Beta admin"),
    "morgan": (UUID("d716829f-6681-4b69-b847-a59848db9140"), "Morgan · Acme member"),
}


async def seed() -> None:
    engine = create_async_engine(DatabaseSettings.from_environment().url())
    try:
        async with asyncio.timeout(5), engine.begin() as connection:
            await connection.execute(insert(actors).on_conflict_do_nothing(), [
                {"id": actor, "issuer": SETTINGS.issuer, "subject": subject}
                for subject, (actor, _) in FIXTURES.items()
            ])
            await connection.execute(insert(workspaces).on_conflict_do_nothing(), [
                {"id": ACME, "name": "Acme"}, {"id": BETA, "name": "Beta"},
            ])
            await connection.execute(insert(memberships).on_conflict_do_nothing(), [
                {"actor_id": FIXTURES[subject][0], "workspace_id": workspace, "role": role}
                for subject, workspace, role in (
                    ("alex", ACME, "admin"), ("alex", BETA, "member"), ("casey", ACME, "admin"),
                    ("jamie", BETA, "admin"), ("morgan", ACME, "member"),
                )
            ])
    finally:
        await engine.dispose()


def mock_identity_handler() -> type[BaseHTTPRequestHandler]:
    key = RSAKey.generate_key(parameters={"kid": "local-rsa", "alg": "RS256", "use": "sig"})
    pending = {}
    codes = {}
    lock = Lock()
    authorize = REALM + "/protocol/openid-connect/auth"
    token = REALM + "/protocol/openid-connect/token"
    jwks = REALM + "/protocol/openid-connect/certs"
    lifetime = int(LOGIN_TTL.total_seconds())
    credentials = f"{SETTINGS.client_id}:{SETTINGS.client_secret}".encode()
    basic_auth = "Basic " + base64.b64encode(credentials).decode()

    def remember(entries, identifier, entry):
        with lock:
            now = time()
            for expired in [item for item, (expiry, _) in entries.items() if expiry <= now]:
                del entries[expired]
            entries[identifier] = (now + lifetime, entry)

    def take(entries, identifier):
        with lock:
            entry = entries.pop(identifier, None)
        return entry[1] if entry and entry[0] > time() else None

    def fields(query):
        values = parse_qs(query, max_num_fields=20)
        if any(len(value) != 1 for value in values.values()):
            raise ValueError
        return {name: value[0] for name, value in values.items()}

    class MockIdentityHandler(BaseHTTPRequestHandler):
        timeout = 5

        def do_GET(self):
            path = urlsplit(self.path)
            if path.path == REALM + "/.well-known/openid-configuration":
                return self.send_json({
                    "issuer": SETTINGS.issuer,
                    "authorization_endpoint": IDP_ORIGIN + authorize,
                    "token_endpoint": IDP_ORIGIN + token,
                    "jwks_uri": IDP_ORIGIN + jwks,
                    "id_token_signing_alg_values_supported": ["RS256"],
                    "authorization_response_iss_parameter_supported": True,
                })
            if path.path == jwks:
                return self.send_json({"keys": [key.as_dict()]})
            if path.path != authorize:
                return self.respond(404)
            try:
                params = fields(path.query)
            except ValueError:
                return self.respond(400)
            expected = {
                "client_id": SETTINGS.client_id, "redirect_uri": SETTINGS.callback,
                "response_type": "code", "response_mode": "query", "scope": "openid",
                "code_challenge_method": "S256",
            }
            if any(params.get(name) != value for name, value in expected.items()) or any(
                not SECRET_PATTERN.fullmatch(params.get(name, ""))
                for name in ("state", "nonce", "code_challenge")
            ):
                return self.respond(400)
            flow = secret()
            remember(pending, flow, params)
            choices = "".join(
                f'<button type="submit" name="subject" value="{escape(subject)}">{escape(label)}</button>'
                for subject, (_, label) in FIXTURES.items()
            )
            page = (
                '<!doctype html><html lang="en"><meta charset="utf-8">'
                '<meta name="viewport" content="width=device-width, initial-scale=1">'
                '<title>Local sign-in</title><style>body{font:1rem system-ui;max-width:32rem;'
                'margin:4rem auto;padding:0 1rem;color:#172033}button{display:block;'
                'padding:.7rem 1rem;margin:.6rem 0;font:inherit;cursor:pointer}</style>'
                '<main><h1>Local sign-in</h1><p>Select a synthetic account.</p>'
                f'<form method="post" action="{authorize}">'
                f'<input type="hidden" name="flow" value="{flow}">{choices}</form></main></html>'
            )
            return self.respond(200, page.encode(), "text/html; charset=utf-8")

        def do_POST(self):
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= 8192:
                    return self.respond(400)
                params = fields(self.rfile.read(length).decode("ascii"))
            except (ValueError, UnicodeError):
                return self.respond(400)
            if self.path == authorize:
                if self.headers.get("Origin") != IDP_ORIGIN:
                    return self.respond(403)
                subject = params.get("subject")
                flow = take(pending, params.get("flow"))
                if flow is None or subject not in FIXTURES:
                    return self.respond(400)
                code = secret()
                remember(codes, code, (flow, subject))
                return self.respond(303, location=SETTINGS.callback + "?" + urlencode({
                    "code": code, "state": flow["state"], "iss": SETTINGS.issuer,
                }))
            if self.path != token:
                return self.respond(404)
            if not compare_digest(self.headers.get("Authorization", "").encode(), basic_auth.encode()):
                return self.respond(401)
            code = take(codes, params.get("code"))
            verifier = params.get("code_verifier", "")
            if (
                code is None or params.get("grant_type") != "authorization_code"
                or params.get("redirect_uri") != SETTINGS.callback or not SECRET_PATTERN.fullmatch(verifier)
            ):
                return self.respond(400)
            flow, subject = code
            challenge = base64.urlsafe_b64encode(sha256(verifier.encode()).digest()).rstrip(b"=").decode()
            if not compare_digest(challenge, flow["code_challenge"]):
                return self.respond(400)
            now = int(time())
            signed = jwt.encode({"alg": "RS256", "kid": "local-rsa"}, {
                "iss": SETTINGS.issuer, "aud": SETTINGS.client_id, "sub": subject,
                "nonce": flow["nonce"], "iat": now, "exp": now + lifetime,
            }, key)
            return self.send_json({"id_token": signed, "token_type": "Bearer"})

        def send_json(self, payload):
            return self.respond(200, json.dumps(payload).encode(), "application/json")

        def respond(self, status, body=b"", content_type=None, location=None):
            self.send_response(status)
            self.send_header("Cache-Control", "no-store")
            policy = "same-origin" if content_type == "text/html; charset=utf-8" else "no-referrer"
            self.send_header("Referrer-Policy", policy)
            self.send_header("Content-Length", str(len(body)))
            if content_type:
                self.send_header("Content-Type", content_type)
            if location:
                self.send_header("Location", location)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    return MockIdentityHandler
