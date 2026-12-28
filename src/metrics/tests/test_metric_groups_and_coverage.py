import json
from datetime import timedelta
from unittest.mock import patch

import h3
import pytest
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import IntegrityError, transaction
from django.urls import reverse
from rest_framework import status
from rest_framework.exceptions import ValidationError

from src.metrics import models, tasks

from . import utils

METRICS_URL = reverse('metrics:metrics-list')
GROUPS_URL = reverse('metrics:metric-groups-list')

Coverage = models.Metric.SpatialCoverage
Aggregation = models.Metric.Aggregation

CENTER = h3.latlng_to_cell(40.4, -3.7, 6)
CELLS = sorted(h3.grid_disk(CENTER, 1))


def create_metric(**kwargs):
    defaults = {'name': 'Effort', 'code': 'effort', 'is_predictable': False, 'h3_resolution': 6}
    return models.Metric.objects.create(**{**defaults, **kwargs})


def ingest(metric, tmp_path, rows, time=utils.time1, header='h3_index,value'):
    path = tmp_path / 'values.csv'
    path.write_text('\n'.join([header, *rows]) + '\n')
    with patch.object(tasks.rasterize_cells_for_time_dimension, 'delay') as rasterize:
        tasks.create_metric_values(
            file_path=str(path), time=time, type=models.MetricTimeDimension.MetricValueType.REANALYSIS,
            metric_id=metric.id)
    return rasterize


def aggregate(client, metric, **params):
    """Aggregates over a polygon that contains many cells around CENTER."""
    lat, lng = h3.cell_to_latlng(CENTER)
    d = 0.2
    geometry = {'type': 'Polygon', 'coordinates': [[
        [lng - d, lat - d], [lng + d, lat - d], [lng + d, lat + d], [lng - d, lat + d], [lng - d, lat - d]]]}
    query = '&'.join(f'{k}={v}' for k, v in params.items())
    res = client.post(
        reverse('metrics:metric-values-aggregate-by-time', args=[metric.id]) + (f'?{query}' if query else ''),
        data=json.dumps({'geometry': geometry}), content_type='application/json')
    assert res.status_code == status.HTTP_200_OK, res.data
    assert set(CELLS) <= set(res.data['h3_indexes'])
    return res.data


@pytest.mark.django_db
class TestMetricGroup:
    @pytest.fixture
    def group(self):
        return models.MetricGroup.objects.create(name='RM0', code='rm0', description='By species')

    def test_list_and_detail(self, client, group):
        metric = create_metric(group=group)
        expected = {
            'id': group.id, 'name': 'RM0', 'code': 'rm0', 'description': 'By species',
            'source_url': '', 'doi': '', 'doi_url': '', 'license': '', 'license_url': '', 'citation': '',
            'metrics': [{'id': metric.id, 'name': 'Effort', 'code': 'effort', 'key': 'rm0.effort', 'group': group.id}],
        }
        assert client.get(GROUPS_URL).json()['results'] == [expected]
        assert client.get(reverse('metrics:metric-groups-detail', args=[group.id])).json() == expected

    def test_not_found(self, client):
        assert client.get(reverse('metrics:metric-groups-detail', args=[999])).status_code == 404

    def test_dataset_metadata(self, client):
        group = models.MetricGroup.objects.create(
            name='Sampling effort', code='sampling_effort',
            source_url='https://zenodo.org/records/1234567', doi='10.5281/zenodo.1234567',
            license='CC-BY-4.0', license_url='https://creativecommons.org/licenses/by/4.0/',
            citation='Mosquito Alert (2026). Sampling effort.')
        group.full_clean()
        data = client.get(reverse('metrics:metric-groups-detail', args=[group.id])).json()
        assert {k: data[k] for k in ('source_url', 'doi', 'doi_url', 'license', 'license_url', 'citation')} == {
            'source_url': 'https://zenodo.org/records/1234567', 'doi': '10.5281/zenodo.1234567',
            'doi_url': 'https://doi.org/10.5281/zenodo.1234567', 'license': 'CC-BY-4.0',
            'license_url': 'https://creativecommons.org/licenses/by/4.0/',
            'citation': 'Mosquito Alert (2026). Sampling effort.'}

    @pytest.mark.parametrize('field, value', [
        ('doi', 'https://doi.org/10.5281/zenodo.1234567'), ('doi', 'zenodo.1234567'), ('source_url', 'not a url')])
    def test_invalid_dataset_metadata(self, field, value):
        group = models.MetricGroup(name='X', code='x', **{field: value})
        with pytest.raises(DjangoValidationError) as error:
            group.full_clean()
        assert field in error.value.message_dict

    def test_list_number_of_queries(self, client, group, django_assert_num_queries):
        create_metric(group=group)
        create_metric(group=models.MetricGroup.objects.create(name='B', code='b'), name='X', code='x')
        # Count, groups and metrics
        with django_assert_num_queries(3):
            client.get(GROUPS_URL)

    def test_filter_metrics_by_group(self, client, group):
        metric = create_metric(group=group)
        create_metric(name='Ungrouped', code='ungrouped')
        assert client.get(METRICS_URL).json()['count'] == 2
        results = client.get(METRICS_URL, {'group': group.id}).json()['results']
        assert [x['id'] for x in results] == [metric.id]

    def test_deleting_group_keeps_metrics(self, group):
        metric = create_metric(group=group)
        group.delete()
        metric.refresh_from_db()
        assert metric.group is None


@pytest.mark.django_db
class TestMetricFields:
    def test_defaults(self, client):
        metric = create_metric()
        data = client.get(reverse('metrics:metrics-detail', args=[metric.id])).json()
        assert data['group'] is None
        assert data['spatial_coverage'] == 'full'
        assert data['aggregation'] == 'mean'
        assert data['fill_value'] is None
        assert data['is_rasterized'] is False

    @pytest.mark.parametrize('kwargs', [
        {'fill_value': 0},
        {'fill_value': 2, 'spatial_coverage': Coverage.SPARSE, 'aggregation': Aggregation.PROBABILITY_UNION},
    ])
    def test_invalid_fill_value(self, kwargs):
        with pytest.raises(IntegrityError), transaction.atomic():
            create_metric(**kwargs)
        with pytest.raises(DjangoValidationError):
            models.Metric(name='A', code='a', is_predictable=False, **kwargs).full_clean()


@pytest.mark.django_db(databases=['default', 'clickhouse'], transaction=True)
class TestIngestion:
    def test_sparse_creates_spatial_dimensions(self, tmp_path):
        metric = create_metric(spatial_coverage=Coverage.SPARSE)
        ingest(metric, tmp_path, [f'{CELLS[0]},1', f'{CELLS[1]},2'])
        ingest(metric, tmp_path, [f'{CELLS[1]},3', f'{CELLS[2]},4'], time=utils.time2)

        dimensions = models.MetricSpatialDimension.objects.filter(metric=metric)
        assert set(dimensions.values_list('h3_index', flat=True)) == set(CELLS[:3])
        values = models.MetricValue.objects.filter(metric_id=metric.id, time=utils.time2)
        assert {x.h3_index: x.value for x in values} == {CELLS[1]: 3, CELLS[2]: 4}

    def test_column_order_is_irrelevant(self, tmp_path):
        metric = create_metric(spatial_coverage=Coverage.SPARSE)
        ingest(metric, tmp_path, [f'5,{CELLS[0]}'], header='value,h3_index')
        assert models.MetricValue.objects.get(metric_id=metric.id).value == 5

    @pytest.mark.parametrize('rows', [
        ['nothex,1'],
        [',1'],
        [f'{h3.cell_to_parent(CELLS[0], 5)},1'],
        [f'{CELLS[0]},1', f'{CELLS[0]},2'],
    ])
    def test_sparse_invalid_cells(self, tmp_path, rows):
        metric = create_metric(spatial_coverage=Coverage.SPARSE)
        with pytest.raises(ValidationError):
            ingest(metric, tmp_path, rows)
        assert not (tmp_path / 'values.csv').exists()
        assert not models.MetricSpatialDimension.objects.filter(metric=metric).exists()
        assert not models.MetricValue.objects.filter(metric_id=metric.id).exists()

    def test_full_still_requires_exact_cells(self, tmp_path):
        metric = create_metric()
        for cell in CELLS[:2]:
            models.MetricSpatialDimension.objects.create(metric=metric, h3_index=cell)
        with pytest.raises(ValidationError):
            ingest(metric, tmp_path, [f'{CELLS[0]},1'])
        ingest(metric, tmp_path, [f'{CELLS[0]},1', f'{CELLS[1]},1'])
        assert models.MetricValue.objects.filter(metric_id=metric.id).count() == 2

    @pytest.mark.parametrize('value', ['-0.1', '1.1'])
    def test_probability_union_value_range(self, tmp_path, value):
        metric = create_metric(
            spatial_coverage=Coverage.SPARSE, aggregation=Aggregation.PROBABILITY_UNION)
        with pytest.raises(ValidationError):
            ingest(metric, tmp_path, [f'{CELLS[0]},{value}'])

    @pytest.mark.parametrize('is_rasterized', [True, False])
    def test_rasterize_flag(self, tmp_path, is_rasterized):
        metric = create_metric(spatial_coverage=Coverage.SPARSE, is_rasterized=is_rasterized)
        assert ingest(metric, tmp_path, [f'{CELLS[0]},1']).called is is_rasterized

    @pytest.mark.parametrize('is_rasterized', [True, False])
    def test_result(self, tmp_path, is_rasterized):
        metric = create_metric(spatial_coverage=Coverage.SPARSE, is_rasterized=is_rasterized)
        path = tmp_path / 'values.csv'
        path.write_text(f'h3_index,value\n{CELLS[0]},1\n{CELLS[1]},2\n')
        with patch.object(tasks.rasterize_cells_for_time_dimension, 'delay') as rasterize:
            rasterize.return_value.id = 'raster-task'
            result = tasks.create_metric_values(
                file_path=str(path), time=utils.time1,
                type=models.MetricTimeDimension.MetricValueType.FORECAST, metric_id=metric.id)
        assert result == {
            'time': '2025-01-01T00:00:00+00:00',
            'type': 'forecast',
            'values': 2,
            'raster_task_id': 'raster-task' if is_rasterized else None,
        }

    def test_errors_list_at_most_100_items(self, tmp_path):
        metric = create_metric(spatial_coverage=Coverage.SPARSE)
        rows = [f'notacell{i:03},1' for i in range(150)]
        with pytest.raises(ValidationError) as error:
            ingest(metric, tmp_path, rows)
        assert error.value.detail['invalid_h3_index'] == [f'notacell{i:03}' for i in range(100)] + ['... and 50 more']

    @pytest.mark.parametrize('is_predictable', [True, False])
    def test_prediction_only_for_predictable_metrics(self, tmp_path, is_predictable):
        metric = create_metric(spatial_coverage=Coverage.SPARSE, is_predictable=is_predictable)
        with patch.object(models.MetricValue, 'refresh_prediction') as refresh_prediction:
            ingest(metric, tmp_path, [f'{CELLS[0]},1', f'{CELLS[1]},2'])
        assert refresh_prediction.call_count == (2 if is_predictable else 0)


@pytest.mark.django_db(databases=['default', 'clickhouse'], transaction=True)
class TestAggregation:
    def load(self, tmp_path, first=0.5, second=0.2, **kwargs):
        metric = create_metric(spatial_coverage=Coverage.SPARSE, **kwargs)
        ingest(metric, tmp_path, [f'{CELLS[0]},{first}', f'{CELLS[1]},{second}'])
        return metric

    def test_default_mean(self, client, tmp_path):
        values = aggregate(client, self.load(tmp_path))['values']
        assert [x['value'] for x in values] == pytest.approx([0.35])

    def test_sum(self, client, tmp_path):
        values = aggregate(client, self.load(tmp_path, aggregation=Aggregation.SUM))['values']
        assert [x['value'] for x in values] == pytest.approx([0.7])
        assert values[0]['prediction'] is None

    @pytest.mark.parametrize('first, expected', [(0.5, 0.6), (1, 1), (0, 0.2)])
    def test_probability_union(self, client, tmp_path, first, expected):
        metric = self.load(tmp_path, first=first, aggregation=Aggregation.PROBABILITY_UNION)
        assert aggregate(client, metric)['values'][0]['value'] == pytest.approx(expected)

    def test_mean_with_fill_value(self, client, tmp_path):
        data = aggregate(client, self.load(tmp_path, fill_value=0))
        assert data['values'][0]['value'] == pytest.approx(0.7 / len(data['h3_indexes']))

    def test_sum_with_fill_value(self, client, tmp_path):
        data = aggregate(client, self.load(tmp_path, fill_value=1, aggregation=Aggregation.SUM))
        assert data['values'][0]['value'] == pytest.approx(0.7 + len(data['h3_indexes']) - 2)

    def test_probability_union_with_fill_value(self, client, tmp_path):
        data = aggregate(client, self.load(
            tmp_path, fill_value=0.01, aggregation=Aggregation.PROBABILITY_UNION))
        expected = 1 - 0.5 * 0.8 * 0.99 ** (len(data['h3_indexes']) - 2)
        assert data['values'][0]['value'] == pytest.approx(expected)

    @pytest.mark.parametrize('fill_value, expected', [(0, [0.7, 0]), (None, [0.7])])
    def test_times_without_rows_in_the_polygon(self, client, tmp_path, fill_value, expected):
        metric = self.load(tmp_path, fill_value=fill_value, aggregation=Aggregation.SUM)
        # Time 2 only has data far from the polygon, and time 3 has no data at all
        ingest(metric, tmp_path, [f'{utils.h3_index1},9'], time=utils.time2)
        models.MetricTimeDimension.objects.create(
            metric=metric, time=utils.time3, type=models.MetricTimeDimension.MetricValueType.REANALYSIS)
        values = aggregate(client, metric)['values']
        assert [x['value'] for x in values] == pytest.approx(expected)
        times = [x['time'] for x in values]
        assert times == sorted(times)

    def test_multipolygon_and_holes(self, client, tmp_path):
        metric = self.load(tmp_path, aggregation=Aggregation.SUM)  # CELLS[0]: 0.5, CELLS[1]: 0.2

        def ring(cell, d):
            lat, lng = h3.cell_to_latlng(cell)
            return [[lng - d, lat - d], [lng + d, lat - d], [lng + d, lat + d], [lng - d, lat + d], [lng - d, lat - d]]

        def post(geometry):
            res = client.post(reverse('metrics:metric-values-aggregate-by-time', args=[metric.id]),
                              data=json.dumps({'geometry': geometry}), content_type='application/json')
            assert res.status_code == status.HTTP_200_OK, res.data
            return res.data

        # Two small squares, one around each cell
        multi = post({'type': 'MultiPolygon', 'coordinates': [[ring(CELLS[0], 0.01)], [ring(CELLS[1], 0.01)]]})
        assert set(multi['h3_indexes']) == {CELLS[0], CELLS[1]}
        assert multi['values'][0]['value'] == pytest.approx(0.7)

        # A big square around CELLS[0] with a hole around it: only the cells around it remain
        holed = post({'type': 'Polygon', 'coordinates': [ring(CELLS[0], 0.2), ring(CELLS[0], 0.01)]})
        assert CELLS[0] not in holed['h3_indexes'] and CELLS[1] in holed['h3_indexes']
        assert holed['values'][0]['value'] == pytest.approx(0.2)

    def test_invalid_geometry(self, client, tmp_path):
        metric = self.load(tmp_path)
        res = client.post(reverse('metrics:metric-values-aggregate-by-time', args=[metric.id]),
                          data=json.dumps({'geometry': {'type': 'Polygon', 'coordinates': 'x'}}),
                          content_type='application/json')
        assert res.status_code == status.HTTP_400_BAD_REQUEST

    @pytest.mark.parametrize('geometry', [
        {'type': 'Point', 'coordinates': [-3.7, 40.4]},
        {'type': 'MultiPoint', 'coordinates': [[-3.7, 40.4], [-3.6, 40.5]]},
        {'type': 'LineString', 'coordinates': [[-3.7, 40.4], [-3.6, 40.5]]},
        {'type': 'GeometryCollection', 'geometries': [{'type': 'Point', 'coordinates': [-3.7, 40.4]}]},
    ])
    def test_geometry_without_area(self, client, tmp_path, geometry):
        # Only Polygon and MultiPolygon have cells: the others used to give a 500
        metric = self.load(tmp_path)
        res = client.post(reverse('metrics:metric-values-aggregate-by-time', args=[metric.id]),
                          data=json.dumps({'geometry': geometry}), content_type='application/json')
        assert res.status_code == status.HTTP_400_BAD_REQUEST
        assert [error['attr'] for error in res.data['errors']] == ['geometry']
        assert geometry['type'] in res.data['errors'][0]['detail']

    def test_big_region(self, client, tmp_path):
        # More cells than the default max_query_size of ClickHouse (256 KiB) fits: 13,794
        metric = self.load(tmp_path, aggregation=Aggregation.SUM)
        lat, lng = h3.cell_to_latlng(CENTER)
        d_lat, d_lng = 3.5, 4
        geometry = {'type': 'Polygon', 'coordinates': [[
            [lng - d_lng, lat - d_lat], [lng + d_lng, lat - d_lat], [lng + d_lng, lat + d_lat],
            [lng - d_lng, lat + d_lat], [lng - d_lng, lat - d_lat]]]}
        res = client.post(reverse('metrics:metric-values-aggregate-by-time', args=[metric.id]),
                          data=json.dumps({'geometry': geometry}), content_type='application/json')
        assert res.status_code == status.HTTP_200_OK, res.data
        assert len(res.data['h3_indexes']) > 13_794
        assert [x['value'] for x in res.data['values']] == pytest.approx([0.7])

    def test_too_many_cells(self, client, tmp_path, settings):
        settings.METRICS_MAX_REGION_CELLS = 5
        metric = self.load(tmp_path)
        lat, lng = h3.cell_to_latlng(CENTER)
        d = 0.2
        geometry = {'type': 'Polygon', 'coordinates': [[
            [lng - d, lat - d], [lng + d, lat - d], [lng + d, lat + d], [lng - d, lat + d], [lng - d, lat - d]]]}
        res = client.post(reverse('metrics:metric-values-aggregate-by-time', args=[metric.id]),
                          data=json.dumps({'geometry': geometry}), content_type='application/json')
        assert res.status_code == status.HTTP_400_BAD_REQUEST
        assert [error['attr'] for error in res.data['errors']] == ['geometry']
        assert 'the maximum is 5' in res.data['errors'][0]['detail']

    def test_filled_times_respect_time_filter(self, client, tmp_path):
        metric = self.load(tmp_path, fill_value=0, aggregation=Aggregation.SUM)
        ingest(metric, tmp_path, [f'{utils.h3_index1},9'], time=utils.time2)
        before = (utils.time1 + timedelta(hours=1)).strftime('%Y-%m-%dT%H:%M:%SZ')
        assert [x['value'] for x in aggregate(client, metric, time_before=before)['values']] == pytest.approx([0.7])

    def test_time_range(self, client, tmp_path):
        metric = self.load(tmp_path, aggregation=Aggregation.SUM)  # Time 1: 0.5 + 0.2
        ingest(metric, tmp_path, [f'{CELLS[0]},0.1'], time=utils.time2)
        after = utils.time2.strftime('%Y-%m-%dT%H:%M:%SZ')
        values = aggregate(client, metric, time_after=after)['values']
        assert [x['value'] for x in values] == pytest.approx([0.1])

    @pytest.mark.parametrize('param', ['time_after', 'time_before'])
    def test_invalid_time(self, client, tmp_path, param):
        # An invalid time used to be ignored, returning the whole history
        metric = self.load(tmp_path)
        res = client.post(reverse('metrics:metric-values-aggregate-by-time', args=[metric.id]) + f'?{param}=not-a-date',
                          data=json.dumps({'geometry': {'type': 'Polygon', 'coordinates': [
                              [[-3.8, 40.3], [-3.6, 40.3], [-3.6, 40.5], [-3.8, 40.3]]]}}),
                          content_type='application/json')
        assert res.status_code == status.HTTP_400_BAD_REQUEST
        assert [error['attr'] for error in res.data['errors']] == ['time']


@pytest.mark.django_db(databases=['default', 'clickhouse'], transaction=True)
class TestAggregationByCell:
    def load(self, tmp_path, **kwargs):
        """Cell 0 has values at times 1 and 2, cell 1 only at time 1; time 3 only has a value in cell 2."""
        metric = create_metric(spatial_coverage=Coverage.SPARSE, **kwargs)
        ingest(metric, tmp_path, [f'{CELLS[0]},0.5', f'{CELLS[1]},0.2'], time=utils.time1)
        ingest(metric, tmp_path, [f'{CELLS[0]},0.1'], time=utils.time2)
        ingest(metric, tmp_path, [f'{CELLS[2]},0.4'], time=utils.time3)
        return metric

    def get(self, client, metric, **params):
        res = client.get(reverse('metrics:metric-values-aggregate-by-cell', args=[metric.id]),
                         {'page_size': -1, **params})
        assert res.status_code == status.HTTP_200_OK, res.data
        return {CELLS.index(x['h3_index']): x['value'] for x in res.data['results']}

    @pytest.mark.parametrize('aggregation, fill_value, expected', [
        (Aggregation.MEAN, None, {0: 0.3, 1: 0.2, 2: 0.4}),
        (Aggregation.SUM, None, {0: 0.6, 1: 0.2, 2: 0.4}),
        (Aggregation.PROBABILITY_UNION, None, {0: 1 - 0.5 * 0.9, 1: 0.2, 2: 0.4}),
        # With a fill value, every cell combines the 3 times
        (Aggregation.MEAN, 0, {0: 0.6 / 3, 1: 0.2 / 3, 2: 0.4 / 3}),
        (Aggregation.SUM, 1, {0: 0.6 + 1, 1: 0.2 + 2, 2: 0.4 + 2}),
        (Aggregation.PROBABILITY_UNION, 0.1, {0: 1 - 0.5 * 0.9 * 0.9, 1: 1 - 0.8 * 0.9 ** 2, 2: 1 - 0.6 * 0.9 ** 2}),
    ])
    def test_aggregations(self, client, tmp_path, aggregation, fill_value, expected):
        metric = self.load(tmp_path, aggregation=aggregation, fill_value=fill_value)
        result = self.get(client, metric)
        assert result.keys() == expected.keys()
        assert result == pytest.approx(expected)

    def test_time_range(self, client, tmp_path):
        metric = self.load(tmp_path, aggregation=Aggregation.MEAN, fill_value=0)
        after = utils.time2.strftime('%Y-%m-%dT%H:%M:%SZ')
        before = (utils.time3 - timedelta(hours=1)).strftime('%Y-%m-%dT%H:%M:%SZ')
        # Only time 2: cell 1 has no value in the range, and only one time is filled
        assert self.get(client, metric, time_after=after, time_before=before) == pytest.approx({0: 0.1})

    def test_times_without_cells_are_not_filled(self, client, tmp_path):
        metric = self.load(tmp_path, aggregation=Aggregation.MEAN, fill_value=0)
        # A failed or ongoing upload (no cells yet) doesn't count as a time with data
        models.MetricTimeDimension.objects.create(
            metric=metric,
            time=utils.time3 + timedelta(days=1),
            type=models.MetricTimeDimension.MetricValueType.REANALYSIS
        )
        assert self.get(client, metric)[1] == pytest.approx(0.2 / 3)

    def test_only_the_active_version(self, client, tmp_path):
        metric = self.load(tmp_path, aggregation=Aggregation.SUM)
        models.MetricValue.objects.get_queryset().bulk_create([models.MetricValue(
            metric_id=metric.id, h3_index=CELLS[3], time=utils.time1, value=9, version=metric.active_version + 1)])
        assert set(self.get(client, metric)) == {0, 1, 2}

    def test_paginated_and_ordered_by_cell(self, client, tmp_path):
        metric = self.load(tmp_path, aggregation=Aggregation.SUM)
        res = client.get(reverse('metrics:metric-values-aggregate-by-cell', args=[metric.id]), {'page_size': 2})
        assert res.status_code == status.HTTP_200_OK
        assert res.data['count'] == 3 and res.data['next'] is not None
        assert [x['h3_index'] for x in res.data['results']] == CELLS[:2]

    def test_invalid_time(self, client, tmp_path):
        metric = self.load(tmp_path)
        res = client.get(reverse('metrics:metric-values-aggregate-by-cell', args=[metric.id]), {'time_after': 'x'})
        assert res.status_code == status.HTTP_400_BAD_REQUEST

    def test_metric_not_found(self, client):
        res = client.get(reverse('metrics:metric-values-aggregate-by-cell', args=[999]))
        assert res.status_code == status.HTTP_404_NOT_FOUND


@pytest.mark.django_db
class TestMetricKeys:
    @pytest.fixture
    def rm0(self):
        return models.MetricGroup.objects.create(name='RM0', code='rm0')

    def test_code_and_name_unique_per_group(self, rm0):
        other = models.MetricGroup.objects.create(name='Bites', code='bites')
        create_metric(group=rm0, code='albopictus', name='Aedes albopictus')
        # Same code and name in another group, and without group
        create_metric(group=other, code='albopictus', name='Aedes albopictus')
        create_metric(code='albopictus', name='Aedes albopictus')
        for kwargs in [{'group': rm0}, {'group': None}]:
            with pytest.raises(IntegrityError), transaction.atomic():
                create_metric(code='albopictus', name='Other', **kwargs)
            with pytest.raises(IntegrityError), transaction.atomic():
                create_metric(code='other', name='Aedes albopictus', **kwargs)
        with pytest.raises(DjangoValidationError):
            models.Metric(group=rm0, code='albopictus', name='X', is_predictable=False).full_clean()

    def test_reserved_code(self):
        with pytest.raises(IntegrityError), transaction.atomic():
            create_metric(code='rasters')

    def test_key_and_storage_path(self, rm0):
        grouped = create_metric(group=rm0, code='albopictus')
        ungrouped = create_metric(code='bites', name='Bites')
        assert (grouped.key, grouped.storage_path) == ('rm0.albopictus', 'rm0/albopictus')
        assert (ungrouped.key, ungrouped.storage_path) == ('bites', 'bites')

    def test_get_by_key(self, rm0):
        grouped = create_metric(group=rm0, code='albopictus')
        ungrouped = create_metric(code='albopictus', name='Ungrouped')
        assert models.Metric.objects.get_by_key('rm0.albopictus') == grouped
        assert models.Metric.objects.get_by_key('albopictus') == ungrouped
        for key in ['rm0', 'other.albopictus', 'a.rm0.albopictus']:
            with pytest.raises(models.Metric.DoesNotExist):
                models.Metric.objects.get_by_key(key)

    def test_natural_keys(self, rm0):
        grouped = create_metric(group=rm0, code='albopictus')
        ungrouped = create_metric(code='bites', name='Bites')
        assert rm0.natural_key() == ('rm0',)
        assert models.MetricGroup.objects.get_by_natural_key('rm0') == rm0
        for metric in (grouped, ungrouped):
            assert models.Metric.objects.get_by_natural_key(*metric.natural_key()) == metric

    def test_api_key_description_unit_and_filters(self, client, rm0):
        grouped = create_metric(group=rm0, code='albopictus', description='R0 of Ae. albopictus', unit='')
        create_metric(code='albopictus', name='Ungrouped', unit='participants')
        data = client.get(reverse('metrics:metrics-detail', args=[grouped.id])).json()
        assert (data['key'], data['description'], data['unit']) == ('rm0.albopictus', 'R0 of Ae. albopictus', '')

        def ids(**params):
            return [x['id'] for x in client.get(METRICS_URL, params).json()['results']]
        assert ids(key='rm0.albopictus') == [grouped.id]
        assert ids(group_code='rm0', code='albopictus') == [grouped.id]
        assert len(ids(code='albopictus')) == 2
        assert ids(key='nope.albopictus') == []

    def test_metric_list_number_of_queries(self, client, rm0, django_assert_num_queries):
        create_metric(group=rm0, code='a', name='A')
        create_metric(group=models.MetricGroup.objects.create(name='B', code='b'), code='b', name='B')
        # Count and results (with their groups)
        with django_assert_num_queries(2):
            keys = [x['key'] for x in client.get(METRICS_URL).json()['results']]
        assert sorted(keys) == ['b.b', 'rm0.a']


@pytest.mark.django_db(databases=['default', 'clickhouse'], transaction=True)
class TestLockedFields:
    @pytest.mark.parametrize('field, value', [
        ('h3_resolution', 7),
        ('time_dimension_step', models.Metric.TimeDimensionStepType.HOURLY),
        ('spatial_coverage', Coverage.SPARSE),
    ])
    def test_locked_once_there_is_data(self, field, value):
        metric = create_metric()
        setattr(metric, field, value)
        metric.save()  # No data yet

        metric = models.Metric.objects.get(pk=metric.pk)
        models.MetricTimeDimension.objects.create(
            metric=metric, time=utils.time1, type=models.MetricTimeDimension.MetricValueType.REANALYSIS)
        setattr(metric, field, getattr(models.Metric, field).field.default)
        with pytest.raises(DjangoValidationError) as error:
            metric.full_clean()
        assert field in error.value.message_dict
        with pytest.raises(DjangoValidationError):
            metric.save()

    def test_other_fields_can_change_with_data(self):
        metric = create_metric()
        models.MetricTimeDimension.objects.create(
            metric=metric, time=utils.time1, type=models.MetricTimeDimension.MetricValueType.REANALYSIS)
        metric.group = models.MetricGroup.objects.create(name='RM0', code='rm0')
        metric.code, metric.unit, metric.is_rasterized = 'albopictus', 'probability', False
        metric.full_clean()
        metric.save()


@pytest.mark.django_db(databases=['default', 'clickhouse'], transaction=True)
class TestRejectedUploadKeepsData:
    @pytest.mark.parametrize('metric_kwargs, rows', [
        ({}, [f'{CELLS[0]},1']),  # Full metric with a missing cell
        ({'spatial_coverage': Coverage.SPARSE}, ['nothex,1']),
        ({'spatial_coverage': Coverage.SPARSE}, []),  # Empty file
    ])
    def test_rejected_reupload(self, tmp_path, metric_kwargs, rows):
        metric = create_metric(**metric_kwargs)
        if not metric_kwargs:
            for cell in CELLS[:2]:
                models.MetricSpatialDimension.objects.create(metric=metric, h3_index=cell)
        ingest(metric, tmp_path, [f'{CELLS[0]},1', f'{CELLS[1]},2'])

        with pytest.raises(ValidationError):
            ingest(metric, tmp_path, rows)

        values = models.MetricValue.objects.filter(metric_id=metric.id)
        assert sorted(x.value for x in values) == [1, 2]
        assert models.MetricTimeDimension.objects.get(metric=metric).total_cells == 2

    def test_rejected_type_change(self, tmp_path):
        metric = create_metric(spatial_coverage=Coverage.SPARSE)
        ingest(metric, tmp_path, [f'{CELLS[0]},1'])
        path = tmp_path / 'values.csv'
        path.write_text(f'h3_index,value\n{CELLS[0]},5\n')
        with pytest.raises(ValidationError):
            tasks.create_metric_values(
                file_path=str(path), time=utils.time1,
                type=models.MetricTimeDimension.MetricValueType.FORECAST, metric_id=metric.id)
        assert [x.value for x in models.MetricValue.objects.filter(metric_id=metric.id)] == [1]


@pytest.mark.django_db(databases=['default', 'clickhouse'], transaction=True)
def test_raster_storage_path(tmp_path, settings):
    group = models.MetricGroup.objects.create(name='RM0', code='rm0')
    metric = create_metric(group=group, code='albopictus')
    time_dimension = models.MetricTimeDimension.objects.create(
        metric=metric, time=utils.time1, type=models.MetricTimeDimension.MetricValueType.REANALYSIS)
    with patch.object(tasks.models.MetricValue.objects, 'for_metric') as values, \
            patch.object(tasks, 's3_client') as s3, patch.dict('os.environ', {'SHARED_TEMP_DIR': str(tmp_path)}):
        values.return_value.filter.return_value.values.return_value.iterator.return_value = [
            {'h3_index': CENTER, 'value': 1.0}]
        tasks.rasterize_cells_for_time_dimension(time_dimension.id)
    assert s3.upload_file.call_args.args[2] == 'rm0/albopictus/rasters/2025-01-01T00:00.tiff'
