# myproject/filters.py
import django_filters as filters
from django import forms
from src.metrics import models
import h3


class MetricFilter(filters.FilterSet):
    """
    Filter for Metric model.
    """
    group_code = filters.CharFilter(field_name='group__code', label='Group code', required=False)
    key = filters.CharFilter(
        method='filter_key', required=False,
        label='Key: "<group code>.<code>", or "<code>" for a metric without group')

    def filter_key(self, queryset, name, value):
        return queryset.filter_by_key(value)

    class Meta:
        model = models.Metric
        fields = ['group', 'group_code', 'code', 'key']


class MetricValueFilterForm(forms.Form):
    """
    Form of MetricValueFilter: a point needs both lat and lng, and can't be combined with h3_index.
    """

    def clean(self):
        cleaned_data = super().clean()

        def given(name):
            return self.data.get(name) not in (None, '')

        if given('lat') != given('lng'):
            missing = 'lng' if given('lat') else 'lat'
            self.add_error(missing, 'Give both lat and lng, or neither.')
        elif given('lat') and given('h3_index'):
            self.add_error('h3_index', 'Filter either by h3_index or by lat and lng, not both.')
        return cleaned_data


class MetricValueFilter(filters.FilterSet):
    """
    Filter for MetricValue model.
    """
    h3_index = filters.CharFilter(field_name='h3_index', lookup_expr='exact',
                                  widget=forms.TextInput, label='H3 Index', required=False)
    # TODO: Implement bbox. Return all the metrics inside it.
    lat = filters.NumberFilter(widget=forms.NumberInput, label='Latitude (-90 to 90), with lng', required=False,
                               min_value=-90, max_value=90, method='filter_point_part')
    lng = filters.NumberFilter(widget=forms.NumberInput, label='Longitude (-180 to 180), with lat', required=False,
                               min_value=-180, max_value=180, method='filter_point_part')
    time = filters.IsoDateTimeFromToRangeFilter(
        field_name='time',
        label='Time Range',
        required=False,
    )

    order_by = filters.OrderingFilter(
        fields=(('time', 'time'),),
        field_labels={'time': 'Time', },
        label='Order By',
        required=False,
    )

    def filter_point_part(self, queryset, name, value):
        # lat and lng need each other to get the cell, so filter_queryset applies them together. Without a method,
        # django-filter would try queryset.filter(lat=...), and MetricValue has no such field.
        return queryset

    def filter_queryset(self, queryset):
        """
        Filters by the cell of the point (lat, lng), at the resolution of the metric. The form has checked that both
        are given, in range, and without h3_index.
        """
        lat = self.form.cleaned_data.get('lat')
        lng = self.form.cleaned_data.get('lng')
        if lat is not None and lng is not None:
            metric = self.request.parser_context['view'].get_metric()
            queryset = queryset.filter(
                h3_index=h3.latlng_to_cell(lat=float(lat), lng=float(lng), res=metric.h3_resolution))
        return super().filter_queryset(queryset)

    class Meta:
        model = models.MetricValue
        fields = ['h3_index', 'time']
        form = MetricValueFilterForm


class MetricValueTimeRangeFilter(filters.FilterSet):
    """
    Filter of MetricValue by time range (time_after, time_before), for the aggregations.
    """
    time = filters.IsoDateTimeFromToRangeFilter(
        field_name='time',
        label='Time Range',
        required=False,
    )

    class Meta:
        model = models.MetricValue
        fields = ['time']


class MetricTimeDimensionFilter(filters.FilterSet):
    """
    Filter for MetricTimeDimension model.
    """
    time = filters.IsoDateTimeFromToRangeFilter(
        field_name='time',
        label='Time Range',
        required=False,
    )
    prediction_progress_gte = filters.NumberFilter(
        field_name='prediction_progress',
        lookup_expr='gte',
        label='Prediction Progress Greater Than or Equal',
        required=False,
    )
    type = filters.ChoiceFilter(
        field_name='type',
        choices=[(x.value, x.label) for x in models.MetricTimeDimension.MetricValueType],
        label='Type',
        required=False,
    )

    order_by = filters.OrderingFilter(
        fields=(('time', 'time'),),
        field_labels={'time': 'Time', },
        label='Order By',
        required=False,
    )

    class Meta:
        model = models.MetricTimeDimension
        fields = ['time', 'prediction_progress_gte', 'type']
