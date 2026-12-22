import os
import re
import uuid
from datetime import datetime, timezone

from dateutil import parser
from django.conf import settings
from django.contrib.gis.geos import MultiPolygon, Polygon
from django.db import transaction
from django.db.models import Max
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers
from rest_framework.exceptions import ValidationError
from rest_framework.serializers import ModelSerializer, Serializer
from rest_framework_gis.fields import GeometryField

from src.metrics.tasks import create_metric_snapshot, create_metric_values
from src.utils.datetime import clean_time_field
from src.utils.geo import TooManyCells, geometry_to_cells
from src.utils.schema import AREA_GEOMETRY_SCHEMA

from . import models


class MetricListSerializer(ModelSerializer):
    """
    Serializer for listing the Metrics.
    """
    key = serializers.CharField(
        read_only=True,
        help_text='Identifies the metric: "<group code>.<code>", or "<code>" if it has no group.')

    class Meta:
        model = models.Metric
        fields = ['id', 'name', 'code', 'key', 'group']
        read_only_fields = ['created_at', 'updated_at']


class MetricGroupSerializer(ModelSerializer):
    """
    Serializer for MetricGroup, with its metrics.
    """
    metrics = MetricListSerializer(many=True, read_only=True)
    doi_url = serializers.CharField(read_only=True, help_text='The URL that resolves the DOI; empty without DOI.')

    class Meta:
        model = models.MetricGroup
        fields = ['id', 'name', 'code', 'description', 'source_url', 'doi', 'doi_url', 'license', 'license_url',
                  'citation', 'metrics']


class MetricSerializer(ModelSerializer):
    """
    Serializer for Metric.
    """
    key = serializers.CharField(
        read_only=True,
        help_text='Identifies the metric: "<group code>.<code>", or "<code>" if it has no group.')
    time_dimension_step = serializers.ChoiceField(choices=[
        x.lower() for x in models.Metric.TimeDimensionStepType.names])
    spatial_coverage = serializers.ChoiceField(choices=[
        x.lower() for x in models.Metric.SpatialCoverage.names])
    aggregation = serializers.ChoiceField(choices=[
        x.lower() for x in models.Metric.Aggregation.names])
    active_version_label = serializers.SerializerMethodField(
        help_text='The label of the served version, e.g. the release of the dataset (v2026-12-03). Cite it with the '
                  'data. Empty if the version has no label, or the metric only has batch uploads (version 0).')

    def get_active_version_label(self, instance) -> str:
        version = instance.get_active_version()
        return version.label if version is not None else ''

    def to_representation(self, instance):
        ret = super().to_representation(instance)
        ret['time_dimension_step'] = [
            x.name.lower()
            for x in models.Metric.TimeDimensionStepType if x.value == instance.time_dimension_step
        ][0]
        ret['spatial_coverage'] = models.Metric.SpatialCoverage(instance.spatial_coverage).name.lower()
        ret['aggregation'] = models.Metric.Aggregation(instance.aggregation).name.lower()
        return ret

    class Meta:
        model = models.Metric
        fields = ['id', 'name', 'code', 'key', 'group', 'description', 'unit', 'active_version',
                  'active_version_label', 'time_dimension_step', 'is_predictable', 'spatial_coverage',
                  'fill_value', 'aggregation', 'is_rasterized']
        read_only_fields = ['created_at', 'updated_at']


@extend_schema_field(AREA_GEOMETRY_SCHEMA)
class AreaGeometryField(GeometryField):
    """
    GeometryField published in the schema as a GeoJSON Polygon or MultiPolygon, which drf-spectacular can't infer.
    """


class GeoJSONModelSerializer(serializers.Serializer):
    """Serializer for validating GeoJSON geometries."""
    geometry = AreaGeometryField(help_text='The region, as a GeoJSON Polygon or MultiPolygon (WGS 84).')

    def validate_geometry(self, value):
        # Only areas have cells: other types (e.g. a Point) give a validation error
        if not isinstance(value, (Polygon, MultiPolygon)):
            raise ValidationError(f'The geometry must be a Polygon or a MultiPolygon, not a {value.geom_type}.')
        return value

    def validate(self, attrs):
        """
        Adds the cells of the region ("h3_indexes"), at the resolution of the metric of the context.
        """
        try:
            attrs['h3_indexes'] = geometry_to_cells(
                attrs['geometry'], self.context['metric'].h3_resolution, settings.METRICS_MAX_REGION_CELLS)
        except TooManyCells as e:
            raise ValidationError({'geometry': str(e)})
        return attrs

    class Meta:
        fields = ['geometry']


class MetricValuePredictorSerializer(serializers.ModelSerializer):
    """
    Serializer for the predicted values of a MetricValue instance.
    """

    def to_representation(self, instance):
        if self.allow_null and instance.predicted_value is None:
            return None
        return super().to_representation(instance)

    class Meta:
        model = models.MetricValue
        fields = ['value', 'lower_confidence_band', 'upper_confidence_band', 'anomaly_degree']
        extra_kwargs = {
            'value': {'source': 'predicted_value', 'required': True, 'allow_null': False},
            'lower_confidence_band': {'required': True, 'allow_null': True},
            'upper_confidence_band': {'required': True, 'allow_null': True},
            'anomaly_degree': {'required': True, 'allow_null': True}
        }


class MetricValueSerializer(ModelSerializer):
    """
    Serializer for the Metric Values.
    """
    prediction = MetricValuePredictorSerializer(source='*', read_only=True, allow_null=True)

    def get_prediction(self, obj):
        """
        Returns the predicted values for the metric value if available.
        """
        if hasattr(obj, 'predicted_value') and obj.predicted_value is not None:
            return {
                'value': obj.predicted_value,
                'lower_confidence_band': obj.lower_confidence_band,
                'upper_confidence_band': obj.upper_confidence_band,
                'anomaly_degree': obj.anomaly_degree
            }
        return None

    class Meta:
        model = models.MetricValue
        fields = ['h3_index', 'time', 'value',  'prediction']


class MetricPredictionSerializer(serializers.ModelSerializer):
    value = serializers.FloatField(source='predicted_value')
    lower_confidence_band = serializers.FloatField(allow_null=True)
    upper_confidence_band = serializers.FloatField(allow_null=True)
    anomaly_degree = serializers.FloatField(allow_null=True)

    def to_representation(self, instance: models.MetricValue):
        if self.allow_null and instance.get('predicted_value') is None:
            return None
        return super().to_representation(instance)

    class Meta:
        model = models.MetricValue
        fields = ['value', 'lower_confidence_band', 'upper_confidence_band', 'anomaly_degree']


class MetricValueTimeAggregateSerializer(serializers.Serializer):
    """
    The values of the cells of a region at a time, combined with the aggregation of the metric.
    """
    time = serializers.DateTimeField()
    value = serializers.FloatField()
    prediction = MetricPredictionSerializer(
        source='*', read_only=True, allow_null=True,
        help_text='Only for metrics aggregated by mean and without fill value.')


class MetricValueTimeSeriesSerializer(serializers.Serializer):
    """
    The time series of a region.
    """
    h3_indexes = serializers.ListField(
        child=serializers.CharField(), help_text='The cells of the region, at the H3 resolution of the metric.')
    values = MetricValueTimeAggregateSerializer(many=True, help_text='One value per time, ordered by time.')


class MetricValueCellAggregateSerializer(serializers.Serializer):
    """
    The values of a cell over a time range, combined with the aggregation of the metric.
    """
    h3_index = serializers.CharField()
    value = serializers.FloatField()


class MetricSpatialDimensionSerializer(ModelSerializer):
    """
    Serializer for the MetricSpatialDimension model.
    """
    class Meta:
        model = models.MetricSpatialDimension
        fields = ['h3_index', 'trend', 'yearly_seasonality', 'weekly_seasonality', 'daily_seasonality']


class MetricTimeDimensionSerializer(ModelSerializer):
    """
    Serializer for the MetricTimeDimension model.
    """

    type = serializers.ChoiceField(choices=[x.lower() for x in models.MetricTimeDimension.MetricValueType.names])

    def to_representation(self, instance):
        ret = super().to_representation(instance)
        ret['type'] = [
            x.name.lower()
            for x in models.MetricTimeDimension.MetricValueType if x.value == instance.type
        ][0]
        return ret

    class Meta:
        model = models.MetricTimeDimension
        fields = ['time', 'prediction_progress', 'type']
        read_only_fields = ['prediction_progress']


class MetricFileSerializer(Serializer):
    """
    Serializer for uploading a file with a batch of metrics.
    """
    file = serializers.FileField()

    def validate_file(self, file):
        """
        Validate if the file is a CSV file and has the correct format.
        """
        # Check content type and extension
        if file.content_type != 'text/csv':
            raise ValidationError('Uploaded file must be a CSV file.')
        if not file.name.endswith('.csv'):
            raise ValidationError('File extension must be .csv')

        # Validate filename pattern
        pattern = r'^([a-zA-Z\-]+)_((?:\d{4}-\d{2}-\d{2})(?:T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2}))?)\.csv$'
        match = re.match(pattern, file.name)
        if not match:
            raise ValidationError('Filename must match the format: {type}_YYYY-MM-DD[TXX.XX.XXXZ].csv')

        # Validate that datetime part is a real valid datetime
        try:
            date_str = match.group(2)
            # Parse ISO 8601 date/time
            parsed_datetime = parser.isoparse(date_str)

            # Ensure it's timezone-aware
            if parsed_datetime.tzinfo is None:
                parsed_datetime = parsed_datetime.replace(tzinfo=timezone.utc)

        except ValueError:
            raise ValidationError(f"Invalid date in filename: {date_str}")
        # Clean the time field
        metric_id = self.context.get('id')
        metric = models.Metric.objects.get(id=metric_id)
        self.context['filename_datetime'] = clean_time_field(parsed_datetime, metric)

        # Validate that the type of the metric is one of the accepted values
        try:
            metric_type = match.group(1)
            parsed_type = models.MetricTimeDimension.MetricValueType[metric_type.upper()].value
        except KeyError:
            raise ValidationError(
                f"Invalid metric type in filename: {metric_type}. Accepted values are: "
                f"{', '.join(x.lower() for x in models.MetricTimeDimension.MetricValueType.names)}")
        # Only observed data (e.g. reanalysis) can't be in the future
        if metric_type.lower() != 'forecast' and parsed_datetime > datetime.now(timezone.utc):
            raise ValidationError('Date cannot be in the future.')
        self.context['filename_type'] = parsed_type
        self.context['metric'] = metric

        return file

    def create(self, validated_data):
        """
        (Async) Creates the metric values contained in the CSV file.
        """
        file = validated_data['file']
        time = self.context.get('filename_datetime')
        type = self.context.get('filename_type')
        metric = self.context.get('metric')

        temp_dir = os.environ.get('SHARED_TEMP_DIR', "/tmp")
        unique_name = f"{uuid.uuid4()}.csv"
        file_path = os.path.join(temp_dir, unique_name)

        # Temporary save the file
        with open(file_path, 'wb+') as destination:
            for chunk in file.chunks():
                destination.write(chunk)

        task_res = create_metric_values.delay(file_path=file_path,
                                              time=time, type=type, metric_id=metric.id)
        return {
            "status": "Processing started in background.",
            "task_id": task_res.id
        }


class MetricVersionSerializer(ModelSerializer):
    """
    Serializer for the MetricVersion model.
    """
    status = serializers.ChoiceField(choices=[x.lower() for x in models.MetricVersion.Status.names])

    def to_representation(self, instance):
        ret = super().to_representation(instance)
        ret['status'] = models.MetricVersion.Status(instance.status).name.lower()
        return ret

    class Meta:
        model = models.MetricVersion
        fields = ['number', 'label', 'status', 'total_values', 'total_times', 'created_at', 'activated_at']
        read_only_fields = fields


class MetricSnapshotSerializer(Serializer):
    """
    Serializer for uploading a snapshot: a file with all the values of a metric, which replaces the served ones.
    """
    SUFFIXES = ('.csv.gz', '.csv')

    file = serializers.FileField(
        help_text='CSV file (optionally gzipped, ".csv.gz") with the columns time, h3_index and value.')
    label = serializers.CharField(
        max_length=255, required=False, allow_blank=True, default='',
        help_text='Identifies the source of the data. Example: the release of the dataset (v2026-12-03).')
    allow_data_loss = serializers.BooleanField(
        required=False, default=False,
        help_text='Accept a snapshot with much fewer values or times than the served one.')

    def validate_file(self, file):
        if not file.name.lower().endswith(self.SUFFIXES):
            raise ValidationError('The file must be a CSV (.csv) or a gzipped CSV (.csv.gz).')
        return file

    def create(self, validated_data):
        """
        (Async) Creates a new version of the metric with the values of the file.
        """
        file = validated_data['file']
        suffix = next(x for x in self.SUFFIXES if file.name.lower().endswith(x))

        temp_dir = os.environ.get('SHARED_TEMP_DIR', "/tmp")
        file_path = os.path.join(temp_dir, f"{uuid.uuid4()}{suffix}")
        with open(file_path, 'wb+') as destination:
            for chunk in file.chunks():
                destination.write(chunk)

        with transaction.atomic():
            # Lock the metric so that concurrent uploads get different version numbers
            metric = models.Metric.objects.select_for_update().get(pk=self.context['metric'].pk)
            last_number = metric.versions.aggregate(number=Max('number'))['number'] or 0
            version = models.MetricVersion.objects.create(
                metric=metric,
                number=max(last_number, metric.active_version) + 1,
                label=validated_data['label'],
                allow_data_loss=validated_data['allow_data_loss'],
            )

        task_res = create_metric_snapshot.delay(file_path=file_path, version_id=version.id)
        return {
            "status": "Processing started in background.",
            "task_id": task_res.id,
            "version": version.number,
        }
