"""Render a tmux pane (with its ANSI colours) to a PNG.

``tmux capture-pane -e`` gives the pane as text with SGR escape codes. This
draws it cell by cell in a monospace font on a dark terminal background —
enough to read Claude Code's TUI on a phone, sent as a document so Telegram
does not recompress it.
"""

from __future__ import annotations

import re
import unicodedata
from pathlib import Path

FONT_CANDIDATES = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf",
    "/usr/share/fonts/truetype/noto/NotoSansMono-Regular.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationMono-Regular.ttf",
)
BOLD_CANDIDATES = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationMono-Bold.ttf",
)
BACKGROUND = (22, 22, 26)
FOREGROUND = (226, 226, 232)
PALETTE = [
    (40, 42, 54), (255, 92, 87), (90, 247, 142), (243, 249, 157),
    (87, 199, 255), (255, 106, 193), (154, 237, 254), (241, 241, 240),
    (104, 104, 104), (255, 110, 103), (95, 250, 104), (255, 252, 103),
    (104, 113, 255), (255, 119, 255), (96, 253, 255), (255, 255, 255),
]
_SGR = re.compile(r"\x1b\[([0-9;:]*)m")
# cursor moves, OSC 8 hyperlinks (ended by BEL or ESC \), charset switches
_OTHER_ESC = re.compile(r"\x1b(?:\[[0-9;?]*[A-Za-ln-z]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[()][A-Z0-9])")


def _xterm(index: int) -> tuple[int, int, int]:
    if index < 16:
        return PALETTE[index]
    if index < 232:
        index -= 16
        steps = [0, 95, 135, 175, 215, 255]
        return steps[index // 36], steps[(index // 6) % 6], steps[index % 6]
    level = 8 + (index - 232) * 10
    return level, level, level


def parse(text: str):
    """Yield lines of ``(char, fg, bg, bold)`` cells."""
    fg, bg, bold = None, None, False
    for raw in text.rstrip("\n").split("\n"):
        raw = _OTHER_ESC.sub("", raw)
        cells = []
        position = 0
        for match in _SGR.finditer(raw):
            for char in raw[position:match.start()]:
                cells.append((char, fg, bg, bold))
            position = match.end()
            codes = [c for c in re.split(r"[;:]", match.group(1)) if c != ""] or ["0"]
            i = 0
            while i < len(codes):
                code = int(codes[i]) if codes[i].isdigit() else 0
                if code == 0:
                    fg, bg, bold = None, None, False
                elif code == 1:
                    bold = True
                elif code == 22:
                    bold = False
                elif 30 <= code <= 37:
                    fg = PALETTE[code - 30]
                elif 90 <= code <= 97:
                    fg = PALETTE[code - 90 + 8]
                elif 40 <= code <= 47:
                    bg = PALETTE[code - 40]
                elif 100 <= code <= 107:
                    bg = PALETTE[code - 100 + 8]
                elif code == 39:
                    fg = None
                elif code == 49:
                    bg = None
                elif code in (38, 48) and i + 1 < len(codes):
                    mode = codes[i + 1]
                    colour = None
                    if mode == "5" and i + 2 < len(codes):
                        colour = _xterm(int(codes[i + 2] or 0))
                        i += 2
                    elif mode == "2" and i + 4 < len(codes):
                        colour = tuple(int(codes[i + k] or 0) for k in (2, 3, 4))
                        i += 4
                    if code == 38:
                        fg = colour
                    else:
                        bg = colour
                i += 1
        for char in raw[position:]:
            cells.append((char, fg, bg, bold))
        yield cells


def _font(candidates, size):
    from PIL import ImageFont

    for path in candidates:
        if Path(path).exists():
            return ImageFont.truetype(path, size)
    return ImageFont.load_default()


def render_ansi(text: str, target: Path | str, size: int = 22) -> Path:
    from PIL import Image, ImageDraw

    lines = list(parse(text))
    # trailing blank rows are just the empty part of the pane
    while lines and not "".join(c[0] for c in lines[-1]).strip():
        lines.pop()
    regular, bold = _font(FONT_CANDIDATES, size), _font(BOLD_CANDIDATES, size)
    cell_w = max(1, int(round(regular.getlength("M"))))
    cell_h = int(size * 1.32)
    cols = max((sum(2 if unicodedata.east_asian_width(c[0]) in "WF" else 1 for c in line)
                for line in lines), default=1)
    pad = 28
    image = Image.new("RGB", (cols * cell_w + pad * 2, max(1, len(lines)) * cell_h + pad * 2),
                      BACKGROUND)
    draw = ImageDraw.Draw(image)
    for row, line in enumerate(lines):
        x = pad
        y = pad + row * cell_h
        for char, fg, bg, is_bold in line:
            width = 2 if unicodedata.east_asian_width(char) in "WF" else 1
            if bg:
                draw.rectangle([x, y, x + cell_w * width, y + cell_h], fill=bg)
            if not char.isspace():
                draw.text((x, y + (cell_h - size) // 2), char, font=bold if is_bold else regular,
                          fill=fg or FOREGROUND)
            x += cell_w * width
    target = Path(target)
    image.save(target, optimize=True)
    return target
