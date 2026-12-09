"""S3 put/get. Raw files go under the `raw/` prefix of the same bucket Textract reads from.

When AWS credentials are not configured and ENV is not production, files are kept on local disk
under ./var/storage instead (local development and tests). See DECISIONS.md.
"""

from functools import lru_cache
from pathlib import Path

from app.config import settings

LOCAL_ROOT = Path(__file__).resolve().parent.parent / "var" / "storage"


def use_s3() -> bool:
    return bool(settings.AWS_ACCESS_KEY_ID and settings.S3_BUCKET) or settings.is_production


@lru_cache
def _s3():
    import boto3

    return boto3.client("s3", region_name=settings.AWS_REGION)


def raw_key(customer_id, sha256: str, filename: str) -> str:
    safe = "".join(c if c.isalnum() or c in "._-" else "_" for c in filename)[-120:] or "file"
    return f"raw/{customer_id}/{sha256[:16]}-{safe}"


def put_bytes(key: str, data: bytes, content_type: str) -> None:
    if use_s3():
        _s3().put_object(Bucket=settings.S3_BUCKET, Key=key, Body=data, ContentType=content_type)
        return
    path = LOCAL_ROOT / key
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def get_bytes(key: str) -> bytes:
    if use_s3():
        return _s3().get_object(Bucket=settings.S3_BUCKET, Key=key)["Body"].read()
    return (LOCAL_ROOT / key).read_bytes()


def delete_key(key: str) -> None:
    if use_s3():
        _s3().delete_object(Bucket=settings.S3_BUCKET, Key=key)
        return
    (LOCAL_ROOT / key).unlink(missing_ok=True)
