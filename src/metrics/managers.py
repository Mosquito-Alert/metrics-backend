from collections import defaultdict
from django.db import connections, router, transaction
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

    def for_metric(self, metric):
        return self.get_queryset().for_metric(metric)

    def lightweight_delete(self, metric_id: int, version: int = None, version_lt: int = None, time=None):
        """
        Deletes the values of a metric that match the given filters (version, versions older than version_lt, time),
        with a ClickHouse lightweight DELETE (the SQL "DELETE FROM ... WHERE ...").

        How the rows disappear:
        1. Immediately (when this method returns): ClickHouse marks the rows as deleted in a hidden column
           (_row_exists) of every data part that contains them. Every query skips them from then on, so for the
           API they are deleted.
        2. Later: the rows are still on disk until ClickHouse merges those data parts. Merges run in the background
           and are decided by ClickHouse itself (nothing in this code starts them); the merged part is written
           without the marked rows, and only then is the disk space freed. A part that is rarely merged (usually a
           large one) can keep its deleted rows for a long time. "OPTIMIZE TABLE ... FINAL" or
           "ALTER TABLE ... APPLY DELETED MASK" force it. The table is partitioned by metric and year, so these
           merges only involve the parts of the same metric: a metric that is replaced often (a snapshot every night)
           has its deleted rows merged away soon, as its new parts merge with the previous ones.

        Why not QuerySet.delete(): django-clickhouse-backend runs it as a mutation ("ALTER TABLE ... DELETE"), which
        rewrites at once every data part that contains a matching row (all the parts of the metric in that year),
        while the lightweight DELETE only writes the hidden column.
        See https://clickhouse.com/docs/sql-reference/statements/delete
        """
        conditions, params = ['metric_id = %s'], [metric_id]
        if version is not None:
            conditions.append('version = %s')
            params.append(version)
        if version_lt is not None:
            conditions.append('version < %s')
            params.append(version_lt)
        if time is not None:
            conditions.append('time = %s')
            params.append(time)
        connection = connections[router.db_for_write(self.model)]
        with connection.cursor() as cursor:
            cursor.execute(
                f'DELETE FROM {connection.ops.quote_name(self.model._meta.db_table)} WHERE {" AND ".join(conditions)}',
                params
            )
