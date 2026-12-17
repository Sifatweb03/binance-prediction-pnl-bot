"""Binance Prediction share-card copy (landscape 1600x920) via Pillow.

Direct copy of Binance's own Prediction share card: pure-black background
with faint rotated-diamond watermark shapes, yellow diamond logo +
"BINANCE", white bold title, dark pill with a green Won / red Loss tag,
large green/red total + gray USDT, ROI pill with arrow, dotted separator,
Total Cost / Total Claim columns. No QR code, no footer text.

Always ALL PAIRS combined for the selected range (1d/7d/30d/all);
no pair name anywhere on the card, no footer text under the columns.
Per-pair breakdown lives in the app/PnL tab, not on the card.

render_bot_card() reuses the same clean style for Bot Trade results
(bot ledger only, paper/live never mixed): title "Bot Trade PnL -
<date range>", pill "LIVE · Won 3W-1L" / "PAPER · ...", bottom
columns Total Staked / Total Return.
"""
import io
import os
from datetime import datetime
from zoneinfo import ZoneInfo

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

_RANGE_TITLE = {"1d": "Today", "7d": "Last 7 Days",
                "30d": "Last 30 Days", "all": "All Time"}
_ASSET_FULL = {"BTC": "Bitcoin", "ETH": "Ethereum", "SOL": "Solana",
               "BNB": "BNB", "XRP": "XRP", "DOGE": "Dogecoin",
               "NVDA": "NVIDIA", "AAPL": "Apple", "TSLA": "Tesla",
               "MSFT": "Microsoft", "AMZN": "Amazon", "META": "Meta",
               "GOOGL": "Alphabet", "SPX": "S&P 500", "GOLD": "Gold",
               "XAU": "Gold"}

# Bundled fonts FIRST: the Railway container has no system fonts, and
# falling back to PIL's tiny bitmap default made all card text invisible
# in production (2026-12-17). Noto Sans (OFL-1.1, see fonts/LICENSE.txt)
# ships in the repo so rendering is identical everywhere.
_BUNDLED_FONT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                 "fonts")
_FONT_DIRS = [_BUNDLED_FONT_DIR,
              "/usr/share/fonts/truetype/noto", "/usr/share/fonts/truetype/dejavu",
              "/usr/share/fonts/truetype/liberation"]
_BOLD = ["NotoSans-Bold.ttf", "DejaVuSans-Bold.ttf", "LiberationSans-Bold.ttf"]
_SEMI = ["NotoSans-SemiBold.ttf", "NotoSans-Bold.ttf", "DejaVuSans-Bold.ttf"]
_MED = ["NotoSans-Medium.ttf", "NotoSans-Regular.ttf", "DejaVuSans.ttf"]
_REG = ["NotoSans-Regular.ttf", "DejaVuSans.ttf", "LiberationSans-Regular.ttf"]

_FONT_CACHE = {}


def _font(names, size):
    key = (tuple(names), size)
    if key in _FONT_CACHE:
        return _FONT_CACHE[key]
    font = None
    # 1) Embedded subset fonts (card_fonts.py) - always present in deploy.
    try:
        from card_fonts import font_bytes
        for n in names:
            data = font_bytes(n)
            if data:
                font = ImageFont.truetype(io.BytesIO(data), size)
                break
    except Exception:
        font = None
    # 2) Bundled/system font files.
    for d in _FONT_DIRS if font is None else []:
        for n in names:
            path = os.path.join(d, n)
            if os.path.exists(path):
                font = ImageFont.truetype(path, size)
                break
        if font is not None:
            break
    if font is None:
        # Last resort only (bundled fonts missing): sized default, never
        # the tiny unscaled bitmap font.
        try:
            font = ImageFont.load_default(size=size)
        except TypeError:
            font = ImageFont.load_default()
    _FONT_CACHE[key] = font
    return font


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
    shapes = [  # (cx, cy, radius, shade) - keep faint, text must dominate
        (820, -60, 300, 11), (1240, 40, 260, 9), (1560, -40, 300, 10),
        (1010, 300, 190, 8), (1420, 330, 210, 7), (620, 210, 130, 7),
        (760, 560, 260, 7), (1130, 640, 300, 8), (1520, 700, 240, 7),
        (420, 820, 220, 7), (900, 900, 260, 7), (1280, 920, 200, 7),
    ]
    for cx, cy, r, shade in shapes:
        _diamond(draw, cx, cy, r, (shade, shade + 2, shade + 4))


def _date_range(summary):
    """Clear period dates (Dhaka), e.g. 'December 11 - December 17, 2026'."""
    tz = ZoneInfo("Asia/Dhaka")
    start_ms, end_ms = summary.get("period_start_ms"), summary.get("period_end_ms")
    if not start_ms or not end_ms:
        return _RANGE_TITLE.get(summary.get("range", "7d"), "Last 7 Days")
    a = datetime.fromtimestamp(start_ms / 1000, tz)
    b = datetime.fromtimestamp(end_ms / 1000, tz)
    if a.date() == b.date():
        return f"{a.strftime('%B')} {a.day}, {a.year}"
    if a.year == b.year and a.month == b.month:
        return f"{a.strftime('%B')} {a.day} - {b.day}, {b.year}"
    if a.year == b.year:
        return (f"{a.strftime('%B')} {a.day} - "
                f"{b.strftime('%B')} {b.day}, {b.year}")
    return (f"{a.strftime('%B')} {a.day}, {a.year} - "
            f"{b.strftime('%B')} {b.day}, {b.year}")


def _title(summary, prefix="Prediction PnL"):
    # Card is always ALL PAIRS combined; no pair name on the card.
    # Only the date range is shown: which date to which date.
    return f"{prefix} - {_date_range(summary)}"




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



def render_card(summary, demo=False, title_prefix="Prediction PnL",
                pill_prefix=None, cost_label="Total Cost",
                claim_label="Total Claim"):
    """summary from pnl.aggregate() all-pairs (pair name never shown).

    Returns PNG bytes, landscape 1600x920, Binance Prediction card style.
    Bot Trade cards pass title_prefix/pill_prefix/labels (render_bot_card).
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
    title = _title(summary, title_prefix)
    d.text((M, 158), title,
           font=_fit_font(d, title, _SEMI, 64, W - 2 * M), fill=WHITE)

    # --- Pill: Won|Loss tag only (no pair name on card) -------------------
    if count == 0:
        tag_text, tag_bg, tag_fg = "No Trades", (38, 40, 44), GRAY
    elif positive:
        tag_text = f"Won {wins}W-{losses}L"
        tag_bg, tag_fg = GREEN_DARK, GREEN
    else:
        tag_text = f"Loss {wins}W-{losses}L"
        tag_bg, tag_fg = RED_DARK, RED
    if pill_prefix:
        tag_text = f"{pill_prefix} · {tag_text}"
    f_tag = _font(_SEMI, 36)
    tw = d.textlength(tag_text, font=f_tag)
    pill_y, pill_h = 258, 82
    pill_w = tw + 72
    d.rounded_rectangle([M, pill_y, M + pill_w, pill_y + pill_h], radius=16,
                        fill=tag_bg, outline=PILL_BORDER, width=3)
    d.text((M + 36, pill_y + 18), tag_text, font=f_tag, fill=tag_fg)

    # --- Large total + USDT ------------------------------------------------
    total_text = f"{'+' if total > 0 else ('-' if total < 0 else '')}" \
                 f"{abs(total):,.2f}"
    f_total = _fit_font(d, total_text, _SEMI, 138, 1050)
    d.text((M, 408), total_text, font=f_total, fill=accent)
    total_w = d.textlength(total_text, font=f_total)
    d.text((M + total_w + 24, 408 + 72), "USDT", font=_font(_MED, 46), fill=GRAY)

    # --- ROI pill ----------------------------------------------------------
    roi_text = f"{roi:+.2f}%"
    f_roi = _font(_SEMI, 38)
    rw = d.textlength(roi_text, font=f_roi)
    roi_y, roi_h = 578, 72
    roi_w = 24 + 30 + 14 + rw + 26
    d.rounded_rectangle([M, roi_y, M + roi_w, roi_y + roi_h], radius=12,
                        fill=accent)
    ink = (4, 20, 14) if positive else WHITE
    _arrow(d, M + 24, roi_y + 18, 30, up=positive, color=ink)
    d.text((M + 24 + 30 + 14, roi_y + 12), roi_text, font=f_roi, fill=ink)

    # --- Dotted separator --------------------------------------------------
    dot_y = 704
    x = M
    while x < W - M - 10:
        d.ellipse([x, dot_y, x + 5, dot_y + 5], fill=(90, 96, 104))
        x += 22

    # --- Bottom columns: Total Cost / Total Claim --------------------------
    cols = [(cost_label, f"${summary['cost']:,.2f}"),
            (claim_label, f"${summary.get('claim', 0):,.2f}")]
    for i, (label, value) in enumerate(cols):
        cx = M + i * 520
        d.text((cx, 744), label, font=_font(_REG, 38), fill=GRAY)
        d.text((cx, 798), value,
               font=_fit_font(d, value, _SEMI, 52, 480), fill=WHITE)

    # --- Rounded corners (transparent) like the reference ------------------
    mask = Image.new("L", (W, H), 0)
    ImageDraw.Draw(mask).rounded_rectangle([0, 0, W, H], radius=40, fill=255)
    out = Image.new("RGBA", (W, H), (0, 0, 0, 9))
    out.paste(img, (0, 0))
    out.putalpha(mask)

    buf = io.BytesIO()
    out.save(buf, "PNG")
    return buf.getvalue()


def render_bot_card(summary, demo=False):
    """Bot Trade result card: same clean style, bot ledger only.

    summary from AutoTrader.bot_card_summary() (mode paper|live, never
    mixed). Title "Bot Trade PnL - <date range>", pill shows the mode
    ("LIVE · Won 3W-1L") so a live result is unmistakable, bottom
    columns Total Staked / Total Return. No pair name, no QR.
    """
    mode = str(summary.get("mode") or "paper").upper()
    return render_card(summary, demo=demo, title_prefix="Bot Trade PnL",
                       pill_prefix=mode, cost_label="Total Staked",
                       claim_label="Total Return")
