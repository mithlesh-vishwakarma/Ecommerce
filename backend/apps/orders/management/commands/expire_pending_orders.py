from django.core.management.base import BaseCommand

from apps.orders.services import expire_abandoned_pending_orders


class Command(BaseCommand):
    help = "Expire abandoned pending orders and release reserved inventory."

    def add_arguments(self, parser):
        parser.add_argument(
            "--minutes",
            type=int,
            default=None,
            help="Override PENDING_ORDER_EXPIRY_MINUTES threshold.",
        )

    def handle(self, *args, **options):
        expired_count = expire_abandoned_pending_orders(
            expiry_minutes=options.get("minutes")
        )
        self.stdout.write(
            self.style.SUCCESS(f"Expired {expired_count} pending order(s).")
        )
