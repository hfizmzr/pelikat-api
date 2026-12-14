"""Covers: FR-76, NFR07, NFR09 — Track 5 server-side watermarking (UC05, UC13).
Layers: Pillow render (real images), worker + views + command with Supabase mocked.

Every photo a runner sees is a watermarked derivative: the owner's name in
diagonal tiled text, downscaled, without EXIF. The worker reads bibs on the
clean original, stores the watermark BEFORE writing tags (a failure fails the
whole photo), and deletes third-party originals afterwards.
"""
from io import BytesIO
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from django.core.management import CommandError, call_command
from PIL import Image, ImageChops, ImageFont
from rest_framework.test import APIRequestFactory

from apps.ai_photos import services, views, watermark
from apps.ai_photos.management.commands import watermark_photos

FIXTURE = Path(__file__).parent / 'fixtures' / 'bib-sample-1.jpg'
BATCH = '11111111-1111-1111-1111-111111111111'
EVENT = '22222222-2222-2222-2222-222222222222'
ORG = '33333333-3333-3333-3333-333333333333'
PHOTO = '55555555-5555-5555-5555-555555555555'
factory = APIRequestFactory()


def jpeg(width, height, color=(40, 90, 160), exif=None):
    out = BytesIO()
    kwargs = {'exif': exif} if exif is not None else {}
    Image.new('RGB', (width, height), color).save(out, 'JPEG', quality=95, **kwargs)
    return out.getvalue()


# ── render ──────────────────────────────────────────────────────

def test_large_photo_is_downscaled_to_2048_long_edge():
    result = watermark.render_watermark(jpeg(4000, 3000), 'Pelikat')
    assert (result.width, result.height) == (2048, 1536)
    image = Image.open(BytesIO(result.jpeg))
    assert image.format == 'JPEG'
    assert image.size == (2048, 1536)


def test_small_photo_keeps_its_size():
    result = watermark.render_watermark(FIXTURE.read_bytes(), 'Larian KL')
    assert (result.width, result.height) == (640, 640)


def test_output_has_no_exif():
    exif = Image.Exif()
    exif[0x010F] = 'CameraMaker'   # Make
    exif[0x0112] = 1               # Orientation
    result = watermark.render_watermark(jpeg(800, 600, exif=exif.tobytes()), 'Pelikat')
    assert not Image.open(BytesIO(result.jpeg)).getexif()


def test_exif_rotation_is_applied():
    exif = Image.Exif()
    exif[0x0112] = 6   # rotate 90° on display
    result = watermark.render_watermark(jpeg(800, 400, exif=exif.tobytes()), 'Pelikat')
    assert (result.width, result.height) == (400, 800)


def changed_pixels(a: Image.Image, b: Image.Image, threshold: int = 25) -> int:
    """Pixels whose largest channel difference exceeds threshold (works on Pillow >= 10.0)."""
    r, g, bl = ImageChops.difference(a, b).split()
    peak = ImageChops.lighter(ImageChops.lighter(r, g), bl)
    return peak.point(lambda v: 255 if v > threshold else 0).histogram()[255]


def test_text_covers_every_quadrant():
    plain = Image.new('RGB', (1200, 800), (40, 90, 160))
    marked = Image.open(BytesIO(watermark.render_watermark(jpeg(1200, 800), 'Snap Studio').jpeg)).convert('RGB')
    for box in ((0, 0, 600, 400), (600, 0, 1200, 400), (0, 400, 600, 800), (600, 400, 1200, 800)):
        assert changed_pixels(plain.crop(box), marked.crop(box)) > 500, box


@pytest.mark.parametrize('name, expected', [
    ('  Larian   Gemilang\nKL ', 'Larian Gemilang KL'),
    ('', 'Pelikat'),
    (None, 'Pelikat'),
    ('x' * 80, 'x' * 60),
])
def test_watermark_text(name, expected):
    assert watermark.watermark_text(name) == expected


@pytest.mark.parametrize('data', [b'', b'not an image at all', FIXTURE.read_bytes()[:200]])
def test_unreadable_image_raises_value_error(data):
    with pytest.raises(ValueError, match='Could not decode image'):
        watermark.render_watermark(data, 'Pelikat')


def test_decompression_bomb_is_refused():
    with patch.object(watermark, 'MAX_SOURCE_PIXELS', 100), pytest.raises(ValueError, match='too large'):
        watermark.render_watermark(jpeg(20, 20), 'Pelikat')


def test_missing_font_falls_back_to_default():
    with patch.object(watermark, '_FONT_PATH', '/nonexistent/font.ttf'):
        result = watermark.render_watermark(jpeg(300, 200), 'Pelikat')
    assert result.width == 300


def test_font_fallback_without_sized_default_font():
    # Pillow < 10.1: load_default() takes no size.
    real = ImageFont.load_default

    def old_pillow(*args):
        if args:
            raise TypeError('load_default() takes 0 positional arguments but 1 was given')
        return real()

    with patch.object(watermark, '_FONT_PATH', '/nonexistent/font.ttf'), \
         patch.object(watermark.ImageFont, 'load_default', side_effect=old_pillow):
        result = watermark.render_watermark(jpeg(300, 200), 'Pelikat')
    assert result.width == 300


# ── worker ──────────────────────────────────────────────────────

def photo(owner_type='organizer', original='u/e/b/a.jpg', watermarked=None):
    return {'photo_id': PHOTO, 'owner_type': owner_type, 'owner_name': 'Org A',
            'original_path': original, 'watermarked_path': watermarked}


def run(photo_row, read=None, rpc_side_effect=None, upload_side_effect=None):
    sb = MagicMock()
    sb.rpc.return_value.execute.return_value.data = [{'status': 'auto', 'bib_number': '7', 'inserted': True}]
    if rpc_side_effect:
        sb.rpc.side_effect = rpc_side_effect
    if upload_side_effect:
        sb.storage.from_.return_value.upload.side_effect = upload_side_effect
    read = read or {'storage_path': 'x', 'detections': [], 'image_bytes': jpeg(400, 300)}
    with patch('apps.ai_photos.services.read_storage_photo', return_value=dict(read)) as reader:
        result = services.process_photo('u/e/b/a.jpg', EVENT, ORG, BATCH, sb=sb,
                                        bib_index=services.BibIndex([]), photo=photo_row)
    return result, sb, reader


def rpc_names(sb):
    return [call.args[0] for call in sb.rpc.call_args_list]


def test_worker_watermarks_before_tags():
    result, sb, reader = run(photo())

    assert 'error' not in result
    assert result['storage_path'] == 'u/e/b/a.jpg'
    assert reader.call_args.kwargs == {'bucket': 'race-photos', 'sb': sb, 'keep_bytes': True}
    assert rpc_names(sb) == ['photo_set_watermark', 'replace_ai_photo_tags']
    params = sb.rpc.call_args_list[0].args[1]
    assert params['p_status'] == 'ready'
    assert params['p_path'] == f'{EVENT}/{PHOTO}.jpg'
    sb.storage.from_.assert_any_call('race-photos-watermarked')
    upload = sb.storage.from_.return_value.upload.call_args.kwargs
    assert upload['path'] == f'{EVENT}/{PHOTO}.jpg'
    assert upload['file_options'] == {'content-type': 'image/jpeg', 'upsert': 'true'}
    sb.storage.from_.return_value.remove.assert_not_called()
    assert 'image_bytes' not in result


def test_watermark_failure_fails_the_photo_without_tags():
    result, sb, _ = run(photo(), upload_side_effect=RuntimeError('storage down'))

    assert result['error'] == 'Watermark failed: storage down'
    assert rpc_names(sb) == ['photo_set_watermark']
    assert sb.rpc.call_args.args[1]['p_status'] == 'failed'


def test_recording_a_watermark_failure_never_raises():
    calls = []

    def rpc(name, params):
        calls.append(name)
        raise RuntimeError('db down')

    result, _, _ = run(photo(), rpc_side_effect=rpc)
    assert result['error'].startswith('Watermark failed')
    assert calls == ['photo_set_watermark', 'photo_set_watermark']


def test_unreadable_original_fails_before_any_write():
    result, sb, _ = run(photo(), read={'storage_path': 'x', 'error': 'Could not decode image'})
    assert result == {'storage_path': 'u/e/b/a.jpg', 'error': 'Could not decode image'}
    sb.rpc.assert_not_called()


def test_third_party_original_is_purged_after_tags():
    result, sb, _ = run(photo(owner_type='third_party'))

    assert 'error' not in result
    assert rpc_names(sb) == ['photo_set_watermark', 'replace_ai_photo_tags', 'photo_set_watermark']
    assert sb.rpc.call_args.args[1] == {'p_photo_id': PHOTO, 'p_status': 'purged'}
    sb.storage.from_.return_value.remove.assert_called_once_with(['u/e/b/a.jpg'])


def test_interrupted_purge_finishes_and_reads_the_watermarked_copy():
    # The original was deleted but the 'purged' RPC never landed, so the row
    # still names it: read the watermarked copy and record the purge.
    row = photo(owner_type='third_party', watermarked=f'{EVENT}/{PHOTO}.jpg')
    sb = MagicMock()
    sb.rpc.return_value.execute.return_value.data = []
    reads = [
        {'storage_path': 'u/e/b/a.jpg', 'error': 'Object not found', 'error_stage': 'download', 'not_found': True},
        {'storage_path': 'x', 'detections': [], 'image_bytes': jpeg(400, 300)},
    ]
    with patch('apps.ai_photos.services.read_storage_photo', side_effect=reads) as reader:
        result = services.process_photo('u/e/b/a.jpg', EVENT, ORG, BATCH, sb=sb,
                                        bib_index=services.BibIndex([]), photo=row)

    assert 'error' not in result
    assert [c.kwargs['bucket'] for c in reader.call_args_list] == ['race-photos', 'race-photos-watermarked']
    assert reader.call_args_list[1].args == (f'{EVENT}/{PHOTO}.jpg',)
    assert rpc_names(sb) == ['photo_set_watermark', 'replace_ai_photo_tags']
    assert sb.rpc.call_args_list[0].args[1] == {'p_photo_id': PHOTO, 'p_status': 'purged'}
    sb.storage.from_.return_value.upload.assert_not_called()


def test_unreadable_original_of_unwatermarked_third_party_photo_just_fails():
    result, sb, reader = run(photo(owner_type='third_party'),
                             read={'storage_path': 'x', 'error': 'Could not decode image'})
    assert result['error'] == 'Could not decode image'
    assert reader.call_count == 1
    sb.rpc.assert_not_called()


def test_ocr_error_does_not_purge_third_party_original():
    row = photo(owner_type='third_party', watermarked=f'{EVENT}/{PHOTO}.jpg')
    result, sb, reader = run(row, read={'storage_path': 'u/e/b/a.jpg', 'error': 'OCR crash', 'error_stage': 'ocr'})
    assert result['error'] == 'OCR crash'
    assert reader.call_count == 1
    sb.storage.from_.return_value.remove.assert_not_called()
    sb.rpc.assert_not_called()


def test_transient_download_error_does_not_purge_third_party_original():
    row = photo(owner_type='third_party', watermarked=f'{EVENT}/{PHOTO}.jpg')
    result, sb, reader = run(
        row,
        read={'storage_path': 'u/e/b/a.jpg', 'error': '503 Service Unavailable',
              'error_stage': 'download', 'not_found': False},
    )
    assert result['error'] == '503 Service Unavailable'
    assert reader.call_count == 1
    sb.storage.from_.return_value.remove.assert_not_called()
    sb.rpc.assert_not_called()


def test_interrupted_purge_aborts_when_watermarked_copy_is_also_unreadable():
    row = photo(owner_type='third_party', watermarked=f'{EVENT}/{PHOTO}.jpg')
    sb = MagicMock()
    reads = [
        {'storage_path': 'u/e/b/a.jpg', 'error': 'Object not found', 'error_stage': 'download', 'not_found': True},
        {'storage_path': f'{EVENT}/{PHOTO}.jpg', 'error': 'Object not found', 'error_stage': 'download', 'not_found': True},
    ]
    with patch('apps.ai_photos.services.read_storage_photo', side_effect=reads) as reader:
        result = services.process_photo('u/e/b/a.jpg', EVENT, ORG, BATCH, sb=sb,
                                        bib_index=services.BibIndex([]), photo=row)
    assert result['error'] == 'Object not found'
    assert reader.call_count == 2
    sb.storage.from_.return_value.remove.assert_not_called()
    sb.rpc.assert_not_called()


def test_failed_purge_is_only_logged():
    sb = MagicMock()
    sb.storage.from_.return_value.remove.side_effect = RuntimeError('nope')
    services.purge_third_party_original(sb, photo(owner_type='third_party'))
    sb.rpc.assert_not_called()


def test_purged_third_party_reprocess_reads_the_watermarked_copy():
    row = photo(owner_type='third_party', original=None, watermarked=f'{EVENT}/{PHOTO}.jpg')
    result, sb, reader = run(row)

    assert 'error' not in result
    assert reader.call_args.args == (f'{EVENT}/{PHOTO}.jpg',)
    assert reader.call_args.kwargs['bucket'] == 'race-photos-watermarked'
    assert rpc_names(sb) == ['replace_ai_photo_tags']
    sb.storage.from_.return_value.upload.assert_not_called()


def test_photo_with_no_file_left_fails():
    result, _sb, reader = run(photo(owner_type='third_party', original=None, watermarked=None))
    assert 'gone' in result['error']
    reader.assert_not_called()


def test_legacy_item_without_photo_only_writes_tags():
    sb = MagicMock()
    sb.rpc.return_value.execute.return_value.data = []
    with patch('apps.ai_photos.services.read_storage_photo',
               return_value={'storage_path': 'a.jpg', 'detections': []}) as reader:
        services.process_photo('a.jpg', EVENT, ORG, BATCH, sb=sb, bib_index=services.BibIndex([]))
    assert reader.call_args.kwargs == {'sb': sb}
    assert rpc_names(sb) == ['replace_ai_photo_tags']


def test_tag_write_failure_after_watermark_returns_error():
    def rpc(name, params):
        if name == 'replace_ai_photo_tags':
            raise RuntimeError('tags failed')
        return MagicMock()

    result, _sb, _ = run(photo(), rpc_side_effect=rpc)
    assert result['error'] == 'tags failed'


def test_run_queue_item_passes_the_claimed_photo():
    item = {'id': 'item-1', 'storage_path': 'a.jpg', 'event_id': EVENT, 'organizer_id': ORG,
            'batch_id': BATCH, 'photo_id': PHOTO, 'owner_type': 'pelikat', 'owner_name': 'Pelikat',
            'original_path': 'a.jpg', 'watermarked_path': None}
    with patch('apps.ai_photos.services.process_photo',
               return_value={'outcome': 'no_bib', 'saved_tags': 1}) as process, \
         patch('apps.ai_photos.services.finish_queue_item'):
        services.run_queue_item(item, sb=MagicMock())
    assert process.call_args.kwargs['photo'] == {
        'photo_id': PHOTO, 'owner_type': 'pelikat', 'owner_name': 'Pelikat',
        'original_path': 'a.jpg', 'watermarked_path': None,
    }


def test_read_storage_photo_keeps_bytes_on_request():
    sb = MagicMock()
    sb.storage.from_.return_value.download.return_value = b'raw'
    with patch('apps.ai_photos.services.read_bibs_from_bytes', return_value={'detections': []}):
        result = services.read_storage_photo('a.jpg', sb=sb, keep_bytes=True)
    assert result['image_bytes'] == b'raw'


def test_read_storage_photo_distinguishes_download_and_ocr_errors():
    sb = MagicMock()
    sb.storage.from_.return_value.download.side_effect = RuntimeError('404 Object not found')
    dl_err = services.read_storage_photo('a.jpg', sb=sb)
    assert dl_err['error_stage'] == 'download'
    assert dl_err['not_found'] is True

    sb.storage.from_.return_value.download.side_effect = None
    sb.storage.from_.return_value.download.return_value = b'raw'
    with patch('apps.ai_photos.services.read_bibs_from_bytes', side_effect=ValueError('bad jpeg')):
        ocr_err = services.read_storage_photo('a.jpg', sb=sb)
    assert ocr_err == {'storage_path': 'a.jpg', 'error': 'bad jpeg', 'error_stage': 'ocr'}


# ── enqueue with owner ──────────────────────────────────────────

def post(view, body):
    return view(factory.post('/', body, format='json'))


BASE = {'batch_id': BATCH, 'event_id': EVENT, 'organizer_id': ORG, 'storage_paths': ['u/e/b/a.jpg']}


def test_process_passes_the_owner_through():
    owner = {'type': 'third_party', 'name': 'Snap', 'contact_url': 'https://wa.me/6012', 'extra': 'dropped'}
    with patch('apps.ai_photos.views.enqueue_batch', return_value={'id': BATCH}) as enqueue:
        res = post(views.process_photos, {**BASE, 'owner': owner})
    assert res.status_code == 202
    assert enqueue.call_args.kwargs['owner'] == {'type': 'third_party', 'name': 'Snap',
                                                  'contact_url': 'https://wa.me/6012'}


@pytest.mark.parametrize('owner', [
    'organizer',
    {'type': 'photographer'},
    {'type': 'third_party', 'name': 'x' * 61},
    {'type': 'third_party', 'name': 'Snap', 'contact_note': 5},
])
def test_process_rejects_malformed_owner(owner):
    with patch('apps.ai_photos.views.enqueue_batch') as enqueue:
        res = post(views.process_photos, {**BASE, 'owner': owner})
    assert res.status_code == 400
    enqueue.assert_not_called()


def test_prefix_rejects_malformed_owner():
    with patch('apps.ai_photos.views.enqueue_prefix') as enqueue:
        res = post(views.process_photo_prefix, {**BASE, 'prefix': 'u/e', 'owner': {'type': 'nope'}})
    assert res.status_code == 400
    enqueue.assert_not_called()


@pytest.mark.parametrize('code, status', [('22023', 400), ('42501', 403)])
def test_owner_rule_errors_from_the_database_map_to_4xx(code, status):
    from postgrest.exceptions import APIError
    error = APIError({'code': code, 'message': 'Only Pelikat admins can upload Pelikat-owned photos',
                      'details': None, 'hint': None})
    with patch('apps.ai_photos.views.enqueue_batch', side_effect=error):
        res = post(views.process_photos, {**BASE, 'owner': {'type': 'pelikat'}})
    assert res.status_code == status
    assert res.data == {'error': 'Only Pelikat admins can upload Pelikat-owned photos'}


def test_enqueue_batch_sends_owner_to_the_rpc():
    sb = MagicMock()
    sb.rpc.return_value.execute.return_value.data = [{'id': BATCH}]
    with patch('apps.ai_photos.services.get_supabase_client', return_value=sb):
        services.enqueue_batch(batch_id=BATCH, event_id=EVENT, organizer_id=ORG,
                               storage_paths=['a.jpg'], owner={'type': 'organizer'})
    assert sb.rpc.call_args.args[1]['p_owner'] == {'type': 'organizer'}


def test_reprocess_of_only_purged_photos_still_enqueues():
    with patch('apps.ai_photos.services.list_storage_image_paths', return_value=[]), \
         patch('apps.ai_photos.services.has_purged_photos', return_value=True), \
         patch('apps.ai_photos.services.enqueue_batch', return_value={'id': BATCH}) as enqueue:
        services.enqueue_prefix(batch_id=BATCH, event_id=EVENT, organizer_id=ORG,
                                bucket='race-photos', prefix='u/e/b')
    assert enqueue.call_args.kwargs['storage_paths'] == []


def test_has_purged_photos_queries_the_prefix():
    sb = MagicMock()
    chain = sb.table.return_value.select.return_value.eq.return_value.or_.return_value.like.return_value
    chain.limit.return_value.execute.return_value.data = [{'id': PHOTO}]
    with patch('apps.ai_photos.services.get_supabase_client', return_value=sb):
        assert services.has_purged_photos(EVENT, '/u/e/b/') is True
    assert sb.table.return_value.select.return_value.eq.return_value.or_.return_value.like.call_args.args == \
        ('storage_path', 'u/e/b/%')


@pytest.mark.parametrize('prefix', ['', '/'])
def test_has_purged_photos_at_the_bucket_root_skips_the_path_filter(prefix):
    sb = MagicMock()
    query = sb.table.return_value.select.return_value.eq.return_value.or_.return_value
    query.limit.return_value.execute.return_value.data = [{'id': PHOTO}]
    with patch('apps.ai_photos.services.get_supabase_client', return_value=sb):
        assert services.has_purged_photos(EVENT, prefix) is True
    query.like.assert_not_called()


# ── watermark_photos command ────────────────────────────────────

ROW = {'id': PHOTO, 'event_id': EVENT, 'owner_type': 'organizer', 'owner_name': 'Org A',
       'original_path': 'u/e/b/a.jpg', 'watermarked_path': None, 'watermark_status': 'pending'}


def command_sb(pages):
    sb = MagicMock()
    query = MagicMock()
    query.not_.is_.return_value = query
    for method in ('in_', 'eq', 'gt', 'order', 'limit'):
        getattr(query, method).return_value = query
    query.execute.side_effect = [MagicMock(data=page) for page in pages]
    sb.table.return_value.select.return_value = query
    sb.storage.from_.return_value.download.return_value = jpeg(300, 200)
    return sb, query


def test_command_renders_pending_photos(capsys):
    sb, query = command_sb([[ROW, {**ROW, 'id': 'p2', 'owner_type': 'third_party'}]])
    with patch('apps.ai_photos.services.get_supabase_client', return_value=sb):
        call_command('watermark_photos', '--pending')
    query.in_.assert_called_once_with('watermark_status', ['pending'])
    assert 'watermark_photos: 2 rendered, 0 failed' in capsys.readouterr().out
    statuses = [c.args[1]['p_status'] for c in sb.rpc.call_args_list]
    assert statuses == ['ready', 'ready', 'purged']


def test_command_counts_failures_and_pages(capsys):
    full = [dict(ROW, id=f'p{i}') for i in range(watermark_photos.PAGE_SIZE)]
    sb, query = command_sb([full, [ROW]])
    sb.storage.from_.return_value.download.side_effect = [b'broken'] + [jpeg(50, 50)] * 300
    with patch('apps.ai_photos.services.get_supabase_client', return_value=sb):
        call_command('watermark_photos', '--failed', '--event', EVENT)
    out = capsys.readouterr()
    assert f'{watermark_photos.PAGE_SIZE} rendered, 1 failed' in out.out
    assert 'Watermark failed' in out.err
    query.gt.assert_called_once_with('id', f'p{watermark_photos.PAGE_SIZE - 1}')
    query.eq.assert_called_with('event_id', EVENT)


def test_command_all_requires_an_event():
    with pytest.raises(CommandError, match='--all needs --event'):
        call_command('watermark_photos', '--all')


def test_command_all_for_one_event_rerenders_every_status():
    sb, query = command_sb([[]])
    with patch('apps.ai_photos.services.get_supabase_client', return_value=sb):
        call_command('watermark_photos', '--all', '--event', EVENT)
    query.in_.assert_not_called()


def test_command_recovers_interrupted_third_party_purge(capsys):
    row = {**ROW, 'owner_type': 'third_party', 'watermarked_path': f'{EVENT}/{PHOTO}.jpg'}
    sb, _ = command_sb([[row]])
    sb.storage.from_.return_value.download.side_effect = [
        RuntimeError('404 Object not found'),
        jpeg(300, 200),
    ]
    with patch('apps.ai_photos.services.get_supabase_client', return_value=sb):
        call_command('watermark_photos', '--pending')
    assert 'watermark_photos: 1 rendered, 0 failed' in capsys.readouterr().out
    assert sb.rpc.call_args.args[1] == {'p_photo_id': PHOTO, 'p_status': 'purged'}
