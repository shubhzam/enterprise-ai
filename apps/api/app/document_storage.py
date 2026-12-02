import base64
import os
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from math import floor
from threading import Lock
from typing import Literal, Protocol
from urllib.parse import parse_qs, urlsplit

import anyio
import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from app.document_store import Document

Verification = Literal["missing", "verified", "object_mismatch", "invalid_pdf_header"]


def checksum_header(document: Document) -> str:
    return base64.b64encode(document.expected_sha256).decode("ascii")


def upload_headers(document: Document) -> dict[str, str]:
    return {
        "Content-Type": document.expected_content_type,
        "If-None-Match": "*",
        "x-amz-checksum-sha256": checksum_header(document),
    }


@dataclass(frozen=True)
class SignedUpload:
    url: str
    expires_at: datetime


class StorageUnavailable(Exception):
    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(reason)


class DocumentStorage(Protocol):
    async def sign(self, document: Document) -> SignedUpload | None: ...

    async def verify(self, document: Document) -> Verification: ...


class S3DocumentStorage:
    def __init__(self, bucket: str, region: str):
        self._bucket = bucket
        self._region = region
        self._client = None
        self._client_lock = Lock()
        self._worker_limit = anyio.CapacityLimiter(8)

    @classmethod
    def from_environment(cls) -> "S3DocumentStorage | None":
        bucket = os.environ.get("DOCUMENT_UPLOAD_BUCKET")
        region = os.environ.get("DOCUMENT_UPLOAD_REGION")
        return cls(bucket, region) if bucket and region else None

    def _s3(self):
        with self._client_lock:
            if self._client is None:
                self._client = boto3.session.Session().client(
                    "s3",
                    region_name=self._region,
                    config=Config(
                        signature_version="s3v4",
                        connect_timeout=2,
                        read_timeout=3,
                        retries={"total_max_attempts": 1},
                        ignore_configured_endpoint_urls=True,
                    ),
                )
            return self._client

    async def sign(self, document: Document) -> SignedUpload | None:
        return await anyio.to_thread.run_sync(self._sign, document, limiter=self._worker_limit)

    def _sign(self, document: Document) -> SignedUpload | None:
        try:
            # Credential refresh can take time. Recalculate after signing if it used the budget.
            for _ in range(2):
                now = datetime.now(UTC)
                seconds = floor((document.upload_deadline - now).total_seconds())
                if seconds < 1:
                    return None
                url = self._s3().generate_presigned_url(
                    "put_object",
                    Params={
                        "Bucket": self._bucket,
                        "Key": document.object_key,
                        "ContentLength": document.expected_size_bytes,
                        "ContentType": document.expected_content_type,
                        "ChecksumSHA256": checksum_header(document),
                        "IfNoneMatch": "*",
                    },
                    ExpiresIn=seconds,
                    HttpMethod="PUT",
                )
                parts = urlsplit(url)
                query = parse_qs(parts.query)
                signed_at = datetime.strptime(query["X-Amz-Date"][0], "%Y%m%dT%H%M%SZ")
                expires_at = signed_at.replace(tzinfo=UTC) + timedelta(
                    seconds=int(query["X-Amz-Expires"][0])
                )
                if parts.scheme != "https":
                    raise StorageUnavailable("invalid_signature")
                if datetime.now(UTC) < expires_at <= document.upload_deadline:
                    return SignedUpload(url, expires_at)
        except (BotoCoreError, ClientError):
            raise StorageUnavailable("signing_failed") from None
        except (KeyError, ValueError, OverflowError):
            raise StorageUnavailable("invalid_signature") from None
        raise StorageUnavailable("signing_deadline")

    async def verify(self, document: Document) -> Verification:
        return await anyio.to_thread.run_sync(self._verify, document, limiter=self._worker_limit)

    def _verify(self, document: Document) -> Verification:
        try:
            client = self._s3()
            address = {"Bucket": self._bucket, "Key": document.object_key}
            head = client.head_object(**address, ChecksumMode="ENABLED")
        except ClientError as error:
            code = error.response.get("Error", {}).get("Code")
            status = error.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
            if status == 404 and code in {"404", "NoSuchKey", "NotFound"}:
                return "missing"
            raise StorageUnavailable("head_failed") from None
        except BotoCoreError:
            raise StorageUnavailable("head_failed") from None

        if type(head.get("ContentLength")) is not int or not head.get("ETag"):
            raise StorageUnavailable("invalid_metadata")
        if (
            head["ContentLength"] != document.expected_size_bytes
            or head.get("ContentType") != document.expected_content_type
            or head.get("ChecksumSHA256") != checksum_header(document)
        ):
            return "object_mismatch"

        try:
            result = client.get_object(**address, Range="bytes=0-4", IfMatch=head["ETag"])
            with closing(result["Body"]) as body:
                if (
                    result.get("ResponseMetadata", {}).get("HTTPStatusCode") != 206
                    or result.get("ContentRange") != f"bytes 0-4/{document.expected_size_bytes}"
                ):
                    raise StorageUnavailable("invalid_range")
                header = body.read(6)
        except (BotoCoreError, ClientError, KeyError):
            raise StorageUnavailable("range_failed") from None
        if len(header) != 5:
            raise StorageUnavailable("invalid_range")
        return "verified" if header == b"%PDF-" else "invalid_pdf_header"
