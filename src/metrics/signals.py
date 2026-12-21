import logging

from django.db import transaction
from django.db.models.signals import post_delete
from django.dispatch import receiver

from src.metrics import storage
from src.metrics.models import Metric, MetricTimeDimension, MetricValue

logger = logging.getLogger(__name__)


@receiver(post_delete, sender=Metric)
def delete_metric_values(sender, instance, **kwargs):
    """
    Deletes the values of a deleted metric, which are in ClickHouse: there are no foreign keys or cascades between
    the databases. It runs once the deletion is committed, so a rolled back deletion keeps them. If it fails, the
    values are left without metric: the command delete_orphan_metric_values removes them.

    It also deletes the rasters of the metric (its whole rasters folder in the S3 bucket).

    post_delete is also sent for every metric of a queryset deletion (e.g. the admin's bulk action).
    """
    metric_id = instance.pk
    # Computed now: after the commit, the metric (and maybe its group) is gone
    rasters_prefix = instance.rasters_prefix

    def delete():
        try:
            MetricValue.objects.delete_metric(metric_id)
        except Exception:
            logger.exception(f"Could not delete the values of the deleted metric {metric_id}.")
        storage.delete_folder(rasters_prefix)

    transaction.on_commit(delete, using='default')


@receiver(post_delete, sender=MetricTimeDimension)
def delete_time_dimension_raster(sender, instance, origin=None, **kwargs):
    """
    Deletes the raster of a deleted time (for example, a time that a new snapshot of the metric doesn't have), once
    the deletion is committed. A metric that was never rasterized has no rasters, and deleting them is a no-op.
    """
    if isinstance(origin, Metric):
        return  # The metric is being deleted: delete_metric_values deletes its whole rasters folder
    key = instance.raster_key  # Computed now, while the metric still exists
    transaction.on_commit(lambda: storage.delete_files([key]), using='default')
