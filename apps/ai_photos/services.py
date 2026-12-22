"""
AI Photo Processing Service

Uses the YOLO ONNX detector for bib detection and RapidOCR (PP-OCRv5
mobile ONNX) for OCR on cropped regions.

Batches are queued in photo_batches / photo_batch_items (migration 087)
and processed one photo at a time by `manage.py run_photo_worker`, so no
HTTP request waits on the models.

Since migration 100 (Track 5) every photo also gets a watermarked copy:
bibs are read on the clean original, then the owner's name is tiled over a
downscaled derivative that goes to race-photos-watermarked. That copy is
the only version runners can read.
"""

import logging
import re
import time

from django.conf import settings

from pelikat.supabase import get_sb as get_supabase_client

from .reader import read_bibs_from_bytes
from .watermark import link_text, render_watermark

logger = logging.getLogger(__name__)

# Clean originals (private; organizer uploads). The queue reads bibs here.
RACE_PHOTOS_BUCKET = 'race-photos'
# Watermarked derivatives (migration 100): what runners see and download free.
WATERMARKED_BUCKET = 'race-photos-watermarked'
IMAGE_EXTENSIONS = ('.jpg', '.jpeg', '.png', '.webp')
STORAGE_LIST_PAGE_SIZE = 1000
REGISTRATION_PAGE_SIZE = 1000
# How long the worker trusts an event's bib list before reloading it.
BIB_INDEX_TTL_SECONDS = 300
# A bib not in the cached list triggers a reload at most this often, so a
# BIB assigned mid-batch is matched within seconds without a query per
# unmatched read (spectator / banner numbers miss all the time).
BIB_MISS_RELOAD_SECONDS = 30


class NoPhotosFound(Exception):
    """A reprocess prefix contained no images."""


def _is_storage_not_found(exc: Exception) -> bool:
    status_code = getattr(exc, 'status_code', None)
    msg = str(exc).lower()
    return status_code == 404 or 'not found' in msg or '404' in msg


def read_storage_photo(
    storage_path: str,
    *,
    bucket: str = RACE_PHOTOS_BUCKET,
    bib_regex: str | None = None,
    bib_format: str | None = None,
    sb=None,
    keep_bytes: bool = False,
) -> dict:
    """
    Download a photo from Supabase Storage and read bib candidates.

    Does not write photo_tags (process_photo does). keep_bytes=True leaves
    the downloaded file in result['image_bytes'] so the worker can
    watermark it without a second download.
    """
    sb = sb or get_supabase_client()

    try:
        image_bytes = sb.storage.from_(bucket).download(storage_path)
    except Exception as e:  # noqa: BLE001 — per-photo graceful degrade; error dict keeps the batch alive
        return {
            'storage_path': storage_path,
            'error': str(e),
            'error_stage': 'download',
            'not_found': _is_storage_not_found(e),
        }

    try:
        result = read_bibs_from_bytes(
            image_bytes,
            source_name=storage_path,
            bib_regex=bib_regex,
            bib_format=bib_format,
        )
        result['storage_path'] = storage_path
        result['bucket'] = bucket
        if keep_bytes:
            result['image_bytes'] = image_bytes
        return result

    except Exception as e:  # noqa: BLE001 — per-photo graceful degrade; error dict keeps the batch alive
        return {'storage_path': storage_path, 'error': str(e), 'error_stage': 'ocr'}


def _is_storage_folder(entry: dict) -> bool:
    # Supabase Storage returns id=None and metadata=None for virtual folders,
    # whereas files carry an id and metadata dict. Minimal test stubs that omit
    # both fall back to checking whether the name looks like a dot/extension file.
    if 'id' in entry or 'metadata' in entry:
        return entry.get('id') is None and entry.get('metadata') is None
    name = entry.get('name') or ''
    return bool(name) and not name.startswith('.') and '.' not in name


def list_storage_image_paths(bucket: str, prefix: str) -> list[str]:
    sb = get_supabase_client()
    storage = sb.storage.from_(bucket)
    image_paths = []

    def walk(folder: str):
        offset = 0
        while True:
            entries = storage.list(folder, {'limit': STORAGE_LIST_PAGE_SIZE, 'offset': offset})
            for entry in entries:
                name = entry.get('name')
                if not name:
                    continue

                path = f"{folder.rstrip('/')}/{name}" if folder else name
                if name.lower().endswith(IMAGE_EXTENSIONS):
                    image_paths.append(path)
                elif _is_storage_folder(entry):
                    walk(path)

            if len(entries) < STORAGE_LIST_PAGE_SIZE:
                return
            offset += STORAGE_LIST_PAGE_SIZE

    walk(prefix.strip('/'))
    return image_paths


def find_registration_for_bib(sb, event_id: str, bib_number: str) -> dict | None:
    if not bib_number:
        return None

    res = (
        sb.table('registrations')
        .select('id, runner_id, bib_number')
        .eq('event_id', event_id)
        .eq('bib_number', bib_number)
        .limit(1)
        .execute()
    )

    if res.data:
        return res.data[0]

    res = (
        sb.table('registrations')
        .select('id, runner_id, bib_number')
        .eq('event_id', event_id)
        .ilike('bib_number', bib_number)
        .limit(1)
        .execute()
    )
    return res.data[0] if res.data else None


class BibIndex:
    """
    An event's registrations by bib, loaded once instead of 1-2 queries per
    detected bib. Same matching as find_registration_for_bib: exact first,
    then case-insensitive.
    """

    def __init__(self, registrations: list[dict]):
        self.exact = {}
        self.folded = {}
        for registration in registrations:
            bib_number = registration.get('bib_number')
            if bib_number:
                self.exact.setdefault(bib_number, registration)
                self.folded.setdefault(bib_number.upper(), registration)

    def find(self, bib_number: str) -> dict | None:
        if not bib_number:
            return None
        return self.exact.get(bib_number) or self.folded.get(bib_number.upper())


def load_bib_index(sb, event_id: str) -> BibIndex:
    registrations = []
    start = 0
    while True:
        page = (
            sb.table('registrations')
            .select('id, runner_id, bib_number')
            .eq('event_id', event_id)
            .not_.is_('bib_number', 'null')
            .order('id')
            .range(start, start + REGISTRATION_PAGE_SIZE - 1)
            .execute()
        ).data or []
        registrations.extend(page)
        if len(page) < REGISTRATION_PAGE_SIZE:
            return BibIndex(registrations)
        start += REGISTRATION_PAGE_SIZE


class BibIndexCache:
    """
    Per-event BibIndex for the worker. Entries expire after ttl_seconds; a
    lookup miss reloads the event's list if it is older than
    miss_reload_seconds. Expired entries are dropped on every get, so a long
    drain over many events doesn't keep them all.
    """

    def __init__(
        self,
        sb,
        ttl_seconds: float = BIB_INDEX_TTL_SECONDS,
        miss_reload_seconds: float = BIB_MISS_RELOAD_SECONDS,
        clock=time.monotonic,
    ):
        self.sb = sb
        self.ttl_seconds = ttl_seconds
        self.miss_reload_seconds = miss_reload_seconds
        self.clock = clock
        self.entries: dict[str, tuple[float, BibIndex]] = {}

    def load(self, event_id: str) -> BibIndex:
        index = load_bib_index(self.sb, event_id)
        self.entries[event_id] = (self.clock(), index)
        return index

    def get(self, event_id: str) -> BibIndex:
        now = self.clock()
        for key in [key for key, (loaded_at, _) in self.entries.items() if now - loaded_at > self.ttl_seconds]:
            del self.entries[key]

        entry = self.entries.get(event_id)
        return entry[1] if entry else self.load(event_id)

    def find(self, event_id: str, bib_number: str) -> dict | None:
        registration = self.get(event_id).find(bib_number)
        if registration or not bib_number:
            return registration

        loaded_at, _ = self.entries[event_id]
        if self.clock() - loaded_at < self.miss_reload_seconds:
            return None
        return self.load(event_id).find(bib_number)

    def for_event(self, event_id: str) -> 'EventBibs':
        return EventBibs(self, event_id)


class EventBibs:
    """BibIndex-shaped view of one event in a BibIndexCache (refreshes on a miss)."""

    def __init__(self, cache: BibIndexCache, event_id: str):
        self.cache = cache
        self.event_id = event_id

    def find(self, bib_number: str) -> dict | None:
        return self.cache.find(self.event_id, bib_number)


def build_photo_tag_rows(
    result: dict,
    event_id: str,
    organizer_id: str,
    batch_id: str,
    sb,
    bib_index: BibIndex | EventBibs | None = None,
) -> list[dict]:
    detections_by_bib = {}
    for detection in result.get('detections', []):
        bib_number = detection.get('bib_number')
        # Below the review threshold is noise (FR-19 flags 0.50 and up).
        if not bib_number or detection.get('status') == 'discarded':
            continue

        existing = detections_by_bib.get(bib_number)
        if existing is None or detection.get('ocr_confidence', 0) > existing.get('ocr_confidence', 0):
            detections_by_bib[bib_number] = detection

    rows = []
    for bib_number, detection in detections_by_bib.items():
        registration = (
            bib_index.find(bib_number) if bib_index else find_registration_for_bib(sb, event_id, bib_number)
        )
        status = detection.get('status') or 'review'
        if not registration:
            status = 'review'

        rows.append({
            'event_id': event_id,
            'organizer_id': organizer_id,
            'storage_path': result['storage_path'],
            'bib_number': bib_number,
            'registration_id': registration.get('id') if registration else None,
            'runner_id': registration.get('runner_id') if registration else None,
            'confidence': round(float(detection.get('ocr_confidence') or 0), 4),
            'status': status,
            'batch_id': batch_id,
        })

    if rows:
        return rows

    return [{
        'event_id': event_id,
        'organizer_id': organizer_id,
        'storage_path': result['storage_path'],
        'bib_number': None,
        'confidence': 0,
        'status': 'discarded',
        'batch_id': batch_id,
    }]


def replace_ai_tags(sb, event_id: str, storage_path: str, rows: list[dict]) -> list[dict]:
    """
    Swap the photo's AI-owned tags for `rows` in one transaction
    (replace_ai_photo_tags, migration 088). Organizer decisions are kept:
    confirmed tags, and discarded reads an organizer rejected (reviewed_at
    set); new reads for those bibs are skipped. Returns every row the photo
    now has, each flagged `inserted`.
    """
    res = sb.rpc('replace_ai_photo_tags', {
        'p_event_id': event_id,
        'p_storage_path': storage_path,
        'p_rows': rows,
    }).execute()
    return res.data or []


def photo_outcome(rows: list[dict], kept: list[dict]) -> str:
    """Per-photo batch outcome (FR-20): any flagged tag wins over auto-tagged."""
    statuses = {row['status'] for row in rows if row.get('bib_number')}
    if 'review' in statuses:
        return 'flagged'
    if 'auto' in statuses or any(tag.get('status') == 'confirmed' for tag in kept):
        return 'auto_tagged'
    return 'no_bib'


def watermarked_path_for(event_id: str, photo_id: str) -> str:
    # Event first, no uploader uid: nothing runners touch names who uploaded it.
    return f'{event_id}/{photo_id}.jpg'


def photo_link_url(photo: dict) -> str | None:
    """
    The link printed on a photo (migration 104): the one entered at upload,
    else the event's public Pelikat page. A photographer who only left
    instructions gets no link: Pelikat's page can't sell their photo.
    """
    if photo.get('contact_url'):
        return photo['contact_url']
    slug = photo.get('event_slug')
    if photo.get('owner_type') == 'third_party' or not slug or not settings.PUBLIC_SITE_URL:
        return None
    return f'{settings.PUBLIC_SITE_URL}/events/{slug}'


def bib_boxes(result: dict) -> list[tuple[float, ...]]:
    """Every detected bib as (x1, y1, x2, y2) fractions of the frame, read or not."""
    width, height = result.get('width'), result.get('height')
    if not width or not height:
        return []
    return [(x1 / width, y1 / height, x2 / width, y2 / height)
            for x1, y1, x2, y2 in (d['box'] for d in result.get('detections', []) if d.get('box'))]


def drop_link_reads(result: dict, photo: dict) -> None:
    """
    Reprocessing a purged third-party photo reads its watermarked copy, where a
    phone number in the printed link could pass for a bib. Removes reads of 4+
    digits that are part of the link and lie along the top or bottom edge.
    """
    link_digits = re.sub(r'\D', '', link_text(photo_link_url(photo)))
    height = result.get('height') or 0

    def is_link(detection: dict) -> bool:
        digits = re.sub(r'\D', '', detection.get('raw_text') or '')
        box = detection.get('box')
        return bool(len(digits) >= 4 and digits in link_digits and box
                    and (box[1] < height * 0.1 or box[3] > height * 0.9))

    result['detections'] = [d for d in result.get('detections', []) if not is_link(d)]


def store_watermark(sb, photo: dict, event_id: str, image_bytes: bytes, avoid=()) -> str:
    """Render the owner-name + link watermark, upload it and mark the photo ready."""
    rendered = render_watermark(image_bytes, photo.get('owner_name'), photo_link_url(photo), avoid=avoid)
    path = watermarked_path_for(event_id, photo['photo_id'])
    sb.storage.from_(WATERMARKED_BUCKET).upload(
        path=path,
        file=rendered.jpeg,
        file_options={'content-type': 'image/jpeg', 'upsert': 'true'},
    )
    sb.rpc('photo_set_watermark', {
        'p_photo_id': photo['photo_id'],
        'p_status': 'ready',
        'p_path': path,
        'p_width': rendered.width,
        'p_height': rendered.height,
    }).execute()
    return path


def record_watermark_failure(sb, photo_id: str, error: str) -> None:
    """Best effort: a photo that already has a watermark stays visible."""
    try:
        sb.rpc('photo_set_watermark', {
            'p_photo_id': photo_id, 'p_status': 'failed', 'p_error': error[:500],
        }).execute()
    except Exception:  # the queue item still records the failure
        logger.warning('could not record watermark failure for photo %s', photo_id, exc_info=True)


def purge_third_party_original(sb, photo: dict) -> None:
    """
    Third-party photos are never sold in-app, so the clean upload is deleted
    once its watermarked copy exists. A failed delete leaves a stray private
    file behind; the photo itself is fine, so it is only logged. If the
    delete succeeds but recording it fails, the row still names the deleted
    original: process_photo notices the unreadable original on the next
    reprocess, finishes the purge and reads the watermarked copy instead.
    """
    try:
        sb.storage.from_(RACE_PHOTOS_BUCKET).remove([photo['original_path']])
        sb.rpc('photo_set_watermark', {'p_photo_id': photo['photo_id'], 'p_status': 'purged'}).execute()
    except Exception:  # see docstring
        logger.warning('could not purge third-party original %r', photo.get('original_path'), exc_info=True)


def photo_source(photo: dict | None, storage_path: str) -> tuple[str, str]:
    """
    Where the worker reads a photo from: the clean original, or for a
    third-party photo whose original was purged, its watermarked copy.
    """
    if not photo or photo.get('original_path'):
        return RACE_PHOTOS_BUCKET, (photo or {}).get('original_path') or storage_path
    if photo.get('watermarked_path'):
        return WATERMARKED_BUCKET, photo['watermarked_path']
    raise FileNotFoundError('The photo file is gone (no original or watermarked copy).')


def _purge_was_interrupted(photo: dict, bucket: str) -> bool:
    """
    A third-party photo whose original can't be read although the row still
    names it, while its watermarked copy exists: the purge deleted the file
    but never recorded it (see purge_third_party_original).
    """
    return (bucket == RACE_PHOTOS_BUCKET
            and photo.get('owner_type') == 'third_party'
            and bool(photo.get('original_path'))
            and bool(photo.get('watermarked_path')))


def process_photo(
    storage_path: str,
    event_id: str,
    organizer_id: str,
    batch_id: str,
    *,
    sb=None,
    bib_index: BibIndex | EventBibs | None = None,
    photo: dict | None = None,
):
    """
    Download a photo, read bib candidates, watermark it, and persist rows
    to photo_tags.

    `photo` is the event_photos part of a claimed queue item (photo_id,
    owner_type, owner_name, original_path, watermarked_path, contact_url,
    event_slug). With it, the
    watermarked copy is rendered and stored BEFORE the tags are written:
    if watermarking fails the photo fails as a whole, so a tagged photo
    always has a watermark (spec §3.3). Without it (direct callers), only
    tags are written.

    Reprocessing replaces only AI-owned rows; confirmed and rejected tags
    survive (see replace_ai_tags). The worker passes a shared client and
    the event's BibIndex; other callers get fresh lookups.
    """
    sb = sb or get_supabase_client()
    has_photo = bool(photo and photo.get('photo_id'))
    try:
        bucket, source_path = photo_source(photo if has_photo else None, storage_path)
    except FileNotFoundError as e:
        return {'storage_path': storage_path, 'error': str(e)}

    if has_photo:
        result = read_storage_photo(source_path, bucket=bucket, sb=sb, keep_bytes=True)
        if (
            result.get('error')
            and result.get('error_stage') == 'download'
            and result.get('not_found')
            and _purge_was_interrupted(photo, bucket)
        ):
            wm_result = read_storage_photo(
                photo['watermarked_path'], bucket=WATERMARKED_BUCKET, sb=sb, keep_bytes=True
            )
            if not wm_result.get('error'):
                logger.warning('original of third-party photo %s is unreadable; finishing its purge',
                               photo['photo_id'])
                purge_third_party_original(sb, photo)
                bucket, source_path = WATERMARKED_BUCKET, photo['watermarked_path']
                result = wm_result
    else:
        result = read_storage_photo(storage_path, sb=sb)
    image_bytes = result.pop('image_bytes', None)
    if result.get('error'):
        return {'storage_path': storage_path, 'error': result['error']}
    # Tags always key on the upload path, whichever file was read.
    result['storage_path'] = storage_path

    rendered_now = has_photo and bucket == RACE_PHOTOS_BUCKET
    if has_photo and not rendered_now:
        drop_link_reads(result, photo)
    if rendered_now:
        try:
            store_watermark(sb, photo, event_id, image_bytes, avoid=bib_boxes(result))
        except Exception as e:  # noqa: BLE001 — per-photo graceful degrade (NFR09)
            error = f'Watermark failed: {e}'
            record_watermark_failure(sb, photo['photo_id'], error)
            return {'storage_path': storage_path, 'error': error}

    try:
        rows = build_photo_tag_rows(result, event_id, organizer_id, batch_id, sb, bib_index)
        saved = replace_ai_tags(sb, event_id, storage_path, rows)
    except Exception as e:  # noqa: BLE001 — per-photo graceful degrade; error dict keeps the batch alive
        return {'storage_path': storage_path, 'error': str(e)}

    if rendered_now and photo.get('owner_type') == 'third_party':
        purge_third_party_original(sb, photo)

    inserted = [tag for tag in saved if tag.get('inserted')]
    kept = [tag for tag in saved if not tag.get('inserted')]
    result.update(
        {
            'event_id': event_id,
            'organizer_id': organizer_id,
            'batch_id': batch_id,
            'saved_tags': len(inserted),
            'outcome': photo_outcome(inserted, kept),
        }
    )
    return result


def enqueue_batch(
    *,
    batch_id: str,
    event_id: str,
    organizer_id: str,
    storage_paths: list[str],
    created_by: str | None = None,
    source: str = 'upload',
    prefix: str | None = None,
    owner: dict | None = None,
) -> dict:
    """
    Queue a batch for the worker. Re-posting the same batch_id returns the
    existing batch. `owner` ({type, name, contact_url, contact_note}) is
    validated by enqueue_photo_batch (migration 100); None = organizer-owned.
    """
    sb = get_supabase_client()
    res = sb.rpc('enqueue_photo_batch', {
        'p_batch_id': batch_id,
        'p_event_id': event_id,
        'p_organizer_id': organizer_id,
        'p_created_by': created_by,
        'p_source': source,
        'p_prefix': prefix,
        'p_paths': storage_paths,
        'p_owner': owner,
    }).execute()
    return res.data[0]


def enqueue_prefix(
    *,
    batch_id: str,
    event_id: str,
    organizer_id: str,
    bucket: str,
    prefix: str,
    created_by: str | None = None,
    owner: dict | None = None,
) -> dict:
    storage_paths = list_storage_image_paths(bucket, prefix)
    if not storage_paths and not has_purged_photos(event_id, prefix):
        raise NoPhotosFound(prefix)

    return enqueue_batch(
        batch_id=batch_id,
        event_id=event_id,
        organizer_id=organizer_id,
        storage_paths=storage_paths,
        created_by=created_by,
        source='reprocess',
        prefix=prefix,
        owner=owner,
    )


def has_purged_photos(event_id: str, prefix: str) -> bool:
    """
    Third-party photos under the prefix whose clean upload was purged:
    storage listing can't see them, but enqueue_photo_batch re-queues them.
    """
    sb = get_supabase_client()
    query = (sb.table('event_photos').select('id')
             .eq('event_id', event_id)
             .or_('original_path.is.null,and(owner_type.eq.third_party,watermarked_path.not.is.null)'))
    folder = prefix.strip('/')
    if folder:  # '' or '/' is the bucket root, as for storage listing
        query = query.like('storage_path', f'{folder}/%')
    res = query.limit(1).execute()
    return bool(res.data)


def get_batch_status(batch_id: str) -> dict | None:
    """Persisted status and per-photo counters for a batch, or None if unknown."""
    sb = get_supabase_client()
    res = sb.table('photo_batches').select('*').eq('id', batch_id).limit(1).execute()
    return res.data[0] if res.data else None


def claim_queue_items(limit: int = 1, *, sb=None) -> list[dict]:
    sb = sb or get_supabase_client()
    return sb.rpc('claim_photo_batch_items', {'p_limit': limit}).execute().data or []


def finish_queue_item(item_id: str, outcome: str | None, error: str | None = None, tag_count: int = 0, *, sb=None):
    sb = sb or get_supabase_client()
    sb.rpc('finish_photo_batch_item', {
        'p_item_id': item_id,
        'p_outcome': outcome,
        'p_error': error,
        'p_tag_count': tag_count,
    }).execute()


def photo_from_item(item: dict) -> dict | None:
    """The event_photos columns claim_photo_batch_items returns (migrations 100, 104)."""
    if not item.get('photo_id'):
        return None
    return {key: item.get(key) for key in
            ('photo_id', 'owner_type', 'owner_name', 'original_path', 'watermarked_path',
             'contact_url', 'event_slug')}


def run_queue_item(item: dict, *, sb=None, bib_indexes: BibIndexCache | None = None) -> dict:
    """Process one claimed photo and record its outcome on the batch."""
    sb = sb or get_supabase_client()
    try:
        bib_index = bib_indexes.for_event(item['event_id']) if bib_indexes else None
        result = process_photo(
            item['storage_path'], item['event_id'], item['organizer_id'], item['batch_id'],
            sb=sb, bib_index=bib_index, photo=photo_from_item(item),
        )
    except Exception as e:  # noqa: BLE001 — a crash on one photo is recorded as failed, the worker moves on
        result = {'storage_path': item['storage_path'], 'error': str(e)}

    if result.get('error'):
        logger.warning('photo %r failed: %s', item['storage_path'], result['error'])
        finish_queue_item(item['id'], None, error=result['error'], sb=sb)
    else:
        finish_queue_item(item['id'], result['outcome'], tag_count=result.get('saved_tags', 0), sb=sb)
    return result


def drain_queue(*, limit: int = 1, should_stop=lambda: False) -> int:
    """
    Process claimed items until the queue is empty. Returns how many photos
    were handled. One Supabase client (one HTTPS connection) and one bib
    cache serve the whole drain.
    """
    sb = get_supabase_client()
    bib_indexes = BibIndexCache(sb)
    handled = 0
    while not should_stop():
        items = claim_queue_items(limit, sb=sb)
        if not items:
            return handled
        for item in items:
            run_queue_item(item, sb=sb, bib_indexes=bib_indexes)
            handled += 1
    return handled
