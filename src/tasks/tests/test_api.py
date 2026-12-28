import pytest
from unittest.mock import patch, MagicMock
from rest_framework.test import APIClient
from django.urls import reverse
from rest_framework.exceptions import ValidationError


@pytest.mark.django_db
class TestTasksViewSet:
    @pytest.fixture
    def client(self, django_user_model):
        user = django_user_model.objects.create_user(
            username="test", password="pass"
        )
        client = APIClient()
        client.force_authenticate(user=user)
        return client

    @patch("src.tasks.views.AsyncResult")
    def test_status_endpoint(self, mock_async_result, client):
        # Arrange
        fake_result = MagicMock()
        fake_result.status = "SUCCESS"
        fake_result.result = None
        fake_result.ready.return_value = True
        fake_result.successful.return_value = True
        fake_result.failed.return_value = False
        mock_async_result.return_value = fake_result

        task_id = "1234"
        url = reverse("tasks:tasks-task-status", kwargs={"id": task_id})

        # Act
        response = client.get(url)

        # Assert
        assert response.status_code == 200
        data = response.json()
        assert data == {
            "task_id": task_id,
            "status": "SUCCESS",
            "ready": True,
            "successful": True,
            "result": None,
            "error": None,
        }

        mock_async_result.assert_called_once_with(task_id, app=mock_async_result.call_args[1]["app"])

    @staticmethod
    def get_status(client, mock_async_result, status, result):
        """The response for a task in the given state, with result as Celery rebuilds it."""
        fake_result = MagicMock(status=status, result=result)
        fake_result.ready.return_value = status in ("SUCCESS", "FAILURE")
        fake_result.successful.return_value = status == "SUCCESS"
        fake_result.failed.return_value = status == "FAILURE"
        mock_async_result.return_value = fake_result
        response = client.get(reverse("tasks:tasks-task-status", kwargs={"id": "1234"}))
        assert response.status_code == 200
        return response.json()

    @patch("src.tasks.views.AsyncResult")
    def test_success_has_the_result(self, mock_async_result, client):
        result = {"time": "2025-01-01T00:00:00+00:00", "type": "reanalysis", "values": 3, "raster_task_id": "5678"}
        data = self.get_status(client, mock_async_result, "SUCCESS", result)
        assert data["result"] == result
        assert data["error"] is None

    @pytest.mark.parametrize("detail", [
        "The uploaded CSV file is empty — no rows found.",
        {"invalid_h3_index": ["abc", "def"]},
    ])
    @patch("src.tasks.views.AsyncResult")
    def test_validation_error(self, mock_async_result, client, detail):
        data = self.get_status(client, mock_async_result, "FAILURE", ValidationError(detail))
        # The detail, not the str() of the exception (with ErrorDetail objects)
        assert data["error"] == {
            "type": "ValidationError",
            "detail": [detail] if isinstance(detail, str) else detail,
        }
        assert data["result"] is None

    @patch("src.tasks.views.AsyncResult")
    def test_other_error(self, mock_async_result, client):
        data = self.get_status(client, mock_async_result, "FAILURE", KeyError("h3_index"))
        assert data["error"] == {"type": "KeyError", "detail": "'h3_index'"}

    @patch("src.tasks.views.AsyncResult")
    def test_started_has_no_result(self, mock_async_result, client):
        # A started task keeps the worker's data in result
        data = self.get_status(client, mock_async_result, "STARTED", {"pid": 1, "hostname": "worker"})
        assert data["result"] is None
        assert data["error"] is None
