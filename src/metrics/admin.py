
from django.contrib import admin
from django.utils.translation import gettext_lazy as _

from src.metrics.models import Metric, MetricGroup, MetricSpatialDimension, MetricVersion, MetricTimeDimension,  PredictorConfig


@admin.register(MetricGroup)
class MetricGroupAdmin(admin.ModelAdmin):
    list_display = ('id', 'name', 'code')
    search_fields = ('name', 'code')
    ordering = ['name']
    readonly_fields = ['created_at', 'updated_at']
    fieldsets = (
        (_('General'), {
            'fields': ['name', 'code', 'description']
        }),
        (_('Dataset'), {
            'description': _('Optional metadata of the dataset the metrics come from.'),
            'fields': ['source_url', 'doi', 'license', 'license_url', 'citation']
        }),
        (_('Dates'), {
            'fields': ['created_at', 'updated_at']
        }),
    )


@admin.register(Metric)
class MetricAdmin(admin.ModelAdmin):
    list_display = ('id', 'name', 'key', 'group', 'is_predictable', 'h3_resolution', 'time_dimension_step')
    search_fields = ('name', 'code', 'group__code')
    list_select_related = ('group',)
    list_filter = ('group', 'is_predictable', 'h3_resolution')
    ordering = ['-created_at']
    readonly_fields = ['created_at', 'updated_at', 'active_version']
    fieldsets = (
        (_('General'), {
            'fields': ['group', 'name', 'code', 'description', 'unit', 'time_dimension_step', 'is_predictable', 'h3_resolution']
        }),
        (_('Spatial behaviour'), {
            'fields': ['spatial_coverage', 'fill_value', 'aggregation', 'is_rasterized', 'active_version']
        }),
        (_('Dates'), {
            'fields': ['created_at', 'updated_at']
        }),
    )

# NOTE: "the Django admin. Models with composite primary keys cannot be registered in the Django admin at this
# time. You can expect to see this in future releases."
# https://docs.djangoproject.com/en/5.2/topics/composite-primary-key/
# @admin.register(MetricValue)
# class MetricValueAdmin(admin.ModelAdmin):
#     list_display = ('metric', 'h3_index', 'time', 'value', 'type')
#     search_fields = ('metric__name', 'h3_index')
#     list_filter = ('metric', 'type')
#     ordering = ['-metric', '-time', 'h3_index']
#     fieldsets = (
#         (_('General'), {
#             'fields': ['metric', 'h3_index', 'time', 'value', 'type']
#         }),
#         (_('Prediction'), {
#             'fields': ['predicted_value', 'lower_confidence_band', 'upper_confidence_band', 'anomaly_degree']
#         }),

#     )
#     readonly_fields = ['anomaly_degree']


@admin.register(MetricVersion)
class MetricVersionAdmin(admin.ModelAdmin):
    list_display = ('metric', 'number', 'label', 'status', 'total_values', 'total_times', 'created_at', 'activated_at')
    list_filter = ('metric', 'status')
    search_fields = ('metric__name', 'metric__code', 'label')
    list_select_related = ('metric',)
    ordering = ['metric', '-number']

    # Versions are created by snapshot uploads only
    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False


@admin.register(PredictorConfig)
class PredictorConfigAdmin(admin.ModelAdmin):
    list_display = ('id', 'metric', 'yearly_seasonality', 'weekly_seasonality',
                    'daily_seasonality', 'growth',)
    search_fields = ('metric__name',)
    list_filter = ('metric', 'yearly_seasonality', 'weekly_seasonality', 'daily_seasonality', 'growth')
    ordering = ['-metric']
    fieldsets = (
        (_('General'), {
            'fields': ['metric', 'yearly_seasonality', 'weekly_seasonality',
                       'daily_seasonality', 'growth']
        }),
    )


@admin.register(MetricSpatialDimension)
class MetricSpatialDimensionAdmin(admin.ModelAdmin):
    list_display = ('metric', 'h3_index')
    search_fields = ('metric__name', 'h3_index')
    list_filter = ('metric',)
    fieldsets = (
        (_('General'), {
            'fields': ['metric', 'h3_index']
        }),
        (_('Predictions'), {
            'fields': ['yearly_seasonality', 'weekly_seasonality', 'daily_seasonality', 'trend']
        }),
    )


@admin.register(MetricTimeDimension)
class MetricTimeDimensionAdmin(admin.ModelAdmin):
    list_display = ('metric', 'time', 'type', 'prediction_progress', )
    search_fields = ('metric__name', 'time')
    list_filter = ('metric', 'type')
    ordering = ['-metric', '-time']
    fieldsets = (
        (_('General'), {
            'fields': ['metric', 'time', 'type']
        }),
        (_('Progress'), {
            'fields': ['prediction_progress', 'total_cells', 'total_cells_predicted']
        }),
    )
    readonly_fields = ['prediction_progress']
