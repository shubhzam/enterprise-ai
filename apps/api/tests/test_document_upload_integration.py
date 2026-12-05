import asyncio
import base64
import hashlib
import os
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import delete, func, select, update

from app.document_storage import SignedUpload, StorageUnavailable
from app.document_store import DocumentStore, documents
from app.documents import Principal, get_principal
from app.main import app

pytestmark = pytest.mark.skipif(
    os.getenv("RUN_POSTGRES_INTEGRATION") != "1", reason="Requires migrated local PostgreSQL"
)
BODY = b"%PDF-1.7\nsynthetic employee handbook"
PAYLOAD = {
    "filename": "employee_handbook.pdf",
    "size_bytes": len(BODY),
    "sha256": base64.b64encode(hashlib.sha256(BODY).digest()).decode(),
}
INITIATE = "/api/documents/uploads"


class FakeStorage:
    def __init__(self):
        self.signed = []
        self.checked = []
        self.sign_failure = False
        self.verify_failure = False
        self.result = "verified"

    async def sign(self, document):
        self.signed.append(document.id)
        if self.sign_failure:
            raise StorageUnavailable("signing_failed")
        return SignedUpload("https://storage.invalid/synthetic", document.upload_deadline)

    async def verify(self, document):
        self.checked.append(document.id)
        if self.verify_failure:
            raise StorageUnavailable("head_failed")
        return self.result


@pytest.fixture
def run_flow():
    def run(test):
        async def exercise():
            owner = Principal(uuid4(), uuid4(), True)
            identity = [owner]
            storage = FakeStorage()
            app.dependency_overrides[get_principal] = lambda: identity[0]
            try:
                async with app.router.lifespan_context(app):
                    app.state.document_storage = storage
                    transport = httpx.ASGITransport(app=app)
                    try:
                        async with httpx.AsyncClient(transport=transport, base_url="http://test") as api:
                            await test(api, storage, identity)
                    finally:
                        # Verified fixtures enqueue jobs that later worker tests can claim.
                        if storage.signed:
                            async with app.state.database.begin() as connection:
                                await connection.execute(delete(documents).where(documents.c.id.in_(storage.signed)))
            finally:
                app.dependency_overrides.pop(get_principal, None)

        asyncio.run(exercise())

    return run


def key():
    return {"Idempotency-Key": str(uuid4())}


def completion(document_id):
    return f"/api/documents/{document_id}/complete"


def assert_error(response, status, code):
    assert response.status_code == status
    assert response.json()["code"] == code
    assert response.headers["Cache-Control"] == "no-store"
    UUID(response.headers["X-Request-ID"])


def test_success_and_concurrent_retries(run_flow):
    async def exercise(api, storage, identity):
        headers = key()
        first, second = await asyncio.gather(
            api.post(INITIATE, headers=headers, json=PAYLOAD),
            api.post(INITIATE, headers=headers, json=PAYLOAD),
        )
        assert sorted((first.status_code, second.status_code)) == [200, 201]
        intent = first.json()
        document_id = intent["document_id"]
        assert document_id == second.json()["document_id"]
        assert intent["upload_deadline"] == second.json()["upload_deadline"]
        assert intent["upload"]["method"] == "PUT"
        assert intent["upload"]["headers"] == {
            "Content-Type": "application/pdf",
            "If-None-Match": "*",
            "x-amz-checksum-sha256": PAYLOAD["sha256"],
        }
        assert first.headers["Cache-Control"] == "no-store"
        async with app.state.database.connect() as connection:
            row = (
                await connection.execute(
                    select(documents).where(documents.c.tenant_id == identity[0].tenant_id)
                )
            ).mappings().one()
        assert row["status"] == "pending"
        assert row["object_key"] == f"tenants/{identity[0].tenant_id}/documents/{document_id}.pdf"
        assert row["upload_deadline"] - row["created_at"] == timedelta(minutes=5)

        both_verifying = asyncio.Event()
        verify = storage.verify

        async def wait_for_both(document):
            result = await verify(document)
            if len(storage.checked) == 2:
                both_verifying.set()
            await asyncio.wait_for(both_verifying.wait(), 3)
            return result

        storage.verify = wait_for_both
        target = completion(document_id)
        first, second = await asyncio.gather(api.post(target), api.post(target))
        assert first.status_code == second.status_code == 200
        assert first.json() == second.json()
        assert first.json()["status"] == "verified"
        assert (await api.post(target)).json() == first.json()
        assert (await api.post(INITIATE, headers=headers, json=PAYLOAD)).json() == first.json()
        assert len(storage.checked) == 2
        assert len(storage.signed) == 2

        changed = await api.post(INITIATE, headers=headers, json={**PAYLOAD, "filename": "other.pdf"})
        assert_error(changed, 409, "idempotency_conflict")

    run_flow(exercise)


def test_authorization_and_tenant_isolation(run_flow):
    async def exercise(api, storage, identity):
        owner = identity[0]
        headers = {**key(), "X-Tenant-ID": str(owner.tenant_id), "X-Workspace-Admin": "true"}
        identity[0] = None
        assert_error(await api.post(INITIATE, headers=headers, json=PAYLOAD), 401, "authentication_required")
        identity[0] = Principal(uuid4(), owner.tenant_id, False)
        assert_error(await api.post(INITIATE, headers=headers, json=PAYLOAD), 403, "workspace_admin_required")
        assert storage.signed == []

        identity[0] = owner
        response = await api.post(INITIATE, headers=headers, json=PAYLOAD)
        assert response.status_code == 201
        target = completion(response.json()["document_id"])
        identity[0] = Principal(owner.actor_id, uuid4(), True)
        foreign = await api.post(target, headers=headers)
        absent = await api.post(completion(uuid4()))
        assert_error(foreign, 404, "document_not_found")
        assert foreign.json() == absent.json() == {"code": "document_not_found"}
        other = await api.post(INITIATE, headers=headers, json=PAYLOAD)
        assert other.status_code == 201
        assert other.json()["document_id"] != response.json()["document_id"]
        assert storage.checked == []

        identity[0] = Principal(uuid4(), owner.tenant_id, True)
        assert (await api.post(target)).status_code == 200

    run_flow(exercise)


def test_expired_intent_is_still_recoverable(run_flow):
    async def exercise(api, storage, identity):
        headers = key()
        response = await api.post(INITIATE, headers=headers, json=PAYLOAD)
        document_id = UUID(response.json()["document_id"])
        target = completion(document_id)
        storage.result = "missing"
        assert_error(await api.post(target), 409, "upload_not_found")
        past = datetime.now(UTC) - timedelta(minutes=1)
        async with app.state.database.begin() as connection:
            await connection.execute(
                update(documents)
                .where(documents.c.id == document_id)
                .values(created_at=past - timedelta(minutes=5), upload_deadline=past)
            )
        expired = await api.post(INITIATE, headers=headers, json=PAYLOAD)
        assert_error(expired, 410, "upload_window_expired")
        assert expired.json()["document_id"] == str(document_id)
        assert len(storage.signed) == 1
        assert_error(await api.post(target), 410, "upload_window_expired")
        storage.result = "verified"
        assert (await api.post(target)).status_code == 200

    run_flow(exercise)


def test_storage_failure_and_terminal_rejection(run_flow, caplog):
    async def exercise(api, storage, identity):
        headers = key()
        storage.sign_failure = True
        failure = await api.post(INITIATE, headers=headers, json=PAYLOAD)
        assert_error(failure, 503, "storage_unavailable")
        assert PAYLOAD["sha256"] not in caplog.text
        assert PAYLOAD["filename"] not in caplog.text
        assert failure.headers["X-Request-ID"] in caplog.text
        storage.sign_failure = False
        response = await api.post(INITIATE, headers=headers, json=PAYLOAD)
        assert response.status_code == 200
        assert storage.signed[0] == storage.signed[1] == UUID(response.json()["document_id"])
        target = completion(response.json()["document_id"])
        storage.verify_failure = True
        assert_error(await api.post(target), 503, "storage_unavailable")
        storage.verify_failure = False
        storage.result = "object_mismatch"
        assert_error(await api.post(target), 409, "upload_rejected")
        assert_error(await api.post(target), 409, "upload_rejected")
        assert_error(await api.post(INITIATE, headers=headers, json=PAYLOAD), 409, "upload_rejected")
        assert len(storage.checked) == 2
        assert len(storage.signed) == 2
        async with app.state.database.connect() as connection:
            reason = await connection.scalar(
                select(documents.c.rejection_reason).where(documents.c.id == storage.signed[0])
            )
        assert reason == "object_mismatch"

    run_flow(exercise)


@pytest.mark.parametrize("committed", [False, True])
def test_commit_failure_is_recoverable(run_flow, monkeypatch, committed):
    finish = DocumentStore.finish

    async def exercise(api, storage, identity):
        response = await api.post(INITIATE, headers=key(), json=PAYLOAD)
        document_id = UUID(response.json()["document_id"])
        target = completion(document_id)

        async def interrupted(store, document, reason):
            if committed:
                original = await finish(store, document, reason)
                assert original.verified_at
            else:
                async with store.engine.begin() as connection:
                    await connection.execute(
                        update(documents)
                        .where(documents.c.id == document_id)
                        .values(status="verified", verified_at=func.statement_timestamp())
                    )
                    raise TimeoutError
            raise TimeoutError

        with monkeypatch.context() as patch:
            patch.setattr(DocumentStore, "finish", interrupted)
            assert_error(await api.post(target), 503, "database_unavailable")
        recovered = await api.post(target)
        assert recovered.status_code == 200
        assert recovered.json() == (await api.post(target)).json()
        assert len(storage.checked) == (1 if committed else 2)

    run_flow(exercise)


def test_invalid_metadata_and_database_connection_failure(run_flow, monkeypatch):
    async def exercise(api, storage, identity):
        for invalid in (
            {"filename": "../handbook.pdf"},
            {"filename": "handbook.docx"},
            {"size_bytes": 10_485_761},
            {"size_bytes": "100"},
            {"sha256": "not-base64"},
            {"tenant_id": str(uuid4())},
        ):
            result = await api.post(INITIATE, headers=key(), json={**PAYLOAD, **invalid})
            assert_error(result, 422, "invalid_request")
            assert result.json() == {"code": "invalid_request"}
        assert_error(await api.post(INITIATE, json=PAYLOAD), 422, "invalid_request")
        assert_error(await api.post(completion(uuid4()), json={}), 422, "invalid_request")
        result = await api.post(INITIATE, headers=key(), json=PAYLOAD)
        assert_error(result, 503, "database_unavailable")
        assert not storage.signed

    monkeypatch.setenv("POSTGRES_PASSWORD", "invalid-synthetic-test-password")
    run_flow(exercise)
