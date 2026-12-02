import asyncio
import hashlib
from datetime import UTC, datetime, timedelta
from io import BytesIO
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import boto3
import pytest
from botocore.config import Config
from botocore.stub import Stubber

from app.document_storage import S3DocumentStorage, StorageUnavailable, checksum_header
from app.document_store import Document

BUCKET = "synthetic-enterprise-ai-uploads"


@pytest.fixture
def adapter():
    storage = S3DocumentStorage(BUCKET, "us-east-1")
    storage._client = boto3.client(
        "s3",
        region_name="us-east-1",
        aws_access_key_id="synthetic-key-for-test",
        aws_secret_access_key="synthetic-secret-for-test",
        config=Config(signature_version="s3v4"),
    )
    return storage


@pytest.fixture
def document():
    actor, tenant, document_id = uuid4(), uuid4(), uuid4()
    body = b"%PDF-1.7\nsynthetic"
    now = datetime.now(UTC)
    return Document(
        document_id,
        tenant,
        actor,
        uuid4(),
        f"tenants/{tenant}/documents/{document_id}.pdf",
        "employee_handbook.pdf",
        "application/pdf",
        len(body),
        hashlib.sha256(body).digest(),
        "pending",
        now,
        now + timedelta(minutes=5),
    )


def test_offline_signer_binds_upload_contract(adapter, document, monkeypatch):
    generate = adapter._client.generate_presigned_url

    def check(operation, *, Params, ExpiresIn, HttpMethod):
        assert operation == "put_object"
        assert HttpMethod == "PUT"
        assert Params == {
            "Bucket": BUCKET,
            "Key": document.object_key,
            "ContentLength": document.expected_size_bytes,
            "ContentType": "application/pdf",
            "ChecksumSHA256": checksum_header(document),
            "IfNoneMatch": "*",
        }
        assert 0 < ExpiresIn <= 300
        return generate(operation, Params=Params, ExpiresIn=ExpiresIn, HttpMethod=HttpMethod)

    monkeypatch.setattr(adapter._client, "generate_presigned_url", check)
    signed = asyncio.run(adapter.sign(document))
    parts = urlsplit(signed.url)
    assert parts.scheme == "https"
    assert parts.netloc.startswith(f"{BUCKET}.s3")
    assert parts.path == f"/{document.object_key}"
    assert parse_qs(parts.query)["X-Amz-SignedHeaders"] == [
        "content-length;content-type;host;if-none-match;x-amz-checksum-sha256"
    ]
    assert datetime.now(UTC) < signed.expires_at <= document.upload_deadline


@pytest.mark.parametrize(
    ("code", "http_status", "expected"),
    [("404", 404, "missing"), ("NoSuchBucket", 404, None), ("403", 403, None), ("503", 503, None)],
)
def test_head_errors_distinguish_missing_from_unavailable(adapter, document, code, http_status, expected):
    with Stubber(adapter._client) as stub:
        stub.add_client_error("head_object", code, http_status_code=http_status)
        if expected is None:
            with pytest.raises(StorageUnavailable, match="head_failed"):
                asyncio.run(adapter.verify(document))
        else:
            assert asyncio.run(adapter.verify(document)) == expected
        stub.assert_no_pending_responses()


@pytest.mark.parametrize(
    ("kind", "expected"),
    [
        ("matched", "verified"),
        ("bad-header", "invalid_pdf_header"),
        ("bad-range", None),
        ("short-range", None),
        ("bad-checksum", "object_mismatch"),
        ("missing-checksum", "object_mismatch"),
        ("bad-length", "object_mismatch"),
        ("bad-type", "object_mismatch"),
    ],
)
def test_verification_compares_metadata_and_closes_range(adapter, document, kind, expected):
    address = {"Bucket": BUCKET, "Key": document.object_key}
    metadata = {
        "ContentLength": document.expected_size_bytes,
        "ContentType": "application/pdf",
        "ChecksumSHA256": checksum_header(document),
        "ETag": '"opaque"',
    }
    if kind == "bad-checksum":
        metadata["ChecksumSHA256"] = "different"
    elif kind == "missing-checksum":
        del metadata["ChecksumSHA256"]
    elif kind == "bad-length":
        metadata["ContentLength"] += 1
    elif kind == "bad-type":
        metadata["ContentType"] = "text/plain"
    with Stubber(adapter._client) as stub:
        stub.add_response("head_object", metadata, {**address, "ChecksumMode": "ENABLED"})
        if expected != "object_mismatch":
            header = {"bad-header": b"hello", "short-range": b"%PDF"}.get(kind, b"%PDF-")
            body = BytesIO(header)
            total = document.expected_size_bytes + int(kind == "bad-range")
            stub.add_response(
                "get_object",
                {
                    "ResponseMetadata": {"HTTPStatusCode": 206},
                    "ContentRange": f"bytes 0-4/{total}",
                    "Body": body,
                },
                {**address, "Range": "bytes=0-4", "IfMatch": '"opaque"'},
            )
        if expected is None:
            with pytest.raises(StorageUnavailable, match="invalid_range"):
                asyncio.run(adapter.verify(document))
        else:
            assert asyncio.run(adapter.verify(document)) == expected
        if expected != "object_mismatch":
            assert body.closed
        stub.assert_no_pending_responses()
