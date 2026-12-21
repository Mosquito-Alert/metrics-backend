from io import StringIO
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.db import connections, transaction

from src.metrics import models

from .test_metric_groups_and_coverage import CELLS, Coverage, create_metric
from .test_snapshots import utc


def add_values(metric_id, *days, version=0):
    models.MetricValue.objects.get_queryset().bulk_create([
        models.MetricValue(metric_id=metric_id, h3_index=CELLS[0], time=utc(day), value=1, version=version)
        for day in days
    ])


def stored(metric_id):
    """All the rows of a metric, whatever their version or value."""
    with connections['clickhouse'].cursor() as cursor:
        cursor.execute('SELECT count() FROM metrics_metricvalue WHERE metric_id = %s', [metric_id])
        return cursor.fetchone()[0]


@pytest.fixture
def metrics():
    first = create_metric(spatial_coverage=Coverage.SPARSE)
    second = create_metric(name='Other', code='other', spatial_coverage=Coverage.SPARSE)
    # Values in two years (two partitions) and in two versions; the other metric shares the years
    add_values(first.id, '2024-12-31', '2025-01-01')
    add_values(first.id, '2025-01-02', version=1)
    add_values(second.id, '2024-12-31', '2025-01-01')
    return first, second


@pytest.mark.django_db(databases=['default', 'clickhouse'], transaction=True)
class TestDeleteMetricValues:
    def test_deleting_a_metric_drops_its_partitions(self, metrics):
        first, second = metrics
        first_id = first.id
        assert models.MetricValue.objects.stored_metric_ids() >= {first_id, second.id}

        first.delete()

        assert stored(first_id) == 0
        assert stored(second.id) == 2
        assert first_id not in models.MetricValue.objects.stored_metric_ids()

    def test_queryset_deletion(self, metrics):
        first, second = metrics
        models.Metric.objects.filter(pk__in=[first.pk, second.pk]).delete()
        assert stored(first.pk) == stored(second.pk) == 0

    def test_rolled_back_deletion_keeps_the_values(self, metrics):
        first, _ = metrics
        with pytest.raises(RuntimeError), transaction.atomic():
            models.Metric.objects.get(pk=first.pk).delete()
            raise RuntimeError
        assert models.Metric.objects.filter(pk=first.pk).exists()
        assert stored(first.pk) == 3

    def test_falls_back_to_a_lightweight_delete(self, metrics):
        first, second = metrics
        # A partition that can't be dropped (e.g. larger than max_partition_size_to_drop)
        with patch.object(models.MetricValue.objects, '_drop_partition', side_effect=RuntimeError('too large')):
            assert models.MetricValue.objects.delete_metric(first.id) == 0
        assert stored(first.id) == 0
        assert stored(second.id) == 2

    def test_a_failure_does_not_block_the_deletion(self, metrics):
        first, _ = metrics
        with patch.object(models.MetricValue.objects, 'delete_metric', side_effect=RuntimeError):
            first.delete()
        assert not models.Metric.objects.filter(pk=first.pk).exists()

    def test_orphan_values_command(self, metrics):
        first, second = metrics
        add_values(999, '2025-01-01')  # a metric deleted before its values were deleted with it

        out = StringIO()
        call_command('delete_orphan_metric_values', '--dry-run', stdout=out)
        assert 'Orphan values: metric 999' in out.getvalue() and stored(999) == 1

        out = StringIO()
        call_command('delete_orphan_metric_values', stdout=out)
        assert 'Deleted the values of the metric 999 (1 partitions)' in out.getvalue()
        assert stored(999) == 0
        assert stored(first.id) == 3 and stored(second.id) == 2
