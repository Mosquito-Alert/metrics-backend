from rest_framework import serializers


class TaskErrorSerializer(serializers.Serializer):
    """
    Why a task failed.
    """
    type = serializers.CharField(help_text='The class of the error, e.g. "ValidationError".')
    detail = serializers.JSONField(
        help_text='What was wrong. For a ValidationError, a list of messages, or an object of lists (e.g. '
                  '"invalid_h3_index"), with at most 100 items and then "... and N more"; for other errors, the '
                  'message.')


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
    result = serializers.JSONField(
        allow_null=True,
        help_text='What the task returned, once it has finished successfully; otherwise null. A batch upload returns '
                  '"time", "type", "values" (how many) and "raster_task_id" (the task that makes the raster, or null '
                  'if the metric is not rasterized). A snapshot returns "version", "status", "values" and "times".')
    error = TaskErrorSerializer(allow_null=True, help_text='Why the task failed; null unless the status is FAILURE.')
