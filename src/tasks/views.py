from celery.result import AsyncResult
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import viewsets
from rest_framework.authentication import TokenAuthentication
from rest_framework.decorators import action
from rest_framework.exceptions import APIException
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from project.celery import app
from src.tasks.serializers import TaskStatusSerializer


class TasksViewSet(viewsets.ViewSet):
    """
    Views for tasks app.
    """
    authentication_classes = [TokenAuthentication]
    permission_classes = [IsAuthenticated]
    lookup_url_kwarg = "id"
    lookup_field = "id"

    @extend_schema(
        parameters=[OpenApiParameter('id', str, OpenApiParameter.PATH, description='The ID of the task.')],
        responses=TaskStatusSerializer,
    )
    @action(
        methods=['GET'],
        detail=True,
        url_name='task-status',
        url_path='status'
    )
    def status(self, request, *args, **kwargs):
        """
        The status of an upload task (batch or snapshot), with the "task_id" of the upload response.
        """
        id = kwargs.get('id')

        result = AsyncResult(id, app=app)
        successful = result.successful()
        return Response(TaskStatusSerializer({
            "task_id": id,
            "status": result.status,
            "ready": result.ready(),
            "successful": successful,
            # Before it finishes, Celery keeps other things in result (e.g. the worker that started it)
            "result": result.result if successful else None,
            "error": task_error(result.result) if result.failed() else None,
        }).data)


def task_error(exception) -> dict:
    """
    Why a task failed. Celery stores the exception of a failed task and rebuilds it: an APIException (e.g. a
    ValidationError) keeps its detail, which its str() would show as ErrorDetail objects.
    """
    if isinstance(exception, APIException):
        detail = exception.detail
    else:
        detail = str(exception)
    return {"type": type(exception).__name__, "detail": detail}
