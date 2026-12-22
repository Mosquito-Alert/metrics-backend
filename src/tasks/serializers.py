from rest_framework import serializers


class TaskStatusSerializer(serializers.Serializer):
    """
    The status of a Celery task.
    """
    task_id = serializers.CharField(help_text='The ID of the task.')
    status = serializers.CharField(
        help_text='The state of the task in Celery: PENDING (also for unknown IDs), STARTED, RETRY, FAILURE or '
                  'SUCCESS.')
    ready = serializers.BooleanField(help_text='Whether the task has finished, successfully or not.')
    successful = serializers.BooleanField(help_text='Whether the task has finished successfully.')
