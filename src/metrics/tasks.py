import heapq
import os
from datetime import datetime, timedelta, timezone

import h3
import numpy as np
import pandas as pd
import pyarrow as pa
import rasterio
from celery import shared_task
from dateutil import parser
from django.conf import settings
from django.db import transaction
from h3ronpy.pandas.raster import rasterize_cells
from rasterio.warp import Resampling, calculate_default_transform, reproject
from rest_framework.exceptions import ValidationError

from project.s3 import s3_client
from src.metrics import models
from src.utils.datetime import clean_time_field


def clean_file(file_path: str):
    """
    Deletes temporary file after processing.
    """
    if os.path.exists(file_path):
        os.remove(file_path)


# The most items an error lists: a file can have millions of wrong cells, and the error is stored in Redis (the
# task result), in MetricVersion.error and in the response of /tasks/{id}/status/.
MAX_ERROR_ITEMS = 100


def error_items(key: str, items) -> dict:
    """
    The first MAX_ERROR_ITEMS of the items (in order), and then how many more there are.
    """
    items = [str(x) for x in items]
    first = heapq.nsmallest(MAX_ERROR_ITEMS, items)
    if len(items) > MAX_ERROR_ITEMS:
        first.append(f"... and {len(items) - MAX_ERROR_ITEMS} more")
    return {key: first}


def validate_cells(cells, metric: models.Metric):
    """
    Validates that the cells are valid H3 cells with the resolution of the metric.
    """
    invalid = [
        str(h3_index) for h3_index in cells
        if not isinstance(h3_index, str)
        or not h3.is_valid_cell(h3_index)
        or h3.get_resolution(h3_index) != metric.h3_resolution
    ]
    if invalid:
        raise ValidationError(error_items("invalid_h3_index", invalid))


def validate_sparse_cells(df: pd.DataFrame, metric: models.Metric):
    """
    Validates the cells of a sparse metric, which are not compared with the existing spatial dimensions.
    """
    validate_cells(df["h3_index"].unique(), metric)

    duplicated = df.loc[df["h3_index"].duplicated(), "h3_index"].unique()
    if len(duplicated):
        raise ValidationError(error_items("duplicated_h3_index", duplicated))


def read_metric_file(file_path: str) -> pd.DataFrame:
    """
    Reads the CSV of an upload, with the columns h3_index and value.
    """
    try:
        df = pd.read_csv(file_path, usecols=["h3_index", "value"], dtype={"h3_index": str})
    except Exception as e:
        raise ValidationError(f"Error reading CSV: {str(e)}")

    if df.empty:
        raise ValidationError("The uploaded CSV file is empty — no rows found.")
    return df[["h3_index", "value"]]


def validate_full_cells(h3_set: set, metric: models.Metric):
    """
    Validates that the cells of a full metric are exactly its spatial dimensions.
    """
    db_h3 = set(
        models.MetricSpatialDimension.objects
        .filter(metric=metric)
        .values_list('h3_index', flat=True)
        .iterator(chunk_size=100000)
    )
    if not db_h3:
        raise ValidationError("No spatial dimensions found in DB for this metric.")
    if h3_set != db_h3:
        raise ValidationError({
            **error_items("missing_in_db", h3_set - db_h3),
            **error_items("extra_in_db", db_h3 - h3_set),
        })


def snapshot_loading_message(version: models.MetricVersion) -> str:
    return (f"Version {version.number} of the metric is loading as a snapshot, which will replace all its values. "
            f"Upload the file again once it has finished (see the versions of the metric).")


@shared_task
def create_metric_values(file_path: str, time: str, type: str, metric_id: int):
    """
    Creates (or replaces) the metric values of a time from a given file.
    The whole file is validated before the stored values of that time are touched, so a rejected upload keeps them.
    """
    metric = models.Metric.objects.select_related('group').get(id=metric_id)
    is_sparse = metric.spatial_coverage == models.Metric.SpatialCoverage.SPARSE

    # The endpoint rejects uploads while a snapshot is loading, but one may have started since this task was queued.
    # Its activation would replace these values, so fail loudly instead of losing them.
    loading_version = metric.get_loading_version()
    if loading_version is not None:
        clean_file(file_path)
        raise ValidationError(snapshot_loading_message(loading_version))

    # --- Read and validate the file ---
    try:
        df = read_metric_file(file_path)
        h3_set = set(df["h3_index"].unique())
        if is_sparse:
            validate_sparse_cells(df, metric)
        else:
            validate_full_cells(h3_set, metric)

        metrics_to_create = []
        for h3_index, value in df.itertuples(index=False, name=None):
            obj = models.MetricValue(
                metric_id=metric.id,
                time=time,
                h3_index=h3_index,
                value=value if pd.notna(value) else None,
                version=metric.active_version,
            )
            obj.clean(metric, bulk=True)
            metrics_to_create.append(obj)
    finally:
        clean_file(file_path)

    print(f"Prepared {len(metrics_to_create)} MetricValue objects for bulk creation, for {time}.")

    if is_sparse:
        models.MetricSpatialDimension.objects.bulk_create(
            [models.MetricSpatialDimension(metric=metric, h3_index=h3_index) for h3_index in h3_set],
            batch_size=2000,
            ignore_conflicts=True
        )

    # --- Create or update the time dimension (rejects invalid type changes before deleting anything) ---
    previous_time_dimension = models.MetricTimeDimension.objects.filter(metric=metric, time=time).first()
    time_dimension, _ = models.MetricTimeDimension.objects.update_or_create(
        metric=metric,
        time=time,
        defaults={'type': type}
    )

    if previous_time_dimension:
        print("Time dimension already has cells, deleting existing MetricValues for this time.")
        models.MetricValue.objects.lightweight_delete(
            metric.id, version=metric.active_version, time=time_dimension.time)
        time_dimension.total_cells = 0
        time_dimension.save()

    # --- Bulk insert ---
    models.MetricValue.objects.bulk_create(
        metrics_to_create,
        batch_size=100_000
    )

    if len(metrics_to_create) != models.MetricValue.objects.for_metric(metric).filter(
            time=time_dimension.time).count():
        print("Mismatch in created MetricValue objects.")
        models.MetricValue.objects.lightweight_delete(
            metric.id, version=metric.active_version, time=time_dimension.time)
        time_dimension.total_cells = 0
        time_dimension.save()
        raise ValidationError("Error creating MetricValue objects.")

    time_dimension.total_cells = len(metrics_to_create)
    time_dimension.save()

    # --- Refresh predictions once all metrics are created ---
    if metric.is_predictable:
        for metric_value in metrics_to_create:
            metric_value.refresh_prediction()

    print(f"MetricValues created successfully for time {time}.")

    # Queued here instead of chained to this task: a chain would fail the upload when only the raster failed, and the
    # uploader would send the file again. The raster task has its own status, with its ID in this task's result.
    raster_task_id = None
    if metric.is_rasterized:
        raster_task_id = rasterize_cells_for_time_dimension.delay(time_dimension.id).id

    return {
        "time": time_dimension.time.isoformat(),
        "type": models.MetricTimeDimension.MetricValueType(time_dimension.type).name.lower(),
        "values": len(metrics_to_create),
        "raster_task_id": raster_task_id,
    }


SNAPSHOT_COLUMNS = ["time", "h3_index", "value"]


def read_snapshot_file(file_path: str, metric: models.Metric) -> pd.DataFrame:
    """
    Reads and validates the file of a snapshot: a CSV (optionally gzipped) with the columns time, h3_index and value.
    Times are converted to UTC and truncated to the time step of the metric.
    """
    try:
        df = pd.read_csv(file_path, usecols=SNAPSHOT_COLUMNS, dtype={"time": str, "h3_index": str})
    except Exception as e:
        raise ValidationError(f"Error reading CSV: {str(e)}")
    df = df[SNAPSHOT_COLUMNS]

    if df.empty:
        raise ValidationError("The uploaded CSV file is empty — no rows found.")
    if df["time"].isna().any() or df["value"].isna().any():
        raise ValidationError("The columns time and value cannot have empty values.")

    now = datetime.now(timezone.utc)
    cleaned_times, invalid, future = {}, [], []
    for raw in df["time"].unique():
        try:
            parsed = parser.isoparse(raw)
        except ValueError:
            invalid.append(raw)
            continue
        parsed = parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)
        if parsed > now:
            future.append(raw)
        cleaned_times[raw] = clean_time_field(parsed, metric)
    if invalid:
        raise ValidationError(error_items("invalid_time", invalid))
    if future:
        raise ValidationError(error_items("future_time", future))
    df["time"] = pd.to_datetime(df["time"].map(cleaned_times), utc=True)

    validate_cells(df["h3_index"].unique(), metric)

    duplicated = df.duplicated(["time", "h3_index"])
    if duplicated.any():
        raise ValidationError({
            "duplicated_time_h3_index": df.loc[duplicated, ["time", "h3_index"]].astype(str).head(100).values.tolist()
        })

    if metric.aggregation == models.Metric.Aggregation.PROBABILITY_UNION:
        if not df["value"].between(0, 1).all():
            raise ValidationError("The values must be between 0 and 1 for probability union metrics.")

    return df


def validate_snapshot_full_cells(df: pd.DataFrame, metric: models.Metric):
    """
    Validates that every time of a full metric has exactly its spatial dimensions.
    """
    db_h3 = set(
        models.MetricSpatialDimension.objects
        .filter(metric=metric)
        .values_list('h3_index', flat=True)
        .iterator(chunk_size=100000)
    )
    if not db_h3:
        raise ValidationError("No spatial dimensions found in DB for this metric.")
    extra = set(df["h3_index"].unique()) - db_h3
    if extra:
        raise ValidationError(error_items("missing_in_db", extra))
    # Without duplicates or extra cells, a time with as many cells as the metric has all of them
    counts = df.groupby("time").size()
    incomplete = counts[counts != len(db_h3)]
    if len(incomplete):
        raise ValidationError(error_items("incomplete_time", incomplete.index))


def validate_snapshot_data_loss(df: pd.DataFrame, metric: models.Metric):
    """
    Rejects a snapshot that loses too many values or times compared with the served data, which usually means that
    the file is truncated or incomplete.
    """
    served = dict(metric.time_dimensions.values_list('time', 'total_cells'))
    if not served:
        return
    max_loss = settings.METRICS_SNAPSHOT_MAX_LOSS
    lost_times = set(served) - {time.to_pydatetime() for time in df["time"].unique()}
    served_values = sum(served.values())
    if len(lost_times) > max_loss * len(served) or len(df) < (1 - max_loss) * served_values:
        raise ValidationError({
            "data_loss": (
                f"The snapshot has {len(df)} values (served: {served_values}) and lacks {len(lost_times)} of the "
                f"{len(served)} served times, more than the allowed {max_loss:.1%}. Upload it with allow_data_loss "
                "if this is intended."
            )
        })


def activate_metric_version(version: models.MetricVersion, df: pd.DataFrame) -> bool:
    """
    Makes the version the served one and replaces the time dimensions of the metric, in one transaction.
    Returns False if the version is not loading anymore (e.g. it was marked as failed for being stale), or if a later
    version was activated meanwhile.
    """
    with transaction.atomic():
        # The metric lock serializes the activations and the clean up of stale versions (fail_stale_metric_versions)
        metric = models.Metric.objects.select_for_update().get(pk=version.metric_id)
        version.refresh_from_db(fields=['status'])
        if version.status != models.MetricVersion.Status.LOADING:
            return False
        if metric.active_version > version.number:
            version.status = models.MetricVersion.Status.SUPERSEDED
            version.save(update_fields=['status'])
            return False

        counts = {time.to_pydatetime(): int(n) for time, n in df.groupby("time").size().items()}
        existing = {td.time: td for td in metric.time_dimensions.all()}
        to_create, to_update = [], []
        for time, n in counts.items():
            time_dimension = existing.pop(time, None)
            if time_dimension is None:
                to_create.append(models.MetricTimeDimension(
                    metric=metric, time=time, total_cells=n,
                    type=models.MetricTimeDimension.MetricValueType.REANALYSIS))
            else:
                time_dimension.total_cells = n
                time_dimension.type = models.MetricTimeDimension.MetricValueType.REANALYSIS
                to_update.append(time_dimension)
        # bulk_create and bulk_update skip save(), which would count the values of the still active version
        models.MetricTimeDimension.objects.bulk_create(to_create, batch_size=5000)
        models.MetricTimeDimension.objects.bulk_update(to_update, ['total_cells', 'type'], batch_size=5000)
        models.MetricTimeDimension.objects.filter(pk__in=[td.pk for td in existing.values()]).delete()

        metric.versions.filter(status=models.MetricVersion.Status.ACTIVE).update(
            status=models.MetricVersion.Status.SUPERSEDED)
        version.status = models.MetricVersion.Status.ACTIVE
        version.activated_at = datetime.now(timezone.utc)
        version.save(update_fields=['status', 'activated_at'])
        models.Metric.objects.filter(pk=metric.pk).update(active_version=version.number)
    return True


def fail_stale_metric_versions(metric_id: int = None, max_age: timedelta = None, exclude_version_id: int = None,
                               dry_run: bool = False) -> list[models.MetricVersion]:
    """
    Marks as failed the versions that are still loading after max_age (METRICS_SNAPSHOT_STALE_HOURS by default), and
    deletes their values. Their load died without finishing (e.g. the worker was killed), so nothing else would.

    A version is only known to be stuck by its age: a load that is just slow is also loading. If one of them was
    still running, it is not activated (see activate_metric_version) and deletes its values when it finishes.
    """
    if max_age is None:
        max_age = timedelta(hours=settings.METRICS_SNAPSHOT_STALE_HOURS)
    stale = models.MetricVersion.objects.filter(
        status=models.MetricVersion.Status.LOADING, created_at__lt=models.MetricVersion.stale_before(max_age))
    if metric_id is not None:
        stale = stale.filter(metric_id=metric_id)
    if exclude_version_id is not None:
        stale = stale.exclude(pk=exclude_version_id)
    stale = list(stale.select_related('metric'))
    if dry_run:
        return stale

    failed = []
    for version in stale:
        with transaction.atomic():
            models.Metric.objects.select_for_update().get(pk=version.metric_id)
            updated = models.MetricVersion.objects.filter(
                pk=version.pk, status=models.MetricVersion.Status.LOADING
            ).update(
                status=models.MetricVersion.Status.FAILED,
                error=f"Stale: still loading after {max_age}. Its load did not finish (e.g. the worker was killed).",
            )
        if updated:
            models.MetricValue.objects.lightweight_delete(version.metric_id, version=version.number)
            print(f"Version {version.number} of the metric {version.metric.key} was stale: marked as failed.")
            failed.append(version)
    return failed


@shared_task
def create_metric_snapshot(file_path: str, version_id: int):
    """
    Loads a snapshot: a file with all the values of a metric (time, h3_index, value), which replaces all the served
    values at once. The values are inserted as a new version, which is only served once it is complete. Then the
    older versions are deleted.
    """
    version = models.MetricVersion.objects.select_related('metric__group').get(id=version_id)
    metric = version.metric
    if version.status != models.MetricVersion.Status.LOADING:
        # E.g. it waited in the queue so long that it was marked as failed for being stale
        clean_file(file_path)
        print(f"Version {version.number} of the metric {metric.key} is not loading anymore: skipped.")
        return {"version": version.number, "status": models.MetricVersion.Status(version.status).name.lower()}

    inserted = False
    try:
        # The earlier loads of the metric that died without finishing
        # (not this one, even if it waited long in the queue)
        fail_stale_metric_versions(metric_id=metric.id, exclude_version_id=version.id)

        try:
            df = read_snapshot_file(file_path, metric)
        finally:
            clean_file(file_path)

        if metric.spatial_coverage == models.Metric.SpatialCoverage.SPARSE:
            models.MetricSpatialDimension.objects.bulk_create(
                [models.MetricSpatialDimension(metric=metric, h3_index=h) for h in df["h3_index"].unique()],
                batch_size=2000,
                ignore_conflicts=True
            )
        else:
            validate_snapshot_full_cells(df, metric)
        if not version.allow_data_loss:
            validate_snapshot_data_loss(df, metric)

        version.total_values, version.total_times = len(df), df["time"].nunique()
        version.save(update_fields=['total_values', 'total_times'])

        # One insert per year, so every insert writes to a single partition (the table is partitioned by metric and
        # year) and creates one data part
        inserted = True
        df = df.sort_values(["time", "h3_index"])
        for _, year in df.groupby(df["time"].dt.year):
            # QuerySet.bulk_create: the manager one groups the inserts by time
            models.MetricValue.objects.get_queryset().bulk_create([
                models.MetricValue(
                    metric_id=metric.id, h3_index=h3_index, time=time.to_pydatetime(), value=float(value),
                    version=version.number)
                for time, h3_index, value in year.itertuples(index=False, name=None)
            ], batch_size=1_000_000)

        stored = models.MetricValue.objects.filter(metric_id=metric.id, version=version.number).count()
        if stored != len(df):
            raise ValidationError(f"Error creating MetricValue objects: {stored} stored of {len(df)}.")

        if not activate_metric_version(version, df):
            models.MetricValue.objects.lightweight_delete(metric.id, version=version.number)
            status = models.MetricVersion.Status(version.status).name.lower()
            print(f"Version {version.number} of the metric {metric.key} was not activated: it is {status}.")
            return {"version": version.number, "status": status}
    except Exception as e:
        version.status = models.MetricVersion.Status.FAILED
        version.error = str(getattr(e, 'detail', e))[:10000]
        version.save(update_fields=['status', 'error'])
        if inserted:
            models.MetricValue.objects.lightweight_delete(metric.id, version=version.number)
        raise

    # The older versions are no longer served. This hides their rows at once; ClickHouse frees their disk space
    # later, when it merges the data parts (see MetricValueManager.lightweight_delete).
    models.MetricValue.objects.lightweight_delete(metric.id, version_lt=version.number)
    print(f"Version {version.number} of the metric {metric.key} activated: {len(df)} values.")

    if metric.is_rasterized:
        for time_dimension_id in metric.time_dimensions.values_list('id', flat=True):
            rasterize_cells_for_time_dimension.delay(time_dimension_id)

    return {"version": version.number, "status": "active", "values": len(df), "times": version.total_times}


@shared_task
def rasterize_cells_for_time_dimension(time_dimension_id: int):
    """
    Rasterizes H3 cells for a given time (specified in the time dimension).
    """
    time_dimension = models.MetricTimeDimension.objects.get(id=time_dimension_id)

    metric = models.Metric.objects.select_related('group').get(id=time_dimension.metric_id)

    print("Starting rasterization for time dimension: ", time_dimension.id, " for the metric: ", metric.key)

    metrics = models.MetricValue.objects.for_metric(metric).filter(
        time=time_dimension.time
    ).values("h3_index", "value").iterator(10000)

    df = pd.DataFrame.from_records(metrics)

    if df.empty:
        print("No MetricValues found for rasterization.")
        return

    # Filter out cells crossing the antimeridian
    df["latlong"] = df["h3_index"].apply(lambda x: h3.cell_to_boundary(x))

    def long_diff_exceeds_180(latlong_tuple):
        longs = [lon for _, lon in latlong_tuple]
        return not (max(longs) - min(longs)) > 180
    filtered_df = df[df["latlong"].apply(long_diff_exceeds_180)].reset_index(drop=True)

    # Convert h3_index from hex string to integer
    filtered_df["h3_index"] = filtered_df["h3_index"].astype(str).apply(lambda x: int(x, 16))

    # Convert to PyArrow arrays
    h3_array = pa.array(filtered_df["h3_index"])
    val_array = pa.array(filtered_df["value"].round(1))

    # Rasterize
    nodata_value = -1
    size = 10000
    array, transform = rasterize_cells(
        h3_array,
        val_array,
        size=(size, size),
        nodata_value=nodata_value
    )

    # Transform the val_array to float32
    array = array.astype(np.float32)

    # Reproject to 3857
    src_crs = "EPSG:4326"
    dst_crs = "EPSG:3857"
    height, width = size, size  # array.shape
    dst_transform, dst_width, dst_height = calculate_default_transform(
        src_crs, dst_crs, width, height, *rasterio.transform.array_bounds(height, width, transform)
    )
    dst_array = np.empty((dst_height, dst_width), dtype=array.dtype)
    reproject(
        source=array,
        destination=dst_array,
        src_transform=transform,
        src_nodata=nodata_value,
        src_crs=src_crs,
        dst_transform=dst_transform,
        dst_crs=dst_crs,
        resampling=Resampling.bilinear
    )

    cog_profile = {
        "driver": "COG",
        "dtype": dst_array.dtype,
        "height": dst_height,
        "width": dst_width,
        "count": 1,
        "crs": dst_crs,
        "transform": dst_transform,
        "compress": "deflate",
        "blockxsize": 256,
        "blockysize": 256,
        "tiled": True,
        "nodata": nodata_value
    }
    # Save to GeoTIFF and upload to S3
    temp_dir = os.environ.get('SHARED_TEMP_DIR', "/tmp")
    temp_tiff_path = f"{temp_dir}/{time_dimension.id}_raster.tiff"

    with rasterio.open(temp_tiff_path, "w", **cog_profile) as dst:
        dst.write(dst_array, 1)

    s3_client.upload_file(temp_tiff_path, settings.S3_BUCKET_NAME, time_dimension.raster_key)
    clean_file(temp_tiff_path)

    print(f"Rasterization complete for time dimension {time_dimension.id}.")
