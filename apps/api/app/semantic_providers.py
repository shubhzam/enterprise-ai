"""Titan and Pinecone transport for optional semantic document search."""

import json
import math
import os
import re
from uuid import UUID

import anyio
import boto3
import httpx
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

TITAN_MODEL = "amazon.titan-embed-text-v2:0"
EMBEDDING_DIMENSIONS = 512
PINECONE_VERSION = "2025-10"
PINECONE_HOST = re.compile(r"[a-z0-9][a-z0-9.-]+\.pinecone\.io", re.ASCII)


class SemanticUnavailable(Exception):
    pass


class SemanticProviders:
    def __init__(self, bedrock, pinecone: httpx.AsyncClient):
        self.bedrock = bedrock
        self.pinecone = pinecone
        self.embed_limit = anyio.CapacityLimiter(4)

    @classmethod
    def from_environment(cls) -> "SemanticProviders | None":
        if os.environ.get("ENTERPRISE_SEMANTIC_ENABLED") != "1":
            return None
        host = os.environ.get("PINECONE_INDEX_HOST", "")
        key = os.environ.get("PINECONE_API_KEY")
        region = os.environ.get("AWS_REGION")
        if not PINECONE_HOST.fullmatch(host) or not key or not region:
            raise SemanticUnavailable
        try:
            bedrock = boto3.client("bedrock-runtime", region_name=region, config=Config(
                connect_timeout=2, read_timeout=5, retries={"total_max_attempts": 1},
            ))
        except BotoCoreError:
            raise SemanticUnavailable from None
        return cls(bedrock, httpx.AsyncClient(
            base_url=f"https://{host}",
            headers={"Api-Key": key, "X-Pinecone-Api-Version": PINECONE_VERSION},
            trust_env=False, follow_redirects=False, timeout=5,
        ))

    async def embed(self, value: str) -> list[float]:
        def invoke() -> list[float]:
            response = self.bedrock.invoke_model(
                modelId=TITAN_MODEL, contentType="application/json", accept="application/json",
                body=json.dumps({"inputText": value, "dimensions": EMBEDDING_DIMENSIONS, "normalize": True}),
            )
            with response["body"] as body:
                vector = json.loads(body.read(32_768))["embedding"]
            if len(vector) != EMBEDDING_DIMENSIONS or any(
                type(item) not in (float, int) or not math.isfinite(item) for item in vector
            ):
                raise SemanticUnavailable
            return vector

        try:
            return await anyio.to_thread.run_sync(invoke, limiter=self.embed_limit, abandon_on_cancel=True)
        except (BotoCoreError, ClientError, ValueError, TypeError, KeyError):
            raise SemanticUnavailable from None

    async def pinecone_post(self, path: str, payload: dict) -> dict:
        try:
            response = await self.pinecone.post(path, json=payload)
            response.raise_for_status()
            body = response.json()
            if isinstance(body, dict):
                return body
        except (httpx.HTTPError, ValueError):
            pass
        raise SemanticUnavailable

    async def upsert(self, tenant_id: UUID, vectors: list[dict]) -> None:
        response = await self.pinecone_post("/vectors/upsert", {"namespace": tenant_id.hex, "vectors": vectors})
        if response.get("upsertedCount") != len(vectors):
            raise SemanticUnavailable

    async def search(self, tenant_id: UUID, query: str, limit: int) -> list[str]:
        response = await self.pinecone_post("/query", {
            "namespace": tenant_id.hex, "vector": await self.embed(query),
            "topK": limit, "includeMetadata": False, "includeValues": False,
        })
        matches = response.get("matches")
        if not isinstance(matches, list):
            raise SemanticUnavailable
        return [match["id"] for match in matches[:limit]
                if isinstance(match, dict) and isinstance(match.get("id"), str)]

    async def close(self) -> None:
        await self.pinecone.aclose()
        await anyio.to_thread.run_sync(self.bedrock.close)
