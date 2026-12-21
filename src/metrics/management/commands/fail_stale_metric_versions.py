from datetime import timedelta

from django.conf import settings
from django.core.management.base import BaseCommand

from src.metrics.tasks import fail_stale_metric_versions


class Command(BaseCommand):
    help = (
        "Marks as failed the metric versions (snapshot uploads) still loading after some hours, and deletes their "
        "values. Their load died without finishing. A new snapshot of a metric also does it for that metric."
    )

    def add_arguments(self, parser):
        parser.add_argument('--metric', type=int, help='Only the versions of this metric (ID).')
        parser.add_argument(
            '--hours', type=float, default=settings.METRICS_SNAPSHOT_STALE_HOURS,
            help='Hours after which a loading version is stale (default: METRICS_SNAPSHOT_STALE_HOURS).')
        parser.add_argument('--dry-run', action='store_true', help='Only list the stale versions.')

    def handle(self, *args, **options):
        versions = fail_stale_metric_versions(
            metric_id=options['metric'], max_age=timedelta(hours=options['hours']), dry_run=options['dry_run'])
        action = 'Stale' if options['dry_run'] else 'Marked as failed'
        for version in versions:
            self.stdout.write(
                f"{action}: version {version.number} of the metric {version.metric.key} "
                f"(created at {version.created_at:%Y-%m-%d %H:%M} UTC)")
        self.stdout.write(f"{len(versions)} stale versions.")
