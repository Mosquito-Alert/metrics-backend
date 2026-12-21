import logging
import re
from collections import defaultdict
from django.db import connections, router, transaction
from django.db.models import Manager

from src.metrics.querysets import MetricQuerySet, MetricValueQuerySet

logger = logging.getLogger(__name__)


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

    def _partitions(self, cursor, table: str) -> list[tuple[int, str]]:
        """The (metric ID, partition ID) of the data parts of the table, from ClickHouse's system.parts."""
        cursor.execute(
            'SELECT DISTINCT partition, partition_id FROM system.parts '
            'WHERE database = currentDatabase() AND table = %s AND active',
            [table]
        )
        partitions = []
        for partition, partition_id in cursor.fetchall():
            # The partition key is (metric_id, toYear(time)), shown as "(1,2025)"
            match = re.match(r'^\((\d+),', partition)
            if match:
                partitions.append((int(match.group(1)), partition_id))
        return partitions

    @staticmethod
    def _drop_partition(cursor, quoted_table: str, partition_id: str):
        cursor.execute(f'ALTER TABLE {quoted_table} DROP PARTITION ID %s', [partition_id])

    def stored_metric_ids(self) -> set[int]:
        """The IDs of the metrics that have values in ClickHouse (from the partitions, without reading the rows)."""
        connection = connections[router.db_for_write(self.model)]
        with connection.cursor() as cursor:
            return {metric_id for metric_id, _ in self._partitions(cursor, self.model._meta.db_table)}

    def delete_metric(self, metric_id: int) -> int:
        """
        Deletes all the values of a metric (every version), for a metric that was deleted. Returns the number of
        partitions dropped.

        The table is partitioned by metric and year, so the values of a metric are whole partitions, which are
        dropped ("ALTER TABLE ... DROP PARTITION"): their files are removed at once, without reading or rewriting
        any row, unlike lightweight_delete (rows hidden, disk freed later by merges) or a mutation.

        ClickHouse refuses to drop a partition larger than max_partition_size_to_drop (50 GB by default); the rows
        of such a partition are deleted with lightweight_delete instead.
        """
        connection = connections[router.db_for_write(self.model)]
        table = self.model._meta.db_table
        quoted_table = connection.ops.quote_name(table)
        dropped = 0
        with connection.cursor() as cursor:
            for partition_metric_id, partition_id in self._partitions(cursor, table):
                if partition_metric_id != metric_id:
                    continue
                try:
                    self._drop_partition(cursor, quoted_table, partition_id)
                    dropped += 1
                except Exception:
                    logger.exception(
                        f"Could not drop the partition {partition_id} of the metric {metric_id}; "
                        f"deleting its rows instead.")
                    self.lightweight_delete(metric_id)
        return dropped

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
