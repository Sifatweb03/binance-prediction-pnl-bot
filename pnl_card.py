"""Binance Prediction share-card copy (landscape 1600x920) via Pillow.

Direct copy of Binance's own Prediction share card: pure-black background
with faint rotated-diamond watermark shapes, yellow diamond logo +
"BINANCE", white bold title, dark pill with a green Won / red Loss tag,
large green/red total + gray USDT, ROI pill with arrow, dotted separator,
Total Cost / Total Claim columns, and a real QR code in a white rounded
square on the right (encodes https://www.binance.com).

Works for any selection: all pairs or one specific pair, x 1d/7d/30d/all.
Per-pair breakdown lives in the Telegram text message, not on the card.
"""
import io
import os
import re
from datetime import datetime
from zoneinfo import ZoneInfo

import qrcode
from PIL import Image, ImageDraw, ImageFont

W, H = 1600, 920
M = 64                       # side margin (reference ~40/970)
BG = (0, 0, 0)
GREEN = (14, 203, 129)       # Binance green
GREEN_DARK = (8, 54, 40)     # Won tag background
RED = (246, 70, 93)          # Binance red
RED_DARK = (64, 18, 28)      # Loss tag background
GOLD = (240, 185, 11)        # Binance yellow
WHITE = (255, 255, 255)
GRAY = (146, 154, 165)       # secondary gray (USDT / labels)
PILL_BORDER = (52, 56, 62)
QR_URL = "https://www.binance.com"

_RANGE_TITLE = {"1d": "Today", "7d": "Last 7 Days",
                "30d": "Last 30 Days", "all": "All Time"}
_ASSET_FULL = {"BTC": "Bitcoin", "ETH": "Ethereum", "SOL": "Solana",
               "BNB": "BNB", "XRP": "XRP", "DOGE": "Dogecoin",
               "NVDA": "NVIDIA", "AAPL": "Apple", "TSLA": "Tesla",
               "MSFT": "Microsoft", "AMZN": "Amazon", "META": "Meta",
               "GOOGL": "Alphabet", "SPX": "S&P 500", "GOLD": "Gold",
               "XAU": "Gold"}

_FONT_DIRS = ["/usr/share/fonts/truetype/noto", "/usr/share/fonts/truetype/dejavu",
              "/usr/share/fonts/truetype/liberation"]
_BOLD = ["NotoSans-Bold.ttf", "DejaVuSans-Bold.ttf", "LiberationSans-Bold.ttf"]
_SEMI = ["NotoSans-SemiBold.ttf", "NotoSans-Bold.ttf", "DejaVuSans-Bold.ttf"]
_MED = ["NotoSans-Medium.ttf", "NotoSans-Regular.ttf", "DejaVuSans.ttf"]
_REG = ["NotoSans-Regular.ttf", "DejaVuSans.ttf", "LiberationSans-Regular.ttf"]


def _font(names, size):
    for d in _FONT_DIRS:
        for n in names:
            path = os.path.join(d, n)
            if os.path.exists(path):
                return ImageFont.truetype(path, size)
    return ImageFont.load_default()


def _fit_font(draw, text, names, size, max_w):
    while size > 30 and draw.textlength(text, font=_font(names, size)) > max_w:
        size -= 4
    return _font(names, size)


def _diamond(draw, cx, cy, r, fill):
    draw.polygon([(cx, cy - r), (cx + r, cy), (cx, cy + r), (cx - r, cy)],
                 fill=fill)


def _binance_mark(draw, x, y, size=56):
    """Geometric yellow diamond mark in the spirit of the Binance logo."""
    c, cy = x + size / 2, y + size / 2
    _diamond(draw, c, cy, size * 0.23, GOLD)
    off, r = size * 0.38, size * 0.16
    for dx, dy in ((0, -off), (0, off), (-off, 0), (off, 0)):
        _diamond(draw, c + dx, cy + dy, r, GOLD)
    # Corner chevrons like the original mark (small L-shaped accents).
    a, b = size * 0.30, size * 0.46
    for sx, sy in ((-1, -1), (1, -1), (-1, 1), (1, 1)):
        draw.polygon([(c + sx * a, cy + sy * b), (c + sx * b, cy + sy * b),
                      (c + sx * b, cy + sy * a),
                      (c + sx * (b - size * 0.13), cy + sy * (b - size * 0.13))],
                     fill=GOLD)


def _watermark(draw):
    """Faint dark-gray rotated diamonds scattered like the reference."""
    shapes = [  # (cx, cy, radius, shade)
        (820, -60, 300, 15), (1240, 40, 260, 12), (1560, -40, 300, 13),
        (1010, 300, 190, 10), (1420, 330, 210, 9), (620, 210, 130, 9),
        (760, 560, 260, 9), (1130, 640, 300, 10), (1520, 700, 240, 9),
        (420, 820, 220, 9), (900, 900, 260, 9), (1280, 920, 200, 9),
    ]
    for cx, cy, r, shade in shapes:
        _diamond(draw, cx, cy, r, (shade, shade + 2, shade + 4))


def _title(summary):
    rng = _RANGE_TITLE.get(summary.get("range", "7d"), "Last 7 Days")
    if summary.get("range") == "1d" and summary.get("period_start_ms"):
        day = datetime.fromtimestamp(
            summary["period_start_ms"] / 1000, ZoneInfo("Asia/Dhaka"))
        rng = f"Today, {day.strftime('%B')} {day.day}"
    pair = summary.get("pair")
    if not pair:
        return f"Prediction PnL - {rng}"
    asset = pair.split()[0].upper()
    full = _ASSET_FULL.get(asset, asset.title())
    if "Up/Down" in pair:
        return f"{full} Up or Down - {rng}"
    return f"{pair} - {rng}"


def _pill_left(summary):
    pair = summary.get("pair")
    if not pair:
        return "All Pairs"
    return re.sub(r"\s*Up/Down$", "", pair)          # e.g. "BTC 15m"


def _arrow(draw, x, y, size, up, color):
    """Draw a diagonal arrow (↗ / ↘) with lines; font glyphs are unreliable."""
    if up:
        draw.line([x, y + size, x + size, y], fill=color, width=6)
        draw.line([x + size * 0.35, y, x + size, y], fill=color, width=6)
        draw.line([x + size, y, x + size, y + size * 0.65], fill=color, width=6)
    else:
        draw.line([x, y, x + size, y + size], fill=color, width=6)
        draw.line([x + size * 0.35, y + size, x + size, y + size],
                  fill=color, width=6)
        draw.line([x + size, y + size * 0.35, x + size, y + size],
                  fill=color, width=6)


def _qr_image(px):
    qr = qrcode.QRCode(border=0, error_correction=qrcode.constants.ERROR_CORRECT_M)
    qr.add_data(QR_URL)
    qr.make(fit=True)
    return qr.make_image(fill_color="black", back_color="white").convert("RGB") \
             .resize((px, px), Image.NEAREST)


def render_card(summary, demo=False):
    """summary from pnl.aggregate() (pair=None or a specific pair).

    Returns PNG bytes, landscape 1600x920, Binance Prediction card style.
    """
    img = Image.new("RGB", (W, H), BG)
    d = ImageDraw.Draw(img)
    _watermark(d)

    total = summary["total"]
    wins, losses, count = summary["wins"], summary["losses"], summary["count"]
    positive = total >= 0
    accent = GREEN if positive else RED
    roi = float(total / summary["cost"] * 100) if summary["cost"] > 0 else 0.0

    # --- Logo row: yellow mark + BINANCE ---------------------------------
    _binance_mark(d, M, 56, 56)
    d.text((M + 76, 60), "BINANCE", font=_font(_BOLD, 46), fill=GOLD)
    if demo:
        tag, f = "DEMO", _font(_BOLD, 24)
        tw = d.textlength(tag, font=f)
        d.rounded_rectangle([W - M - tw - 36, 62, W - M, 112], radius=25,
                            fill=(58, 45, 8))
        d.text((W - M - tw - 18, 73), tag, font=f, fill=GOLD)

    # --- Title ------------------------------------------------------------
    title = _title(summary)
    d.text((M, 158), title,
           font=_fit_font(d, title, _SEMI, 56, W - 2 * M), fill=WHITE)

    # --- Pill: pair / All Pairs + Won|Loss tag ----------------------------
    left = _pill_left(summary)
    if count == 0:
        tag_text, tag_bg, tag_fg = "No Trades", (38, 40, 44), GRAY
    elif positive:
        tag_text = f"Won {wins}W-{losses}L"
        tag_bg, tag_fg = GREEN_DARK, GREEN
    else:
        tag_text = f"Loss {wins}W-{losses}L"
        tag_bg, tag_fg = RED_DARK, RED
    f_left, f_tag = _font(_MED, 38), _font(_SEMI, 34)
    lw = d.textlength(left, font=f_left)
    tw = d.textlength(tag_text, font=f_tag)
    pill_y, pill_h = 248, 76
    pill_w = 28 + lw + 30 + tw + 36 + 24
    d.rounded_rectangle([M, pill_y, M + pill_w, pill_y + pill_h], radius=16,
                        fill=(10, 11, 13), outline=PILL_BORDER, width=3)
    d.text((M + 28, pill_y + 16), left, font=f_left, fill=WHITE)
    tag_x = M + 28 + lw + 30
    d.rounded_rectangle([tag_x, pill_y + 13, tag_x + tw + 36, pill_y + pill_h - 13],
                        radius=10, fill=tag_bg)
    d.text((tag_x + 18, pill_y + 20), tag_text, font=f_tag, fill=tag_fg)

    # --- Large total + USDT ------------------------------------------------
    total_text = f"{'+' if total > 0 else ('-' if total < 0 else '')}" \
                 f"{abs(total):,.2f}"
    f_total = _fit_font(d, total_text, _SEMI, 104, 760)
    d.text((M, 412), total_text, font=f_total, fill=accent)
    total_w = d.textlength(total_text, font=f_total)
    d.text((M + total_w + 20, 412 + 52), "USDT", font=_font(_MED, 40), fill=GRAY)

    # --- ROI pill ----------------------------------------------------------
    roi_text = f"{roi:+.2f}%"
    f_roi = _font(_SEMI, 38)
    rw = d.textlength(roi_text, font=f_roi)
    roi_y, roi_h = 548, 66
    roi_w = 24 + 30 + 14 + rw + 26
    d.rounded_rectangle([M, roi_y, M + roi_w, roi_y + roi_h], radius=12,
                        fill=accent)
    ink = (4, 20, 14) if positive else WHITE
    _arrow(d, M + 24, roi_y + 18, 30, up=positive, color=ink)
    d.text((M + 24 + 30 + 14, roi_y + 12), roi_text, font=f_roi, fill=ink)

    # --- Dotted separator --------------------------------------------------
    dot_y = 672
    x = M
    while x < M + 580:
        d.ellipse([x, dot_y, x + 5, dot_y + 5], fill=(90, 96, 104))
        x += 22

    # --- Bottom columns: Total Cost / Total Claim --------------------------
    cols = [("Total Cost", f"${summary['cost']:,.2f}"),
            ("Total Claim", f"${summary.get('claim', 0):,.2f}")]
    for i, (label, value) in enumerate(cols):
        cx = M + i * 340
        d.text((cx, 716), label, font=_font(_REG, 36), fill=GRAY)
        d.text((cx, 766), value,
               font=_fit_font(d, value, _SEMI, 46, 320), fill=WHITE)

    # --- QR in white rounded square, lower right ---------------------------
    qr_size, qr_pad = 366, 30
    qr_x, qr_y = W - M - qr_size, H - 84 - qr_size
    d.rounded_rectangle([qr_x, qr_y, qr_x + qr_size, qr_y + qr_size],
                        radius=28, fill=WHITE)
    img.paste(_qr_image(qr_size - 2 * qr_pad), (qr_x + qr_pad, qr_y + qr_pad))

    # --- Rounded corners (transparent) like the reference ------------------
    mask = Image.new("L", (W, H), 0)
    ImageDraw.Draw(mask).rounded_rectangle([0, 0, W, H], radius=40, fill=255)
    out = Image.new("RGBA", (W, H), (0, 0, 0, 9))
    out.paste(img, (0, 0))
    out.putalpha(mask)

    buf = io.BytesIO()
    out.save(buf, "PNG")
    return buf.getvalue()
