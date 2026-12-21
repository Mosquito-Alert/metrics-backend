

import h3
from drf_spectacular.utils import (OpenApiParameter, OpenApiResponse,
                                   extend_schema, inline_serializer)
from rest_framework import serializers as drf_serializers
from rest_framework import status
from rest_framework.authentication import TokenAuthentication
from rest_framework.decorators import action
from rest_framework.exceptions import APIException
from rest_framework.generics import get_object_or_404
from rest_framework.mixins import ListModelMixin, RetrieveModelMixin
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.viewsets import GenericViewSet
from rest_framework_nested.viewsets import NestedViewSetMixin

from src.metrics import filters, serializers
from src.metrics.models import (Metric, MetricGroup, MetricSpatialDimension,
                                MetricTimeDimension, MetricValue,
                                MetricVersion)
from src.metrics.querysets import combine_values
from src.metrics.tasks import snapshot_loading_message
from src.utils.geo import geojson_to_h3_shape


class Conflict(APIException):
    status_code = status.HTTP_409_CONFLICT
    default_detail = 'The request conflicts with the current state of the resource.'
    default_code = 'conflict'


class MetricGroupViewSet(GenericViewSet, ListModelMixin, RetrieveModelMixin):
    """
    ViewSet for MetricGroup model.
    """
    queryset = MetricGroup.objects.prefetch_related('metrics')
    serializer_class = serializers.MetricGroupSerializer
    permission_classes = [AllowAny]
    lookup_url_kwarg = "id"


class MetricViewSet(GenericViewSet, ListModelMixin, RetrieveModelMixin):
    """
    ViewSet for Metric model.
    """
    queryset = Metric.objects.select_related('group')
    serializer_class = serializers.MetricSerializer
    permission_classes = [AllowAny]
    filterset_class = filters.MetricFilter
    lookup_url_kwarg = "id"

    def get_serializer_class(self):
        if self.action == 'list':
            return serializers.MetricListSerializer
        return super().get_serializer_class()

    class NestedMetricAttributeMixin(NestedViewSetMixin):
        """
        Mixin to add nested routing for metric attributes.
        """
        parent_lookup_kwargs = {
            'id': 'metric_id'
        }

        def get_metric(self) -> Metric:
            """
            The metric of the URL (cached), or a 404 error.
            """
            if not hasattr(self, '_metric'):
                self._metric = get_object_or_404(Metric.objects.select_related('group'), pk=self.kwargs.get('id'))
            return self._metric

        def get_serializer_context(self):
            context = super().get_serializer_context()
            context['metric'] = self.get_metric()
            return context

    class MetricValueViewSet(NestedMetricAttributeMixin, ListModelMixin, GenericViewSet):
        """
        ViewSet for MetricValue model.
        """
        queryset = MetricValue.objects.all()
        serializer_class = serializers.MetricValueSerializer
        permission_classes = [AllowAny]
        filterset_class = filters.MetricValueFilter

        def get_queryset(self):
            queryset = super().get_queryset()
            if getattr(self, 'swagger_fake_view', False):
                return queryset
            # Only the active version of the metric is served
            return queryset.filter(version=self.get_metric().active_version)

        @extend_schema(
            responses={
                202: OpenApiResponse(
                    description='File accepted for processing',
                    response=inline_serializer(
                        name='MetricSnapshotResponse',
                        fields={
                            'status': drf_serializers.CharField(),
                            'task_id': drf_serializers.CharField(),
                            'version': drf_serializers.IntegerField(),
                        }
                    ),
                )
            }
        )
        @action(
            methods=['POST'],
            detail=False,
            url_path='snapshot',
            url_name='snapshot',
            serializer_class=serializers.MetricSnapshotSerializer,
            authentication_classes=[TokenAuthentication],
            permission_classes=[IsAuthenticated]
        )
        def post_snapshot(self, request, *args, **kwargs):
            """
            Action that replaces all the values of a metric with the ones of a file (a snapshot).\n

            The endpoint accepts a **CSV file**, optionally gzipped (".csv.gz"), with the columns **time, h3_index,
            value**: "time" is an ISO 8601 date or datetime (UTC if it has no timezone), "h3_index" (hexadecimal
            string) is the H3 index of the cell and "value" (float) is the value for that cell and time.
            Times cannot be in the future, and they are stored as reanalysis.\n

            The values are loaded as a new version of the metric, which is only served once it is complete and valid,
            together with its time dimensions. Until then, the previous version is served. Times that are not in the
            file stop being served. A snapshot that lacks more than a small share of the served values or times is
            rejected, unless "allow_data_loss" is true.\n

            The response contains the number of the new version, whose status is listed in the versions of the
            metric.\n
            """
            serializer = self.get_serializer(data=request.data)
            serializer.is_valid(raise_exception=True)
            return Response(serializer.save(), status=status.HTTP_202_ACCEPTED)

        @extend_schema(
            responses={
                202: OpenApiResponse(
                    description='File accepted for processing',
                    response=inline_serializer(
                        name='MetricFileResponse',
                        fields={
                            'status': drf_serializers.CharField(),
                            'task_id': drf_serializers.CharField(),
                        }
                    ),
                ),
                409: OpenApiResponse(description='A snapshot of the metric is loading'),
            }
        )
        @action(
            methods=['POST'],
            detail=False,
            url_path='batch',
            url_name='batch',
            serializer_class=serializers.MetricFileSerializer,
            authentication_classes=[TokenAuthentication],
            permission_classes=[IsAuthenticated]
        )
        def post_batch_create(self, request, *args, **kwargs):
            """
            Action that creates a batch of metric values, and calls a Predictor model to predict values.\n

            The endpoint accepts a **CSV file** with the following filename format:
            "**{type}_YYYY-MM-DD[TXX.XX.XXXZ].csv**", where [TXX.XX.XXXZ] is the time part, which is optional, and
            where "Z" could be replaced by the timezone (+XX:XX).
            The type is the type of the metric value (accepted values: "forecast", "reanalysis").
            The Regex pattern is:
            ^([a-zA-Z\\-]+)_((?:\\d{4}-\\d{2}-\\d{2})(?:T\\d{2}:\\d{2}:\\d{2}(?:\\.\\d+)?(?:Z|[+-]\\d{2}:\\d{2}))?)\\.csv$\n

            The content of the CSV file should be in the format: **h3_index, value**,
            where "h3_index" (hexadecimal string) is the H3 index of the cell and "value" (float) is the estimated value
            for that cell.\n

            While a snapshot of the metric is loading, the upload is rejected (409), since the snapshot will replace
            all the values of the metric. Upload it again once the snapshot has finished.\n
            """
            loading_version = self.get_metric().get_loading_version()
            if loading_version is not None:
                raise Conflict(snapshot_loading_message(loading_version))

            id = kwargs.get('id')
            serializer = self.get_serializer(data=request.FILES, context={'id': id})
            serializer.is_valid(raise_exception=True)

            serializer_response = serializer.save()

            return Response(
                serializer_response,
                status=status.HTTP_202_ACCEPTED
            )

        @extend_schema(
            operation_id="metrics_values_aggregate_by_time",
            request=serializers.GeoJSONModelSerializer,
            parameters=[
                OpenApiParameter(
                    name='time_after',
                    type=str,
                    location=OpenApiParameter.QUERY,
                    description='Start datetime (ISO8601), included'
                ),
                OpenApiParameter(
                    name='time_before',
                    type=str,
                    location=OpenApiParameter.QUERY,
                    description='End datetime (ISO8601), included'
                ),
            ],
            responses={
                200: OpenApiResponse(
                    description="The time series of the region",
                    response=serializers.MetricValueTimeSeriesSerializer,
                )}
        )
        @action(
            methods=['POST'],
            detail=False,
            url_path='aggregate_by_time',
            url_name='aggregate-by-time',
            filterset_class=filters.MetricValueTimeRangeFilter
        )
        def aggregate_by_time(self, request, *args, **kwargs):
            """
            **Time series of a region**: one value per time, combining the cells inside a geometry with the
            aggregation of the metric: the mean of their values, their sum, or the probability that at least one of
            them happened (probability union).\n

            Typical use: A chart showing the daily sampling effort for a city over a month.

            The geometry (Polygon or MultiPolygon) goes in the request body, as GeoJSON. The response lists the cells
            of the region ("h3_indexes") and the values, ordered by time ("time_after", "time_before"; the whole history
            by default). If the metric has a fill value, the cells of the region without a value at a time take it,
            and times with data elsewhere but none in the region are included.\n

            For the opposite (one value per cell over a time range, e.g. for a map), see aggregate_by_cell.\n
            """
            # TODO: Check permissions, maybe we don't want to allow any user to filter by geometry
            # Validate that metric exists
            metric = self.get_metric()

            # Validate geometry
            req_serializer = serializers.GeoJSONModelSerializer(data=request.data)
            req_serializer.is_valid(raise_exception=True)
            geometry = req_serializer.validated_data['geometry']

            # Compute H3 indexes
            h3_shape = geojson_to_h3_shape(geometry)
            h3_indexes = list(h3.polygon_to_cells(h3shape=h3_shape, res=metric.h3_resolution))

            # Base queryset
            qs = self.get_queryset().filter(metric_id=metric.id).filter_by_polygon(
                geometry,
                resolution=metric.h3_resolution
            )

            # TODO: If req_serialzer.validate_date['time_FROM'] then qs = qs.filter(time__gte)
            # If req_serialzer.validate_date['time_TO'] then qs = qs.filter(time__lte)
            # TODO: Remove the following lines filterset
            # Apply filters
            filterset = filters.MetricValueTimeRangeFilter(
                request.query_params,
                queryset=qs
            )
            if filterset.is_valid():
                qs = filterset.qs

            # Aggregate by time
            times = None
            if metric.fill_value is not None:
                # Times without cells are failed or ongoing uploads: their values are unknown, so they aren't filled
                times_qs = MetricTimeDimension.objects.filter(metric=metric, total_cells__gt=0)
                times_filterset = filters.MetricValueTimeRangeFilter(request.query_params, queryset=times_qs)
                if times_filterset.is_valid():
                    times_qs = times_filterset.qs
                times = times_qs.values_list('time', flat=True)
            qs = qs.aggregate_by_time(metric, n_cells=len(h3_indexes), times=times)

            # Wrap response
            response_data = {
                "h3_indexes": h3_indexes,
                "values": qs,
            }

            # Serialize values
            response = serializers.MetricValueTimeSeriesSerializer(response_data).data

            return Response(response, status=status.HTTP_200_OK)

        @extend_schema(
            operation_id='metrics_values_aggregate_by_cell',
            responses={200: serializers.MetricValueCellAggregateSerializer(many=True)},
        )
        @action(
            methods=['GET'],
            detail=False,
            url_path='aggregate_by_cell',
            url_name='aggregate-by-cell',
            filterset_class=filters.MetricValueTimeRangeFilter,
            serializer_class=serializers.MetricValueCellAggregateSerializer,
        )
        def aggregate_by_cell(self, request, *args, **kwargs):
            """
            **Map of a period**: one value per cell, combining the times of a range ("time_after", "time_before"; the
            whole history by default) with the aggregation of the metric: the mean of its values, their sum, or the
            probability that at least one of them happened (probability union).\n

            Typical use: A map showing the total sampling effort for each cell over a year.

            Only cells with at least one value in the range are listed, ordered by H3 index. If the metric has a fill
            value, the times of the range without a value in a cell take it (a cell without any value has the fill
            value for the whole range); otherwise, only the times with a value are combined. Use "page_size=-1" to
            get all the cells at once.\n


            For the opposite (one value per time for a region, e.g. for a chart), see aggregate_by_time.\n
            """
            metric = self.get_metric()
            queryset = self.filter_queryset(self.get_queryset()).aggregate_by_cell(metric)

            n_times = 0
            if metric.fill_value is not None:
                # The times with data in the range. Times without cells are failed or ongoing uploads: their values
                # are unknown, so they aren't filled
                times = filters.MetricValueTimeRangeFilter(
                    request.query_params,
                    queryset=MetricTimeDimension.objects.filter(metric=metric, total_cells__gt=0)
                )
                n_times = times.qs.count() if times.is_valid() else 0

            def finish(rows):
                return self.get_serializer([
                    {'h3_index': row['h3_index'],
                     'value': combine_values(metric, row['total'], row['n'], n_times)}
                    for row in rows
                ], many=True).data

            page = self.paginate_queryset(queryset)
            if page is not None:
                return self.get_paginated_response(finish(page))
            return Response(finish(queryset))

    class MetricSpatialDimensionViewSet(NestedMetricAttributeMixin, RetrieveModelMixin, GenericViewSet):
        """
        ViewSet for MetricSpatialDimension model.
        """
        queryset = MetricSpatialDimension.objects.all()
        serializer_class = serializers.MetricSpatialDimensionSerializer
        permission_classes = [AllowAny]
        lookup_field = 'h3_index'  # the actual model field
        # lookup_url_kwarg = 'h3_index'  # matches the router kwarg name

    class MetricVersionViewSet(NestedMetricAttributeMixin, ListModelMixin, GenericViewSet):
        """
        ViewSet for MetricVersion model: the snapshot uploads of a metric.
        """
        queryset = MetricVersion.objects.all()
        serializer_class = serializers.MetricVersionSerializer
        permission_classes = [AllowAny]

    class MetricTimeDimensionViewSet(NestedMetricAttributeMixin, ListModelMixin, GenericViewSet):
        """
        ViewSet for MetricTimeDimension model.
        """
        queryset = MetricTimeDimension.objects.all()
        serializer_class = serializers.MetricTimeDimensionSerializer
        permission_classes = [AllowAny]
        filterset_class = filters.MetricTimeDimensionFilter
