from celery.result import AsyncResult
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import viewsets
from rest_framework.authentication import TokenAuthentication
from rest_framework.decorators import action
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
        return Response(TaskStatusSerializer({
            "task_id": id,
            "status": result.status,
            "ready": result.ready(),
            "successful": result.successful(),
        }).data)
