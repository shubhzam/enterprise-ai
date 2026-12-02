import asyncio
import base64
from uuid import uuid4

import httpx

from app.main import app


def test_default_app_cannot_derive_admin_from_client_headers():
    async def exercise():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            headers = {
                "Idempotency-Key": str(uuid4()),
                "X-Tenant-ID": str(uuid4()),
                "X-Workspace-Admin": "true",
            }
            initiation = await client.post(
                "/api/documents/uploads",
                headers=headers,
                json={
                    "filename": "employee_handbook.pdf",
                    "size_bytes": 5,
                    "sha256": base64.b64encode(bytes(32)).decode(),
                },
            )
            completion = await client.post(f"/api/documents/{uuid4()}/complete", headers=headers)
            for response in (initiation, completion):
                assert response.status_code == 401
                assert response.json() == {"code": "authentication_required"}

    asyncio.run(exercise())
