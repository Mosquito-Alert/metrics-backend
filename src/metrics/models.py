import math
from datetime import datetime, timedelta
from typing import Optional, TypedDict

import h3
from clickhouse_backend import models as clickhouse_models
from django.conf import settings
from django.contrib.postgres.fields import ArrayField
from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.validators import RegexValidator
from django.db import IntegrityError, models
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django_lifecycle import BEFORE_UPDATE, LifecycleModelMixin, hook
from django_lifecycle.conditions import WhenFieldHasChanged
from rest_framework.exceptions import ValidationError
from rest_framework.fields import MaxValueValidator, MinValueValidator

from src.metrics.managers import (MetricGroupManager, MetricManager,
                                  MetricValueManager)
from src.metrics.querysets import KEY_SEPARATOR
from src.utils.database_features import RealField
from src.utils.datetime import clean_time_field


class PredictionResult(TypedDict):
    datetime: datetime
    yhat: float
    yhat_upper: float
    yhat_lower: float


class toYear(clickhouse_models.toYYYYMM):
    """
    ClickHouse toYear(time, timezone), used in the partition key of MetricValue (django-clickhouse-backend only
    provides toYYYYMM and similar). The SQL function name is the class name.
    """
    output_field = clickhouse_models.UInt16Field()


class MetricGroup(models.Model):
    """
    Model to group related metrics under the same concept.
    For example, the group "RM0" contains one metric per species (Aedes albopictus, Anopheles, etc.).
    """
    name = models.CharField(
        max_length=255,
        unique=True, null=False, blank=False,
        verbose_name=_('Name'),
        help_text=_('The name of the metric group.')
    )
    code = models.SlugField(
        max_length=32,
        unique=True, null=False, blank=False,
        verbose_name=_('Code'),
        help_text=_('The code of the metric group, used for identification purposes. Example: sampling_effort.'),
    )
    description = models.TextField(
        null=False, blank=True, default='',
        verbose_name=_('Description'),
        help_text=_('The description of the metric group.')
    )
    # Optional metadata of the dataset the metrics come from, so users can find, credit and reuse it. The release of
    # the data served is the label of each metric's active version (MetricVersion.label).
    source_url = models.URLField(
        max_length=500,
        null=False, blank=True, default='',
        verbose_name=_('Source URL'),
        help_text=_('Where the dataset is published or described. Example: its page in a repository.')
    )
    doi = models.CharField(
        max_length=255,
        null=False, blank=True, default='',
        validators=[RegexValidator(
            r'^10\.\d{4,9}/\S+$', message=_('Enter a DOI without its URL, like 10.5281/zenodo.1234567.'))],
        verbose_name=_('DOI'),
        help_text=_('The DOI of the dataset, without its URL. Example: 10.5281/zenodo.1234567.')
    )
    license = models.CharField(
        max_length=100,
        null=False, blank=True, default='',
        verbose_name=_('License'),
        help_text=_('The license of the dataset, preferably its SPDX identifier. Example: CC-BY-4.0.')
    )
    license_url = models.URLField(
        max_length=500,
        null=False, blank=True, default='',
        verbose_name=_('License URL'),
        help_text=_('The text of the license. Example: https://creativecommons.org/licenses/by/4.0/.')
    )
    citation = models.TextField(
        null=False, blank=True, default='',
        verbose_name=_('Citation'),
        help_text=_('How to cite the dataset.')
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = MetricGroupManager()

    class Meta:
        ordering = ['name']
        verbose_name = _('Metric Group')
        verbose_name_plural = _('Metric Groups')

    def __str__(self):
        return self.name

    def natural_key(self):
        return (self.code,)

    @property
    def doi_url(self) -> str:
        """The URL that resolves the DOI, or an empty string without DOI."""
        return f'https://doi.org/{self.doi}' if self.doi else ''


class Metric(models.Model):
    """
    Model to store the different metrics.
    For example, the Bites Index, the Suitability Index, etc.
    """
    class TimeDimensionStepType(models.IntegerChoices):
        """
        Time dimension step for the metric.
        """
        DAILY = 1, _('Daily')
        HOURLY = 2, _('Hourly')

    class SpatialCoverage(models.IntegerChoices):
        """
        Which cells every upload has to contain.
        """
        FULL = 1, _('Full')
        SPARSE = 2, _('Sparse')

    class Aggregation(models.IntegerChoices):
        """
        How several values of the metric are combined into one: the cells of a region, or the times of a cell.
        """
        MEAN = 1, _('Mean')
        SUM = 2, _('Sum')
        PROBABILITY_UNION = 3, _('Probability union')

    group = models.ForeignKey(
        MetricGroup,
        on_delete=models.SET_NULL,
        related_name='metrics',
        null=True, blank=True,
        verbose_name=_('Group'),
        help_text=_('The group the metric belongs to, if any.')
    )
    name = models.CharField(
        max_length=255,
        null=False, blank=False,
        verbose_name=_('Name'),
        help_text=_('The name of the metric. Unique within its group.')
    )
    code = models.SlugField(
        max_length=32,
        null=False, blank=False,
        verbose_name=_('Code'),
        help_text=_('The code of the metric, used for identification purposes. Unique within its group. '
                    'Example: aedes_albopictus.'),
    )
    description = models.TextField(
        null=False, blank=True, default='',
        verbose_name=_('Description'),
        help_text=_('The description of the metric.')
    )
    unit = models.CharField(
        max_length=64,
        null=False, blank=True, default='',
        verbose_name=_('Unit'),
        help_text=_('The unit of the values. Example: probability, participants. Empty if dimensionless.')
    )
    time_dimension_step = models.PositiveSmallIntegerField(
        choices=TimeDimensionStepType.choices,
        null=False, blank=True,
        default=TimeDimensionStepType.DAILY,
        verbose_name=_('Time Dimension Step'),
        help_text=_('The time dimension step for the metric. Minutes are the smallest unit.')
    )
    is_predictable = models.BooleanField(
        null=False, blank=False,
        verbose_name=_('Is Predictable'),
        help_text=_('Whether the metric is predictable or not. If true, the metric will have a predictor '
                    'associated to it, and the values will be predicted.'),
    )
    h3_resolution = models.PositiveSmallIntegerField(
        default=6,
        null=False, blank=False,
        verbose_name=_('H3 Resolution'),
        help_text=_('The H3 resolution of the metric. This is used to determine the H3 index of the metric.'),
        validators=[MinValueValidator(0), MaxValueValidator(15)]
    )
    spatial_coverage = models.PositiveSmallIntegerField(
        choices=SpatialCoverage.choices,
        null=False, blank=False,
        default=SpatialCoverage.FULL,
        verbose_name=_('Spatial Coverage'),
        help_text=_('Full: every upload must contain exactly the spatial dimensions of the metric. '
                    'Sparse: an upload can contain any cell, and its spatial dimensions are created when missing.')
    )
    fill_value = models.FloatField(
        null=True, blank=True,
        verbose_name=_('Fill Value'),
        help_text=_('Only for sparse metrics. The value of the cells that are absent from a time that has data. '
                    'If null, absent cells are unknown.')
    )
    aggregation = models.PositiveSmallIntegerField(
        choices=Aggregation.choices,
        null=False, blank=False,
        default=Aggregation.MEAN,
        verbose_name=_('Aggregation'),
        help_text=_('How several values are combined into one: the cells of a region (aggregate by time) or the times '
                    'of a cell (aggregate by cell). Probability union is 1 - prod(1 - value), the probability that '
                    'at least one happened, for values that are independent probabilities.')
    )
    is_rasterized = models.BooleanField(
        null=False, blank=False,
        default=False,
        verbose_name=_('Is Rasterized'),
        help_text=_('Whether a raster is generated for every uploaded time.')
    )
    active_version = models.PositiveIntegerField(
        null=False, blank=False,
        default=0,
        editable=False,
        verbose_name=_('Active Version'),
        help_text=_('The version of the values that is served. 0 for metrics that were never uploaded as a snapshot.')
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    # Fields that define how the stored values are interpreted. They cannot change once the metric has data.
    LOCKED_FIELDS_WITH_DATA = ('h3_resolution', 'time_dimension_step', 'spatial_coverage')

    objects = MetricManager()

    class Meta:
        constraints = [
            # A NULL group counts as a value, so codes and names are also unique among ungrouped metrics.
            models.UniqueConstraint(
                fields=['group', 'code'],
                nulls_distinct=False,
                name='metric_unique_group_code',
                violation_error_message=_('A metric with this code already exists in this group.'),
            ),
            models.UniqueConstraint(
                fields=['group', 'name'],
                nulls_distinct=False,
                name='metric_unique_group_name',
                violation_error_message=_('A metric with this name already exists in this group.'),
            ),
            models.CheckConstraint(
                # Reserved, since rasters are stored in "<storage path>/rasters/"
                condition=~models.Q(code='rasters'),
                name='metric_code_not_reserved',
                violation_error_message=_('The code "rasters" is reserved.'),
            ),
            models.CheckConstraint(
                # 2 is SpatialCoverage.SPARSE (not reachable from here)
                condition=models.Q(fill_value__isnull=True) | models.Q(spatial_coverage=2),
                name='metric_fill_value_only_if_sparse',
                violation_error_message=_('The fill value can only be set for sparse metrics.'),
            ),
            models.CheckConstraint(
                # 3 is Aggregation.PROBABILITY_UNION (not reachable from here)
                condition=(
                    models.Q(fill_value__isnull=True)
                    | ~models.Q(aggregation=3)
                    | models.Q(fill_value__gte=0, fill_value__lte=1)
                ),
                name='metric_fill_value_is_probability',
                violation_error_message=_('The fill value must be between 0 and 1 for probability union metrics.'),
            ),
        ]
        ordering = ['-created_at']
        verbose_name = _('Metric')
        verbose_name_plural = _('Metrics')

    def __str__(self):
        return self.name

    def natural_key(self):
        return (self.group.code if self.group_id else None, self.code)
    natural_key.dependencies = ['metrics.metricgroup']

    @property
    def key(self) -> str:
        """
        Identifies the metric across groups: "<group code>.<code>", or "<code>" if the metric has no group.
        """
        if self.group_id is None:
            return self.code
        return f"{self.group.code}{KEY_SEPARATOR}{self.code}"

    @property
    def storage_path(self) -> str:
        """
        The folder of the metric files in the S3 bucket: "<group code>/<code>", or "<code>" without group.
        """
        if self.group_id is None:
            return self.code
        return f"{self.group.code}/{self.code}"

    @property
    def rasters_prefix(self) -> str:
        """
        The folder of the metric rasters in the S3 bucket. No other metric's files are under it: a group's folder
        has its metrics' codes inside, and no code can be "rasters".
        """
        return f"{self.storage_path}/rasters/"

    def has_data(self) -> bool:
        return self.pk is not None and self.time_dimensions.exists()

    def get_active_version(self) -> Optional['MetricVersion']:
        """
        The MetricVersion that is served, or None if the metric only has batch uploads (version 0).
        """
        if not self.active_version:
            return None
        return self.versions.filter(number=self.active_version).first()

    def get_loading_version(self) -> Optional['MetricVersion']:
        """
        The newest version of the metric whose snapshot is still loading, or None. Stale versions (see
        MetricVersion.stale_before) don't count: their load died, and they will never be activated.
        """
        return self.versions.filter(
            status=MetricVersion.Status.LOADING, created_at__gte=MetricVersion.stale_before()
        ).order_by('-number').first()

    def _check_locked_fields(self):
        if self._state.adding or self.pk is None:
            return
        stored = Metric.objects.filter(pk=self.pk).values(*self.LOCKED_FIELDS_WITH_DATA).first()
        if stored is None:
            return
        changed = [field for field, value in stored.items() if getattr(self, field) != value]
        if changed and self.has_data():
            raise DjangoValidationError({
                field: _('It cannot be changed once the metric has data.') for field in changed
            })

    def clean(self):
        super().clean()
        self._check_locked_fields()

    def save(self, *args, **kwargs):
        self._check_locked_fields()
        super().save(*args, **kwargs)


class MetricVersion(models.Model):
    """
    Model to store each snapshot upload of a metric: a complete set of values that replaces the previous one.
    """
    class Status(models.IntegerChoices):
        LOADING = 1, _('Loading')
        ACTIVE = 2, _('Active')
        SUPERSEDED = 3, _('Superseded')
        FAILED = 4, _('Failed')

    metric = models.ForeignKey(
        Metric,
        on_delete=models.CASCADE,
        related_name='versions',
        verbose_name=_('Metric'),
        help_text=_('The metric of the version.')
    )
    number = models.PositiveIntegerField(
        null=False, blank=False,
        verbose_name=_('Number'),
        help_text=_('The number of the version, stored with every value of the metric. It starts at 1.')
    )
    label = models.CharField(
        max_length=255,
        null=False, blank=True, default='',
        verbose_name=_('Label'),
        help_text=_('Identifies the source of the data. Example: the release of the dataset (v2026-12-03).')
    )
    status = models.PositiveSmallIntegerField(
        choices=Status.choices,
        null=False, blank=False,
        default=Status.LOADING,
        verbose_name=_('Status'),
        help_text=_('Loading, active (the one served), superseded (by a later version) or failed.')
    )
    allow_data_loss = models.BooleanField(
        null=False, blank=False,
        default=False,
        verbose_name=_('Allow Data Loss'),
        help_text=_('Whether the version can have much fewer values or times than the active one.')
    )
    total_values = models.PositiveIntegerField(
        null=True, blank=True,
        verbose_name=_('Total Values'),
        help_text=_('The number of values of the version.')
    )
    total_times = models.PositiveIntegerField(
        null=True, blank=True,
        verbose_name=_('Total Times'),
        help_text=_('The number of times of the version.')
    )
    error = models.TextField(
        null=False, blank=True, default='',
        verbose_name=_('Error'),
        help_text=_('Why the version failed.')
    )
    created_at = models.DateTimeField(auto_now_add=True)
    activated_at = models.DateTimeField(
        null=True, blank=True,
        verbose_name=_('Activated At'),
        help_text=_('When the version started being served.')
    )

    @staticmethod
    def stale_before(max_age: Optional[timedelta] = None) -> datetime:
        """
        A version still loading that was created before this time is stale: its load died without finishing.
        max_age defaults to METRICS_SNAPSHOT_STALE_HOURS.
        """
        if max_age is None:
            max_age = timedelta(hours=settings.METRICS_SNAPSHOT_STALE_HOURS)
        return timezone.now() - max_age

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['metric', 'number'], name='metric_version_unique_number'),
        ]
        ordering = ['metric', '-number']
        verbose_name = _('Metric Version')
        verbose_name_plural = _('Metric Versions')

    def __str__(self):
        return f"Version {self.number} of the metric {self.metric_id}"


class PredictorConfig(models.Model):
    """
    Model to store the configuration of the predictor.
    """
    metric = models.OneToOneField(
        Metric,
        on_delete=models.CASCADE,
        related_name='predictor_config',
        verbose_name=_('Metric'),
        help_text=_('The metric associated to the predictor configuration.')
    )
    yearly_seasonality = models.BooleanField(
        null=False, blank=False,
        default=True,
        verbose_name=_('Yearly Seasonality'),
        help_text=_('Whether the predictor should consider yearly seasonality.')
    )
    weekly_seasonality = models.BooleanField(
        null=False, blank=False,
        default=False,
        verbose_name=_('Weekly Seasonality'),
        help_text=_('Whether the predictor should consider weekly seasonality.')
    )
    daily_seasonality = models.BooleanField(
        null=False, blank=False,
        default=False,
        verbose_name=_('Daily Seasonality'),
        help_text=_('Whether the predictor should consider daily seasonality.')
    )
    growth = models.CharField(
        max_length=32,
        null=False, blank=False,
        default='logistic',
        verbose_name=_('Growth'),
        help_text=_('The growth model to use for the predictor.'),
    )

    def __str__(self):
        return f"Predictor Config for {self.metric.name}"

    class Meta:
        verbose_name = _('Predictor Config')
        verbose_name_plural = _('Predictor Configs')


class MetricValue(clickhouse_models.ClickhouseModel, LifecycleModelMixin):
    """
    Model to store the raw and predicted values of a metric.
    """
    # The compression codecs of the columns are in the Meta comment.
    metric_id = clickhouse_models.Int64Field(
        null=False, blank=False,
        verbose_name=_('Metric ID'),
        help_text=_('The ID of the metric associated to the value.'),
    )
    # TODO: integer conversion
    h3_index = clickhouse_models.FixedStringField(
        null=False, blank=True,
        max_bytes=15,
        verbose_name=_('H3 Index'),
        help_text=_('The H3 index of the cell, as a hexadecimal string (e.g. "86394461fffffff"), at the resolution '
                    'of the metric.'),
    )
    time = clickhouse_models.DateTimeField(
        null=False, blank=True,
        verbose_name=_('Time'),
        help_text=_('The time in which the raw value was recorded. Maximum precision is one minute.'),
    )
    version = clickhouse_models.UInt32Field(
        null=False, blank=True,
        default=0,
        verbose_name=_('Version'),
        help_text=_('The version of the metric the value belongs to. Only the active version of the metric is served.'),
    )
    value = clickhouse_models.Float32Field(
        null=True, blank=True,
        verbose_name=_('Value'),
        help_text=_('The actual value of the raw data.'),
    )
    # Predictor fields
    # It is preferible then to have these fields nullable (null takes only 1 bit per nullable field).
    predicted_value = clickhouse_models.Float32Field(
        null=True, blank=True,
        verbose_name=_('Value'),
        help_text=_('The predicted value.'),
    )
    lower_confidence_band = clickhouse_models.Float32Field(
        null=True, blank=True,
        verbose_name=_('Lower Confidence Band'),
        help_text=_('The lower confidence band of the predicted value.'),
    )
    upper_confidence_band = clickhouse_models.Float32Field(
        null=True, blank=True,
        verbose_name=_('Upper Confidence Band'),
        help_text=_('The upper confidence band of the predicted value.'),
    )
    anomaly_degree = clickhouse_models.Float32Field(
        null=True, blank=True,
        verbose_name=_('Anomaly Degree'),
        help_text=_('The degree of the anomaly, a range of values that starts on -1 (a lower anomaly of the '
                    'highest degree) and ends on +1 (a upper anomaly of the highest degree). The 0 value means that '
                    'there is no anomaly. This value will be estimated at creation.'),
    )

    objects = MetricValueManager()

    @property
    def metric(self):
        try:
            return Metric.objects.get(pk=self.metric_id)
        except Metric.DoesNotExist:
            return None

    @property
    def spatial_dimension(self):
        try:
            return MetricSpatialDimension.objects.get(metric_id=self.metric_id, h3_index=self.h3_index)
        except MetricSpatialDimension.DoesNotExist:
            raise ValidationError(
                f"The spatial dimension for metric {self.metric_id} and H3 index {self.h3_index} does not exist."
            )

    @property
    def time_dimension(self):
        try:
            return MetricTimeDimension.objects.get(metric_id=self.metric_id, time=self.time)
        except MetricTimeDimension.DoesNotExist:
            raise ValidationError(
                f"The time dimension for metric {self.metric_id} and time {self.time} does not exist."
            )

    def refresh_prediction(self) -> None:
        """
        (Async) Invokes the predictor and assign the Prediction fields.
        """
        pass
        # refresh_prediction_task(self.metric.id, self.h3_index, self.time, refresh_progress=refresh_progress)
        # refresh_prediction_task.delay(self.metric.id, self.h3_index, self.time, refresh_progress=refresh_progress)

    def calculate_anomaly_degree(self) -> Optional[float]:
        """
        Calculates the anomaly degree based on the value and confidence bands.
        """
        anomaly_degree = None
        if self.value is not None and self.lower_confidence_band is not None and self.upper_confidence_band is not None:
            if self.value == 0:
                # Handle the value == 0 case explicitly
                if self.upper_confidence_band < 0:
                    anomaly_degree = 1.0
                elif self.lower_confidence_band > 0:
                    anomaly_degree = -1.0
                else:
                    anomaly_degree = 0.0
            # Value above upper confidence band
            elif self.value > self.upper_confidence_band:
                anomaly_degree = (self.value - self.upper_confidence_band) / self.value
            # Value below lower confidence band
            elif self.value < self.lower_confidence_band:
                anomaly_degree = (self.value - self.lower_confidence_band) / self.value
            # Value within confidence bands
            else:
                anomaly_degree = 0.0

        return anomaly_degree

    def clean(self, metric: Optional[Metric] = None, bulk=False):
        if metric is None:
            metric = Metric.objects.get(id=self.metric_id)

        # H3 Index Validation
        try:
            int(self.h3_index, 16)
        except TypeError:
            raise ValidationError("Invalid H3 index. Needs to be hexadecimal.")
        if not h3.is_valid_cell(self.h3_index):
            raise ValidationError(
                "The H3 index must be a valid H3 cell."
            )
        if h3.get_resolution(self.h3_index) != metric.h3_resolution:
            raise ValidationError(
                f"The H3 index ({self.h3_index}) must have the same resolution as the metric."
            )

        # Value Validation
        if self.value is not None and math.isnan(self.value):
            self.value = None
        if self.value is None and self.predicted_value is None:
            raise ValidationError(
                "Either 'value' or 'predicted_value' must be provided."
            )
        if (
            metric.aggregation == Metric.Aggregation.PROBABILITY_UNION
            and self.value is not None and not 0 <= self.value <= 1
        ):
            raise ValidationError("The value must be between 0 and 1 for probability union metrics.")
        if self._state.adding or self.has_changed(field_name='time'):
            self.time = clean_time_field(self.time, metric)

        if not bulk:
            # The dimensions must exist. At bulk creation, we assume they already exist.
            _ = self.spatial_dimension
            _ = self.time_dimension

        super().clean()

    def save(self, *args, **kwargs):
        self.clean()

        self.anomaly_degree = self.calculate_anomaly_degree()

        is_adding = self._state.adding
        if not is_adding:
            # force updates to exclude primary key fields
            # NOTE: Clickhouse doesn't support updates on primary key fields
            if "update_fields" not in kwargs:
                kwargs["update_fields"] = [
                    f.name for f in self._meta.fields
                    if f.name not in ("time", "metric_id", "h3_index", "version", "id")
                ]

        # Check if the metric value already exists
        if is_adding:
            # Single values are always written to the active version (snapshots are bulk inserted)
            self.version = self.metric.active_version
            existing = MetricValue.objects.filter(
                metric_id=self.metric_id,
                h3_index=self.h3_index,
                time=self.time,
                version=self.version,
            ).exists()
            if existing:
                raise IntegrityError(
                    f"A MetricValue for metric {self.metric_id}, H3 index {self.h3_index} "
                    f"and time {self.time} already exists."
                )
        super().save(*args, **kwargs)

        if is_adding:  # A new object is being created
            self.time_dimension.increase_total_cells()
            if self.metric.is_predictable:
                # If the Metric is being created, we need to assign a predictor and refresh the prediction
                self.refresh_prediction()

    class Meta:
        # How the table is laid out on disk. ClickHouse stores it as immutable data parts, sorted by the sorting key
        # (order_by) and grouped by the partition key (partition_by). It never merges parts of different partitions.

        engine = clickhouse_models.ReplacingMergeTree(
            # Primary key (metric_id, h3_index, time): the sparse index used to skip data in queries. Every query
            # filters by metric_id first, then by cell and/or time. It must be a prefix of the sorting key.
            primary_key=['metric_id', 'h3_index', 'time'],

            # Sorting key (+ version): a ReplacingMergeTree collapses rows with the same sorting key on merge. With
            # the version in it, the rows of a snapshot being loaded never replace the rows of the active version of the
            # same cell and time; the old version is removed afterwards with a lightweight delete.
            order_by=['metric_id', 'h3_index', 'time', 'version'],

            # Partition key (metric_id, year): values are always written, replaced and deleted one metric at a time.
            # With metric_id in the partition key, a data part never holds rows of two metrics, so deleting or replacing
            # the values of a metric (and the merges that later free the deleted rows) never rewrites the parts of
            # another metric. Partitions could also be dropped per metric (e.g. when a metric is deleted).
            # The time part is a year because the number of partitions is the number of metrics times the number of
            # periods, and ClickHouse recommends coarse partitions: with thousands of them, inserts, merges and server
            # startup slow down. A year adds a single partition per metric and year. A finer period (e.g. a month)
            # would multiply the partitions (12 per metric and year), and split small metrics (a few thousand values
            # per period) into many tiny parts that never merge together, as merges never cross partitions: worse
            # compression and more files per query. Its only gain is that queries over a short time range could skip
            # more data by partition, which does not make up for those costs. A year of the largest metric (RM0, ~1B
            # rows) is still a reasonable partition size.
            # Changing the partition key requires rebuilding the table (see migration 0003_metric_versions).
            partition_by=['metric_id', toYear('time')],

            # Index granularity: the rows of a granule, the block that the primary key and the skip indexes select or
            # skip (the ClickHouse default is 8192).
            index_granularity=4096,

            # Compression codecs (migration 0006, since django-clickhouse-backend can't declare them): ZSTD(2) in id,
            # time, h3_index and value, and Delta before it in id and time. The other columns keep the default (LZ4).
            # - id is almost random in the sorting order, and took most of the table with LZ4; Delta fixes it.
            # - time increases by one step from row to row of a cell, so Delta leaves almost only zeros.
            # - h3_index repeats in each row of a cell, and its neighbours share most of their characters.
            # - value is what is left: most of the table. The floating point codecs (Gorilla, FPC) don't improve it.
            # - metric_id is constant in a part, and version almost, so LZ4 already makes them almost nothing (ZSTD
            #   doesn't improve them). The prediction columns are null for now.
            # We used level ZSTD(2) because ZSTD(3) compresses the same as ZSTD(2), and is slower to write.
            # A table rebuild (as in migration 0003) must declare the codecs again.
        )
        constraints = [
            models.CheckConstraint(
                check=models.Q(value__isnull=False) | models.Q(predicted_value__isnull=False),
                name='value_or_predicted_value_must_be_present',
            )
        ]
        ordering = ['metric_id', 'h3_index', '-time']
        # h3_index bloom filter: a skip index. It lets the queries that filter by a set of cells skip the granules
        # (blocks of index_granularity rows) holding none of them, where the primary key alone cannot.
        indexes = [
            clickhouse_models.Index(
                fields=['h3_index'],
                name='h3_index_bloom_filter_index',
                type=clickhouse_models.BloomFilter(),
                granularity=32,
            ),
        ]
        verbose_name = _('Metric Value')
        verbose_name_plural = _('Metric Values')

    def __str__(self):
        return f"{self.metric_id} on {self.time} for {self.h3_index}: {self.value}"


class MetricTimeDimension(LifecycleModelMixin, models.Model):
    """
    Model to store the metric time dimension related attributes.
    """

    class MetricValueType(models.IntegerChoices):
        """
        Type of the metric value.
        """
        REANALYSIS = 1, _('Reanalysis')
        FORECAST = 2, _('Forecast')

    ALLOWED_TYPE_CHANGES = {
        MetricValueType.REANALYSIS: [],
        MetricValueType.FORECAST: [MetricValueType.REANALYSIS,]
    }

    metric = models.ForeignKey(
        Metric,
        on_delete=models.CASCADE,
        related_name='time_dimensions',
        verbose_name=_('Metric'),
        help_text=_('The metric associated to the time dimensions.')
    )
    time = models.DateTimeField(
        null=False, blank=False,
        verbose_name=_('Time'),
        help_text=_('The date and time of the metric values.')
    )
    type = models.PositiveSmallIntegerField(
        choices=MetricValueType.choices,
        null=False, blank=False,
        verbose_name=_('Type'),
        help_text=_('The type of the raw value.')
    )
    total_cells = models.IntegerField(
        null=False, blank=True, default=0,
        verbose_name=_('Total Cells'),
        help_text=_('The total number of cells.')
    )
    total_cells_predicted = models.IntegerField(
        null=True, blank=True,
        verbose_name=_('Total Cells Completed'),
        help_text=_('The total number of cells processed with a prediction.'),
    )
    prediction_progress = models.GeneratedField(
        expression=models.Case(
            models.When(total_cells_predicted__isnull=True, then=models.Value(None)),
            default=models.F('total_cells_predicted') * 1.0 / models.F('total_cells')
        ),
        output_field=RealField(),
        # If db_persist is set to false, then the field will not be persisted in the database
        # and the computed value will be calculated on the READ queries, which is not optimal.
        db_persist=True,
        null=True, blank=True,
        verbose_name=_('Prediction Progress'),
        help_text=_('The percentage of cells completed with a prediction.'),
        validators=[MinValueValidator(0), MaxValueValidator(1)]
    )

    @property
    def raster_key(self) -> str:
        """The key of the raster of this time in the S3 bucket (it only exists if the metric is rasterized)."""
        return f"{self.metric.rasters_prefix}{self.time.strftime('%Y-%m-%dT%H:%M')}.tiff"

    def increase_total_cells_predicted(self, inc_value=1):
        """
        Increment the total finished count.
        """
        self.total_cells_predicted = models.Case(
            models.When(total_cells_predicted__isnull=True, then=models.Value(inc_value)),
            default=models.F('total_cells_predicted') + inc_value
        )
        self.save(update_fields=['total_cells_predicted'])
        self.refresh_from_db(fields=['total_cells_predicted'])

    def increase_total_cells(self, inc_value=1):
        """
        Increment the total cells count.
        """
        self.total_cells = models.F('total_cells') + inc_value
        self.save(update_fields=['total_cells'])
        self.refresh_from_db(fields=['total_cells'])

    @hook(BEFORE_UPDATE, condition=WhenFieldHasChanged('type', has_changed=True))
    def _check_type_field_changes(self):
        old_type = self.initial_value("type")
        new_value = self.type
        if new_value not in self.ALLOWED_TYPE_CHANGES.get(old_type, []):
            raise ValidationError(
                f"Invalid type change from {self.MetricValueType(old_type).label} to "
                f"{self.MetricValueType(new_value).label}."
            )

    def save(self, *args, **kwargs):
        if self._state.adding or self.has_changed(field_name='time'):
            self.time = clean_time_field(self.time, self.metric)
            self.total_cells = MetricValue.objects.for_metric(self.metric).filter(time=self.time).count()
        super().save(*args, **kwargs)

    def __str__(self):
        return f"Statistics for the metric {self.metric_id} at {self.time}."

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['metric', 'time'], name='unique_metric_time_dimension'
            ),
        ]
        ordering = ['metric', '-time']
        indexes = [
            models.Index(fields=['metric', 'time'])
        ]
        verbose_name = "Metric Time Dimension"
        verbose_name_plural = "Metric Time Dimensions"


class MetricSpatialDimension(models.Model):
    """
    Model to store the metric spatial dimension related attributes.
    """
    metric = models.ForeignKey(
        Metric,
        on_delete=models.CASCADE,
        related_name='spatial_dimensions',
        verbose_name=_('Metric'),
        help_text=_('The metric associated to the spatial dimensions.')
    )
    h3_index = models.CharField(
        null=False, blank=False,
        max_length=16,
        verbose_name=_('H3 Index'),
        help_text=_('The H3 index of the region.'),
    )
    trend = ArrayField(
        base_field=RealField(),
        null=True, blank=True,
        verbose_name=_('Trend'),
        help_text=_('The predicted trend for the metric.')
    )
    yearly_seasonality = ArrayField(  # ! CAREFUL: The type ArrayField only works in PostgreSQL
        base_field=RealField(),  # ! CAREFUL: The type RealField only works in PostgreSQL
        size=365,
        null=True, blank=True,
        verbose_name=_('Yearly Seasonality'),
        help_text=_('The predicted yearly seasonality for the metric.')
    )
    weekly_seasonality = ArrayField(
        base_field=RealField(),
        size=7,
        null=True, blank=True,
        verbose_name=_('Weekly Seasonality'),
        help_text=_('The predicted weekly seasonality for the metric.')
    )
    daily_seasonality = ArrayField(
        base_field=RealField(),
        size=24,
        null=True, blank=True,
        verbose_name=_('Daily Seasonality'),
        help_text=_('The predicted daily seasonality for the metric.')
    )

    def clean(self):
        # H3 Index Validation
        try:
            int(self.h3_index, 16)
        except TypeError:
            raise ValidationError("Invalid H3 index. Needs to be hexadecimal.")
        if not h3.is_valid_cell(self.h3_index):
            raise ValidationError(
                "The H3 index must be a valid H3 cell."
            )
        if h3.get_resolution(self.h3_index) != self.metric.h3_resolution:
            raise ValidationError(
                f"The H3 index ({self.h3_index}) must have the same resolution as the metric."
            )

        super().clean()

    def save(self, *args, **kwargs):
        self.clean()
        super().save(*args, **kwargs)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['metric', 'h3_index'],
                name='spatial_dimension_unique_metric_h3_index'
            ),
        ]
        ordering = ['metric', 'h3_index']
        indexes = [
            models.Index(fields=['metric', 'h3_index'])
        ]
        verbose_name = _('Metric Spatial Dimension')
        verbose_name_plural = _('Metric Spatial Dimensions')

    def __str__(self):
        return f"Spatial Dimension for metric {self.metric_id} in H3 cell {self.h3_index}"
