"""One-time import of selected Evotor venues; never reads keys or changes orders."""
import sqlite3
from pathlib import Path
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from core.models import Organization, SiteSettings
from core.tenancy import organization_context


class Command(BaseCommand):
    help = 'Preview/import selected Evotor venues from a read-only queue snapshot. Run before enabling the new release.'

    def add_arguments(self, parser):
        parser.add_argument('--queue', required=True)
        parser.add_argument('--apply', action='store_true')

    @transaction.atomic
    def handle(self, *args, **options):
        try:
            with sqlite3.connect(Path(options['queue']).resolve().as_uri() + '?mode=ro', uri=True) as db:
                rows = db.execute('SELECT venue,device_id,payment_timing FROM venue_settings WHERE device_id IS NOT NULL AND device_id != ?', ('',)).fetchall()
        except sqlite3.Error as exc:
            raise CommandError('Cannot read queue settings; no changes made.') from exc
        for venue, device, timing in rows:
            if not str(venue).isdigit() or timing not in ('before', 'after'):
                raise CommandError('Queue needs verified Organization IDs and valid payment timing; no changes made.')
            try:
                org = Organization.objects.get(pk=venue, is_active=True)
            except Organization.DoesNotExist as exc:
                raise CommandError(f'Unknown active venue {venue}; no changes made.') from exc
            with organization_context(org):
                site = SiteSettings.objects.select_for_update().filter(organization=org).first()
                if site is None or site.kassa not in (SiteSettings.Kassa.NONE, SiteSettings.Kassa.EVOTOR):
                    raise CommandError(f'Venue {venue} has conflicting settings; no changes made.')
                if site.kassa == SiteSettings.Kassa.EVOTOR:
                    self.stdout.write(f'{venue}: already imported; current payment timing preserved')
                    continue
                self.stdout.write(f'{venue}: select Evotor, payment timing {timing}')
                if options['apply']:
                    site.kassa = SiteSettings.Kassa.EVOTOR
                    site.prepay_required = timing == 'before'
                    site.save(update_fields=['kassa', 'prepay_required'])
        self.stdout.write('Applied.' if options['apply'] else 'Preview only; no changes made.')
