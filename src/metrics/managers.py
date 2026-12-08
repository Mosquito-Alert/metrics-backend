from collections import defaultdict
from django.db import transaction
from django.db.models import Manager

from src.metrics.querysets import MetricQuerySet, MetricValueQuerySet


class MetricGroupManager(Manager):
    """
    Custom manager for the MetricGroup model.
    """

    def get_by_natural_key(self, code):
        return self.get(code=code)


class MetricManager(Manager.from_queryset(MetricQuerySet)):
    """
    Custom manager for the Metric model.
    """

    def get_by_natural_key(self, group_code, code):
        return self.filter_by_natural_key(group_code, code).get()

    def get_by_key(self, key: str):
        """
        Returns the metric of a key such as "rm0.aedes_albopictus" (group code and metric code), or "bites" for a
        metric without group.
        """
        return self.filter_by_key(key).get()


class MetricValueManager(Manager):
    """
    Custom manager for the MetricValue model.
    """

    def get_queryset(self):
        return MetricValueQuerySet(model=self.model, using=self._db, hints=self._hints).filter(value__isnull=False)

    def bulk_create(self, objs, **kwargs):
        """
        Create multiple MetricValue instances in bulk.
        Limitation: all MetricValues must be of the same metric.
        """
        if not objs:
            return []

        values_grouped_by_datetime = defaultdict(list)
        for obj in objs:
            values_grouped_by_datetime[obj.time].append(obj)

        result = []
        with transaction.atomic():
            for grouped_values in values_grouped_by_datetime.values():
                result.extend(super().bulk_create(grouped_values, **kwargs))

        return result

    def filter_by_polygon(self, *args, **kwargs):
        return self.get_queryset().filter_by_polygon(*args, **kwargs)
