"""
Server-side photo watermarking (Track 5, FR-76).

Every race photo a runner sees is a derivative rendered here: the owner's
name ("Pelikat", the organizer's name or the photographer's) as diagonal,
tiled text over the whole frame, plus the link entered at upload, if any, as
one line at the bottom (or the top when a bib is in the way). No logo.
The clean original never leaves the private race-photos bucket except through
a paid HD unlock.

The derivative is also a preview: downscaled to 2048 px on the long edge,
JPEG q82, with no EXIF (drops GPS and camera serials).
"""

import math
import re
from dataclasses import dataclass
from io import BytesIO

from PIL import Image, ImageDraw, ImageFont, ImageOps, UnidentifiedImageError

MAX_LONG_EDGE = 2048
JPEG_QUALITY = 82
ANGLE_DEGREES = 30
# Refuse decompression bombs well before Pillow's own warning threshold.
MAX_SOURCE_PIXELS = 80_000_000
TEXT_FILL = (255, 255, 255, 40)      # ~16% white
STROKE_FILL = (0, 0, 0, 28)          # thin dark edge so the text shows on light shots
MAX_TEXT_LENGTH = 60
# The link line has to be typed by hand from a shared photo, so it is far more
# opaque than the tiles and never wider than the frame.
LINK_FILL = (255, 255, 255, 215)
LINK_STROKE_FILL = (0, 0, 0, 130)
# Past the first a link loses its query, past the second its path too.
MAX_LINK_WITH_QUERY = 60
MAX_LINK_LENGTH = 100
LINK_MAX_WIDTH_RATIO = 0.9

_FONT_PATH = '/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf'


@dataclass(frozen=True)
class Watermarked:
    jpeg: bytes
    width: int
    height: int


def watermark_text(owner_name: str | None) -> str:
    """Owner name on one line, trimmed; 'Pelikat' when empty."""
    text = ' '.join((owner_name or '').split())[:MAX_TEXT_LENGTH]
    return text or 'Pelikat'


def link_text(url: str | None) -> str:
    """
    The link as printed: no https://, www. or trailing slash. A long link
    loses its query first and only a very long one its path, so what is left
    can still be typed and still opens the right page.
    pelikat-web mirrors this in src/lib/photos.ts (printedLink) for the preview.
    """
    text = re.sub(r'^https?://(www\.)?', '', (url or '').strip(), flags=re.IGNORECASE).rstrip('/')
    if len(text) > MAX_LINK_WITH_QUERY:
        text = re.split(r'[?#]', text, maxsplit=1)[0].rstrip('/')
    if len(text) > MAX_LINK_LENGTH:
        text = text.split('/', 1)[0]
    return text[:MAX_LINK_LENGTH]


def _font(size: int):
    try:
        return ImageFont.truetype(_FONT_PATH, size)
    except OSError:
        try:
            return ImageFont.load_default(size)
        except TypeError:  # Pillow < 10.1 has no sized default font
            return ImageFont.load_default()


def _open(image_bytes: bytes, max_long_edge: int) -> Image.Image:
    if not image_bytes:
        raise ValueError('Could not decode image: empty file')
    try:
        image = Image.open(BytesIO(image_bytes))
        width, height = image.size
        if width * height > MAX_SOURCE_PIXELS:
            raise ValueError(f'Image too large to watermark: {width}x{height}')
        # JPEG only: decode at 1/2, 1/4 or 1/8 scale when that is still at
        # least the preview size (much faster than a full decode + resize).
        scale = min(1.0, max_long_edge / max(width, height))
        image.draft('RGB', (math.ceil(width * scale), math.ceil(height * scale)))
        image.load()
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as exc:
        raise ValueError(f'Could not decode image: {exc}') from exc
    return image


def _stamp(text: str, font_size: int, fill=TEXT_FILL, stroke_fill=STROKE_FILL) -> Image.Image:
    """One line of outlined text on a transparent background, cropped to fit."""
    font = _font(font_size)
    stroke = max(1, font_size // 24)
    probe = ImageDraw.Draw(Image.new('RGBA', (1, 1)))
    left, top, right, bottom = probe.textbbox((0, 0), text, font=font, stroke_width=stroke)
    pad = stroke + 2
    stamp = Image.new('RGBA', (right - left + 2 * pad, bottom - top + 2 * pad), (0, 0, 0, 0))
    ImageDraw.Draw(stamp).text((pad - left, pad - top), text, font=font, fill=fill,
                               stroke_width=stroke, stroke_fill=stroke_fill)
    return stamp


def _tile_layer(width: int, height: int, text: str) -> Image.Image:
    """
    Transparent layer with the text repeated on a grid tilted by
    ANGLE_DEGREES. Odd rows shift by half a tile, so no diagonal strip of
    the photo is left clean. The text is rasterised once and pasted, which
    keeps a 2048 px frame well under 0.1 s.
    """
    font_size = max(14, round(max(width, height) / 22))
    flat = _stamp(text, font_size)
    tile_w = flat.width + max(int(font_size * 1.5), int(flat.width * 0.3))
    tile_h = int(flat.height * 2.4) + 1
    # Rotate premultiplied (RGBa): straight-alpha interpolation would blend
    # the transparent black around the glyphs into their edges.
    stamp = (flat.convert('RGBa')
             .rotate(ANGLE_DEGREES, resample=Image.Resampling.BICUBIC, expand=True)
             .convert('RGBA'))

    angle = math.radians(ANGLE_DEGREES)
    ux, uy = math.cos(angle), -math.sin(angle)   # along the text (up and to the right)
    vx, vy = math.sin(angle), math.cos(angle)    # across rows
    cx, cy = width / 2, height / 2
    reach = math.hypot(width, height) / 2 + max(stamp.width, stamp.height)

    layer = Image.new('RGBA', (width, height), (0, 0, 0, 0))
    rows = math.ceil(reach / tile_h)
    cols = math.ceil(reach / tile_w) + 1
    for j in range(-rows, rows + 1):
        shift = tile_w / 2 if j % 2 else 0
        for i in range(-cols, cols + 1):
            s, t = i * tile_w + shift, j * tile_h
            x = round(cx + s * ux + t * vx - stamp.width / 2)
            y = round(cy + s * uy + t * vy - stamp.height / 2)
            _composite_clipped(layer, stamp, x, y)
    return layer


def _composite_clipped(layer: Image.Image, stamp: Image.Image, x: int, y: int) -> None:
    """
    alpha_composite the stamp at (x, y), clipped to the layer. (paste() with
    the stamp as its own mask would square its alpha; alpha_composite
    needs a destination inside the layer.)
    """
    left, top = max(0, -x), max(0, -y)
    right = min(stamp.width, layer.width - x)
    bottom = min(stamp.height, layer.height - y)
    if right <= left or bottom <= top:
        return
    layer.alpha_composite(stamp, dest=(x + left, y + top), source=(left, top, right, bottom))


def _link_line(size: tuple[int, int], text: str) -> tuple[Image.Image, int, tuple[int, int]]:
    """The link as one centred line that fits the frame: image, x, (bottom y, top y)."""
    width, height = size
    font_size = max(12, round(max(size) / 52))
    line = _stamp(text, font_size, LINK_FILL, LINK_STROKE_FILL)
    limit = max(1, int(width * LINK_MAX_WIDTH_RATIO))
    if line.width > limit:
        font_size = max(1, int(font_size * limit / line.width))
        line = _stamp(text, font_size, LINK_FILL, LINK_STROKE_FILL)
    margin = round(font_size * 0.8)
    return line, (width - line.width) // 2, (height - line.height - margin, margin)


def link_strips(size: tuple[int, int], text: str) -> list[tuple[int, int, int, int]]:
    """The two places (x1, y1, x2, y2) a watermarked copy of this size can have its link."""
    if not text:
        return []
    line, x, ys = _link_line(size, text)
    return [(x, y, x + line.width, y + line.height) for y in ys]


def _draw_link(layer: Image.Image, text: str, avoid) -> None:
    """
    Draws the link at the bottom, or at the top when that covers less of the
    `avoid` boxes: a covered bib can't be read by runners, nor by a later
    reprocess of this copy.
    """
    line, x, ys = _link_line(layer.size, text)

    def covered(y: int) -> float:
        return sum(max(0, min(x + line.width, x2 * layer.width) - max(x, x1 * layer.width))
                   * max(0, min(y + line.height, y2 * layer.height) - max(y, y1 * layer.height))
                   for x1, y1, x2, y2 in avoid)

    y = min(ys, key=covered)
    _composite_clipped(layer, line, x, y)


def render_watermark(image_bytes: bytes, owner_name: str | None, link_url: str | None = None,
                     *, avoid=(), max_long_edge: int = MAX_LONG_EDGE) -> Watermarked:
    """
    Decode, orient (EXIF), downscale and watermark one photo. Without a
    link_url only the owner's name is drawn. `avoid` lists bib boxes as
    (x1, y1, x2, y2) fractions of the frame for the link line to stay clear of.
    Raises ValueError for anything that isn't a readable image.
    """
    image = _open(image_bytes, max_long_edge)
    # Shrink first: orienting and converting a full 24 MP frame costs more
    # than the whole watermark.
    image.thumbnail((max_long_edge, max_long_edge), Image.Resampling.LANCZOS)
    image = ImageOps.exif_transpose(image).convert('RGB')
    width, height = image.size

    layer = _tile_layer(width, height, watermark_text(owner_name))
    link = link_text(link_url)
    if link:
        _draw_link(layer, link, avoid)
    composed = Image.alpha_composite(image.convert('RGBA'), layer)

    out = BytesIO()
    # No exif= argument: the derivative carries no metadata at all.
    composed.convert('RGB').save(out, 'JPEG', quality=JPEG_QUALITY, progressive=True)
    return Watermarked(out.getvalue(), width, height)
