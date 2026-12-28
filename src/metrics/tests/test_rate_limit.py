import json
from unittest.mock import patch

import h3
import pytest
from django.urls import reverse
from rest_framework import status

from src.metrics import models
from src.utils.throttling import ActionRateThrottle

from .test_metric_groups_and_coverage import create_metric

LAT, LNG = 40.4, -3.7
GEOMETRY = {'type': 'Polygon', 'coordinates': [[
    [LNG - 0.1, LAT - 0.1], [LNG + 0.1, LAT - 0.1], [LNG + 0.1, LAT + 0.1], [LNG - 0.1, LAT + 0.1],
    [LNG - 0.1, LAT - 0.1]]]}

# As in production: the client, then the Nginx of the host, which appends it; the Nginx of the compose appends the
# host's, and gunicorn gets the header.
CLIENT, OTHER_CLIENT, HOST_NGINX = '203.0.113.5', '198.51.100.7', '10.0.0.2'


def forwarded_for(client, faked=None):
    return {'HTTP_X_FORWARDED_FOR': ', '.join([*([faked] if faked else []), client, HOST_NGINX])}


@pytest.fixture(autouse=True)
def two_per_minute(settings):
    settings.REST_FRAMEWORK = {**settings.REST_FRAMEWORK, 'NUM_PROXIES': 2}
    # The rates are read once, when DRF's throttling module is imported
    with patch.object(ActionRateThrottle, 'THROTTLE_RATES', {'costly': '2/min'}):
        yield


@pytest.fixture
def metric():
    metric = create_metric(spatial_coverage=models.Metric.SpatialCoverage.SPARSE)
    models.MetricSpatialDimension.objects.create(metric=metric, h3_index=h3.latlng_to_cell(LAT, LNG, 6))
    return metric


def by_cell(client, metric, **headers):
    return client.get(reverse('metrics:metric-values-aggregate-by-cell', args=[metric.id]), **headers)


def by_time(client, metric, **headers):
    return client.post(reverse('metrics:metric-values-aggregate-by-time', args=[metric.id]),
                       data=json.dumps({'geometry': GEOMETRY}), content_type='application/json', **headers)


@pytest.mark.django_db(databases=['default', 'clickhouse'])
class TestRateLimit:
    @pytest.mark.parametrize('aggregate', [by_cell, by_time])
    def test_limit_per_client(self, client, metric, aggregate):
        assert [aggregate(client, metric, **forwarded_for(CLIENT)).status_code for _ in range(2)] == [200, 200]

        res = aggregate(client, metric, **forwarded_for(CLIENT))
        assert res.status_code == status.HTTP_429_TOO_MANY_REQUESTS
        assert int(res['Retry-After']) > 0
        assert res.json()['errors'][0]['code'] == 'throttled'

        # Another client still has its whole rate
        assert aggregate(client, metric, **forwarded_for(OTHER_CLIENT)).status_code == status.HTTP_200_OK

    def test_each_aggregation_counts_apart(self, client, metric):
        assert [by_cell(client, metric, **forwarded_for(CLIENT)).status_code for _ in range(3)] == [200, 200, 429]
        assert by_time(client, metric, **forwarded_for(CLIENT)).status_code == status.HTTP_200_OK

    def test_a_faked_forwarded_for_is_the_same_client(self, client, metric):
        for faked in ['1.1.1.1', '2.2.2.2']:
            assert by_cell(client, metric, **forwarded_for(CLIENT, faked)).status_code == status.HTTP_200_OK
        assert by_cell(client, metric, **forwarded_for(CLIENT, '3.3.3.3')).status_code == 429

    def test_other_endpoints_are_not_limited(self, client, metric):
        url = reverse('metrics:metric-values-list', args=[metric.id])
        assert {client.get(url, **forwarded_for(CLIENT)).status_code for _ in range(3)} == {200}
