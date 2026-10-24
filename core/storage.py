"""S3/R2-backed product image storage with tenant-scoped keys and signed reads."""
from uuid import uuid4
from core.config import settings
from db.tenant_scope import current_tenant_id


class ObjectStorageUnavailable(RuntimeError):
    """Object storage is unconfigured or not reachable."""


class S3ObjectStorage:
    def __init__(self, client=None):
        self._client = client

    @property
    def configured(self) -> bool:
        return bool(settings.S3_BUCKET)

    def _s3(self):
        if not self.configured:
            raise ObjectStorageUnavailable("S3/R2 object storage is not configured.")
        if self._client is None:
            try:
                import boto3
                self._client = boto3.client("s3", region_name=settings.S3_REGION or None,
                                            endpoint_url=settings.S3_ENDPOINT_URL or None)
            except ImportError as exc:
                raise ObjectStorageUnavailable("The S3 storage dependency is unavailable.") from exc
        return self._client

    def upload(self, content: bytes, extension: str, content_type: str) -> str:
        key = f"{current_tenant_id.get()}/products/{uuid4().hex}{extension}"
        try:
            self._s3().put_object(Bucket=settings.S3_BUCKET, Key=key, Body=content,
                                  ContentType=content_type)
            return f"s3://{settings.S3_BUCKET}/{key}"
        except Exception as exc:
            raise ObjectStorageUnavailable("Could not store the uploaded product image.") from exc

    def read(self, uri: str) -> tuple[bytes, str]:
        bucket, key = self._parse_uri(uri)
        try:
            response = self._s3().get_object(Bucket=bucket, Key=key)
            return response["Body"].read(), response.get("ContentType", "application/octet-stream")
        except Exception as exc:
            raise ObjectStorageUnavailable("Could not read the stored product image.") from exc

    def signed_url(self, uri: str, expires: int = 900) -> str:
        bucket, key = self._parse_uri(uri)
        try:
            return self._s3().generate_presigned_url("get_object", Params={"Bucket": bucket, "Key": key},
                                                     ExpiresIn=expires)
        except Exception as exc:
            raise ObjectStorageUnavailable("Could not create a signed image URL.") from exc

    @staticmethod
    def _parse_uri(uri: str) -> tuple[str, str]:
        if not uri.startswith("s3://"):
            raise ObjectStorageUnavailable("Invalid object-storage URI.")
        bucket, separator, key = uri[5:].partition("/")
        expected_prefix = current_tenant_id.get() + "/"
        if bucket != settings.S3_BUCKET or not separator or not key.startswith(expected_prefix):
            raise ObjectStorageUnavailable("Object is outside the current tenant's storage namespace.")
        return bucket, key


object_storage = S3ObjectStorage()
