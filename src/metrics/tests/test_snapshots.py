import gzip
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import h3
import pytest
from django.db import connections as db_connections
from django.test import override_settings
from django.urls import reverse
from rest_framework import status
from rest_framework.exceptions import ValidationError
from rest_framework.test import APIClient

from src.metrics import models, tasks

from .test_metric_groups_and_coverage import CELLS, Aggregation, Coverage, aggregate, create_metric, ingest

Status = models.MetricVersion.Status
DAY1, DAY2, DAY3 = '2025-01-01', '2025-01-02', '2025-01-03'


def utc(day):
    return datetime.fromisoformat(day).replace(tzinfo=timezone.utc)


def rows(*values):
    """CSV rows from (day, cell index, value) tuples."""
    return [f'{day},{CELLS[cell]},{value}' for day, cell, value in values]


BASE = rows((DAY1, 0, 1), (DAY1, 1, 2), (DAY2, 0, 3), (DAY3, 2, 4))


def load(metric, tmp_path, lines, header='time,h3_index,value', gz=False, allow_data_loss=False, label=''):
    """Runs a snapshot load synchronously, as the endpoint does in the background."""
    content = '\n'.join([header, *lines]) + '\n'
    path = tmp_path / ('snapshot.csv.gz' if gz else 'snapshot.csv')
    path.write_bytes(gzip.compress(content.encode()) if gz else content.encode())
    version = models.MetricVersion.objects.create(
        metric=metric, number=(metric.versions.count() + 1), label=label, allow_data_loss=allow_data_loss)
    with patch.object(tasks.rasterize_cells_for_time_dimension, 'delay'):
        tasks.create_metric_snapshot(file_path=str(path), version_id=version.id)
    return version


def served(metric):
    metric.refresh_from_db()
    return {
        (value.time.date().isoformat(), CELLS.index(value.h3_index), value.value)
        for value in models.MetricValue.objects.for_metric(metric)
    }


def time_dimensions(metric):
    return {
        td.time.date().isoformat(): td.total_cells
        for td in models.MetricTimeDimension.objects.filter(metric=metric)
    }


def stored_versions(metric):
    return set(models.MetricValue.objects.filter(metric_id=metric.id).values_list('version', flat=True))


@pytest.fixture
def sparse():
    return create_metric(spatial_coverage=Coverage.SPARSE)


@pytest.mark.django_db(databases=['default', 'clickhouse'], transaction=True)
class TestSnapshotLoad:
    def test_first_snapshot(self, tmp_path, sparse):
        version = load(sparse, tmp_path, BASE, label='v2026-12-03')
        version.refresh_from_db()
        assert (version.status, version.label, version.total_values, version.total_times) == (
            Status.ACTIVE, 'v2026-12-03', 4, 3)
        assert version.activated_at is not None
        assert sparse.active_version == 0
        assert served(sparse) == {(DAY1, 0, 1), (DAY1, 1, 2), (DAY2, 0, 3), (DAY3, 2, 4)}
        assert sparse.active_version == 1
        assert time_dimensions(sparse) == {DAY1: 2, DAY2: 1, DAY3: 1}
        assert set(models.MetricTimeDimension.objects.filter(metric=sparse).values_list('type', flat=True)) == {
            models.MetricTimeDimension.MetricValueType.REANALYSIS}
        assert set(models.MetricSpatialDimension.objects.filter(metric=sparse).values_list(
            'h3_index', flat=True)) == set(CELLS[:3])

    def test_gzipped_file_and_column_order(self, tmp_path, sparse):
        load(sparse, tmp_path, [f'{CELLS[0]},5,{DAY1}'], header='h3_index,value,time', gz=True)
        assert served(sparse) == {(DAY1, 0, 5)}

    def test_replaces_everything(self, tmp_path, sparse):
        load(sparse, tmp_path, BASE)
        # Values change, a row and a time disappear, a time is added
        second = load(sparse, tmp_path, rows((DAY1, 0, 10), (DAY2, 0, 30), (DAY2, 1, 31)), allow_data_loss=True)
        assert served(sparse) == {(DAY1, 0, 10), (DAY2, 0, 30), (DAY2, 1, 31)}
        assert time_dimensions(sparse) == {DAY1: 1, DAY2: 2}
        assert stored_versions(sparse) == {2}
        assert list(sparse.versions.order_by('number').values_list('status', flat=True)) == [
            Status.SUPERSEDED, Status.ACTIVE]
        assert second.number == sparse.active_version

    def test_forecast_time_dimension_becomes_reanalysis(self, tmp_path, sparse):
        models.MetricTimeDimension.objects.create(
            metric=sparse, time=utc(DAY1), type=models.MetricTimeDimension.MetricValueType.FORECAST)
        load(sparse, tmp_path, BASE, allow_data_loss=True)
        assert models.MetricTimeDimension.objects.get(metric=sparse, time=utc(DAY1)).type == (
            models.MetricTimeDimension.MetricValueType.REANALYSIS)

    def test_times_are_converted_to_utc_and_truncated(self, tmp_path, sparse):
        load(sparse, tmp_path, [f'2025-01-02T01:30:00+02:00,{CELLS[0]},1', f'2025-01-02T13:00:00,{CELLS[1]},2'])
        # 01:30 at +02:00 is the 1st in UTC; a time without timezone is UTC
        assert served(sparse) == {(DAY1, 0, 1), (DAY2, 1, 2)}

    def test_full_metric(self, tmp_path):
        metric = create_metric()
        for cell in CELLS[:2]:
            models.MetricSpatialDimension.objects.create(metric=metric, h3_index=cell)
        load(metric, tmp_path, rows((DAY1, 0, 1), (DAY1, 1, 2)))
        assert served(metric) == {(DAY1, 0, 1), (DAY1, 1, 2)}

    def test_per_time_upload_writes_to_the_active_version(self, tmp_path, sparse):
        load(sparse, tmp_path, BASE)
        ingest(sparse, tmp_path, [f'{CELLS[0]},7'], time=utc(DAY2))
        assert served(sparse) == {(DAY1, 0, 1), (DAY1, 1, 2), (DAY2, 0, 7), (DAY3, 2, 4)}
        assert stored_versions(sparse) == {1}

    def test_single_value_save_writes_to_the_active_version(self, tmp_path, sparse):
        load(sparse, tmp_path, BASE)
        value = models.MetricValue.objects.create(
            metric_id=sparse.id, h3_index=CELLS[1], time=utc(DAY3), value=9)
        assert value.version == 1
        assert (DAY3, 1, 9) in served(sparse)

    def test_rasterizes_every_time_only_if_enabled(self, tmp_path):
        metric = create_metric(spatial_coverage=Coverage.SPARSE, is_rasterized=True)
        path = tmp_path / 'snapshot.csv'
        path.write_text('\n'.join(['time,h3_index,value', *BASE]))
        version = models.MetricVersion.objects.create(metric=metric, number=1)
        with patch.object(tasks.rasterize_cells_for_time_dimension, 'delay') as rasterize:
            tasks.create_metric_snapshot(file_path=str(path), version_id=version.id)
        assert rasterize.call_count == 3


@pytest.mark.django_db(databases=['default', 'clickhouse'], transaction=True)
class TestRejectedSnapshot:
    @pytest.mark.parametrize('lines, kwargs', [
        (rows((DAY1, 0, 1)) + ['2025-01-01,nothex,1'], {}),
        (rows((DAY1, 0, 1), (DAY1, 0, 2)), {}),
        (rows((DAY1, 0, 1)) + [f'2025-01-01T10:00:00,{CELLS[0]},2'], {}),  # Duplicate after truncation
        (rows((DAY1, 0, 1)) + [f'not-a-date,{CELLS[0]},2'], {}),
        (rows((DAY1, 0, 1)) + [f'{(datetime.now(timezone.utc) + timedelta(days=2)).date()},{CELLS[0]},2'], {}),
        (rows((DAY1, 0, 1)) + [f'{DAY2},{CELLS[0]},'], {}),
        ([], {}),
        (rows((DAY1, 0, 1.5)), {'aggregation': Aggregation.PROBABILITY_UNION}),
    ])
    def test_invalid_file_keeps_active_version(self, tmp_path, lines, kwargs):
        metric = create_metric(spatial_coverage=Coverage.SPARSE, **kwargs)
        load(metric, tmp_path, rows((DAY1, 0, 0.5), (DAY2, 1, 0.5)))
        with pytest.raises(ValidationError):
            load(metric, tmp_path, lines, allow_data_loss=True)

        failed = metric.versions.get(number=2)
        assert failed.status == Status.FAILED and failed.error
        assert served(metric) == {(DAY1, 0, 0.5), (DAY2, 1, 0.5)}
        assert metric.active_version == 1
        assert stored_versions(metric) == {1}
        assert time_dimensions(metric) == {DAY1: 1, DAY2: 1}
        assert not list(tmp_path.glob('snapshot.csv*'))

    def test_unreadable_file(self, tmp_path):
        metric = create_metric(spatial_coverage=Coverage.SPARSE)
        path = tmp_path / 'snapshot.csv.gz'
        path.write_bytes(b'not gzip')
        version = models.MetricVersion.objects.create(metric=metric, number=1)
        with pytest.raises(ValidationError, match='Error reading CSV'):
            tasks.create_metric_snapshot(file_path=str(path), version_id=version.id)
        assert models.MetricVersion.objects.get(pk=version.pk).status == Status.FAILED
        assert not path.exists()

    def test_full_metric_incomplete_time(self, tmp_path):
        metric = create_metric()
        for cell in CELLS[:2]:
            models.MetricSpatialDimension.objects.create(metric=metric, h3_index=cell)
        with pytest.raises(ValidationError):
            load(metric, tmp_path, rows((DAY1, 0, 1), (DAY1, 1, 2), (DAY2, 0, 3)))
        with pytest.raises(ValidationError):
            load(metric, tmp_path, rows((DAY1, 0, 1), (DAY1, 2, 2)))
        assert served(metric) == set()

    @override_settings(METRICS_SNAPSHOT_MAX_LOSS=0.2)
    @pytest.mark.parametrize('lines, accepted', [
        (BASE + rows((DAY1, 2, 5)), True),  # More values
        (rows((DAY1, 0, 9)) + BASE[1:], True),  # Changed values
        (BASE[1:], False),  # 25% fewer values
        (BASE[:3] + rows((DAY2, 1, 5)), False),  # Same number of values, but 1 of the 3 times lost
    ])
    def test_data_loss(self, tmp_path, sparse, lines, accepted):
        load(sparse, tmp_path, BASE)
        if accepted:
            load(sparse, tmp_path, lines)
            assert sparse.versions.get(number=2).status == Status.ACTIVE
        else:
            with pytest.raises(ValidationError, match='allow_data_loss'):
                load(sparse, tmp_path, lines)
            load(sparse, tmp_path, lines, allow_data_loss=True)
            assert sparse.versions.get(number=3).status == Status.ACTIVE

    def test_superseded_while_loading(self, tmp_path, sparse):
        load(sparse, tmp_path, BASE)
        # A later version became active while version 2 was loading
        models.Metric.objects.filter(pk=sparse.pk).update(active_version=3)
        load(sparse, tmp_path, BASE)
        assert sparse.versions.get(number=2).status == Status.SUPERSEDED
        assert stored_versions(sparse) == {1}


@pytest.mark.django_db(databases=['default', 'clickhouse'], transaction=True)
class TestOnlyActiveVersionIsServed:
    """
    While a version loads, its rows are already stored: the reads must ignore them.
    """

    @pytest.fixture
    def metric(self, tmp_path):
        metric = create_metric(spatial_coverage=Coverage.SPARSE, aggregation=Aggregation.SUM)
        load(metric, tmp_path, rows((DAY1, 0, 1), (DAY1, 1, 2)))
        models.MetricValue.objects.get_queryset().bulk_create([
            models.MetricValue(metric_id=metric.id, h3_index=CELLS[i], time=utc(DAY1), value=100, version=2)
            for i in range(3)
        ])
        metric.refresh_from_db()
        return metric

    def test_values_list(self, client, metric):
        res = client.get(reverse('metrics:metric-values-list', args=[metric.id]))
        assert sorted(x['value'] for x in res.json()['results']) == [1, 2]

    def test_aggregate(self, client, metric):
        assert [x['value'] for x in aggregate(client, metric)['values']] == pytest.approx([3])

    def test_time_dimension_count(self, metric):
        models.MetricTimeDimension.objects.filter(metric=metric).delete()
        td = models.MetricTimeDimension.objects.create(
            metric=metric, time=utc(DAY1), type=models.MetricTimeDimension.MetricValueType.REANALYSIS)
        assert td.total_cells == 2

    def test_raster(self, metric, tmp_path):
        td = models.MetricTimeDimension.objects.get(metric=metric)
        with patch.object(tasks, 'rasterize_cells') as rasterize, patch.object(tasks, 's3_client'), \
                patch.dict('os.environ', {'SHARED_TEMP_DIR': str(tmp_path)}):
            rasterize.side_effect = RuntimeError('stop')
            with pytest.raises(RuntimeError):
                tasks.rasterize_cells_for_time_dimension(td.id)
        assert sorted(rasterize.call_args.args[1].to_pylist()) == [1, 2]

    def test_values_list_number_of_queries(self, client, metric, connections):
        res = client.get(reverse('metrics:metric-values-list', args=[metric.id]))
        assert res.status_code == 200
        # Metric (with its active version), values and count
        assert len(connections['default'].queries) + len(connections['clickhouse'].queries) == 3


@pytest.mark.django_db(databases=['default', 'clickhouse'], transaction=True)
class TestSnapshotEndpoint:
    @pytest.fixture
    def api(self, django_user_model):
        client = APIClient()
        client.force_authenticate(django_user_model.objects.create_user(username='uploader', password='x'))
        return client

    def post(self, api, metric, name, content=b'time,h3_index,value\n', **data):
        from django.core.files.uploadedfile import SimpleUploadedFile
        return api.post(
            reverse('metrics:metric-values-snapshot', args=[metric.id]),
            {'file': SimpleUploadedFile(name, content), **data}, format='multipart')

    def test_requires_authentication(self, sparse):
        res = APIClient().post(reverse('metrics:metric-values-snapshot', args=[sparse.id]))
        assert res.status_code == status.HTTP_401_UNAUTHORIZED

    def test_metric_not_found(self, api):
        res = api.post(reverse('metrics:metric-values-snapshot', args=[999]), {}, format='multipart')
        assert res.status_code == status.HTTP_404_NOT_FOUND

    def test_invalid_extension(self, api, sparse):
        assert self.post(api, sparse, 'snapshot.txt').status_code == status.HTTP_400_BAD_REQUEST

    def test_accepted_and_versions_listed(self, api, client, sparse, tmp_path):
        content = '\n'.join(['time,h3_index,value', *BASE]).encode()
        with patch.object(tasks.create_metric_snapshot, 'delay') as delay, \
                patch.dict('os.environ', {'SHARED_TEMP_DIR': str(tmp_path)}):
            delay.return_value.id = 'task-id'
            first = self.post(api, sparse, 'se.csv.gz', gzip.compress(content), label='v1', allow_data_loss='true')
            second = self.post(api, sparse, 'se.csv', content)
        assert first.status_code == status.HTTP_202_ACCEPTED, first.data
        assert (first.data['version'], second.data['version']) == (1, 2)
        assert delay.call_args_list[0].kwargs['file_path'].endswith('.csv.gz')
        version = models.MetricVersion.objects.get(metric=sparse, number=1)
        assert (version.label, version.allow_data_loss, version.status) == ('v1', True, Status.LOADING)

        # Run the first one
        with patch.object(tasks.rasterize_cells_for_time_dimension, 'delay'):
            tasks.create_metric_snapshot(**delay.call_args_list[0].kwargs)
        versions = client.get(reverse('metrics:metric-versions-list', args=[sparse.id])).json()['results']
        assert [(x['number'], x['status'], x['total_values']) for x in versions] == [
            (2, 'loading', None), (1, 'active', 4)]
        detail = client.get(reverse('metrics:metrics-detail', args=[sparse.id])).json()
        assert (detail['active_version'], detail['active_version_label']) == (1, 'v1')

    def test_active_version_label(self, client, tmp_path, sparse):
        def label():
            return client.get(reverse('metrics:metrics-detail', args=[sparse.id])).json()['active_version_label']

        assert label() == ''  # version 0: batch uploads only
        load(sparse, tmp_path, BASE, label='v2026-12-03')
        assert label() == 'v2026-12-03'
        loading_version(sparse, 2, hours_ago=0)  # a version still loading is not served
        assert label() == 'v2026-12-03'
        load(sparse, tmp_path, BASE)
        assert label() == ''  # the served version has no label


@pytest.mark.django_db(databases=['default', 'clickhouse'])
def test_metric_value_table_keys():
    """
    The table is built by a migration, not from the model (see 0003_metric_versions): it must match the model.
    """
    from src.metrics.models import MetricValue
    with db_connections['clickhouse'].cursor() as cursor:
        cursor.execute("SELECT partition_key, sorting_key, primary_key FROM system.tables "
                       "WHERE name = 'metrics_metricvalue' AND database = currentDatabase()")
        assert cursor.fetchall() == [(
            "(metric_id, toYear(time, 'UTC'))",
            'metric_id, h3_index, time, version',
            'metric_id, h3_index, time',
        )]
        cursor.execute("SELECT name FROM system.columns WHERE table = 'metrics_metricvalue' "
                       "AND database = currentDatabase() ORDER BY position")
        assert [row[0] for row in cursor.fetchall()] == [field.column for field in MetricValue._meta.concrete_fields]
        cursor.execute("SELECT name FROM system.data_skipping_indices WHERE table = 'metrics_metricvalue' "
                       "AND database = currentDatabase()")
        assert cursor.fetchall() == [('h3_index_bloom_filter_index',)]


@pytest.mark.django_db(databases=['default', 'clickhouse'], transaction=True)
def test_metrics_have_separate_parts(tmp_path):
    first, second = create_metric(name='A', code='a', spatial_coverage=Coverage.SPARSE), \
        create_metric(name='B', code='b', spatial_coverage=Coverage.SPARSE)
    load(first, tmp_path, BASE)
    load(second, tmp_path, BASE)
    with db_connections['clickhouse'].cursor() as cursor:
        cursor.execute("SELECT partition, groupUniqArray(toInt64(splitByChar(',', trim(BOTH '()' FROM partition))[1])) "
                       "FROM system.parts WHERE table = 'metrics_metricvalue' AND database = currentDatabase() "
                       "AND active GROUP BY partition")
        assert all(len(metrics) == 1 for _, metrics in cursor.fetchall())


def loading_version(metric, number, hours_ago, values=()):
    """A version still loading, created hours ago, with some values already inserted (as a dead load leaves them)."""
    version = models.MetricVersion.objects.create(metric=metric, number=number)
    models.MetricVersion.objects.filter(pk=version.pk).update(
        created_at=datetime.now(timezone.utc) - timedelta(hours=hours_ago))
    models.MetricValue.objects.get_queryset().bulk_create([
        models.MetricValue(metric_id=metric.id, h3_index=CELLS[cell], time=utc(day), value=value, version=number)
        for day, cell, value in values
    ])
    return version


def status_of(version):
    version.refresh_from_db()
    return version.status


@pytest.mark.django_db(databases=['default', 'clickhouse'], transaction=True)
class TestStaleVersions:
    @pytest.fixture(autouse=True)
    def stale_hours(self, settings):
        settings.METRICS_SNAPSHOT_STALE_HOURS = 6

    def test_fails_stale_versions_and_deletes_their_values(self, tmp_path, sparse):
        load(sparse, tmp_path, BASE)
        stale = loading_version(sparse, 2, hours_ago=7, values=[(DAY1, 0, 99)])
        recent = loading_version(sparse, 3, hours_ago=1, values=[(DAY1, 0, 98)])

        failed = tasks.fail_stale_metric_versions()

        assert [version.pk for version in failed] == [stale.pk]
        assert status_of(stale) == Status.FAILED
        assert 'Stale' in models.MetricVersion.objects.get(pk=stale.pk).error
        assert status_of(recent) == Status.LOADING
        assert stored_versions(sparse) == {1, 3}
        # The active version is untouched
        assert served(sparse) == {(DAY1, 0, 1), (DAY1, 1, 2), (DAY2, 0, 3), (DAY3, 2, 4)}

    def test_filters_by_metric_and_dry_run(self, sparse):
        other = create_metric(name='Other', code='other', spatial_coverage=Coverage.SPARSE)
        mine = loading_version(sparse, 1, hours_ago=7, values=[(DAY1, 0, 1)])
        theirs = loading_version(other, 1, hours_ago=7)

        assert [v.pk for v in tasks.fail_stale_metric_versions(metric_id=sparse.id, dry_run=True)] == [mine.pk]
        assert status_of(mine) == Status.LOADING
        assert stored_versions(sparse) == {1}

        tasks.fail_stale_metric_versions(metric_id=sparse.id)
        assert (status_of(mine), status_of(theirs)) == (Status.FAILED, Status.LOADING)

    def test_a_new_snapshot_cleans_the_stale_versions_of_its_metric(self, tmp_path, sparse):
        other = create_metric(name='Other', code='other', spatial_coverage=Coverage.SPARSE)
        stale = loading_version(sparse, 1, hours_ago=7, values=[(DAY1, 0, 99)])
        theirs = loading_version(other, 1, hours_ago=7)

        version = load(sparse, tmp_path, BASE)

        assert (status_of(stale), status_of(version), status_of(theirs)) == (
            Status.FAILED, Status.ACTIVE, Status.LOADING)
        assert stored_versions(sparse) == {2}

    def test_a_snapshot_that_waited_long_in_the_queue_is_not_its_own_stale_version(self, tmp_path, sparse):
        path = tmp_path / 'snapshot.csv'
        path.write_text('\n'.join(['time,h3_index,value', *BASE]) + '\n')
        version = loading_version(sparse, 1, hours_ago=7)
        with patch.object(tasks.rasterize_cells_for_time_dimension, 'delay'):
            tasks.create_metric_snapshot(file_path=str(path), version_id=version.id)
        assert status_of(version) == Status.ACTIVE

    def test_a_version_marked_as_failed_meanwhile_is_not_activated(self, tmp_path, sparse):
        load(sparse, tmp_path, BASE)

        # The load was slow, not dead: it is marked as failed while it inserts its values
        def fail_meanwhile(version, df):
            tasks.fail_stale_metric_versions(max_age=timedelta(0))
            return original(version, df)
        original = tasks.activate_metric_version
        with patch.object(tasks, 'activate_metric_version', side_effect=fail_meanwhile):
            second = load(sparse, tmp_path, rows((DAY1, 0, 10), (DAY1, 1, 20), (DAY2, 0, 30), (DAY3, 2, 40)))

        assert status_of(second) == Status.FAILED
        assert stored_versions(sparse) == {1}
        assert served(sparse) == {(DAY1, 0, 1), (DAY1, 1, 2), (DAY2, 0, 3), (DAY3, 2, 4)}
        assert sparse.active_version == 1

    def test_a_task_of_a_failed_version_is_skipped(self, tmp_path, sparse):
        path = tmp_path / 'snapshot.csv'
        path.write_text('\n'.join(['time,h3_index,value', *BASE]) + '\n')
        version = loading_version(sparse, 1, hours_ago=7)
        tasks.fail_stale_metric_versions()

        assert tasks.create_metric_snapshot(file_path=str(path), version_id=version.id) == {
            'version': 1, 'status': 'failed'}
        assert not path.exists()
        assert stored_versions(sparse) == set()
        assert time_dimensions(sparse) == {}

    def test_command(self, sparse):
        from io import StringIO
        from django.core.management import call_command
        stale = loading_version(sparse, 1, hours_ago=3)

        out = StringIO()
        call_command('fail_stale_metric_versions', '--hours', '2', '--dry-run', stdout=out)
        assert 'Stale: version 1' in out.getvalue() and status_of(stale) == Status.LOADING

        call_command('fail_stale_metric_versions', stdout=StringIO())  # 6 hours by default: not stale yet
        assert status_of(stale) == Status.LOADING

        out = StringIO()
        call_command('fail_stale_metric_versions', '--hours', '2', '--metric', str(sparse.id), stdout=out)
        assert 'Marked as failed: version 1' in out.getvalue() and status_of(stale) == Status.FAILED


@pytest.mark.django_db(databases=['default', 'clickhouse'], transaction=True)
class TestBatchUploadsWhileASnapshotIsLoading:
    @pytest.fixture(autouse=True)
    def stale_hours(self, settings):
        settings.METRICS_SNAPSHOT_STALE_HOURS = 6

    @pytest.fixture
    def api(self, django_user_model):
        client = APIClient()
        client.force_authenticate(django_user_model.objects.create_user(username='uploader', password='x'))
        return client

    def post_batch(self, api, metric, tmp_path):
        from django.core.files.uploadedfile import SimpleUploadedFile
        with patch.object(tasks.create_metric_values, 'delay') as delay, \
                patch.dict('os.environ', {'SHARED_TEMP_DIR': str(tmp_path)}):
            delay.return_value.id = 'task-id'
            res = api.post(
                reverse('metrics:metric-values-batch', args=[metric.id]),
                {'file': SimpleUploadedFile('reanalysis_2025-01-01.csv', f'h3_index,value\n{CELLS[0]},1\n'.encode(),
                                           content_type='text/csv')},
                format='multipart')
        return res, delay

    def test_rejected_while_a_snapshot_is_loading(self, api, tmp_path, sparse):
        load(sparse, tmp_path, BASE)
        loading_version(sparse, 2, hours_ago=1)

        res, delay = self.post_batch(api, sparse, tmp_path)

        assert res.status_code == status.HTTP_409_CONFLICT
        assert 'Version 2' in res.json()['errors'][0]['detail']
        delay.assert_not_called()
        assert list(tmp_path.glob('*.csv')) == []  # the upload was not saved

    @pytest.mark.parametrize('state', ['none', 'active', 'failed', 'stale', 'other_metric'])
    def test_accepted_otherwise(self, api, tmp_path, sparse, state):
        if state == 'active':
            load(sparse, tmp_path, BASE)
        elif state == 'failed':
            version = loading_version(sparse, 1, hours_ago=1)
            models.MetricVersion.objects.filter(pk=version.pk).update(status=Status.FAILED)
        elif state == 'stale':
            loading_version(sparse, 1, hours_ago=7)
        elif state == 'other_metric':
            loading_version(create_metric(name='Other', code='other', spatial_coverage=Coverage.SPARSE), 1, 1)

        res, delay = self.post_batch(api, sparse, tmp_path)

        assert res.status_code == status.HTTP_202_ACCEPTED, res.data
        delay.assert_called_once()

    def test_the_task_fails_if_a_snapshot_started_after_it_was_queued(self, tmp_path, sparse):
        load(sparse, tmp_path, BASE)
        loading_version(sparse, 2, hours_ago=1)

        with pytest.raises(ValidationError, match='Version 2'):
            ingest(sparse, tmp_path, [f'{CELLS[0]},99'], time=utc(DAY1))

        assert not (tmp_path / 'values.csv').exists()
        assert served(sparse) == {(DAY1, 0, 1), (DAY1, 1, 2), (DAY2, 0, 3), (DAY3, 2, 4)}
