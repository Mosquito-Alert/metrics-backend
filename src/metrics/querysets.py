from django.db.models import Aggregate, Avg, Count, FloatField, Sum
from rest_framework.generics import QuerySet
import h3


from src.utils.geo import geojson_to_h3_shape

# Separator between the group code and the metric code in a metric key
KEY_SEPARATOR = '.'


class MetricQuerySet(QuerySet):

    def filter_by_natural_key(self, group_code, code):
        if group_code is None:
            return self.filter(group__isnull=True, code=code)
        return self.filter(group__code=group_code, code=code)

    def filter_by_key(self, key: str):
        """
        Filters by a key such as "rm0.aedes_albopictus", or "bites" for a metric without group.
        Codes are slugs, so they cannot contain the separator.
        """
        group_code, _, code = key.rpartition(KEY_SEPARATOR)
        return self.filter_by_natural_key(group_code or None, code)


class ProbabilityUnion(Aggregate):
    """
    Probability of at least one of several independent events: 1 - prod(1 - p).
    """
    function = 'ProbabilityUnion'
    template = '(1 - exp(sum(log1p(-%(expressions)s))))'
    output_field = FloatField()


def combine_values(metric, total: float, n: int, n_expected: int) -> float:
    """
    Finishes an aggregate of n values (total is their sum, or their probability union) out of n_expected: the missing
    ones take the fill value of the metric, if it has one, and means are divided by the number of values.
    """
    aggregation = metric.aggregation
    if metric.fill_value is not None:
        n_missing = max(n_expected - n, 0)
        if aggregation == metric.Aggregation.PROBABILITY_UNION:
            total = 1 - (1 - total) * (1 - metric.fill_value) ** n_missing
        else:
            total += metric.fill_value * n_missing
            n += n_missing
    if aggregation == metric.Aggregation.MEAN:
        total /= n
    return total


def sum_function(metric):
    """The aggregate that adds values up for the aggregation of the metric (means divide it afterwards)."""
    if metric.aggregation == metric.Aggregation.PROBABILITY_UNION:
        return ProbabilityUnion
    return Sum


class MetricValueQuerySet(QuerySet):

    def for_metric(self, metric):
        """
        The values of a metric that are served: those of its active version.
        """
        return self.filter(metric_id=metric.id, version=metric.active_version)

    def filter_by_polygon(self, geometry: dict, resolution: int):
        h3_shape = geojson_to_h3_shape(geometry)

        h3_indexes = h3.polygon_to_cells(h3shape=h3_shape, res=resolution)

        return self.filter(h3_index__in=h3_indexes)

    def aggregate_by_time(self, metric, n_cells: int, times=None):
        """
        Combines the cells of each time, with the aggregation of the metric.

        If the metric has a fill value, the cells without a value (out of n_cells) take it, and `times` (the times
        with data of the metric) that have no rows here are included. Predictions are only aggregated for means
        without fill value, since confidence bands cannot be combined otherwise.
        """
        aggregation = metric.aggregation
        is_mean = aggregation == metric.Aggregation.MEAN

        if metric.fill_value is None and is_mean:
            return self.aggregate_mean_by_time()

        function = sum_function(metric)
        rows = {
            row['time']: row
            for row in self.values('time').annotate(total=function('value'), n=Count('value')).order_by('time')
        }

        fill_times = []
        if metric.fill_value is not None and n_cells > 0:
            fill_times = [time for time in (times or []) if time not in rows]

        results = []
        for time in sorted([*rows, *fill_times]):
            row = rows.get(time, {'total': 0.0, 'n': 0})
            results.append({
                'time': time,
                'value': combine_values(metric, row['total'], row['n'], n_cells),
                'predicted_value': None,
                'lower_confidence_band': None,
                'upper_confidence_band': None,
                'anomaly_degree': None,
            })
        return results

    def aggregate_by_cell(self, metric):
        """
        Combines the times of each cell, with the aggregation of the metric. It returns one row per cell
        with a value (ordered by H3 index), with the sum (or probability union) of its values, "total", and their
        number, "n": finish each row with combine_values(metric, total, n, n_times).
        """
        return (
            self
            .values('h3_index')
            .annotate(total=sum_function(metric)('value'), n=Count('value'))
            .order_by('h3_index')
        )

    def aggregate_mean_by_time(self):
        return (
            self
            .values('time')
            .annotate(
                value=Avg('value'),
                predicted_value=Avg('predicted_value'),
                lower_confidence_band=Avg('lower_confidence_band'),
                upper_confidence_band=Avg('upper_confidence_band'),
                anomaly_degree=Avg('anomaly_degree'),
            )
            .order_by('time')
        )
