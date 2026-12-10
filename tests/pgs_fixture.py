"""Write a small synthetic PGS (.sup) subtitle stream: rendered text, no real media needed."""
import struct

from PIL import Image, ImageDraw, ImageFont

W, H = 1280, 720


def _seg(kind, pts, data):
    return b"PG" + struct.pack(">IIBH", pts, 0, kind, len(data)) + data


def _rle(img):
    """PGS run-length encoding of a palette-index image."""
    out = bytearray()
    w, h = img.size
    px = img.load()
    for y in range(h):
        x = 0
        while x < w:
            c = px[x, y]
            n = 1
            while x + n < w and px[x + n, y] == c and n < 16383:
                n += 1
            if c == 0:
                out += bytes([0, n]) if n < 64 else bytes([0, 0x40 | (n >> 8), n & 0xFF])
            elif n < 3:
                out += bytes([c]) * n
            else:
                out += bytes([0, 0x80 | n, c]) if n < 64 else bytes([0, 0xC0 | (n >> 8), n & 0xFF, c])
            x += n
        out += b"\x00\x00"
    return bytes(out)


def _text_image(text):
    font = ImageFont.load_default(size=48)
    probe = ImageDraw.Draw(Image.new("L", (1, 1)))
    l, t, r, b = probe.textbbox((0, 0), text, font=font)
    img = Image.new("P", (r - l + 20, b - t + 20), 0)
    ImageDraw.Draw(img).text((10 - l, 10 - t), text, font=font, fill=1)
    return img


def display_set(n, pts, text):
    img = _text_image(text)
    w, h = img.size
    x, y = (W - w) // 2, H - h - 40
    pcs = struct.pack(">HHBHBBBB", W, H, 0x10, n, 0x80, 0, 0, 1) + struct.pack(">HBBHH", 0, 0, 0, x, y)
    wds = struct.pack(">BBHHHH", 1, 0, x, y, w, h)
    pds = struct.pack(">BB", 0, 0) + bytes([0, 16, 128, 128, 0]) + bytes([1, 235, 128, 128, 255])
    data = _rle(img)
    ods = struct.pack(">HBB", 0, 0, 0xC0) + (len(data) + 4).to_bytes(3, "big") + struct.pack(">HH", w, h) + data
    show = b"".join([_seg(0x16, pts, pcs), _seg(0x17, pts, wds), _seg(0x14, pts, pds),
                     _seg(0x15, pts, ods), _seg(0x80, pts, b"")])
    end = pts + 90_000 * 8 // 10
    clear = struct.pack(">HHBHBBBB", W, H, 0x10, n + 1, 0x00, 0, 0, 0)
    hide = b"".join([_seg(0x16, end, clear), _seg(0x17, end, wds), _seg(0x80, end, b"")])
    return show + hide


def write_sup(path, lines):
    with open(path, "wb") as f:
        for i, text in enumerate(lines):
            f.write(display_set(2 * i, 90_000 * (i + 1), text))
