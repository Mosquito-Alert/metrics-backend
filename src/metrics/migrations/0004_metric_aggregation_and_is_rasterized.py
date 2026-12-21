from django.db import migrations, models


class Migration(migrations.Migration):
    """
    - Metrics aren't rasterized by default.
    - Renames Metric.spatial_aggregation to aggregation: it also combines the times of a cell (aggregate by cell), not
      only the cells of a region. Only PostgreSQL changes; the values are kept.
    """

    dependencies = [
        ('metrics', '0003_metric_versions'),
    ]

    operations = [
        migrations.AlterField(
            model_name='metric',
            name='is_rasterized',
            field=models.BooleanField(default=False, help_text='Whether a raster is generated for every uploaded time.', verbose_name='Is Rasterized'),
        ),
        # The check constraint refers to the field by name, so it is recreated around the rename
        migrations.RemoveConstraint(
            model_name='metric',
            name='metric_fill_value_is_probability',
        ),
        migrations.RenameField(
            model_name='metric',
            old_name='spatial_aggregation',
            new_name='aggregation',
        ),
        migrations.AlterField(
            model_name='metric',
            name='aggregation',
            field=models.PositiveSmallIntegerField(
                choices=[(1, 'Mean'), (2, 'Sum'), (3, 'Probability union')],
                default=1,
                help_text='How several values are combined into one: the cells of a region (aggregate by time) or the '
                          'times of a cell (aggregate by cell). Probability union is 1 - prod(1 - value), the '
                          'probability that at least one happened, for values that are independent probabilities.',
                verbose_name='Aggregation'),
        ),
        migrations.AddConstraint(
            model_name='metric',
            constraint=models.CheckConstraint(
                condition=models.Q(('fill_value__isnull', True), models.Q(('aggregation', 3), _negated=True),
                                   models.Q(('fill_value__gte', 0), ('fill_value__lte', 1)), _connector='OR'),
                name='metric_fill_value_is_probability',
                violation_error_message='The fill value must be between 0 and 1 for probability union metrics.'),
        ),
    ]
