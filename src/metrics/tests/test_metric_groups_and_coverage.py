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
Aggregation = models.Metric.SpatialAggregation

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
        reverse('metrics:metric-values-aggregate-by-geometry', args=[metric.id]) + (f'?{query}' if query else ''),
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
            'metrics': [{'id': metric.id, 'name': 'Effort', 'code': 'effort', 'group': group.id}],
        }
        assert client.get(GROUPS_URL).json()['results'] == [expected]
        assert client.get(reverse('metrics:metric-groups-detail', args=[group.id])).json() == expected

    def test_not_found(self, client):
        assert client.get(reverse('metrics:metric-groups-detail', args=[999])).status_code == 404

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
        assert data['spatial_aggregation'] == 'mean'
        assert data['fill_value'] is None
        assert data['is_rasterized'] is True

    @pytest.mark.parametrize('kwargs', [
        {'fill_value': 0},
        {'fill_value': 2, 'spatial_coverage': Coverage.SPARSE, 'spatial_aggregation': Aggregation.PROBABILITY_UNION},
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
            spatial_coverage=Coverage.SPARSE, spatial_aggregation=Aggregation.PROBABILITY_UNION)
        with pytest.raises(ValidationError):
            ingest(metric, tmp_path, [f'{CELLS[0]},{value}'])

    @pytest.mark.parametrize('is_rasterized', [True, False])
    def test_rasterize_flag(self, tmp_path, is_rasterized):
        metric = create_metric(spatial_coverage=Coverage.SPARSE, is_rasterized=is_rasterized)
        assert ingest(metric, tmp_path, [f'{CELLS[0]},1']).called is is_rasterized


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
        values = aggregate(client, self.load(tmp_path, spatial_aggregation=Aggregation.SUM))['values']
        assert [x['value'] for x in values] == pytest.approx([0.7])
        assert values[0]['prediction'] is None

    @pytest.mark.parametrize('first, expected', [(0.5, 0.6), (1, 1), (0, 0.2)])
    def test_probability_union(self, client, tmp_path, first, expected):
        metric = self.load(tmp_path, first=first, spatial_aggregation=Aggregation.PROBABILITY_UNION)
        assert aggregate(client, metric)['values'][0]['value'] == pytest.approx(expected)

    def test_mean_with_fill_value(self, client, tmp_path):
        data = aggregate(client, self.load(tmp_path, fill_value=0))
        assert data['values'][0]['value'] == pytest.approx(0.7 / len(data['h3_indexes']))

    def test_sum_with_fill_value(self, client, tmp_path):
        data = aggregate(client, self.load(tmp_path, fill_value=1, spatial_aggregation=Aggregation.SUM))
        assert data['values'][0]['value'] == pytest.approx(0.7 + len(data['h3_indexes']) - 2)

    def test_probability_union_with_fill_value(self, client, tmp_path):
        data = aggregate(client, self.load(
            tmp_path, fill_value=0.01, spatial_aggregation=Aggregation.PROBABILITY_UNION))
        expected = 1 - 0.5 * 0.8 * 0.99 ** (len(data['h3_indexes']) - 2)
        assert data['values'][0]['value'] == pytest.approx(expected)

    @pytest.mark.parametrize('fill_value, expected', [(0, [0.7, 0]), (None, [0.7])])
    def test_times_without_rows_in_the_polygon(self, client, tmp_path, fill_value, expected):
        metric = self.load(tmp_path, fill_value=fill_value, spatial_aggregation=Aggregation.SUM)
        # Time 2 only has data far from the polygon, and time 3 has no data at all
        ingest(metric, tmp_path, [f'{utils.h3_index1},9'], time=utils.time2)
        models.MetricTimeDimension.objects.create(
            metric=metric, time=utils.time3, type=models.MetricTimeDimension.MetricValueType.REANALYSIS)
        values = aggregate(client, metric)['values']
        assert [x['value'] for x in values] == pytest.approx(expected)
        times = [x['time'] for x in values]
        assert times == sorted(times)

    def test_filled_times_respect_time_filter(self, client, tmp_path):
        metric = self.load(tmp_path, fill_value=0, spatial_aggregation=Aggregation.SUM)
        ingest(metric, tmp_path, [f'{utils.h3_index1},9'], time=utils.time2)
        before = (utils.time1 + timedelta(hours=1)).strftime('%Y-%m-%dT%H:%M:%SZ')
        assert [x['value'] for x in aggregate(client, metric, time_before=before)['values']] == pytest.approx([0.7])
