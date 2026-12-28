from django.conf import settings
from django.core.cache import cache
from django.db import reset_queries, connection as db_connection, connections as db_connections
import pytest

from src.metrics.models import Metric, MetricSpatialDimension, MetricTimeDimension, MetricValue, PredictorConfig
from . import utils


@pytest.fixture
def connection():
    """Fixture to reset queries after each test and return the connection."""
    settings.DEBUG = True
    # Reset queries to count the number of queries executed
    reset_queries()
    return db_connection


@pytest.fixture
def connections():
    """Fixture to reset queries after each test and return the connection."""
    settings.DEBUG = True
    # Reset queries to count the number of queries executed
    reset_queries()
    return db_connections


# TODO: Use factory_boy
@pytest.fixture
def metrics():
    """Fixture to create a Metric instance."""
    metric1 = Metric.objects.create(
        name="Metric 1",
        code="metric_1",
        time_dimension_step=Metric.TimeDimensionStepType.DAILY,
        is_predictable=True,
        h3_resolution=6
    )
    metric2 = Metric.objects.create(
        name="Metric 2",
        code="metric_2",
        time_dimension_step=Metric.TimeDimensionStepType.HOURLY,
        is_predictable=False,
        h3_resolution=8
    )
    return metric1, metric2


@pytest.fixture
def predictor_configs(metrics):
    """Fixture to create a PredictorConfig instance."""
    metric1, metric2 = metrics
    predictor_config1 = PredictorConfig.objects.create(
        metric=metric1,
        yearly_seasonality=True,
        weekly_seasonality=False,
        daily_seasonality=False,
        growth='linear'
    )
    predictor_config2 = PredictorConfig.objects.create(
        metric=metric2,
        yearly_seasonality=False,
        weekly_seasonality=True,
        daily_seasonality=True,
        growth='logistic'
    )
    return predictor_config1, predictor_config2


@pytest.fixture
def metric_time_dimensions(metrics):
    """Fixture to create a MetricTimeDimension instance."""
    metric1, metric2 = metrics
    metric_time_dimension1 = MetricTimeDimension.objects.create(
        metric=metric1,
        time=utils.time1,
        type=MetricTimeDimension.MetricValueType.REANALYSIS
    )
    metric_time_dimension2 = MetricTimeDimension.objects.create(
        metric=metric1,
        time=utils.time2,
        type=MetricTimeDimension.MetricValueType.FORECAST
    )
    metric_time_dimension3 = MetricTimeDimension.objects.create(
        metric=metric2,
        time=utils.time1,
        type=MetricTimeDimension.MetricValueType.REANALYSIS
    )
    return metric_time_dimension1, metric_time_dimension2, metric_time_dimension3


@pytest.fixture
def metric_spatial_dimensions(metrics):
    """Fixture to create a MetricSpatialDimension instance."""
    metric1, metric2 = metrics
    metric_spatial_dimension1 = MetricSpatialDimension.objects.create(
        metric=metric1,
        h3_index=utils.h3_index1,
    )
    metric_spatial_dimension2 = MetricSpatialDimension.objects.create(
        metric=metric1,
        h3_index=utils.h3_index2,
    )
    metric_spatial_dimension3 = MetricSpatialDimension.objects.create(
        metric=metric2,
        h3_index=utils.h3_index_lvl8,
    )
    return metric_spatial_dimension1, metric_spatial_dimension2, metric_spatial_dimension3


@pytest.fixture
def metric_values(metric_time_dimensions, metric_spatial_dimensions):
    """Fixture to create MetricValue instances."""
    time_dimension1, time_dimension2, time_dimension3 = metric_time_dimensions
    spatial_dimension1, spatial_dimension2, spatial_dimension3 = metric_spatial_dimensions
    metric_value1 = MetricValue.objects.create(
        metric_id=spatial_dimension1.metric.id,
        h3_index=spatial_dimension1.h3_index,
        time=time_dimension1.time,
        value=0.123,
    )
    metric_value2 = MetricValue.objects.create(
        metric_id=spatial_dimension2.metric.id,
        h3_index=spatial_dimension2.h3_index,
        time=time_dimension1.time,
        value=0.456,
    )
    metric_value3 = MetricValue.objects.create(
        metric_id=spatial_dimension1.metric.id,
        h3_index=spatial_dimension1.h3_index,
        time=time_dimension2.time,
        value=0.789,
        predicted_value=0.654,
        lower_confidence_band=0.500,
        upper_confidence_band=0.800
    )
    metric_value4 = MetricValue.objects.create(
        metric_id=spatial_dimension2.metric.id,
        h3_index=spatial_dimension2.h3_index,
        time=time_dimension2.time,
        value=0.789,
    )
    metric_value5 = MetricValue.objects.create(
        metric_id=spatial_dimension3.metric.id,
        h3_index=spatial_dimension3.h3_index,
        time=time_dimension3.time,
        value=0.489,
    )
    return metric_value1, metric_value2, metric_value3, metric_value4, metric_value5


@pytest.fixture(autouse=True)
def s3_deletes():
    """
    The S3 client of the file deletions (src/metrics/storage.py), mocked in every test: deleting metrics or times
    deletes their rasters, and the tests don't use a real bucket.
    """
    from unittest.mock import MagicMock, patch
    client = MagicMock()
    client.delete_objects.return_value = {}
    client.get_paginator.return_value.paginate.return_value = []
    with patch('src.metrics.storage.s3_client', client):
        yield client


@pytest.fixture(autouse=True)
def clear_cache():
    """The request rates of the aggregations count in the cache: each test starts with none."""
    cache.clear()
