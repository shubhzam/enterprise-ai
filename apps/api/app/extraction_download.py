import json
import os
import signal
import sys
from pathlib import Path

from app.document_storage import S3DocumentStorage, SourceMismatch, SourceMissing, StorageUnavailable, VerifiedSource
from app.extraction_limits import DOWNLOAD_SECONDS, ChildExit

BUCKET_SETTINGS = ("DOCUMENT_UPLOAD_BUCKET", "DOCUMENT_UPLOAD_REGION")
LOCAL_SETTINGS = (
    "DOCUMENT_UPLOAD_LOCAL_ENDPOINT",
    "DOCUMENT_UPLOAD_LOCAL_ACCESS_KEY", "DOCUMENT_UPLOAD_LOCAL_SECRET_KEY", "DOCUMENT_UPLOAD_LOCAL_CA_FILE",
)
STORAGE_MODE = "DOCUMENT_EXTRACTION_STORAGE"
AWS_SETTINGS = (
    "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN", "AWS_SECURITY_TOKEN",
    "AWS_PROFILE", "AWS_DEFAULT_PROFILE", "AWS_CONFIG_FILE", "AWS_SHARED_CREDENTIALS_FILE", "AWS_CA_BUNDLE",
    "AWS_ROLE_ARN", "AWS_ROLE_SESSION_NAME", "AWS_WEB_IDENTITY_TOKEN_FILE",
    "AWS_CONTAINER_CREDENTIALS_RELATIVE_URI", "AWS_CONTAINER_CREDENTIALS_FULL_URI",
    "AWS_CONTAINER_AUTHORIZATION_TOKEN", "AWS_CONTAINER_AUTHORIZATION_TOKEN_FILE",
    "AWS_EC2_METADATA_DISABLED", "AWS_METADATA_SERVICE_TIMEOUT", "AWS_METADATA_SERVICE_NUM_ATTEMPTS",
    "AWS_DEFAULT_REGION", "AWS_STS_REGIONAL_ENDPOINTS", "HOME", "PATH",
)


def extraction_storage() -> S3DocumentStorage:
    mode = os.environ.get(STORAGE_MODE, "minio")
    if mode == "minio":
        if not all(os.environ.get(key) for key in LOCAL_SETTINGS[:-1]):
            raise ValueError("MinIO extraction requires an explicit loopback endpoint and credentials")
    elif mode == "s3":
        if any(key in os.environ for key in LOCAL_SETTINGS):
            raise ValueError("S3 extraction requires MinIO settings to be unset")
    else:
        raise ValueError("DOCUMENT_EXTRACTION_STORAGE must be 'minio' or 's3'")
    storage = S3DocumentStorage.from_environment()
    if storage is None:
        raise ValueError("Extraction requires DOCUMENT_UPLOAD_BUCKET and DOCUMENT_UPLOAD_REGION")
    return storage


def storage_environment() -> dict[str, str]:
    extraction_storage()  # Validate configuration before claiming work.
    mode = os.environ.get(STORAGE_MODE, "minio")
    settings = BUCKET_SETTINGS + (LOCAL_SETTINGS if mode == "minio" else AWS_SETTINGS)
    environment = {STORAGE_MODE: mode, **{key: os.environ[key] for key in settings if key in os.environ}}
    if mode == "s3":
        environment.setdefault("AWS_DEFAULT_REGION", environment["DOCUMENT_UPLOAD_REGION"])
    return environment


def main(manifest: Path, destination: Path) -> ChildExit:
    storage = extraction_storage()
    source = VerifiedSource(**json.loads(manifest.read_text(encoding="utf-8")))
    try:
        storage.download_verified(source, destination)
    except SourceMissing:
        return ChildExit.SOURCE_MISSING
    except SourceMismatch:
        return ChildExit.SOURCE_MISMATCH
    except StorageUnavailable:
        return ChildExit.STORAGE_UNAVAILABLE
    return ChildExit.OK


if __name__ == "__main__":
    signal.setitimer(signal.ITIMER_REAL, DOWNLOAD_SECONDS)
    sys.exit(main(Path(sys.argv[1]), Path(sys.argv[2])))
