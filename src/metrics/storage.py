"""
Deletion of the files of the metrics in the S3 bucket.
"""
import logging

from django.conf import settings

from project.s3 import s3_client

logger = logging.getLogger(__name__)

# S3 deletes at most 1000 keys per request
DELETE_BATCH_SIZE = 1000


def delete_files(keys: list[str]) -> int:
    """
    Deletes the given keys from the bucket (missing ones are ignored). Returns the number of keys deleted.
    Errors are logged, not raised: a file left behind must not break the deletion that caused it.
    """
    deleted = 0
    for start in range(0, len(keys), DELETE_BATCH_SIZE):
        batch = keys[start:start + DELETE_BATCH_SIZE]
        try:
            response = s3_client.delete_objects(
                Bucket=settings.S3_BUCKET_NAME,
                Delete={'Objects': [{'Key': key} for key in batch], 'Quiet': True},
            )
        except Exception:
            logger.exception(f"Could not delete {len(batch)} files from the bucket, e.g. {batch[0]}.")
            continue
        errors = response.get('Errors', [])
        for error in errors:
            logger.error(f"Could not delete {error.get('Key')} from the bucket: {error.get('Message')}")
        deleted += len(batch) - len(errors)
    return deleted


def delete_folder(prefix: str) -> int:
    """Deletes every file under the prefix (e.g. "rm0/aedes_albopictus/rasters/"). Returns the number deleted."""
    keys = []
    try:
        for page in s3_client.get_paginator('list_objects_v2').paginate(Bucket=settings.S3_BUCKET_NAME, Prefix=prefix):
            keys.extend(item['Key'] for item in page.get('Contents', []))
    except Exception:
        logger.exception(f"Could not list the files under {prefix} in the bucket.")
        return 0
    return delete_files(keys)
