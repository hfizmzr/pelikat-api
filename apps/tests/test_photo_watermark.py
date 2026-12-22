"""Covers: FR-76, NFR07, NFR09 — Track 5 server-side watermarking (UC05, UC13).
Layers: Pillow render (real images), worker + views + command with Supabase mocked.

Every photo a runner sees is a watermarked derivative: the owner's name in
diagonal tiled text plus one link line (migration 104), downscaled, without EXIF. The worker reads bibs on the
clean original, stores the watermark BEFORE writing tags (a failure fails the
whole photo), and deletes third-party originals afterwards.
"""
from io import BytesIO
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np
import pytest
from django.core.management import CommandError, call_command
from PIL import Image, ImageChops, ImageFont
from rest_framework.test import APIRequestFactory

from apps.ai_photos import reader, services, views, watermark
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


# Same cases as printedLink in pelikat-web/tests/lib/photos.test.ts.
@pytest.mark.parametrize('url, expected', [
    ('https://wa.me/60123456789', 'wa.me/60123456789'),
    ('https://www.kk-photos.com/galleries/PBHM26/', 'kk-photos.com/galleries/PBHM26'),
    ('https://facebook.com/profile.php?id=123', 'facebook.com/profile.php?id=123'),
    ('https://wa.me/60123456789?text=' + 'x' * 60, 'wa.me/60123456789'),
    ('https://photos.example/' + 'a' * 60, 'photos.example/' + 'a' * 60),
    ('https://photos.example/' + 'a' * 100, 'photos.example'),
    ('https://' + 'h' * 120, 'h' * 100),
    ('', ''),
    (None, ''),
])
def test_link_text(url, expected):
    assert watermark.link_text(url) == expected


@pytest.mark.parametrize('size', [(1200, 800), (1365, 2048), (300, 600)])
def test_link_is_one_line_at_the_bottom_inside_the_frame(size):
    width, height = size
    url = 'https://photos.example/' + 'w' * 85
    without = Image.open(BytesIO(watermark.render_watermark(jpeg(*size), 'Org A').jpeg)).convert('RGB')
    linked = Image.open(BytesIO(watermark.render_watermark(jpeg(*size), 'Org A', url).jpeg)).convert('RGB')
    diff = ImageChops.difference(without, linked).convert('L').point(lambda v: 255 if v > 40 else 0)
    left, top, right, bottom = diff.getbbox()
    assert top > height * 0.9 and bottom < height
    assert left >= width * 0.03 and right <= width * 0.97
    assert abs((left + right) / 2 - width / 2) < width * 0.03


@pytest.mark.parametrize('avoid, at_top', [
    ([], False),
    ([(0.1, 0.3, 0.3, 0.5)], False),                              # bib mid-frame
    ([(0.4, 0.85, 0.6, 1.0)], True),                              # bib under the bottom line
    ([(0.0, 0.85, 0.05, 1.0)], False),                            # beside the line
    ([(0.49, 0.9, 0.51, 1.0), (0.3, 0.0, 0.7, 0.2)], False),      # both blocked: cover less
])
def test_link_moves_to_the_top_rather_than_cover_a_bib(avoid, at_top):
    args = (jpeg(1200, 800), 'Org A')
    plain = Image.open(BytesIO(watermark.render_watermark(*args).jpeg)).convert('L')
    linked = Image.open(BytesIO(watermark.render_watermark(*args, 'https://org.example', avoid=avoid).jpeg)).convert('L')
    _, top, _, bottom = ImageChops.difference(plain, linked).point(lambda v: 255 if v > 40 else 0).getbbox()
    assert (bottom < 80) if at_top else (top > 720)


def test_no_link_leaves_the_photo_as_before():
    assert watermark.render_watermark(jpeg(400, 300), 'Org A', None).jpeg == \
        watermark.render_watermark(jpeg(400, 300), 'Org A').jpeg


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


def test_bib_boxes_are_fractions_of_the_frame():
    result = {'width': 400, 'height': 200, 'detections': [{'box': [100, 150, 200, 200]}, {'bib_number': '7'}]}
    assert services.bib_boxes(result) == [(0.25, 0.75, 0.5, 1.0)]
    assert services.bib_boxes({'detections': [{'box': [1, 2, 3, 4]}]}) == []


def test_worker_keeps_the_link_off_detected_bibs():
    read = {'storage_path': 'x', 'width': 400, 'height': 300, 'image_bytes': jpeg(400, 300),
            'detections': [{'box': [100, 270, 200, 300], 'bib_number': None, 'status': 'discarded'}]}
    with patch('apps.ai_photos.services.render_watermark', wraps=watermark.render_watermark) as render:
        run(photo(), read=read)
    assert render.call_args.kwargs['avoid'] == [(0.25, 0.9, 0.5, 1.0)]


def test_reprocess_ignores_a_phone_number_read_from_the_printed_link():
    row = {**photo(owner_type='third_party', original=None, watermarked=f'{EVENT}/{PHOTO}.jpg'),
           'contact_url': 'https://wa.me/60123456789'}

    bottom, top = watermark.link_strips((1200, 800), 'wa.me/60123456789')
    middle = (bottom[0] + bottom[2]) // 2

    def read(bib, text_box, raw=None):
        return {'bib_number': bib, 'raw_text': raw or bib, 'text_box': text_box, 'box': [0, 0, 1200, 800],
                'status': 'auto', 'ocr_confidence': 0.99}

    detections = [read('123456', [middle, *bottom[1:]], '123456789'),               # the link itself
                  read('60123456', [top[0], top[1], middle, top[3]]),               # the link, printed at the top
                  read('2345', [middle, 300, middle + 90, 340]),                    # real bib, mid-frame
                  read('3456', [middle, 730, middle + 90, 795]),                    # real bib, larger than the link
                  read('4567', [20, bottom[1], 60, bottom[3]]),                     # real bib, beside the link
                  read('3063', [middle, *bottom[1:]]),                              # not in the link
                  read('234', [middle, *bottom[1:]]),                               # too short to be sure
                  read('5678', None)]                                               # position unknown
    result, sb, _ = run(row, read={'storage_path': 'x', 'width': 1200, 'height': 800, 'bib_number': '123456',
                                   'confidence': 0.99, 'status': 'auto', 'detections': detections})
    saved = sb.rpc.call_args_list[0].args[1]['p_rows']
    assert [r['bib_number'] for r in saved] == ['2345', '3456', '4567', '3063', '234', '5678']
    assert result['bib_number'] == '2345'


def test_photo_with_only_a_link_read_has_no_bib():
    strip = watermark.link_strips((1200, 800), 'wa.me/60123456789')[0]
    result = {'width': 1200, 'height': 800, 'bib_number': '123456', 'confidence': 0.99, 'status': 'auto',
              'detections': [{'bib_number': '123456', 'raw_text': '123456', 'text_box': list(strip)}]}
    services.drop_link_reads(result, {'owner_type': 'third_party', 'contact_url': 'https://wa.me/60123456789'})
    assert (result['detections'], result['bib_number'], result['confidence'], result['status']) == \
        ([], None, 0.0, 'discarded')


def test_text_box_is_mapped_back_to_the_photo():
    crop, ocr_input = np.zeros((40, 100, 3)), np.zeros((120, 300, 3))
    points = [[30, 60], [150, 60], [150, 90], [30, 90]]
    assert reader.text_box_in_frame(points, (200, 500, 300, 540), crop, ocr_input) == [210, 520, 250, 530]
    assert reader.text_box_in_frame([], (0, 0, 1, 1), crop, ocr_input) is None


def test_worker_prints_the_batch_link():
    with patch('apps.ai_photos.services.render_watermark', wraps=watermark.render_watermark) as render:
        run({**photo(), 'contact_url': 'https://org.example'})
        run(photo('pelikat'))
    assert [c.args[1:] for c in render.call_args_list] == [('Org A', 'https://org.example'), ('Org A', None)]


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
            'original_path': 'a.jpg', 'watermarked_path': None,
            'contact_url': None, 'event_slug': 'run-1a2b3c4d'}
    with patch('apps.ai_photos.services.process_photo',
               return_value={'outcome': 'no_bib', 'saved_tags': 1}) as process, \
         patch('apps.ai_photos.services.finish_queue_item'):
        services.run_queue_item(item, sb=MagicMock())
    assert process.call_args.kwargs['photo'] == {
        'photo_id': PHOTO, 'owner_type': 'pelikat', 'owner_name': 'Pelikat',
        'original_path': 'a.jpg', 'watermarked_path': None,
        'contact_url': None,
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


def test_command_rerender_keeps_each_photos_link():
    rows = [{**ROW, 'external_contact_url': 'https://org.example'},
            {**ROW, 'id': 'p2', 'owner_type': 'pelikat', 'external_contact_url': None}]
    sb, _ = command_sb([rows])
    found = {'width': 400, 'height': 200, 'detections': [{'box': [100, 160, 200, 200]}]}
    with patch('apps.ai_photos.services.get_supabase_client', return_value=sb), \
         patch('apps.ai_photos.services.read_bibs_from_bytes', return_value=found), \
         patch('apps.ai_photos.services.render_watermark', wraps=watermark.render_watermark) as render:
        call_command('watermark_photos', '--all', '--event', EVENT)
    assert [c.args[2] for c in render.call_args_list] == ['https://org.example', None]
    # Bibs are only looked up for a photo that gets a link.
    assert [c.kwargs['avoid'] for c in render.call_args_list] == [[(0.25, 0.8, 0.5, 1.0)], ()]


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
