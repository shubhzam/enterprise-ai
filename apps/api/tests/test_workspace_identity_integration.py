import asyncio
import base64
import hashlib
import os
from dataclasses import dataclass
from datetime import timedelta
from time import time
from urllib.parse import parse_qs
from uuid import UUID, uuid4

import httpx
import pytest
from joserfc import jwt
from joserfc.jwk import RSAKey
from sqlalchemy import func, insert, select, update

from app.document_storage import SignedUpload
from app.document_store import documents
from app.identity_store import actors, login_transactions, memberships, sessions, workspaces
from app.main import create_app
from app.oidc import IdentitySettings
from test_document_upload_integration import FakeStorage, INITIATE, PAYLOAD, assert_error, completion

pytestmark = pytest.mark.skipif(
    os.getenv("RUN_POSTGRES_INTEGRATION") != "1", reason="Requires migrated local PostgreSQL",
)
ORIGIN = "https://app.example.test"
ISSUER = "https://identity.example.test/realms/test"
SETTINGS = IdentitySettings(ORIGIN, ISSUER, "test-app", "synthetic-client-secret")
ORIGIN_HEADER = {"Origin": ORIGIN}


@pytest.fixture(scope="module")
def signing_keys():
    return (
        RSAKey.generate_key(parameters={"kid": "key-1", "alg": "RS256", "use": "sig"}),
        RSAKey.generate_key(parameters={"kid": "key-1", "alg": "RS256", "use": "sig"}),
    )


class MockProvider:
    def __init__(self, signing_keys):
        self.key, self.other_key = signing_keys
        self.codes = {}
        self.token_calls = 0
        self.token_override = None
        self.outage = False

    def handle(self, request):
        if str(request.url) == ISSUER + "/.well-known/openid-configuration":
            return httpx.Response(200, json={
                "issuer": ISSUER,
                "authorization_endpoint": ISSUER + "/authorize",
                "token_endpoint": ISSUER + "/token",
                "jwks_uri": ISSUER + "/jwks",
                "id_token_signing_alg_values_supported": ["RS256"],
                "authorization_response_iss_parameter_supported": True,
            })
        if str(request.url) == ISSUER + "/jwks":
            return httpx.Response(200, json={"keys": [self.key.as_dict()]})
        assert request.method == "POST" and str(request.url) == ISSUER + "/token"
        self.token_calls += 1
        if self.outage:
            return httpx.Response(503)
        assert request.headers["Authorization"] == "Basic " + base64.b64encode(
            b"test-app:synthetic-client-secret"
        ).decode()
        params = parse_qs(request.content.decode())
        assert params["grant_type"] == ["authorization_code"]
        assert params["redirect_uri"] == [SETTINGS.callback]
        authorize, subject = self.codes.pop(params["code"][0])
        verifier = params["code_verifier"][0]
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        assert [challenge] == authorize["code_challenge"]
        now = int(time())
        claims = {
            "iss": ISSUER, "aud": SETTINGS.client_id, "sub": subject,
            "nonce": authorize["nonce"][0], "iat": now, "exp": now + 300,
        }
        key = self.key
        if self.token_override == "signature":
            key = self.other_key
        elif self.token_override is not None:
            field, value = self.token_override
            claims[field] = value
        return httpx.Response(200, json={
            "id_token": jwt.encode({"alg": "RS256", "kid": "key-1"}, claims, key),
        })

    async def begin(self, browser, subject):
        response = await browser.post("/api/auth/login", headers=ORIGIN_HEADER)
        assert response.status_code == 303
        assert response.headers["cache-control"] == "no-store"
        cookie = response.headers["set-cookie"].lower()
        for attribute in ("__host-enterprise-login=", "secure", "httponly", "samesite=lax", "path=/"):
            assert attribute in cookie
        assert "domain=" not in cookie
        params = parse_qs(response.headers["location"].split("?", 1)[1])
        assert params["code_challenge_method"] == ["S256"]
        assert params["response_type"] == ["code"]
        assert "code_verifier" not in params
        code = str(uuid4())
        self.codes[code] = (params, subject)
        return {"code": code, "state": params["state"][0], "iss": ISSUER}

    async def sign_in(self, browser, subject):
        params = await self.begin(browser, subject)
        callback = await browser.get("/api/auth/callback", params=params)
        assert callback.status_code == 303 and callback.headers["location"] == "/"
        session = await browser.get("/api/auth/session")
        assert session.status_code == 200
        return session.json()


@dataclass
class Scenario:
    app: object
    storage: FakeStorage
    provider: MockProvider
    alpha: UUID
    beta: UUID
    actor: UUID
    local_admin: UUID
    foreign_admin: UUID
    member: UUID
    no_membership: UUID

    def browser(self):
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url=ORIGIN)

    async def edit_membership(self, **values):
        async with self.app.state.database.begin() as connection:
            await connection.execute(
                update(memberships)
                .where(memberships.c.actor_id == self.actor, memberships.c.workspace_id == self.alpha)
                .values(**values)
            )


@pytest.fixture
def run_identity(signing_keys):
    def run(test):
        async def exercise():
            storage, provider = FakeStorage(), MockProvider(signing_keys)
            app = create_app(
                document_storage=storage, identity_settings=SETTINGS,
                oidc_transport=httpx.MockTransport(provider.handle),
            )
            scenario = Scenario(app, storage, provider, *(uuid4() for _ in range(7)))
            async with app.router.lifespan_context(app):
                async with app.state.database.begin() as connection:
                    await connection.execute(insert(actors), [
                        {"id": actor, "issuer": ISSUER, "subject": str(actor)}
                        for actor in (
                            scenario.actor, scenario.local_admin, scenario.foreign_admin,
                            scenario.member, scenario.no_membership,
                        )
                    ])
                    await connection.execute(insert(workspaces), [
                        {"id": scenario.alpha, "name": "Acme"}, {"id": scenario.beta, "name": "Beta"},
                    ])
                    await connection.execute(insert(memberships), [
                        {"actor_id": actor, "workspace_id": workspace, "role": role}
                        for actor, workspace, role in (
                            (scenario.actor, scenario.alpha, "admin"),
                            (scenario.actor, scenario.beta, "member"),
                            (scenario.local_admin, scenario.alpha, "admin"),
                            (scenario.foreign_admin, scenario.beta, "admin"),
                            (scenario.member, scenario.alpha, "member"),
                        )
                    ])
                await test(scenario)

        asyncio.run(exercise())

    return run


def protected(view):
    return {
        **ORIGIN_HEADER, "X-CSRF-Token": view["csrf_token"],
        "X-Workspace-Context": view["context_version"],
    }


async def choose(browser, view, workspace):
    response = await browser.post(
        "/api/auth/workspace", json={"workspace_id": str(workspace)}, headers=protected(view),
    )
    assert response.status_code == 200, response.text
    return response.json()


def test_sign_in_session_binding_expiry_and_logout(run_identity):
    async def exercise(scenario):
        async with scenario.browser() as browser, scenario.browser() as other:
            assert_error(await browser.get("/api/auth/session"), 401, "authentication_required")
            assert_error(await browser.post("/api/auth/login"), 403, "csrf_invalid")
            params = await scenario.provider.begin(browser, str(scenario.local_admin))
            unbound = await other.get("/api/auth/callback", params=params)
            assert unbound.headers["location"] == "/?signin=sign_in_failed"
            wrong_state = await browser.get("/api/auth/callback", params={**params, "state": "a" * 43})
            assert wrong_state.headers["location"] == "/?signin=sign_in_failed"
            assert scenario.provider.token_calls == 0
            signed_in = await browser.get("/api/auth/callback", params=params)
            assert signed_in.headers["location"] == "/"
            assert signed_in.headers["referrer-policy"] == "no-referrer"
            cookie = signed_in.headers.get_list("set-cookie")[1].lower()
            for attribute in ("__host-enterprise-session=", "secure", "httponly", "samesite=lax", "max-age=28800"):
                assert attribute in cookie
            replay = await browser.get("/api/auth/callback", params=params)
            assert replay.headers["location"] == "/?signin=sign_in_failed"
            assert scenario.provider.token_calls == 1
            view = (await browser.get("/api/auth/session")).json()
            assert view["active_workspace"]["id"] == str(scenario.alpha)
            assert view["actor_id"] == str(scenario.local_admin)

            stale_cookie = browser.cookies.get(SETTINGS.session_cookie)
            new_view = await scenario.provider.sign_in(browser, str(scenario.local_admin))
            assert new_view["csrf_token"] != view["csrf_token"]
            other.cookies.set(SETTINGS.session_cookie, stale_cookie)
            assert_error(await other.get("/api/auth/session"), 401, "authentication_required")
            active_cookie = browser.cookies.get(SETTINGS.session_cookie)
            assert_error(await browser.post("/api/auth/logout", headers=ORIGIN_HEADER), 403, "csrf_invalid")
            assert (await browser.post("/api/auth/logout", headers=protected(new_view))).status_code == 204
            assert browser.cookies.get(SETTINGS.session_cookie) is None
            other.cookies.set(SETTINGS.session_cookie, active_cookie)
            assert_error(await other.get("/api/auth/session"), 401, "authentication_required")

            view = await scenario.provider.sign_in(browser, str(scenario.local_admin))
            async with scenario.app.state.database.begin() as db:
                await db.execute(update(sessions).where(sessions.c.actor_id == scenario.local_admin).values(
                    created_at=func.now() - timedelta(hours=9), expires_at=func.now() - timedelta(hours=1),
                ))
            assert_error(await browser.post(
                INITIATE, json=PAYLOAD, headers={**protected(view), "Idempotency-Key": str(uuid4())},
            ), 401, "authentication_required")
            assert (await browser.post("/api/auth/logout", headers=ORIGIN_HEADER)).status_code == 204

    run_identity(exercise)


@pytest.mark.parametrize("override", [
    ("iss", "https://other.example.test"), ("aud", "different-app"), ("nonce", "wrong"),
    ("exp", 1), ("nbf", 4_000_000_000), ("azp", "other-client"), "signature",
])
def test_invalid_id_token_cannot_create_session(run_identity, override):
    async def exercise(scenario):
        scenario.provider.token_override = override
        async with scenario.browser() as browser:
            params = await scenario.provider.begin(browser, str(scenario.actor))
            response = await browser.get("/api/auth/callback", params=params)
            assert response.headers["location"] == "/?signin=sign_in_failed"
            assert_error(await browser.get("/api/auth/session"), 401, "authentication_required")

    run_identity(exercise)


def test_expired_login_provider_outage_and_unprovisioned_identity(run_identity):
    async def exercise(scenario):
        async with scenario.browser() as browser:
            params = await scenario.provider.begin(browser, str(scenario.actor))
            async with scenario.app.state.database.begin() as db:
                await db.execute(update(login_transactions).values(expires_at=func.now() - timedelta(seconds=1)))
            response = await browser.get("/api/auth/callback", params=params)
            assert response.headers["location"] == "/?signin=sign_in_failed"
            assert scenario.provider.token_calls == 0
            params = await scenario.provider.begin(browser, str(uuid4()))
            response = await browser.get("/api/auth/callback", params=params)
            assert response.headers["location"] == "/?signin=access_unavailable"
            scenario.provider.outage = True
            params = await scenario.provider.begin(browser, str(scenario.actor))
            response = await browser.get("/api/auth/callback", params=params)
            assert response.headers["location"] == "/?signin=sign_in_unavailable"
            assert_error(await browser.get("/api/auth/session"), 401, "authentication_required")

    run_identity(exercise)


def test_workspace_guards_and_upload_recovery(run_identity):
    async def exercise(scenario):
        async with scenario.browser() as browser, scenario.browser() as other:
            provider = scenario.provider
            view = await provider.sign_in(browser, str(scenario.actor))
            assert view["active_workspace"] is None
            assert [(x["name"], x["role"]) for x in view["workspaces"]] == [
                ("Acme", "admin"), ("Beta", "member"),
            ]
            key = {"Idempotency-Key": str(uuid4())}
            assert_error(await browser.post(INITIATE, json=PAYLOAD, headers={**key, **protected(view)}),
                         403, "workspace_admin_required")
            assert_error(await browser.post(
                "/api/auth/workspace", json={"workspace_id": str(uuid4())}, headers=protected(view),
            ), 404, "workspace_not_found")
            alpha = await choose(browser, view, scenario.alpha)
            for invalid in ({"Origin": "null"}, {"Origin": "https://evil.test"}, {"X-CSRF-Token": "bad"}):
                assert_error(await browser.post(
                    INITIATE, json=PAYLOAD, headers={**key, **protected(alpha), **invalid},
                ), 403, "csrf_invalid")
            assert_error(await browser.post(INITIATE, json=PAYLOAD, headers={**key, **protected(view)}),
                         409, "workspace_context_changed")
            assert scenario.storage.signed == []
            created = await browser.post(INITIATE, json=PAYLOAD, headers={**key, **protected(alpha)})
            assert created.status_code == 201, created.text
            doc_id = created.json()["document_id"]
            replay = await browser.post(INITIATE, json=PAYLOAD, headers={**key, **protected(alpha)})
            assert replay.status_code == 200 and replay.json()["document_id"] == doc_id
            foreign = await provider.sign_in(other, str(scenario.foreign_admin))
            missing = await other.post(completion(str(uuid4())), headers=protected(foreign))
            crossed = await other.post(completion(doc_id), headers=protected(foreign))
            assert_error(crossed, 404, "document_not_found")
            assert crossed.json() == missing.json() and scenario.storage.checked == []

            beta = await choose(browser, alpha, scenario.beta)
            assert_error(await browser.post(completion(doc_id), headers=protected(alpha)),
                         409, "workspace_context_changed")
            assert_error(await browser.post(completion(doc_id), headers=protected(beta)),
                         403, "workspace_admin_required")
            alpha = await choose(browser, beta, scenario.alpha)
            await scenario.edit_membership(role="member")
            assert_error(await browser.post(completion(doc_id), headers=protected(alpha)),
                         403, "workspace_admin_required")
            await scenario.edit_membership(revoked_at=func.now())
            revoked = (await browser.get("/api/auth/session")).json()
            assert revoked["active_workspace"] is None
            assert [item["name"] for item in revoked["workspaces"]] == ["Beta"]
            assert_error(await browser.post(completion(doc_id), headers=protected(alpha)),
                         403, "workspace_admin_required")
            assert scenario.storage.checked == []
            assert_error(await browser.post(
                "/api/auth/workspace", json={"workspace_id": str(scenario.alpha)}, headers=protected(alpha),
            ), 404, "workspace_not_found")

            owner = await provider.sign_in(other, str(scenario.local_admin))
            first = await other.post(completion(doc_id), headers=protected(owner))
            second = await other.post(completion(doc_id), headers=protected(owner))
            assert first.status_code == second.status_code == 200
            assert first.json() == second.json() and scenario.storage.checked == [UUID(doc_id)]

            empty = await provider.sign_in(other, str(scenario.no_membership))
            assert empty["workspaces"] == []
            assert_error(await other.post(INITIATE, json=PAYLOAD, headers={**key, **protected(empty)}),
                         403, "workspace_admin_required")
            member = await provider.sign_in(other, str(scenario.member))
            assert member["active_workspace"]["role"] == "member"
            assert_error(await other.post(INITIATE, json=PAYLOAD, headers={**key, **protected(member)}),
                         403, "workspace_admin_required")

    run_identity(exercise)


@pytest.mark.parametrize("operation", ["sign", "complete"])
@pytest.mark.parametrize("change", ["revocation", "sign-out", "switch"])
def test_access_change_during_storage_blocks_release_or_commit(run_identity, operation, change):
    async def exercise(scenario):
        async with scenario.browser() as browser:
            view = await scenario.provider.sign_in(browser, str(scenario.actor))
            view = await choose(browser, view, scenario.alpha)
            headers = {**protected(view), "Idempotency-Key": str(uuid4())}
            started, proceed = asyncio.Event(), asyncio.Event()
            if operation == "sign":
                async def pause(document):
                    started.set()
                    await proceed.wait()
                    return SignedUpload("https://storage.invalid/test-capability", document.upload_deadline)

                scenario.storage.sign = pause
                pending = asyncio.create_task(browser.post(INITIATE, headers=headers, json=PAYLOAD))
            else:
                response = await browser.post(INITIATE, headers=headers, json=PAYLOAD)
                assert response.status_code == 201, response.text

                async def pause(_document):
                    started.set()
                    await proceed.wait()
                    return "verified"

                scenario.storage.verify = pause
                pending = asyncio.create_task(
                    browser.post(completion(response.json()["document_id"]), headers=headers)
                )
            try:
                await asyncio.wait_for(started.wait(), 4)
                if change == "revocation":
                    await scenario.edit_membership(revoked_at=func.now())
                    status, code = 403, "workspace_admin_required"
                elif change == "sign-out":
                    assert (await browser.post("/api/auth/logout", headers=protected(view))).status_code == 204
                    status, code = 401, "authentication_required"
                else:
                    await choose(browser, view, scenario.beta)
                    status, code = 409, "workspace_context_changed"
            finally:
                proceed.set()
            result = await pending
            assert_error(result, status, code)
            assert "upload" not in result.json()
            async with scenario.app.state.database.connect() as db:
                state = await db.scalar(select(documents.c.status).where(documents.c.created_by == scenario.actor))
            assert state == "pending"

    run_identity(exercise)
