from django.core.management.base import BaseCommand

from src.metrics.models import Metric, MetricValue


class Command(BaseCommand):
    help = (
        "Deletes the values (in ClickHouse) of metrics that no longer exist (in PostgreSQL). Deleting a metric "
        "already deletes its values; this is for metrics deleted before that, or when it failed."
    )

    def add_arguments(self, parser):
        parser.add_argument('--dry-run', action='store_true', help='Only list the metrics without values to delete.')

    def handle(self, *args, **options):
        orphans = sorted(MetricValue.objects.stored_metric_ids() - set(Metric.objects.values_list('id', flat=True)))
        for metric_id in orphans:
            if options['dry_run']:
                self.stdout.write(f"Orphan values: metric {metric_id}")
            else:
                dropped = MetricValue.objects.delete_metric(metric_id)
                self.stdout.write(f"Deleted the values of the metric {metric_id} ({dropped} partitions)")
        self.stdout.write(f"{len(orphans)} deleted metrics with values.")
