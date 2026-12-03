"""QR codes for invite links, as PNG images (shown on the page and downloadable)."""
import io

import segno

DARK = "#14532D"   # theme forest green; dark-on-white scans reliably


def qr_png_data_uri(url):
    """The QR as a data: URI, so an <img> tag can show it without saving a file."""
    return segno.make_qr(url, error="m").png_data_uri(scale=8, border=4, dark=DARK, light="#ffffff")


def qr_png(url):
    """The QR as PNG bytes, for the Download button."""
    buf = io.BytesIO()
    segno.make_qr(url, error="m").save(buf, kind="png", scale=10, border=4, dark=DARK, light="#ffffff")
    return buf.getvalue()