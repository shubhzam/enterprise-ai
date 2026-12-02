import asyncio

import httpx
import pytest

from app.main import app


@pytest.fixture
def request_api():
    def get(*paths):
        async def request_paths():
            async with app.router.lifespan_context(app):
                transport = httpx.ASGITransport(app=app)
                async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
                    return tuple([await client.get(path) for path in paths])

        return asyncio.run(request_paths())

    return get
