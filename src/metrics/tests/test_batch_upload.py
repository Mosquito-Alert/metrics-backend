"""
Validation of the batch upload endpoint (POST /metrics/{id}/values/batch/): the file and its name.
"""
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APIClient

from src.metrics import models, tasks

from .test_metric_groups_and_coverage import CELLS, create_metric

TYPE = models.MetricTimeDimension.MetricValueType


@pytest.fixture
def api(django_user_model):
    client = APIClient()
    client.force_authenticate(django_user_model.objects.create_user(username='uploader', password='x'))
    return client


def post(api, metric, name, content_type='text/csv', tmp_path=None):
    file = SimpleUploadedFile(name, f'h3_index,value\n{CELLS[0]},1\n'.encode(), content_type=content_type)
    with patch.object(tasks.create_metric_values, 'delay') as delay, \
            patch.dict('os.environ', {'SHARED_TEMP_DIR': str(tmp_path or '/tmp')}):
        delay.return_value.id = 'task-id'
        res = api.post(reverse('metrics:metric-values-batch', args=[metric.id]), {'file': file}, format='multipart')
    return res, delay


@pytest.mark.django_db
class TestBatchUpload:
    def test_requires_authentication(self):
        metric = create_metric()
        res = APIClient().post(reverse('metrics:metric-values-batch', args=[metric.id]))
        assert res.status_code == status.HTTP_401_UNAUTHORIZED

    def test_metric_not_found(self, api):
        res = api.post(reverse('metrics:metric-values-batch', args=[999]), {}, format='multipart')
        assert res.status_code == status.HTTP_404_NOT_FOUND

    @pytest.mark.parametrize('name, time, type', [
        ('reanalysis_2025-01-01.csv', datetime(2025, 1, 1, tzinfo=timezone.utc), TYPE.REANALYSIS),
        # The time is truncated to the step of the metric (daily), and a timezone is converted
        ('reanalysis_2025-01-01T10:30:00Z.csv', datetime(2025, 1, 1, tzinfo=timezone.utc), TYPE.REANALYSIS),
        ('forecast_2025-01-02T00:00:00+00:00.csv', datetime(2025, 1, 2, tzinfo=timezone.utc), TYPE.FORECAST),
    ])
    def test_accepted(self, api, tmp_path, name, time, type):
        metric = create_metric()
        res, delay = post(api, metric, name, tmp_path=tmp_path)

        assert res.status_code == status.HTTP_202_ACCEPTED, res.data
        assert res.data['task_id'] == 'task-id'
        kwargs = delay.call_args.kwargs
        assert (kwargs['time'], kwargs['type'], kwargs['metric_id']) == (time, type, metric.id)
        # The file is saved for the worker
        with open(kwargs['file_path']) as file:
            assert file.read() == f'h3_index,value\n{CELLS[0]},1\n'

    def test_forecast_can_be_in_the_future(self, api, tmp_path):
        tomorrow = (datetime.now(timezone.utc) + timedelta(days=2)).date()
        res, _ = post(api, create_metric(), f'forecast_{tomorrow}.csv', tmp_path=tmp_path)
        assert res.status_code == status.HTTP_202_ACCEPTED, res.data

    @pytest.mark.parametrize('name, content_type, error', [
        ('reanalysis_2025-01-01.csv', 'text/plain', 'must be a CSV'),
        ('reanalysis_2025-01-01.txt', 'text/csv', 'extension'),
        ('2025-01-01.csv', 'text/csv', 'format'),
        ('reanalysis_2025-13-01.csv', 'text/csv', 'Invalid date'),
        ('observed_2025-01-01.csv', 'text/csv', 'Invalid metric type'),
        (f'reanalysis_{(datetime.now(timezone.utc) + timedelta(days=2)).date()}.csv', 'text/csv', 'future'),
    ])
    def test_rejected(self, api, name, content_type, error):
        res, delay = post(api, create_metric(), name, content_type=content_type)
        assert res.status_code == status.HTTP_400_BAD_REQUEST
        assert error in res.json()['errors'][0]['detail']
        delay.assert_not_called()
