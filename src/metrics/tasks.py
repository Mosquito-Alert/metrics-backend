import os

import h3
import numpy as np
import pandas as pd
import pyarrow as pa
import rasterio
from celery import shared_task
from django.conf import settings
from h3ronpy.pandas.raster import rasterize_cells
from rasterio.warp import Resampling, calculate_default_transform, reproject
from rest_framework.exceptions import ValidationError

from project.s3 import s3_client
from src.metrics import models


def clean_file(file_path: str):
    """
    Deletes temporary file after processing.
    """
    if os.path.exists(file_path):
        os.remove(file_path)


def validate_sparse_cells(df: pd.DataFrame, metric: models.Metric):
    """
    Validates the cells of a sparse metric, which are not compared with the existing spatial dimensions.
    """
    invalid = [
        str(h3_index) for h3_index in df["h3_index"].unique()
        if not isinstance(h3_index, str)
        or not h3.is_valid_cell(h3_index)
        or h3.get_resolution(h3_index) != metric.h3_resolution
    ]
    if invalid:
        raise ValidationError({"invalid_h3_index": invalid})

    duplicated = df.loc[df["h3_index"].duplicated(), "h3_index"].unique()
    if len(duplicated):
        raise ValidationError({"duplicated_h3_index": list(duplicated)})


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
            "missing_in_db": list(h3_set - db_h3),
            "extra_in_db": list(db_h3 - h3_set),
        })


@shared_task
def create_metric_values(file_path: str, time: str, type: str, metric_id: int):
    """
    Creates (or replaces) the metric values of a time from a given file.
    The whole file is validated before the stored values of that time are touched, so a rejected upload keeps them.
    """
    metric = models.Metric.objects.select_related('group').get(id=metric_id)
    is_sparse = metric.spatial_coverage == models.Metric.SpatialCoverage.SPARSE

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
    for metric_value in metrics_to_create:
        metric_value.refresh_prediction()

    print(f"MetricValues created successfully for time {time}.")

    # TODO: Better to chain them when calling the first task. For that, see how to retrieve the task IDs.
    if metric.is_rasterized:
        rasterize_cells_for_time_dimension.delay(time_dimension.id)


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
    # Time format to YYYY-MM-DDTHH:MM
    time = time_dimension.time.strftime("%Y-%m-%dT%H:%M")

    # Save to GeoTIFF and upload to S3
    temp_dir = os.environ.get('SHARED_TEMP_DIR', "/tmp")
    temp_tiff_path = f"{temp_dir}/{time_dimension.id}_raster.tiff"

    with rasterio.open(temp_tiff_path, "w", **cog_profile) as dst:
        dst.write(dst_array, 1)

    key = f"{metric.storage_path}/rasters/{time}.tiff"
    s3_client.upload_file(temp_tiff_path, settings.S3_BUCKET_NAME, key)
    clean_file(temp_tiff_path)

    print(f"Rasterization complete for time dimension {time_dimension.id}.")
