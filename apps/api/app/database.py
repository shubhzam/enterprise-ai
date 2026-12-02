import asyncio

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

READINESS_TIMEOUT_SECONDS = 3


async def check_database(engine: AsyncEngine) -> None:
    async with asyncio.timeout(READINESS_TIMEOUT_SECONDS):
        async with engine.connect() as connection:
            result = await connection.scalar(text("SELECT 1"))
            if result != 1:
                raise RuntimeError("Unexpected PostgreSQL readiness query result")
