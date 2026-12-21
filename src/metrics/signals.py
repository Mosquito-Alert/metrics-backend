import logging

from django.db import transaction
from django.db.models.signals import post_delete
from django.dispatch import receiver

from src.metrics.models import Metric, MetricValue

logger = logging.getLogger(__name__)


@receiver(post_delete, sender=Metric)
def delete_metric_values(sender, instance, **kwargs):
    """
    Deletes the values of a deleted metric, which are in ClickHouse: there are no foreign keys or cascades between
    the databases. It runs once the deletion is committed, so a rolled back deletion keeps them. If it fails, the
    values are left without metric: the command delete_orphan_metric_values removes them.

    post_delete is also sent for every metric of a queryset deletion (e.g. the admin's bulk action).
    """
    metric_id = instance.pk

    def delete():
        try:
            MetricValue.objects.delete_metric(metric_id)
        except Exception:
            logger.exception(f"Could not delete the values of the deleted metric {metric_id}.")

    transaction.on_commit(delete, using='default')
