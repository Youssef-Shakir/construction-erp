"""
The company's own logo as the app's logo and icons.

The logo uploaded in company settings is shown in the sidebar and on the
login page, and is turned into square PNGs for the browser tab (favicon),
the iPhone home screen (apple-touch-icon) and the installed app (PWA
manifest). Without a logo the bundled icons in static/pwa/ are used.

Icon URLs carry ?v=<version> (from the logo's file name), so a new upload
shows up at once while browsers can cache each version for a long time.
"""
import hashlib
import logging
from io import BytesIO

from django.core.cache import cache

from .money import company_snapshot

logger = logging.getLogger(__name__)

DEFAULT_NAME = 'نظام المحاسبة'

# size -> bundled fallback in static/
ICON_SIZES = {
    32: 'pwa/favicon-32.png',
    180: 'pwa/apple-touch-icon.png',
    192: 'pwa/icon-192.png',
    512: 'pwa/icon-512.png',
}


def brand():
    """What templates need: {'name', 'has_logo', 'version'}."""
    snap = company_snapshot()
    logo = snap.get('logo') or ''
    return {
        'name': snap.get('name') or DEFAULT_NAME,
        'has_logo': bool(logo),
        'version': hashlib.sha1(logo.encode()).hexdigest()[:10] if logo else 'default',
    }


def square_png(data, size, padding=0.08):
    """
    The logo centred on a white square of size x size (keeps its proportions,
    a small margin so it is not cut off by rounded icon masks).
    """
    from PIL import Image, ImageOps

    with Image.open(BytesIO(data)) as img:
        img = ImageOps.exif_transpose(img)
        img = img.convert('RGBA')
        inner = max(1, round(size * (1 - 2 * padding)))
        img.thumbnail((inner, inner), Image.LANCZOS)
        canvas = Image.new('RGBA', (size, size), (255, 255, 255, 255))
        canvas.paste(img, ((size - img.width) // 2, (size - img.height) // 2), img)
        out = BytesIO()
        canvas.convert('RGB').save(out, 'PNG', optimize=True)
        return out.getvalue()


def icon_png(size):
    """PNG bytes of the company logo at this size, or None (no/unreadable logo)."""
    info = brand()
    if not info['has_logo']:
        return None
    key = f"brand-icon:{info['version']}:{size}"
    png = cache.get(key)
    if png is not None:
        return png or None
    png = b''
    try:
        from .models import CompanySettings
        logo = CompanySettings.get_settings().logo
        with logo.open('rb') as fh:
            png = square_png(fh.read(), size)
    except Exception:
        logger.warning('Company logo could not be turned into a %spx icon', size, exc_info=True)
    cache.set(key, png, 24 * 3600)  # b'' remembers a failure, so we don't retry every request
    return png or None
