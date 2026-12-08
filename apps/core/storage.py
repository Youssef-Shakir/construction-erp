"""
S3 storage tuned for the MinIO server behind Cloudflare.

That server answers HEAD on a missing key with 403 Forbidden (instead of 404)
when the key's "folder" does not exist yet, e.g. expenses/expense/12/<uuid>.pdf
for a brand-new document. Django asks exists() before every save to pick a free
name, so the stock S3Storage raised and the upload crashed with a 500.

A 403 on HEAD is treated as "does not exist". This hides nothing: names are
UUIDs, and if the key genuinely lacks permission the following PUT fails with
its own clear error.
"""
from botocore.exceptions import ClientError
from storages.backends.s3 import S3Storage


class MinioS3Storage(S3Storage):
    def exists(self, name):
        try:
            return super().exists(name)
        except ClientError as exc:
            if exc.response.get('Error', {}).get('Code') in ('403', 'Forbidden', 'AccessDenied'):
                return False
            raise
