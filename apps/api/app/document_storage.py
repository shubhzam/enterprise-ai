import base64
import hashlib
import os
from contextlib import closing
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from math import floor
from pathlib import Path
from threading import Lock
from typing import Literal, Protocol, runtime_checkable
from urllib.parse import parse_qs, urlsplit

import anyio
import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from app.document_store import MAX_UPLOAD_BYTES, MIN_UPLOAD_BYTES, Document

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


@dataclass(frozen=True)
class VerifiedSource:
    key: str
    size_bytes: int
    content_type: str
    sha256: str


class SourceMissing(Exception):
    pass


class SourceMismatch(Exception):
    pass


def object_missing(error: ClientError) -> bool:
    code = error.response.get("Error", {}).get("Code")
    status = error.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
    return status == 404 and code in {"404", "NoSuchKey", "NotFound"}


class DocumentStorage(Protocol):
    async def sign(self, document: Document) -> SignedUpload | None: ...

    async def verify(self, document: Document) -> Verification: ...


@runtime_checkable
class DocumentSourceStorage(Protocol):
    def download_verified(self, source: VerifiedSource, destination: Path) -> None: ...


@dataclass(frozen=True)
class LocalS3Settings:
    endpoint: str
    access_key: str = field(repr=False)
    secret_key: str = field(repr=False)
    ca_file: str | None = None

    def __post_init__(self) -> None:
        url = urlsplit(self.endpoint)
        if (
            url.scheme != "https" or url.hostname not in {"127.0.0.1", "localhost", "::1"}
            or url.username is not None or url.path not in ("", "/")
            or "?" in self.endpoint or "#" in self.endpoint or not url.port
            or any(char.isspace() or char == "\\" for char in self.endpoint)
        ):
            raise ValueError("DOCUMENT_UPLOAD_LOCAL_ENDPOINT must be an HTTPS loopback origin with a port")
        if not self.access_key or not self.secret_key:
            raise ValueError("Local S3 requires explicit local storage credentials")


class S3DocumentStorage:
    def __init__(self, bucket: str, region: str, *, local: LocalS3Settings | None = None):
        self._bucket = bucket
        self._region = region
        self._local = local
        self._client = None
        self._client_lock = Lock()
        self._worker_limit = anyio.CapacityLimiter(8)

    @classmethod
    def from_environment(cls) -> "S3DocumentStorage | None":
        bucket = os.environ.get("DOCUMENT_UPLOAD_BUCKET")
        region = os.environ.get("DOCUMENT_UPLOAD_REGION")
        endpoint = os.environ.get("DOCUMENT_UPLOAD_LOCAL_ENDPOINT")
        access_key = os.environ.get("DOCUMENT_UPLOAD_LOCAL_ACCESS_KEY")
        secret_key = os.environ.get("DOCUMENT_UPLOAD_LOCAL_SECRET_KEY")
        ca_file = os.environ.get("DOCUMENT_UPLOAD_LOCAL_CA_FILE")
        local = None
        if any(value is not None for value in (endpoint, access_key, secret_key, ca_file)):
            if not endpoint or not bucket or not region:
                raise ValueError("Local S3 requires an explicit endpoint, bucket and region")
            local = LocalS3Settings(endpoint, access_key or "", secret_key or "", ca_file)
        return cls(bucket, region, local=local) if bucket and region else None

    def _s3(self):
        with self._client_lock:
            if self._client is None:
                options = {}
                if self._local is not None:
                    options = {
                        "endpoint_url": self._local.endpoint,
                        "aws_access_key_id": self._local.access_key,
                        "aws_secret_access_key": self._local.secret_key,
                        "verify": self._local.ca_file or True,
                    }
                self._client = boto3.session.Session().client(
                    "s3",
                    region_name=self._region,
                    config=Config(
                        signature_version="s3v4",
                        connect_timeout=2,
                        read_timeout=3,
                        retries={"total_max_attempts": 1},
                        ignore_configured_endpoint_urls=True,
                        s3={"addressing_style": "path"} if self._local else None,
                        proxies={} if self._local else None,
                    ),
                    **options,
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
            if object_missing(error):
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

    def download_verified(self, source: VerifiedSource, destination: Path) -> None:
        if not MIN_UPLOAD_BYTES <= source.size_bytes <= MAX_UPLOAD_BYTES:
            raise SourceMismatch
        digest = hashlib.sha256()
        size = 0
        try:
            result = self._s3().get_object(Bucket=self._bucket, Key=source.key)
            with closing(result["Body"]) as body:
                if (
                    result.get("ResponseMetadata", {}).get("HTTPStatusCode") != 200
                    or type(result.get("ContentLength")) is not int
                    or result.get("ContentRange") is not None
                ):
                    raise StorageUnavailable("invalid_download")
                if result["ContentLength"] != source.size_bytes or result.get("ContentType") != source.content_type:
                    raise SourceMismatch
                with destination.open("xb") as output:
                    for chunk in body.iter_chunks(64 * 1024):
                        size += len(chunk)
                        if size > source.size_bytes:
                            raise SourceMismatch
                        digest.update(chunk)
                        output.write(chunk)
        except ClientError as error:
            if object_missing(error):
                raise SourceMissing from None
            raise StorageUnavailable("download_failed") from None
        except (BotoCoreError, KeyError):
            raise StorageUnavailable("download_failed") from None
        if size != source.size_bytes:
            raise StorageUnavailable("incomplete_download")
        if base64.b64encode(digest.digest()).decode("ascii") != source.sha256:
            raise SourceMismatch
