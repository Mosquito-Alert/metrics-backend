from django.db import migrations

TABLE = 'metrics_metricvalue'

# The reasons for each codec are in the comment of MetricValue.Meta. Changing a codec only changes the table metadata:
# it is instant, and only the data parts written afterwards (inserts and merges) use it. The existing parts are
# recompressed when they merge, or at once with OPTIMIZE TABLE ... FINAL, by hand (not here: the api container runs
# the migrations when it starts).
CODECS = {
    'id': 'Delta, ZSTD(2)',
    'time': 'Delta, ZSTD(2)',
    'h3_index': 'ZSTD(2)',
    'value': 'ZSTD(2)',
}


class Migration(migrations.Migration):

    dependencies = [
        ('metrics', '0005_metricvalue_h3_index_help_text'),
    ]

    operations = [
        # django-clickhouse-backend can't declare codecs, so the model state doesn't change
        migrations.RunSQL(
            sql=f'ALTER TABLE {TABLE} ' + ', '.join(
                f'MODIFY COLUMN {column} CODEC({codec})' for column, codec in CODECS.items()),
            reverse_sql=f'ALTER TABLE {TABLE} ' + ', '.join(
                f'MODIFY COLUMN {column} REMOVE CODEC' for column in CODECS),
            hints={'clickhouse': True},
        ),
    ]
