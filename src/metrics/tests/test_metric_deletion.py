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


def deleted_keys(s3):
    return sorted(
        item['Key'] for call in s3.delete_objects.call_args_list for item in call.kwargs['Delete']['Objects'])


@pytest.mark.django_db(databases=['default', 'clickhouse'], transaction=True)
class TestDeleteRasters:
    @pytest.fixture
    def metric(self):
        group = models.MetricGroup.objects.create(name='Sampling effort', code='sampling_effort')
        return create_metric(group=group, spatial_coverage=Coverage.SPARSE, is_rasterized=True)

    def test_a_snapshot_deletes_the_rasters_of_the_times_it_removes(self, s3_deletes, tmp_path, metric):
        from .test_snapshots import DAY1, DAY2, DAY3, load, rows
        load(metric, tmp_path, rows((DAY1, 0, 1), (DAY2, 0, 2), (DAY3, 0, 3)))
        assert deleted_keys(s3_deletes) == []

        load(metric, tmp_path, rows((DAY1, 0, 1), (DAY3, 0, 3)), allow_data_loss=True)

        assert deleted_keys(s3_deletes) == ['sampling_effort/effort/rasters/2025-01-02T00:00.tiff']

    def test_deleting_a_time_deletes_its_raster(self, s3_deletes, metric):
        time_dimension = models.MetricTimeDimension.objects.create(
            metric=metric, time=utc('2025-01-01'), type=models.MetricTimeDimension.MetricValueType.REANALYSIS)
        time_dimension.delete()
        assert deleted_keys(s3_deletes) == ['sampling_effort/effort/rasters/2025-01-01T00:00.tiff']

    def test_deleting_a_metric_deletes_its_rasters_folder(self, s3_deletes, metric):
        for day in ('2025-01-01', '2025-01-02'):
            models.MetricTimeDimension.objects.create(
                metric=metric, time=utc(day), type=models.MetricTimeDimension.MetricValueType.REANALYSIS)
        s3_deletes.get_paginator.return_value.paginate.return_value = [
            {'Contents': [{'Key': 'sampling_effort/effort/rasters/2025-01-01T00:00.tiff'},
                          {'Key': 'sampling_effort/effort/rasters/2025-01-02T00:00.tiff'}]}]

        metric.delete()

        paginate = s3_deletes.get_paginator.return_value.paginate
        assert paginate.call_args.kwargs['Prefix'] == 'sampling_effort/effort/rasters/'
        # One listing and one batch delete, not one request per time
        assert s3_deletes.delete_objects.call_count == 1
        assert deleted_keys(s3_deletes) == [
            'sampling_effort/effort/rasters/2025-01-01T00:00.tiff',
            'sampling_effort/effort/rasters/2025-01-02T00:00.tiff']

    def test_rolled_back_deletion_keeps_the_rasters(self, s3_deletes, metric):
        with pytest.raises(RuntimeError), transaction.atomic():
            metric.delete()
            raise RuntimeError
        s3_deletes.delete_objects.assert_not_called()

    def test_an_s3_failure_does_not_block_the_deletion(self, s3_deletes, metric):
        time_dimension = models.MetricTimeDimension.objects.create(
            metric=metric, time=utc('2025-01-01'), type=models.MetricTimeDimension.MetricValueType.REANALYSIS)
        s3_deletes.delete_objects.side_effect = RuntimeError('S3 down')
        time_dimension.delete()
        assert not models.MetricTimeDimension.objects.filter(pk=time_dimension.pk).exists()


def test_delete_files_in_batches(s3_deletes):
    from src.metrics import storage
    s3_deletes.delete_objects.return_value = {'Errors': [{'Key': 'k0', 'Message': 'denied'}]}
    assert storage.delete_files([f'k{i}' for i in range(2500)]) == 2500 - 3
    assert [len(call.kwargs['Delete']['Objects']) for call in s3_deletes.delete_objects.call_args_list] == [
        1000, 1000, 500]


def test_delete_folder_listing_error(s3_deletes):
    from src.metrics import storage
    s3_deletes.get_paginator.return_value.paginate.side_effect = RuntimeError('S3 down')
    assert storage.delete_folder('x/rasters/') == 0
    s3_deletes.delete_objects.assert_not_called()
