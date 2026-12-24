"""
umm.core.pdf - documents for the printer agent (umm_printer)
============================================================
What kind of document some bytes are, and a plain PDF made of text or of a
JPEG or PNG picture, with nothing but the standard library.
"""

from __future__ import annotations

import struct
import textwrap
import zlib
from typing import List, Tuple

A4 = (595, 842)                       # points: 1/72 inch
LETTER = (612, 792)
MARGIN = 54
FONT, LEADING = 10, 12                # Courier: every character is 0.6 of its size

KINDS = {'pdf': '.pdf', 'jpeg': '.jpg', 'png': '.png', 'text': '.txt'}


def kind_of(data: bytes) -> str:
    """pdf, jpeg, png or text; '' for anything else (a Word file, say)."""
    if b'%PDF-' in data[:1024]:
        return 'pdf'
    if data[:3] == b'\xff\xd8\xff':
        return 'jpeg'
    if data[:8] == b'\x89PNG\r\n\x1a\n':
        return 'png'
    if data[:2] == b'%!':             # PostScript is a program: not printed
        return ''
    try:
        text = data.decode('utf-8')
    except UnicodeDecodeError:
        return ''
    return '' if any(ord(c) < 32 and c not in '\t\n\r\f\b' for c in text) else 'text'


def _file(objects: List[bytes]) -> bytes:
    """A PDF of these objects (1, 2, ...); the first is its catalogue."""
    out, at = bytearray(b'%PDF-1.4\n%\xe2\xe3\xcf\xd3\n'), []
    for n, body in enumerate(objects, 1):
        at.append(len(out))
        out += b'%d 0 obj\n' % n + body + b'\nendobj\n'
    start = len(out)
    out += b'xref\n0 %d\n0000000000 65535 f \n' % (len(objects) + 1)
    for a in at:
        out += b'%010d 00000 n \n' % a
    out += b'trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n' % (len(objects) + 1, start)
    return bytes(out)


def _stream(data: bytes, extra: bytes = b'') -> bytes:
    return b'<< /Length %d %s>>\nstream\n' % (len(data), extra) + data + b'\nendstream'


def text_pdf(text: str, page: Tuple[int, int] = A4) -> bytes:
    """Text as a PDF, in Courier.  A form feed starts a new page.  Letters
    outside Western European become ?, as the built-in fonts lack them."""
    width, height = page
    across = int((width - 2 * MARGIN) / (FONT * 0.6))
    down = int((height - 2 * MARGIN) / LEADING)
    pages: List[List[str]] = []
    for part in text.replace('\r\n', '\n').replace('\r', '\n').rstrip('\n').split('\f'):
        lines: List[str] = []
        for line in part.split('\n'):
            line = line.replace('\b', '').expandtabs(8)
            lines += textwrap.wrap(line, across, drop_whitespace=False,
                                   replace_whitespace=False) or ['']
        pages += [lines[i:i + down] for i in range(0, len(lines), down)] or [[]]
    objects = [b'<< /Type /Catalog /Pages 2 0 R >>', b'',
               b'<< /Type /Font /Subtype /Type1 /BaseFont /Courier /Encoding /WinAnsiEncoding >>']
    kids = []
    for lines in pages:
        body = [b'BT /F1 %d Tf %d TL %d %d Td' % (FONT, LEADING, MARGIN, height - MARGIN - FONT)]
        for line in lines:
            raw = line.encode('cp1252', 'replace')
            for c in (b'\\', b'(', b')'):
                raw = raw.replace(c, b'\\' + c)
            body.append(b'(' + raw + b") '")
        body.append(b'ET')
        # ' moves down before it shows a line: start one line higher
        body[0] = body[0].replace(b' Td', b' Td 0 %d Td' % LEADING)
        objects.append(b'<< /Type /Page /Parent 2 0 R /MediaBox [0 0 %d %d] /Contents %d 0 R '
                       b'/Resources << /Font << /F1 3 0 R >> >> >>' % (width, height, len(objects) + 2))
        kids.append(len(objects))
        objects.append(_stream(b'\n'.join(body)))
    objects[1] = b'<< /Type /Pages /Count %d /Kids [%s] >>' % (
        len(kids), b' '.join(b'%d 0 R' % k for k in kids))
    return _file(objects)


def _jpeg(data: bytes) -> Tuple[int, int, bytes, bytes]:
    i = 2
    while i + 9 < len(data):
        if data[i] != 0xFF:
            i += 1
            continue
        m = data[i + 1]
        if m == 0xFF or m == 0x01 or 0xD0 <= m <= 0xD8:
            i += 1 if m == 0xFF else 2
            continue
        if 0xC0 <= m <= 0xCF and m not in (0xC4, 0xC8, 0xCC):
            h, w, n = struct.unpack('!HHB', data[i + 5:i + 10])
            space = {1: b'/DeviceGray', 3: b'/DeviceRGB', 4: b'/DeviceCMYK'}.get(n)
            if not space or not w or not h:
                break
            extra = b'/Decode [1 0 1 0 1 0 1 0] ' if n == 4 else b''
            return w, h, data, b'/ColorSpace %s /BitsPerComponent 8 /Filter /DCTDecode %s' % (space, extra)
        i += 2 + struct.unpack('!H', data[i + 2:i + 4])[0]
    raise ValueError('the JPEG picture cannot be read')


def _png(data: bytes) -> Tuple[int, int, bytes, bytes]:
    i, head, palette, idat = 8, None, b'', []
    while i + 8 <= len(data):
        n, tag = struct.unpack('!I4s', data[i:i + 8])
        body = data[i + 8:i + 8 + n]
        i += 12 + n
        if tag == b'IHDR':
            head = struct.unpack('!IIBBBBB', body)
        elif tag == b'PLTE':
            palette = body
        elif tag == b'IDAT':
            idat.append(body)
    if not head or not idat:
        raise ValueError('the PNG picture cannot be read')
    w, h, bits, colour, _c, _f, interlaced = head
    if interlaced:
        raise ValueError('an interlaced PNG cannot be made into a PDF: save it as a JPEG')
    pixels = b''.join(idat)
    if colour in (4, 6):              # with transparency: laid on white
        if bits != 8:
            raise ValueError('a 16-bit PNG with transparency cannot be made into a PDF: '
                             'save it as a JPEG')
        pixels, colour = _flatten(pixels, w, h, 2 if colour == 4 else 4)
    if colour == 3:
        space = b'[/Indexed /DeviceRGB %d <%s>]' % (len(palette) // 3 - 1, palette.hex().encode())
        colours = 1
    else:
        colours = 3 if colour == 2 else 1
        space = b'/DeviceRGB' if colours == 3 else b'/DeviceGray'
    return w, h, pixels, (b'/ColorSpace %s /BitsPerComponent %d /Filter /FlateDecode /DecodeParms '
                          b'<< /Predictor 15 /Colors %d /BitsPerComponent %d /Columns %d >> '
                          % (space, bits, colours, bits, w))


def _flatten(pixels: bytes, w: int, h: int, n: int) -> Tuple[bytes, int]:
    """8-bit grey+alpha (n 2) or RGB+alpha (n 4) pixels on white, compressed
    again as PNG rows, and their new colour type."""
    size = w * n
    if w * h > 40_000_000:
        raise ValueError('the PNG picture is too large')
    raw = zlib.decompressobj().decompress(pixels, (size + 1) * h)
    if len(raw) < (size + 1) * h:
        raise ValueError('the PNG picture is cut short')
    out, before = bytearray(), bytearray(size)
    for y in range(h):
        kind = raw[y * (size + 1)]
        row = bytearray(raw[y * (size + 1) + 1:(y + 1) * (size + 1)])
        if kind == 1:
            for x in range(n, size):
                row[x] = (row[x] + row[x - n]) & 255
        elif kind == 2:
            for x in range(size):
                row[x] = (row[x] + before[x]) & 255
        elif kind == 3:
            for x in range(size):
                row[x] = (row[x] + ((row[x - n] if x >= n else 0) + before[x]) // 2) & 255
        elif kind == 4:
            for x in range(size):
                a, b, c = (row[x - n] if x >= n else 0), before[x], (before[x - n] if x >= n else 0)
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                row[x] = (row[x] + (a if pa <= pb and pa <= pc else b if pb <= pc else c)) & 255
        before = row
        out.append(0)
        for x in range(0, size, n):
            alpha = row[x + n - 1]
            for v in row[x:x + n - 1]:
                out.append(v if alpha == 255 else (v * alpha + 255 * (255 - alpha)) // 255)
    return zlib.compress(bytes(out)), 0 if n == 2 else 2


def picture_pdf(data: bytes, kind: str, page: Tuple[int, int] = A4) -> bytes:
    """A JPEG or PNG picture as a one-page PDF, as large as fits (turned
    page for a wide one), never larger than 72 dots an inch makes it."""
    w, h, body, extra = _jpeg(data) if kind == 'jpeg' else _png(data)
    width, height = page if h >= w else (page[1], page[0])
    scale = min((width - 2 * MARGIN) / w, (height - 2 * MARGIN) / h, 1.0)
    pw, ph = w * scale, h * scale
    draw = b'q %.2f 0 0 %.2f %.2f %.2f cm /P Do Q' % (pw, ph, (width - pw) / 2, (height - ph) / 2)
    return _file([
        b'<< /Type /Catalog /Pages 2 0 R >>', b'<< /Type /Pages /Count 1 /Kids [3 0 R] >>',
        b'<< /Type /Page /Parent 2 0 R /MediaBox [0 0 %d %d] /Contents 4 0 R '
        b'/Resources << /XObject << /P 5 0 R >> >> >>' % (width, height),
        _stream(draw),
        _stream(body, b'/Type /XObject /Subtype /Image /Width %d /Height %d %s' % (w, h, extra))])


def as_pdf(data: bytes, page: Tuple[int, int] = A4) -> bytes:
    """The document as a PDF; ValueError says why it cannot be."""
    kind = kind_of(data)
    if kind == 'pdf':
        return data
    if kind == 'text':
        return text_pdf(data.decode('utf-8'), page)
    if kind:
        return picture_pdf(data, kind, page)
    raise ValueError(NOT_PRINTABLE)


NOT_PRINTABLE = ('not a PDF, a JPEG or PNG picture, or plain text: save it as a PDF first')
