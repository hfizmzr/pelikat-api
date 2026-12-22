"""
Render watermarked copies without changing bib tags (Track 5, migration 100).
Bibs are only looked up to keep the printed link off them.

    python manage.py watermark_photos --pending            # after deploy: photos backfilled by 100
    python manage.py watermark_photos --failed --event <id>
    python manage.py watermark_photos --all --event <id>   # re-render (e.g. after an organizer rename)

Third-party photos whose clean upload is already purged are skipped: their
watermarked copy is the only file left. A freshly rendered third-party photo
has its clean upload deleted, as the worker does.
"""

from django.core.management.base import BaseCommand, CommandError

from apps.ai_photos import services

PAGE_SIZE = 200
COLUMNS = ('id, event_id, owner_type, owner_name, original_path, watermarked_path, watermark_status, '
           'external_contact_url')


def select_photos(sb, statuses: list[str] | None, event_id: str | None, after_id: str | None):
    query = sb.table('event_photos').select(COLUMNS).not_.is_('original_path', 'null')
    if statuses:
        query = query.in_('watermark_status', statuses)
    if event_id:
        query = query.eq('event_id', event_id)
    if after_id:
        query = query.gt('id', after_id)
    return query.order('id').limit(PAGE_SIZE).execute().data or []


def watermark_one(sb, row: dict) -> str | None:
    """Render and store one photo. Returns an error message, or None."""
    photo = {
        'photo_id': row['id'],
        'owner_type': row['owner_type'],
        'owner_name': row['owner_name'],
        'original_path': row['original_path'],
        'watermarked_path': row.get('watermarked_path'),
        'contact_url': row.get('external_contact_url'),
    }
    try:
        image_bytes = sb.storage.from_(services.RACE_PHOTOS_BUCKET).download(row['original_path'])
    except Exception as exc:  # noqa: BLE001 — one bad photo must not stop the run
        if services._is_storage_not_found(exc) and services._purge_was_interrupted(
            photo, services.RACE_PHOTOS_BUCKET
        ):
            try:
                sb.storage.from_(services.WATERMARKED_BUCKET).download(photo['watermarked_path'])
                services.purge_third_party_original(sb, photo)
                return None
            except Exception:  # noqa: BLE001 — fall through to record failure
                services.logger.warning(
                    'watermarked copy unreadable for %s during purge recovery',
                    row['id'],
                    exc_info=True,
                )
        error = f'Watermark failed: {exc}'
        services.record_watermark_failure(sb, row['id'], error)
        return error

    try:
        avoid = ()
        if photo['contact_url']:
            avoid = services.bib_boxes(services.read_bibs_from_bytes(image_bytes))
        services.store_watermark(sb, photo, row['event_id'], image_bytes, avoid=avoid)
    except Exception as exc:  # noqa: BLE001 — one bad photo must not stop the run
        error = f'Watermark failed: {exc}'
        services.record_watermark_failure(sb, row['id'], error)
        return error
    if row['owner_type'] == 'third_party':
        services.purge_third_party_original(sb, photo)
    return None


class Command(BaseCommand):
    help = 'Render watermarked copies of race photos (bib tags stay as they are)'

    def add_arguments(self, parser):
        which = parser.add_mutually_exclusive_group(required=True)
        which.add_argument('--pending', action='store_true', help='Photos never watermarked')
        which.add_argument('--failed', action='store_true', help='Photos whose watermark failed')
        which.add_argument('--all', action='store_true', help='Every photo (re-render)')
        parser.add_argument('--event', help='Only this event id')

    def handle(self, *args, **options):
        if options['all'] and not options['event']:
            raise CommandError('--all needs --event, so a re-render is never platform-wide by accident')

        statuses = ['pending'] if options['pending'] else ['failed'] if options['failed'] else None
        sb = services.get_supabase_client()
        done = failed = 0
        after_id = None
        while True:
            rows = select_photos(sb, statuses, options['event'], after_id)
            for row in rows:
                error = watermark_one(sb, row)
                if error:
                    failed += 1
                    self.stderr.write(f"{row['id']}: {error}")
                else:
                    done += 1
            if len(rows) < PAGE_SIZE:
                break
            after_id = rows[-1]['id']

        self.stdout.write(f'watermark_photos: {done} rendered, {failed} failed')
