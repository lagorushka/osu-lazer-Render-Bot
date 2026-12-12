"""Генератор компактной PNG-карточки карты osu! с официальными шрифтами Torus, иконками и палитрой osu!lazer."""

from __future__ import annotations

import hashlib
import io
import math
import struct
import zipfile
from dataclasses import dataclass
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw, ImageFont

from osr_parser import ReplayInfo

# Битовые маски модов osu! (legacy .osr)
MOD_NF = 1 << 0
MOD_EZ = 1 << 1
MOD_TD = 1 << 2
MOD_HD = 1 << 3
MOD_HR = 1 << 4
MOD_SD = 1 << 5
MOD_DT = 1 << 6
MOD_RX = 1 << 7
MOD_HT = 1 << 8
MOD_NC = 1 << 9
MOD_FL = 1 << 10
MOD_AT = 1 << 11
MOD_SO = 1 << 12
MOD_AP = 1 << 13
MOD_PF = 1 << 14
MOD_K4 = 1 << 15
MOD_K5 = 1 << 16
MOD_K6 = 1 << 17
MOD_K7 = 1 << 18
MOD_K8 = 1 << 19
MOD_FI = 1 << 20
MOD_RD = 1 << 21
MOD_CM = 1 << 22
MOD_TP = 1 << 23
MOD_K9 = 1 << 24
MOD_MR = 1 << 30

# Порядок модов (DT/NC/HT -> HR/EZ -> HD -> FL -> SD/PF -> NF -> SO -> ...)
MOD_LIST: tuple[tuple[int, str], ...] = (
    (MOD_DT, "DT"),
    (MOD_NC, "NC"),
    (MOD_HT, "HT"),
    (MOD_HR, "HR"),
    (MOD_EZ, "EZ"),
    (MOD_HD, "HD"),
    (MOD_FI, "FI"),
    (MOD_FL, "FL"),
    (MOD_SD, "SD"),
    (MOD_PF, "PF"),
    (MOD_NF, "NF"),
    (MOD_SO, "SO"),
    (MOD_RX, "RX"),
    (MOD_AP, "AP"),
    (MOD_AT, "AT"),
    (MOD_TD, "TD"),
    (MOD_RD, "RD"),
    (MOD_MR, "MR"),
    (MOD_K4, "4K"),
    (MOD_K5, "5K"),
    (MOD_K6, "6K"),
    (MOD_K7, "7K"),
    (MOD_K8, "8K"),
    (MOD_K9, "9K"),
)

# Соответствие аббревиатуры мода файлу официальной иконки из osu.Game.Resources
MOD_ICON_FILES: dict[str, str] = {
    "NM": "mod-no-mod.png",
    "DT": "mod-double-time.png",
    "NC": "mod-nightcore.png",
    "HT": "mod-half-time.png",
    "HR": "mod-hard-rock.png",
    "EZ": "mod-easy.png",
    "HD": "mod-hidden.png",
    "FI": "mod-fade-in.png",
    "FL": "mod-flashlight.png",
    "SD": "mod-sudden-death.png",
    "PF": "mod-perfect.png",
    "NF": "mod-no-fail.png",
    "SO": "mod-spun-out.png",
    "RX": "mod-relax.png",
    "AP": "mod-autopilot.png",
    "AT": "mod-autoplay.png",
    "TD": "mod-touch-device.png",
    "RD": "mod-random.png",
    "MR": "mod-mirror.png",
    "4K": "mod-four-keys.png",
    "5K": "mod-five-keys.png",
    "6K": "mod-six-keys.png",
    "7K": "mod-seven-keys.png",
    "8K": "mod-eight-keys.png",
    "9K": "mod-nine-keys.png",
}

RULESET_ICON_FILES: dict[int, str] = {
    0: "RulesetOsu.png",
    1: "RulesetTaiko.png",
    2: "RulesetCatch.png",
    3: "RulesetMania.png",
}

# === ОФИЦИАЛЬНЫЕ ЦВЕТА ИЗ osu.Game/Graphics/OsuColour.cs ===
OSU_RED1 = (0xFF, 0x66, 0x66)       # ModType.DifficultyIncrease / бафф статов
OSU_RED_DELTA = (0xF2, 0x52, 0x5E)  # Дельта увеличения сложности на полоске
OSU_LIME1 = (0xB2, 0xFF, 0x66)      # ModType.DifficultyReduction / нёрф статов
OSU_BLUE1 = (0x66, 0xCC, 0xFF)      # ModType.Automation
OSU_PURPLE1 = (0x8C, 0x66, 0xFF)    # ModType.Conversion
OSU_PINK1 = (0xFF, 0x66, 0xAB)      # ModType.Fun / osu! accent
OSU_YELLOW = (0xFF, 0xCC, 0x22)     # ModType.System
OSU_ORANGE1 = (0xFF, 0xD9, 0x66)    # Золотой текст для 6.5 <= SR < 9.0

# Непрозрачные (solid) цвета поверхностей в стиле osu!lazer SongSelect UI
SURFACE_BG = (24, 26, 33)
SURFACE_PANEL = (33, 36, 46)
SURFACE_CHIP = (38, 41, 53)
SURFACE_BORDER = (56, 61, 78)
SURFACE_TRACK = (14, 15, 20)
SURFACE_DIVIDER = (52, 56, 72)

STAR_DIFFICULTY_DEFINED_COLOUR_CUTOFF = 6.5
STAR_DIFFICULTY_TEXT_GRADIENT_CUTOFF = 9.0

# Точный спектр из OsuColour.STAR_DIFFICULTY_SPECTRUM
STAR_DIFFICULTY_SPECTRUM: tuple[tuple[float, tuple[int, int, int]], ...] = (
    (0.1, (0xAA, 0xAA, 0xAA)),
    (0.1, (0x42, 0x90, 0xFB)),
    (1.25, (0x4F, 0xC0, 0xFF)),
    (2.0, (0x4F, 0xFF, 0xD5)),
    (2.5, (0x7C, 0xFF, 0x4F)),
    (3.3, (0xF6, 0xF0, 0x5C)),
    (4.2, (0xFF, 0x80, 0x68)),
    (4.9, (0xFF, 0x4E, 0x6F)),
    (5.8, (0xC6, 0x45, 0xB8)),
    (6.7, (0x65, 0x63, 0xDE)),
    (7.7, (0x18, 0x15, 0x8E)),
    (9.0, (0x00, 0x00, 0x00)),
    (10.0, (0x00, 0x00, 0x00)),
)

# Точный спектр из OsuColour.STAR_DIFFICULTY_TEXT_SPECTRUM (для SR >= 9.0)
STAR_DIFFICULTY_TEXT_SPECTRUM: tuple[tuple[float, tuple[int, int, int]], ...] = (
    (9.0, (0xF6, 0xF0, 0x5C)),
    (9.9, (0xFF, 0x80, 0x68)),
    (10.6, (0xFF, 0x4E, 0x6F)),
    (11.5, (0xC6, 0x45, 0xB8)),
    (12.4, (0x65, 0x63, 0xDE)),
)

# Официальная карта Mod -> OsuColour.ForModType
MOD_TYPE_COLOURS: dict[str, tuple[int, int, int]] = {
    "DT": OSU_RED1,
    "NC": OSU_RED1,
    "HR": OSU_RED1,
    "HD": OSU_RED1,
    "FI": OSU_RED1,
    "FL": OSU_RED1,
    "SD": OSU_RED1,
    "PF": OSU_RED1,
    "EZ": OSU_LIME1,
    "NF": OSU_LIME1,
    "HT": OSU_LIME1,
    "AT": OSU_BLUE1,
    "RX": OSU_BLUE1,
    "AP": OSU_BLUE1,
    "SO": OSU_BLUE1,
    "RD": OSU_PURPLE1,
    "MR": OSU_PURPLE1,
    "4K": OSU_PURPLE1,
    "5K": OSU_PURPLE1,
    "6K": OSU_PURPLE1,
    "7K": OSU_PURPLE1,
    "8K": OSU_PURPLE1,
    "9K": OSU_PURPLE1,
    "TD": OSU_YELLOW,
    "SV2": OSU_YELLOW,
    "NM": (92, 96, 118),
}

MODE_COLOURS: dict[int, tuple[int, int, int]] = {
    0: OSU_PINK1,
    1: OSU_RED1,
    2: OSU_BLUE1,
    3: OSU_PURPLE1,
}

WIN_FONT_DIR = Path(r"C:\Windows\Fonts")
ASSETS_DIR = Path(__file__).resolve().parent / "assets"
ICONS_DIR = ASSETS_DIR / "osu_icons"
OSU_FONTS_DIR = ASSETS_DIR / "osu_fonts"

_ICON_CACHE: dict[str, Image.Image | None] = {}
_BMF_CACHE: dict[str, _BMFontFace | None] = {}
_TTF_CACHE: dict[tuple[str, int], ImageFont.FreeTypeFont | ImageFont.ImageFont] = {}


@dataclass(slots=True)
class BeatmapStats:
    title: str
    artist: str
    creator: str
    version: str
    cs: float
    ar: float
    od: float
    hp: float
    bpm: float
    bpm_min: float
    bpm_max: float
    length_sec: float
    object_count: int
    beatmap_id: int | None = None
    beatmapset_id: int | None = None
    bg_bytes: bytes | None = None
    osu_bytes: bytes | None = None


# === ОФИЦИАЛЬНЫЙ РЕНДЕРЕР ШРИФТА TORUS (BMFont v3 из osu.Game.Resources) ===


class _BMFontFace:
    """Парсер и хранитель атласа AngelCode BMFont v3 (100px native Torus / Torus-Alternate)."""

    def __init__(self, font_file: Path) -> None:
        data = font_file.read_bytes()
        if data[:4] != b"BMF\x03":
            raise ValueError(f"Unsupported BMFont header in {font_file.name}")

        self.font_size: int = 100
        self.line_height: int = 100
        self.base: int = 84
        self.pages: list[Image.Image] = []
        self.chars: dict[int, tuple[int, int, int, int, int, int, int, int]] = {}
        self.kernings: dict[tuple[int, int], int] = {}

        page_names: list[str] = []
        pos = 4
        while pos < len(data):
            btype = data[pos]
            bsize = struct.unpack_from("<I", data, pos + 1)[0]
            pos += 5
            block = data[pos : pos + bsize]
            pos += bsize

            if btype == 1:
                self.font_size = abs(struct.unpack_from("<h", block, 0)[0]) or 100
            elif btype == 2:
                self.line_height, self.base = struct.unpack_from("<HH", block, 0)
            elif btype == 3:
                page_names = [p.decode("utf-8", errors="replace") for p in block.split(b"\x00") if p]
            elif btype == 4:
                for off in range(0, len(block), 20):
                    cid, x, y, w, h, xoff, yoff, xadv, page, _chnl = struct.unpack_from(
                        "<IHHHHhhhBB", block, off
                    )
                    self.chars[cid] = (x, y, w, h, xoff, yoff, xadv, page)
            elif btype == 5:
                for off in range(0, len(block), 10):
                    first, second, amount = struct.unpack_from("<IIh", block, off)
                    self.kernings[(first, second)] = amount

        # Резолвим страницы атласа регистронезависимо (например, Semibold vs SemiBold)
        existing = {p.name.lower(): p for p in font_file.parent.iterdir() if p.is_file()}
        for pname in page_names:
            target = font_file.parent / pname
            if not target.is_file():
                target = existing.get(pname.lower(), target)
            atlas = Image.open(target).convert("LA")
            self.pages.append(atlas.split()[1])  # Канал A содержит точную маску покрытия

        # Метрики визуальной высоты заглавных (для точного вертикального центрирования)
        ref = self.chars.get(ord("H")) or self.chars.get(ord("0"))
        if ref is not None:
            self.cap_top = float(ref[5])
            self.cap_height = float(ref[3])
        else:
            self.cap_top = 28.0
            self.cap_height = 56.0
        self.cap_center = self.cap_top + self.cap_height * 0.5


def _load_bmf_face(filename: str) -> _BMFontFace | None:
    if filename not in _BMF_CACHE:
        path = OSU_FONTS_DIR / filename
        if path.is_file():
            try:
                _BMF_CACHE[filename] = _BMFontFace(path)
            except Exception:
                _BMF_CACHE[filename] = None
        else:
            _BMF_CACHE[filename] = None
    return _BMF_CACHE[filename]


def _load_ttf(filename: str, size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    key = (filename, size)
    if key not in _TTF_CACHE:
        for cand in (filename, "segoeuib.ttf", "seguisb.ttf", "segoeui.ttf", "arialbd.ttf", "arial.ttf"):
            fp = WIN_FONT_DIR / cand
            if fp.is_file():
                try:
                    _TTF_CACHE[key] = ImageFont.truetype(str(fp), size=size)
                    break
                except Exception:
                    pass
        else:
            _TTF_CACHE[key] = ImageFont.load_default()
    return _TTF_CACHE[key]


def _load_cjk_ttf(size: int, bold: bool = True) -> ImageFont.FreeTypeFont | ImageFont.ImageFont | None:
    candidates = (
        ("YuGothB.ttc", "meiryob.ttc", "msyhbd.ttc", "msgothic.ttc")
        if bold
        else ("YuGothM.ttc", "meiryo.ttc", "msyh.ttc", "msgothic.ttc")
    )
    for cand in candidates:
        fp = WIN_FONT_DIR / cand
        if fp.is_file():
            key = (cand, size)
            if key not in _TTF_CACHE:
                try:
                    _TTF_CACHE[key] = ImageFont.truetype(str(fp), size=size)
                except Exception:
                    continue
            return _TTF_CACHE[key]
    return None


def _is_cjk(codepoint: int) -> bool:
    return (
        (0x3000 <= codepoint <= 0x9FFF)
        or (0xAC00 <= codepoint <= 0xD7AF)
        or (0xF900 <= codepoint <= 0xFAFF)
        or (0xFF00 <= codepoint <= 0xFFEF)
    )


class OsuFontRenderer:
    """
    Высококачественный рендерер текста шрифтом Torus / Torus-Alternate (из osu.Game.Resources)
    с субпиксельным 2x сглаживанием, кернингом и прозрачным фолбэком на системные TTF для кириллицы/CJK.
    """

    def __init__(
        self,
        bmf_filename: str,
        size: float,
        *,
        fallback_ttf: str = "segoeuib.ttf",
        bold_fallback: bool = True,
        tracking: float = 0.0,
    ) -> None:
        self.face = _load_bmf_face(bmf_filename)
        self.size = float(size)
        self.scale = (self.size / self.face.font_size) if self.face is not None else 1.0
        self.fallback_ttf_name = fallback_ttf
        self.bold_fallback = bold_fallback
        self.tracking = float(tracking)
        self._fb_size_2x = max(12, int(round(self.size * 0.74 * 2)))
        self._fb_font_2x = _load_ttf(fallback_ttf, self._fb_size_2x)
        self._cjk_font_2x = _load_cjk_ttf(self._fb_size_2x, bold=bold_fallback)

    def _fallback_for(self, ch: str) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
        if _is_cjk(ord(ch)) and self._cjk_font_2x is not None:
            return self._cjk_font_2x
        return self._fb_font_2x

    def measure(self, text: str) -> float:
        if not text:
            return 0.0
        if self.face is None:
            fb_1x = _load_ttf(self.fallback_ttf_name, max(10, int(round(self.size * 0.74))))
            return float(fb_1x.getlength(text))

        face = self.face
        scale = self.scale
        width = 0.0
        prev_cid: int | None = None
        for idx, ch in enumerate(text):
            cid = ord(ch)
            glyph = face.chars.get(cid)
            if glyph is not None:
                if prev_cid is not None:
                    width += face.kernings.get((prev_cid, cid), 0) * scale
                width += glyph[6] * scale
                prev_cid = cid
            else:
                fb = self._fallback_for(ch)
                width += float(fb.getlength(ch)) * 0.5
                prev_cid = None
            if idx < len(text) - 1 and self.tracking != 0.0:
                width += self.tracking
        return max(0.0, width)

    def truncate(self, text: str, max_width: float) -> str:
        if self.measure(text) <= max_width:
            return text
        ellipsis = "…"
        lo, hi = 0, len(text)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if self.measure(text[:mid].rstrip() + ellipsis) <= max_width:
                lo = mid
            else:
                hi = mid - 1
        return text[:lo].rstrip() + ellipsis

    def draw(
        self,
        canvas: Image.Image,
        pos: tuple[float, float],
        text: str,
        fill: tuple[int, int, int] | tuple[int, int, int, int],
        anchor: str = "lt",
    ) -> float:
        """Рисует текст с 2x суперсэмплингом и возвращает его ширину."""
        if not text:
            return 0.0

        rgba = (*fill, 255) if len(fill) == 3 else fill
        if self.face is None:
            fb_1x = _load_ttf(self.fallback_ttf_name, max(10, int(round(self.size * 0.74))))
            d = ImageDraw.Draw(canvas)
            d.text(pos, text, font=fb_1x, fill=rgba, anchor=anchor)
            return float(d.textlength(text, font=fb_1x))

        face = self.face
        scale2 = self.scale * 2.0  # Собираем строку в 2x разрешении
        line_h2 = max(8, int(math.ceil(face.line_height * scale2)) + 12)
        baseline2 = face.base * scale2 + 4.0

        # Сначала считаем 2x ширину
        adv_w2 = 0.0
        prev_cid: int | None = None
        for idx, ch in enumerate(text):
            cid = ord(ch)
            glyph = face.chars.get(cid)
            if glyph is not None:
                if prev_cid is not None:
                    adv_w2 += face.kernings.get((prev_cid, cid), 0) * scale2
                adv_w2 += glyph[6] * scale2
                prev_cid = cid
            else:
                adv_w2 += float(self._fallback_for(ch).getlength(ch))
                prev_cid = None
            if idx < len(text) - 1 and self.tracking != 0.0:
                adv_w2 += self.tracking * 2.0

        pad_x2 = 8
        buf_w2 = max(4, int(math.ceil(adv_w2)) + pad_x2 * 2)
        mask2 = Image.new("L", (buf_w2, line_h2), 0)
        mdraw2 = ImageDraw.Draw(mask2)

        pen_x = float(pad_x2)
        prev_cid = None
        for idx, ch in enumerate(text):
            cid = ord(ch)
            glyph = face.chars.get(cid)
            if glyph is not None:
                gx, gy, gw, gh, xoff, yoff, xadv, page_idx = glyph
                if prev_cid is not None:
                    pen_x += face.kernings.get((prev_cid, cid), 0) * scale2

                if cid != 32 and gw > 0 and gh > 0 and page_idx < len(face.pages):
                    crop = face.pages[page_idx].crop((gx, gy, gx + gw, gy + gh))
                    dw = max(1, int(round(gw * scale2)))
                    dh = max(1, int(round(gh * scale2)))
                    scaled = crop.resize((dw, dh), Image.Resampling.LANCZOS)
                    px = int(round(pen_x + xoff * scale2))
                    py = int(round(4.0 + yoff * scale2))
                    # Аккуратно смешиваем через lighter (max), чтобы соседние глифы не затирали друг друга
                    x0 = max(0, px)
                    y0 = max(0, py)
                    x1 = min(buf_w2, px + dw)
                    y1 = min(line_h2, py + dh)
                    if x1 > x0 and y1 > y0:
                        sub_src = scaled.crop((x0 - px, y0 - py, x1 - px, y1 - py))
                        sub_dst = mask2.crop((x0, y0, x1, y1))
                        mask2.paste(ImageChops.lighter(sub_dst, sub_src), (x0, y0))

                pen_x += xadv * scale2
                prev_cid = cid
            else:
                fb = self._fallback_for(ch)
                mdraw2.text((pen_x, baseline2), ch, font=fb, fill=255, anchor="ls")
                pen_x += float(fb.getlength(ch))
                prev_cid = None

            if idx < len(text) - 1 and self.tracking != 0.0:
                pen_x += self.tracking * 2.0

        # Даунсэмпл 2x -> 1x с LANCZOS для идеальной плавности и субпиксельного кернинга
        out_w = max(1, int(round(buf_w2 / 2.0)))
        out_h = max(1, int(round(line_h2 / 2.0)))
        mask1 = mask2.resize((out_w, out_h), Image.Resampling.LANCZOS)

        if rgba[3] < 255:
            alpha_factor = rgba[3] / 255.0
            mask1 = mask1.point(lambda v: int(round(v * alpha_factor)))

        text_rgba = Image.new("RGBA", (out_w, out_h), (rgba[0], rgba[1], rgba[2], 0))
        text_rgba.putalpha(mask1)

        text_w = adv_w2 * 0.5
        pad_x1 = pad_x2 * 0.5
        cap_top1 = 2.0 + face.cap_top * self.scale
        cap_center1 = 2.0 + face.cap_center * self.scale
        base1 = 2.0 + face.base * self.scale

        h_anc = anchor[0] if len(anchor) >= 1 else "l"
        v_anc = anchor[1] if len(anchor) >= 2 else "t"

        if h_anc == "m":
            dst_x = pos[0] - pad_x1 - text_w * 0.5
        elif h_anc == "r":
            dst_x = pos[0] - pad_x1 - text_w
        else:
            dst_x = pos[0] - pad_x1

        if v_anc == "m":
            dst_y = pos[1] - cap_center1
        elif v_anc == "s":
            dst_y = pos[1] - base1
        else:
            dst_y = pos[1] - cap_top1

        ix, iy = int(round(dst_x)), int(round(dst_y))
        cx0 = max(0, ix)
        cy0 = max(0, iy)
        cx1 = min(canvas.width, ix + out_w)
        cy1 = min(canvas.height, iy + out_h)
        if cx1 > cx0 and cy1 > cy0:
            cropped_txt = text_rgba.crop((cx0 - ix, cy0 - iy, cx1 - ix, cy1 - iy))
            canvas.alpha_composite(cropped_txt, (cx0, cy0))

        return text_w


# === УТИЛИТЫ ЦВЕТА, ИКОНОК И СГЛАЖЕННОЙ ГЕОМЕТРИИ ===


def _blend_rgb(
    bg: tuple[int, int, int],
    fg: tuple[int, int, int],
    alpha: float,
) -> tuple[int, int, int]:
    t = max(0.0, min(1.0, alpha))
    return (
        int(round(bg[0] * (1.0 - t) + fg[0] * t)),
        int(round(bg[1] * (1.0 - t) + fg[1] * t)),
        int(round(bg[2] * (1.0 - t) + fg[2] * t)),
    )


def _get_raw_icon(filename: str) -> Image.Image | None:
    if filename not in _ICON_CACHE:
        path = ICONS_DIR / filename
        if path.is_file():
            try:
                _ICON_CACHE[filename] = Image.open(path).convert("RGBA")
            except Exception:
                _ICON_CACHE[filename] = None
        else:
            _ICON_CACHE[filename] = None
    return _ICON_CACHE[filename]


def _tint_icon(img: Image.Image, rgb: tuple[int, int, int]) -> Image.Image:
    """Тонирует RGBA-иконку умножением RGB (как Sprite.Colour в osu.Framework)."""
    rgba = img.convert("RGBA")
    tint = Image.new("RGBA", rgba.size, (*rgb, 255))
    return ImageChops.multiply(rgba, tint)


def _sample_gradient(
    stops: tuple[tuple[float, tuple[int, int, int]], ...],
    point: float,
) -> tuple[int, int, int]:
    """Точный аналог osu.Game.Utils.ColourUtils.SampleFromLinearGradient."""
    if point < stops[0][0]:
        return stops[0][1]
    for i in range(len(stops) - 1):
        p0, c0 = stops[i]
        p1, c1 = stops[i + 1]
        if point == p0:
            return c0
        if p0 < point < p1:
            t = (point - p0) / (p1 - p0)
            return (
                int(round(c0[0] + (c1[0] - c0[0]) * t)),
                int(round(c0[1] + (c1[1] - c0[1]) * t)),
                int(round(c0[2] + (c1[2] - c0[2]) * t)),
            )
    return stops[-1][1]


def for_star_difficulty(star_rating: float) -> tuple[int, int, int]:
    return _sample_gradient(STAR_DIFFICULTY_SPECTRUM, round(star_rating, 2))


def for_star_difficulty_text(
    star_rating: float,
    pill_bg: tuple[int, int, int] | None = None,
) -> tuple[int, int, int]:
    """Точный аналог OsuColour.ForStarDifficultyText (включая Color4.Black.Opacity(0.75f) при < 6.5★)."""
    if star_rating < STAR_DIFFICULTY_DEFINED_COLOUR_CUTOFF:
        bg = pill_bg if pill_bg is not None else for_star_difficulty(star_rating)
        return _blend_rgb(bg, (0, 0, 0), 0.75)
    if star_rating < STAR_DIFFICULTY_TEXT_GRADIENT_CUTOFF:
        return OSU_ORANGE1
    return _sample_gradient(STAR_DIFFICULTY_TEXT_SPECTRUM, round(star_rating, 2))


def difficulty_foreground_colour(star_rating: float | None) -> tuple[int, int, int]:
    if star_rating is None or star_rating <= 0:
        return OSU_BLUE1
    if star_rating >= STAR_DIFFICULTY_DEFINED_COLOUR_CUTOFF:
        return for_star_difficulty_text(star_rating)
    return for_star_difficulty(star_rating)


def _draw_rounded_rect_aa(
    canvas: Image.Image,
    bbox: tuple[int, int, int, int],
    radius: float,
    *,
    fill: tuple[int, int, int] | tuple[int, int, int, int] | None = None,
    outline: tuple[int, int, int] | tuple[int, int, int, int] | None = None,
    width: int = 1,
) -> None:
    """Рисует идеально сглаженный прямоугольник или капсулу через 2x суперсэмплинг."""
    x0, y0, x1, y1 = bbox
    w = x1 - x0
    h = y1 - y0
    if w <= 0 or h <= 0:
        return
    pad = 2
    s = 2
    layer = Image.new("RGBA", ((w + pad * 2) * s, (h + pad * 2) * s), (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    fill_rgba = (*fill, 255) if (fill is not None and len(fill) == 3) else fill
    out_rgba = (*outline, 255) if (outline is not None and len(outline) == 3) else outline
    rad = min(radius, w * 0.5, h * 0.5)
    d.rounded_rectangle(
        (pad * s, pad * s, (w + pad) * s - 1, (h + pad) * s - 1),
        radius=rad * s,
        fill=fill_rgba,
        outline=out_rgba,
        width=width * s if out_rgba is not None else 0,
    )
    down = layer.resize((w + pad * 2, h + pad * 2), Image.Resampling.LANCZOS)
    canvas.alpha_composite(down, (x0 - pad, y0 - pad))


def _draw_solid_star(
    canvas: Image.Image,
    cx: float,
    cy: float,
    outer_r: float,
    colour: tuple[int, int, int],
) -> None:
    """
    Рисует плотную заполненную 5-конечную звезду с мягко скруглёнными концами
    в стиле FontAwesome.Solid.Star (StarRatingDisplay в osu!lazer).
    """
    size = int(math.ceil(outer_r * 2.6))
    s = 4
    w4 = size * s
    layer = Image.new("RGBA", (w4, w4), (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)

    center = w4 * 0.5
    # Слегка уменьшаем основной многоугольник и добавляем круглые кончики,
    # чтобы получить фирменную мягкую звёздочку FontAwesome.Solid.Star
    tip_r = outer_r * 0.135 * s
    r_out = outer_r * 0.87 * s
    r_in = outer_r * 0.45 * s
    rgba = (*colour, 255)

    pts: list[tuple[float, float]] = []
    tip_centers: list[tuple[float, float]] = []
    for i in range(10):
        ang = -math.pi / 2.0 + i * (math.pi / 5.0)
        r = r_out if i % 2 == 0 else r_in
        px = center + r * math.cos(ang)
        py = center + r * math.sin(ang)
        pts.append((px, py))
        if i % 2 == 0:
            tip_centers.append((px, py))

    # Заполняем ядро и прорисовываем утолщённые лучи + скруглённые вершины
    d.polygon(pts, fill=rgba)
    stroke_w = max(2, int(round(tip_r * 2.0)))
    for i in range(10):
        p0 = pts[i]
        p1 = pts[(i + 1) % 10]
        d.line((p0, p1), fill=rgba, width=stroke_w)
    for tx, ty in tip_centers:
        d.ellipse((tx - tip_r, ty - tip_r, tx + tip_r, ty + tip_r), fill=rgba)

    down = layer.resize((size, size), Image.Resampling.LANCZOS)
    canvas.alpha_composite(down, (int(round(cx - size * 0.5)), int(round(cy - size * 0.5))))


def _draw_sort_triangle(
    canvas: Image.Image,
    cx: float,
    cy: float,
    direction: int,
    colour: tuple[int, int, int],
    *,
    width: float = 10.5,
    height: float = 6.0,
) -> None:
    """
    Рисует компактный заполненный треугольник ▲ / ▼ как FontAwesome.Solid.SortUp/SortDown
    в osu!lazer (BeatmapTitleWedge.StatisticDifficulty).
    """
    if direction == 0:
        return
    box_w = int(math.ceil(width + 6))
    box_h = int(math.ceil(height + 6))
    s = 4
    layer = Image.new("RGBA", (box_w * s, box_h * s), (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)

    mx = box_w * s * 0.5
    my = box_h * s * 0.5
    hw = width * 0.44 * s
    hh = height * 0.44 * s
    cr = 0.85 * s  # Лёгкое скругление уголков как в FontAwesome
    rgba = (*colour, 255)

    if direction > 0:
        pts = [(mx, my - hh), (mx - hw, my + hh), (mx + hw, my + hh)]
    else:
        pts = [(mx, my + hh), (mx - hw, my - hh), (mx + hw, my - hh)]

    d.polygon(pts, fill=rgba)
    lw = max(2, int(round(cr * 2.0)))
    for i in range(3):
        d.line((pts[i], pts[(i + 1) % 3]), fill=rgba, width=lw)
    for px, py in pts:
        d.ellipse((px - cr, py - cr, px + cr, py + cr), fill=rgba)

    down = layer.resize((box_w, box_h), Image.Resampling.LANCZOS)
    canvas.alpha_composite(down, (int(round(cx - box_w * 0.5)), int(round(cy - box_h * 0.5))))


# === ПАРСИНГ МОДОВ И .OSU ===


def decode_mods(mods_bitmask: int) -> list[str]:
    result: list[str] = []
    for bit, name in MOD_LIST:
        if mods_bitmask & bit:
            if name == "DT" and (mods_bitmask & MOD_NC):
                continue
            if name == "SD" and (mods_bitmask & MOD_PF):
                continue
            result.append(name)
    return result


def default_rate_for_mod(mod_acronym: str) -> float | None:
    if mod_acronym in ("DT", "NC"):
        return 1.5
    if mod_acronym in ("HT", "DC"):
        return 0.75
    return None


def apply_mods_to_stats(
    stats: BeatmapStats,
    mods_bitmask: int,
    mode: int = 0,
    custom_rate: float | None = None,
) -> dict[str, tuple[float, float, int]]:
    """
    Пересчитывает CS, AR, OD, HP, BPM, Length с учётом модов.
    Возвращает: ключ -> (базовое_значение, итоговое_значение, направление: -1 / 0 / +1).
    """
    cs, ar, od, hp = stats.cs, stats.ar, stats.od, stats.hp

    if mods_bitmask & MOD_HR:
        if mode != 3:
            cs = min(10.0, cs * 1.3)
        ar = min(10.0, ar * 1.4)
        od = min(10.0, od * 1.4)
        hp = min(10.0, hp * 1.4)
    elif mods_bitmask & MOD_EZ:
        if mode != 3:
            cs = cs * 0.5
        ar = ar * 0.5
        od = od * 0.5
        hp = hp * 0.5

    if custom_rate is not None and custom_rate > 0:
        rate = custom_rate
    elif mods_bitmask & (MOD_DT | MOD_NC):
        rate = 1.5
    elif mods_bitmask & MOD_HT:
        rate = 0.75
    else:
        rate = 1.0

    if abs(rate - 1.0) > 1e-4:
        preempt = (1200.0 + 600.0 * (5.0 - ar) / 5.0) if ar < 5.0 else (1200.0 - 750.0 * (ar - 5.0) / 5.0)
        preempt /= rate
        ar = (5.0 + (1200.0 - preempt) / 150.0) if preempt <= 1200.0 else (5.0 - (preempt - 1200.0) / 120.0)

        hit_window_300 = (80.0 - 6.0 * od) / rate
        od = (80.0 - hit_window_300) / 6.0

    bpm = stats.bpm * rate
    length = stats.length_sec / rate if stats.length_sec > 0 else 0.0

    def _dir(new: float, old: float, invert: bool = False) -> int:
        if abs(new - old) < 0.015:
            return 0
        d = 1 if new > old else -1
        return -d if invert else d

    return {
        "cs": (stats.cs, cs, _dir(cs, stats.cs)),
        "ar": (stats.ar, ar, _dir(ar, stats.ar)),
        "od": (stats.od, od, _dir(od, stats.od)),
        "hp": (stats.hp, hp, _dir(hp, stats.hp)),
        "bpm": (stats.bpm, bpm, _dir(bpm, stats.bpm)),
        "length": (stats.length_sec, length, _dir(length, stats.length_sec, invert=True)),
        "rate": (1.0, rate, 1 if rate > 1.005 else (-1 if rate < 0.995 else 0)),
    }


def _parse_osu_file(content: bytes) -> tuple[BeatmapStats, str | None]:
    text = content.decode("utf-8", errors="replace")
    section = ""

    title = ""
    artist = ""
    creator = ""
    version = ""
    beatmap_id: int | None = None
    beatmapset_id: int | None = None
    cs = 4.0
    od = 5.0
    hp = 5.0
    ar: float | None = None
    bg_filename: str | None = None

    uninherited_tp: list[tuple[float, float]] = []
    first_obj_ms: float | None = None
    last_obj_ms: float | None = None
    object_count = 0

    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("//"):
            continue
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1].strip().lower()
            continue

        if section == "metadata" and ":" in line:
            k, v = line.split(":", 1)
            kl = k.strip().lower()
            val = v.strip()
            if kl == "title":
                title = val
            elif kl == "artist":
                artist = val
            elif kl == "creator":
                creator = val
            elif kl == "version":
                version = val
            elif kl == "beatmapid":
                try:
                    ival = int(val)
                    if ival > 0:
                        beatmap_id = ival
                except ValueError:
                    pass
            elif kl == "beatmapsetid":
                try:
                    ival = int(val)
                    if ival > 0:
                        beatmapset_id = ival
                except ValueError:
                    pass
        elif section == "difficulty" and ":" in line:
            k, v = line.split(":", 1)
            kl = k.strip().lower()
            try:
                fval = float(v.strip())
            except ValueError:
                continue
            if kl == "circlesize":
                cs = fval
            elif kl == "overalldifficulty":
                od = fval
            elif kl == "hpdrainrate":
                hp = fval
            elif kl == "approachrate":
                ar = fval
        elif section == "events" and bg_filename is None:
            parts = line.split(",")
            if len(parts) >= 3 and parts[0].strip() in ("0", "Background"):
                cand = parts[2].strip().strip('"')
                if cand and Path(cand).suffix.lower() in (".jpg", ".jpeg", ".png", ".webp", ".bmp"):
                    bg_filename = cand
        elif section == "timingpoints":
            parts = line.split(",")
            if len(parts) >= 2:
                try:
                    t_ms = float(parts[0])
                    beat_len = float(parts[1])
                    uninherited = int(parts[6]) if len(parts) > 6 else 1
                    if beat_len > 0 and uninherited != 0:
                        uninherited_tp.append((t_ms, beat_len))
                except ValueError:
                    pass
        elif section == "hitobjects":
            parts = line.split(",")
            if len(parts) >= 3:
                try:
                    t_ms = float(parts[2])
                    object_count += 1
                    if first_obj_ms is None:
                        first_obj_ms = t_ms
                    last_obj_ms = t_ms
                except ValueError:
                    pass

    if ar is None:
        ar = od

    bpm_dominant = 120.0
    bpm_min = 120.0
    bpm_max = 120.0
    if uninherited_tp:
        end_ref = last_obj_ms if last_obj_ms is not None else (uninherited_tp[-1][0] + 60000.0)
        weights: dict[int, float] = {}
        bpms: list[float] = []
        for idx, (t_ms, beat_len) in enumerate(uninherited_tp):
            cur_bpm = 60000.0 / beat_len
            if not (10.0 <= cur_bpm <= 2000.0):
                continue
            bpms.append(cur_bpm)
            next_t = uninherited_tp[idx + 1][0] if idx + 1 < len(uninherited_tp) else end_ref
            dur = max(1.0, next_t - t_ms)
            bucket = int(round(cur_bpm))
            weights[bucket] = weights.get(bucket, 0.0) + dur
        if bpms:
            bpm_min = min(bpms)
            bpm_max = max(bpms)
            bpm_dominant = float(max(weights.items(), key=lambda kv: kv[1])[0]) if weights else bpms[0]

    length_sec = 0.0
    if first_obj_ms is not None and last_obj_ms is not None and last_obj_ms > first_obj_ms:
        length_sec = (last_obj_ms - first_obj_ms) / 1000.0

    return (
        BeatmapStats(
            title=title or "Unknown Title",
            artist=artist or "Unknown Artist",
            creator=creator or "Unknown",
            version=version or "Normal",
            cs=cs,
            ar=ar,
            od=od,
            hp=hp,
            bpm=bpm_dominant,
            bpm_min=bpm_min,
            bpm_max=bpm_max,
            length_sec=length_sec,
            object_count=object_count,
            beatmap_id=beatmap_id,
            beatmapset_id=beatmapset_id,
            osu_bytes=content,
        ),
        bg_filename,
    )


def parse_osu_bytes(osu_bytes: bytes, bg_bytes: bytes | None = None) -> BeatmapStats:
    """Парсит BeatmapStats напрямую из байтов .osu (например, скачанных с osu.ppy.sh/osu/{id})."""
    stats, _ = _parse_osu_file(osu_bytes)
    stats.bg_bytes = bg_bytes
    return stats


def extract_beatmap_stats_from_osz(osz_path: Path, beatmap_md5: str) -> BeatmapStats | None:
    target_md5 = beatmap_md5.strip().lower()
    if not osz_path.is_file():
        return None

    with zipfile.ZipFile(osz_path, "r") as zf:
        infos = [i for i in zf.infolist() if not i.is_dir()]
        chosen_osu: bytes | None = None
        fallback_osu: bytes | None = None

        for info in infos:
            if info.filename.lower().endswith(".osu"):
                data = zf.read(info)
                if fallback_osu is None:
                    fallback_osu = data
                if hashlib.md5(data).hexdigest().lower() == target_md5:
                    chosen_osu = data
                    break

        osu_bytes = chosen_osu or fallback_osu
        if osu_bytes is None:
            return None

        stats, bg_name = _parse_osu_file(osu_bytes)

        if bg_name:
            norm_bg = bg_name.replace("\\", "/").lstrip("/").lower()
            bg_basename = Path(norm_bg).name
            bg_info = None
            for info in infos:
                norm_entry = info.filename.replace("\\", "/").lstrip("/").lower()
                if norm_entry == norm_bg:
                    bg_info = info
                    break
            if bg_info is None:
                for info in infos:
                    if Path(info.filename).name.lower() == bg_basename:
                        bg_info = info
                        break
            if bg_info is not None and bg_info.file_size <= 25 * 1024 * 1024:
                try:
                    stats.bg_bytes = zf.read(bg_info)
                except Exception:
                    stats.bg_bytes = None

        return stats


def _cover_crop(img: Image.Image, target_w: int, target_h: int) -> Image.Image:
    src_w, src_h = img.size
    scale = max(target_w / src_w, target_h / src_h)
    new_w = max(target_w, int(round(src_w * scale)))
    new_h = max(target_h, int(round(src_h * scale)))
    resized = img.resize((new_w, new_h), Image.Resampling.LANCZOS)
    left = (new_w - target_w) // 2
    top = (new_h - target_h) // 2
    return resized.crop((left, top, left + target_w, top + target_h))


def _rounded_image(img: Image.Image, size: tuple[int, int], radius: int) -> Image.Image:
    cropped = _cover_crop(img.convert("RGBA"), size[0], size[1])
    mask = Image.new("L", (size[0] * 2, size[1] * 2), 0)
    ImageDraw.Draw(mask).rounded_rectangle(
        (0, 0, size[0] * 2 - 1, size[1] * 2 - 1),
        radius=radius * 2,
        fill=255,
    )
    mask = mask.resize(size, Image.Resampling.LANCZOS)
    out = Image.new("RGBA", size, (0, 0, 0, 0))
    out.paste(cropped, (0, 0), mask)
    return out


def _render_lazer_mod_icon(
    mod_acronym: str,
    target_h: int = 36,
    extended_label: str | None = None,
) -> Image.Image:
    """
    Собирает официальную иконку мода osu!lazer (bd-mod-icon.png + mod-*.png + опциональный extender)
    точно по геометрии, цветам ModIcon.cs и шрифту Torus-Bold.
    """
    bg_rgb = MOD_TYPE_COLOURS.get(mod_acronym, OSU_PURPLE1)
    fg_rgb = (int(bg_rgb[0] * 0.12), int(bg_rgb[1] * 0.12), int(bg_rgb[2] * 0.12))

    base_raw = _get_raw_icon("bd-mod-icon.png")
    glyph_file = MOD_ICON_FILES.get(mod_acronym)
    glyph_raw = _get_raw_icon(glyph_file) if glyph_file else None

    if base_raw is None:
        w = int(target_h * 1.35)
        img = Image.new("RGBA", (w, target_h), (0, 0, 0, 0))
        _draw_rounded_rect_aa(img, (0, 0, w, target_h), radius=target_h * 0.32, fill=bg_rgb)
        f_fb = OsuFontRenderer("Torus-Bold.bin", max(14, int(target_h * 0.50)))
        f_fb.draw(img, (w * 0.5, target_h * 0.5), mod_acronym, fg_rgb, anchor="mm")
        return img

    icon_h = target_h
    icon_w = int(round(icon_h * (135.0 / 100.0)))

    ext_w = 0
    ext_overlap = 0
    ext_img: Image.Image | None = None
    if extended_label:
        ext_raw = _get_raw_icon("bd-mod-icon-extender.png")
        if ext_raw is not None:
            ext_w = int(round(icon_h * (182.0 / 100.0)))
            ext_overlap = int(round(icon_w * 0.34))
            dark_bg = (int(bg_rgb[0] * 0.28), int(bg_rgb[1] * 0.28), int(bg_rgb[2] * 0.28))
            ext_tinted = _tint_icon(ext_raw, dark_bg).resize((ext_w, icon_h), Image.Resampling.LANCZOS)
            f_ext = OsuFontRenderer("Torus-Bold.bin", max(15, icon_h * 0.47))
            f_ext.draw(ext_tinted, (ext_w * 0.62, icon_h * 0.50), extended_label, bg_rgb, anchor="mm")
            ext_img = ext_tinted

    total_w = icon_w + (ext_w - ext_overlap if ext_img is not None else 0)
    out = Image.new("RGBA", (total_w, icon_h), (0, 0, 0, 0))

    if ext_img is not None:
        out.alpha_composite(ext_img, (icon_w - ext_overlap, 0))

    base_tinted = _tint_icon(base_raw, bg_rgb).resize((icon_w, icon_h), Image.Resampling.LANCZOS)
    out.alpha_composite(base_tinted, (0, 0))

    if glyph_raw is not None:
        gw = int(round(icon_w * (120.0 / 135.0)))
        gh = int(round(icon_h * (84.0 / 100.0)))
        glyph_tinted = _tint_icon(glyph_raw, fg_rgb).resize((gw, gh), Image.Resampling.LANCZOS)
        gx = (icon_w - gw) // 2
        gy = (icon_h - gh) // 2 - 1
        out.alpha_composite(glyph_tinted, (gx, gy))
    else:
        f_fb = OsuFontRenderer("Torus-Bold.bin", max(14, icon_h * 0.48))
        f_fb.draw(out, (icon_w * 0.5, icon_h * 0.5), mod_acronym, fg_rgb, anchor="mm")

    return out


def _paste_icon(
    canvas: Image.Image,
    filename: str,
    x: int,
    y: int,
    size: int,
    rgb: tuple[int, int, int],
) -> bool:
    raw = _get_raw_icon(filename)
    if raw is None:
        return False
    tinted = _tint_icon(raw, rgb).resize((size, size), Image.Resampling.LANCZOS)
    canvas.alpha_composite(tinted, (x, y))
    return True


def _format_duration(seconds: float) -> str:
    total = max(0, int(round(seconds)))
    m, s = divmod(total, 60)
    return f"{m}:{s:02d}"


def _format_stat(value: float) -> str:
    return f"{value:.1f}"


def _stat_text_colour(direction: int) -> tuple[int, int, int]:
    """Официальные цвета текста статов из BeatmapTitleWedge.StatisticDifficulty.cs."""
    if direction > 0:
        return OSU_RED1
    if direction < 0:
        return OSU_LIME1
    return (255, 255, 255)


def _draw_diff_bar(
    canvas: Image.Image,
    x: int,
    y: int,
    width: int,
    height: int,
    base_val: float,
    eff_val: float,
    max_val: float,
    base_colour: tuple[int, int, int],
) -> None:
    """
    Прогресс-бар точно по логике BeatmapTitleWedge.StatisticDifficulty.cs:
    - Трек: тёмный SURFACE_TRACK.
    - Без модов: [0..base] цветом сложности.
    - Бафф (eff > base): [0..base] цветом сложности, [base..eff] — красным (OSU_RED_DELTA).
    - Нёрф (eff < base): [0..eff] — лаймово-зелёным (OSU_LIME1), [eff..base] — приглушённым (полупрозрачным)
      цветом основной сложности поверх тёмного трека!
    """
    s = 2
    w2, h2 = width * s, height * s
    bar = Image.new("RGBA", (w2, h2), (*SURFACE_TRACK, 255))
    bdraw = ImageDraw.Draw(bar)

    base_ratio = max(0.0, min(1.0, base_val / max_val))
    eff_ratio = max(0.0, min(1.0, eff_val / max_val))
    base_px = int(round(w2 * base_ratio))
    eff_px = int(round(w2 * eff_ratio))

    if eff_val > base_val + 0.015:
        if base_px > 0:
            bdraw.rectangle((0, 0, base_px, h2), fill=(*base_colour, 255))
        delta_end = max(eff_px, min(w2, base_px + 6))
        bdraw.rectangle((base_px, 0, delta_end, h2), fill=(*OSU_RED_DELTA, 255))
    elif eff_val < base_val - 0.015:
        # Основная сложность (утраченная часть) — полупрозрачный цвет сложности поверх трека
        if base_px > 0:
            faded_base = _blend_rgb(SURFACE_TRACK, base_colour, 0.42)
            bdraw.rectangle((0, 0, base_px, h2), fill=(*faded_base, 255))
        # Активная сниженная сложность — ярко-зелёная OSU_LIME1 (#B2FF66)
        if eff_px > 0:
            bdraw.rectangle((0, 0, eff_px, h2), fill=(*OSU_LIME1, 255))
    else:
        if base_px > 0:
            bdraw.rectangle((0, 0, base_px, h2), fill=(*base_colour, 255))

    # Полная капсула со сглаженными краями
    mask = Image.new("L", (w2, h2), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, w2 - 1, h2 - 1), radius=h2 // 2, fill=255)
    bar.putalpha(mask)

    down = bar.resize((width, height), Image.Resampling.LANCZOS)
    canvas.alpha_composite(down, (x, y))


_OSU_FONT_CACHE: dict[tuple[str, float, str, bool, float], OsuFontRenderer] = {}


def _get_osu_font(
    bmf_filename: str,
    size: float,
    *,
    fallback_ttf: str = "segoeuib.ttf",
    bold_fallback: bool = True,
    tracking: float = 0.0,
) -> OsuFontRenderer:
    key = (bmf_filename, float(size), fallback_ttf, bold_fallback, float(tracking))
    inst = _OSU_FONT_CACHE.get(key)
    if inst is None:
        inst = OsuFontRenderer(
            bmf_filename,
            size,
            fallback_ttf=fallback_ttf,
            bold_fallback=bold_fallback,
            tracking=tracking,
        )
        _OSU_FONT_CACHE[key] = inst
    return inst


def render_beatmap_card(
    stats: BeatmapStats,
    replay_info: ReplayInfo,
    output_path: Path,
    *,
    avatar_path: Path | None = None,
    star_rating: float | None = None,
    custom_rate: float | None = None,
) -> Path:
    """Рендерит компактную скруглённую PNG-карточку карты в стиле osu!lazer (шрифт Torus, официальные иконки и цвета)."""
    W, H = 940, 374
    canvas = Image.new("RGBA", (W, H), (*SURFACE_BG, 255))

    accent_colour = difficulty_foreground_colour(star_rating)

    # Шрифты osu!lazer (кешируются на уровне модуля)
    f_title = _get_osu_font("Torus-Alternate-Bold.fnt", 35, fallback_ttf="segoeuib.ttf", bold_fallback=True)
    f_sub = _get_osu_font("Torus-SemiBold.bin", 21, fallback_ttf="seguisb.ttf", bold_fallback=False)
    f_diff = _get_osu_font("Torus-Bold.bin", 22, fallback_ttf="segoeuib.ttf", bold_fallback=True)
    f_badge = _get_osu_font("Torus-Bold.bin", 20, fallback_ttf="segoeuib.ttf", bold_fallback=True)
    f_sr = _get_osu_font("Torus-Bold.bin", 21, fallback_ttf="segoeuib.ttf", bold_fallback=True, tracking=-0.3)
    f_meta = _get_osu_font("Torus-SemiBold.bin", 19, fallback_ttf="seguisb.ttf", bold_fallback=False)
    f_stat_lbl = _get_osu_font("Torus-SemiBold.bin", 20, fallback_ttf="seguisb.ttf", bold_fallback=False)
    f_stat_val = _get_osu_font("Torus-Bold.bin", 22, fallback_ttf="segoeuib.ttf", bold_fallback=True)
    f_footer_b = _get_osu_font("Torus-Bold.bin", 22, fallback_ttf="segoeuib.ttf", bold_fallback=True)
    f_footer = _get_osu_font("Torus-SemiBold.bin", 20, fallback_ttf="seguisb.ttf", bold_fallback=False)

    # Мягкая акцентная полоска-капсула сверху в цвет сложности
    pad = 26
    _draw_rounded_rect_aa(canvas, (pad, 0, W - pad, 4), radius=2, fill=accent_colour)

    # 1. Обложка карты слева (сильно скруглённая в стиле osu!lazer)
    cover_x, cover_y, cover_sz = pad, 22, 160
    cover_r = 24

    bg_pil: Image.Image | None = None
    if stats.bg_bytes:
        try:
            bg_pil = Image.open(io.BytesIO(stats.bg_bytes)).convert("RGB")
        except Exception:
            bg_pil = None

    if bg_pil is not None:
        cover_img = _rounded_image(bg_pil, (cover_sz, cover_sz), radius=cover_r)
        canvas.alpha_composite(cover_img, (cover_x, cover_y))
    else:
        _draw_rounded_rect_aa(
            canvas,
            (cover_x, cover_y, cover_x + cover_sz, cover_y + cover_sz),
            radius=cover_r,
            fill=SURFACE_PANEL,
        )
        f_title.draw(canvas, (cover_x + cover_sz * 0.5, cover_y + cover_sz * 0.5), "osu!", accent_colour, anchor="mm")

    _draw_rounded_rect_aa(
        canvas,
        (cover_x, cover_y, cover_x + cover_sz, cover_y + cover_sz),
        radius=cover_r,
        outline=SURFACE_BORDER,
        width=2,
    )

    # 2. Верхняя правая область
    info_x = cover_x + cover_sz + 22
    right_edge = W - pad
    info_w = right_edge - info_x

    pill_y = 22
    pill_h = 30
    pill_r = pill_h * 0.5  # Полная капсула как в osu!lazer!
    pill_cy = pill_y + pill_h * 0.5
    cur_x = info_x

    # Капсула режима с официальной иконкой Ruleset*.png
    mode_text = replay_info.mode_name
    mode_rgb = MODE_COLOURS.get(replay_info.mode, OSU_PINK1)
    mode_fg = _blend_rgb(mode_rgb, (0, 0, 0), 0.78)
    ruleset_icon_file = RULESET_ICON_FILES.get(replay_info.mode, "RulesetOsu.png")
    has_ruleset_icon = _get_raw_icon(ruleset_icon_file) is not None
    mw = int(math.ceil(f_badge.measure(mode_text))) + (42 if has_ruleset_icon else 26)
    _draw_rounded_rect_aa(canvas, (cur_x, pill_y, cur_x + mw, pill_y + pill_h), radius=pill_r, fill=mode_rgb)
    if has_ruleset_icon:
        _paste_icon(canvas, ruleset_icon_file, cur_x + 10, int(round(pill_cy - 8)), 16, mode_fg)
        f_badge.draw(canvas, (cur_x + 31, pill_cy), mode_text, mode_fg, anchor="lm")
    else:
        f_badge.draw(canvas, (cur_x + mw * 0.5, pill_cy), mode_text, mode_fg, anchor="mm")
    cur_x += mw + 10

    # Официальная капсула Star Rating (StarRatingDisplay из osu!lazer: полная капсула, без обводки, плотная звезда ★)
    if star_rating is not None and star_rating > 0:
        sr_num = f"{star_rating:.2f}"
        sr_bg_rgb = for_star_difficulty(star_rating)
        sr_text_rgb = for_star_difficulty_text(star_rating, pill_bg=sr_bg_rgb)
        sr_txt_w = f_sr.measure(sr_num)
        star_r = 6.8
        pad_l = 12.0
        pad_r = 12.0
        gap_s = 6.5
        sw = int(math.ceil(pad_l + star_r * 2.0 + gap_s + sr_txt_w + pad_r))

        _draw_rounded_rect_aa(
            canvas,
            (cur_x, pill_y, cur_x + sw, pill_y + pill_h),
            radius=pill_r,
            fill=sr_bg_rgb,
        )
        _draw_solid_star(canvas, cur_x + pad_l + star_r, pill_cy - 0.3, star_r, sr_text_rgb)
        f_sr.draw(canvas, (cur_x + pad_l + star_r * 2.0 + gap_s, pill_cy), sr_num, sr_text_rgb, anchor="lm")
        cur_x += sw + 10

    # Стандартные иконки модов osu!lazer справа (DT HR HD и т.д.)
    mods = decode_mods(replay_info.mods)
    display_mods = mods if mods else ["NM"]
    mod_h = 34
    mod_y = pill_y - 2

    mod_images: list[Image.Image] = []
    for m in display_mods:
        # Как в osu!lazer: скорость пишется ТОЛЬКО если она нестандартная
        ext_label: str | None = None
        def_rate = default_rate_for_mod(m)
        if def_rate is not None and custom_rate is not None and abs(custom_rate - def_rate) > 0.005:
            ext_label = f"{custom_rate:.2f}x"
        mod_images.append(_render_lazer_mod_icon(m, target_h=mod_h, extended_label=ext_label))

    mod_gap = 4
    total_mods_w = sum(im.width for im in mod_images) + mod_gap * (len(mod_images) - 1)
    mx = right_edge - total_mods_w
    for im in mod_images:
        canvas.alpha_composite(im, (mx, mod_y))
        mx += im.width + mod_gap

    # Название трека (Torus-Alternate-Bold как в osu!lazer!)
    title_str = f_title.truncate(stats.title, info_w)
    f_title.draw(canvas, (info_x, 66), title_str, (255, 255, 255), anchor="lt")

    # Исполнитель • маппер (Torus-SemiBold)
    artist_mapper = f"{stats.artist}  •  mapped by {stats.creator}"
    artist_str = f_sub.truncate(artist_mapper, info_w)
    f_sub.draw(canvas, (info_x, 102), artist_str, (186, 192, 212), anchor="lt")

    # Сложность в цвет сложности (Torus-Bold)
    diff_str = f_diff.truncate(f"[{stats.version}]", info_w)
    f_diff.draw(canvas, (info_x, 128), diff_str, accent_colour, anchor="lt")

    # Раздельные скруглённые капсулы Времени и BPM (белый текст, без объектов)
    eff = apply_mods_to_stats(stats, replay_info.mods, mode=replay_info.mode, custom_rate=custom_rate)
    _, len_eff, _ = eff["length"]
    _, bpm_eff, bpm_dir = eff["bpm"]

    meta_y = 154
    meta_h = 28
    meta_r = meta_h * 0.5  # Полная капсула!
    meta_cy = meta_y + meta_h * 0.5
    chip_x = info_x
    white = (255, 255, 255)

    # Капсула 1: Время (clock.png + белый текст, без стрелки)
    len_txt = _format_duration(len_eff)
    len_w = int(math.ceil(f_meta.measure(len_txt))) + 42
    _draw_rounded_rect_aa(
        canvas,
        (chip_x, meta_y, chip_x + len_w, meta_y + meta_h),
        radius=meta_r,
        fill=SURFACE_CHIP,
        outline=SURFACE_BORDER,
        width=1,
    )
    _paste_icon(canvas, "clock.png", chip_x + 11, int(round(meta_cy - 7.5)), 15, white)
    f_meta.draw(canvas, (chip_x + 31, meta_cy), len_txt, white, anchor="lm")
    chip_x += len_w + 10

    # Капсула 2: BPM (metronome.png + белый текст + белый треугольник ▲/▼ при ускорении/замедлении)
    bpm_txt = f"{int(round(bpm_eff))} BPM"
    bpm_txt_w = f_meta.measure(bpm_txt)
    tri_extra = 16 if bpm_dir != 0 else 0
    bpm_w = int(math.ceil(bpm_txt_w)) + 42 + tri_extra
    _draw_rounded_rect_aa(
        canvas,
        (chip_x, meta_y, chip_x + bpm_w, meta_y + meta_h),
        radius=meta_r,
        fill=SURFACE_CHIP,
        outline=SURFACE_BORDER,
        width=1,
    )
    _paste_icon(canvas, "metronome.png", chip_x + 11, int(round(meta_cy - 8)), 16, white)
    f_meta.draw(canvas, (chip_x + 32, meta_cy), bpm_txt, white, anchor="lm")
    if bpm_dir != 0:
        tri_x = chip_x + 32 + bpm_txt_w + 10.5
        tri_y = meta_cy - (1.0 if bpm_dir > 0 else 0.5)
        _draw_sort_triangle(canvas, tri_x, tri_y, bpm_dir, white, width=9.0, height=5.2)

    # 3. Скруглённая непрозрачная панель сложности (2x2: CS, AR, OD, HP)
    panel_x, panel_y = pad, 200
    panel_w, panel_h = W - pad * 2, 94
    _draw_rounded_rect_aa(
        canvas,
        (panel_x, panel_y, panel_x + panel_w, panel_y + panel_h),
        radius=22,
        fill=SURFACE_PANEL,
        outline=SURFACE_BORDER,
        width=1,
    )

    cs_base, cs_eff, cs_dir = eff["cs"]
    ar_base, ar_eff, ar_dir = eff["ar"]
    od_base, od_eff, od_dir = eff["od"]
    hp_base, hp_eff, hp_dir = eff["hp"]

    cs_lbl = "KEYS" if replay_info.mode == 3 else "CS"
    cs_str = str(int(round(cs_eff))) if replay_info.mode == 3 else _format_stat(cs_eff)

    grid_items = [
        (0, 0, cs_lbl, cs_base, cs_eff, 10.0, cs_str, cs_dir),
        (1, 0, "AR", ar_base, ar_eff, 11.0, _format_stat(ar_eff), ar_dir),
        (0, 1, "OD", od_base, od_eff, 11.0, _format_stat(od_eff), od_dir),
        (1, 1, "HP", hp_base, hp_eff, 10.0, _format_stat(hp_eff), hp_dir),
    ]

    mid_x = panel_x + panel_w // 2
    draw = ImageDraw.Draw(canvas)
    draw.line((mid_x, panel_y + 18, mid_x, panel_y + panel_h - 18), fill=(*SURFACE_DIVIDER, 255), width=1)

    half_w = panel_w // 2
    row_centers = (panel_y + 28, panel_y + 66)
    inner_pad = 24
    lbl_w = 50
    val_area_w = 66
    bar_h = 9

    for col_i, row_i, lbl, base_v, eff_v, max_v, val_str, direction in grid_items:
        cell_x = panel_x + col_i * half_w
        cy = row_centers[row_i]

        f_stat_lbl.draw(canvas, (cell_x + inner_pad, cy), lbl, (176, 182, 204), anchor="lm")

        bx = cell_x + inner_pad + lbl_w
        bw = half_w - inner_pad * 2 - lbl_w - val_area_w - 14
        _draw_diff_bar(
            canvas,
            x=bx,
            y=int(round(cy - bar_h * 0.5)),
            width=bw,
            height=bar_h,
            base_val=base_v,
            eff_val=eff_v,
            max_val=max_v,
            base_colour=accent_colour,
        )

        # Значение + треугольник ▲/▼ как на скриншотах osu!lazer
        val_col = _stat_text_colour(direction)
        vx = bx + bw + 14
        vw = f_stat_val.draw(canvas, (vx, cy), val_str, val_col, anchor="lm")
        if direction != 0:
            # Как в BeatmapTitleWedge.StatisticDifficulty.cs (Top = -4f, Left = 2)
            tri_x = vx + vw + 9.0
            tri_y = cy - 2.0
            _draw_sort_triangle(canvas, tri_x, tri_y, direction, val_col, width=10.5, height=5.8)

    # 4. Нижняя строка: скруглённая аватарка + игрок слева | точность, комбо, 300/100/50/miss справа
    foot_y = 313
    av_sz = 38
    av_r = 13
    foot_cy = foot_y + av_sz * 0.5
    fx = pad

    av_loaded = False
    if avatar_path is not None and avatar_path.is_file():
        try:
            av_src = Image.open(avatar_path).convert("RGB")
            av_img = _rounded_image(av_src, (av_sz, av_sz), radius=av_r)
            canvas.alpha_composite(av_img, (fx, foot_y))
            _draw_rounded_rect_aa(
                canvas,
                (fx, foot_y, fx + av_sz, foot_y + av_sz),
                radius=av_r,
                outline=SURFACE_BORDER,
                width=1,
            )
            av_loaded = True
        except Exception:
            av_loaded = False

    if not av_loaded:
        _draw_rounded_rect_aa(
            canvas,
            (fx, foot_y, fx + av_sz, foot_y + av_sz),
            radius=av_r,
            fill=SURFACE_CHIP,
            outline=SURFACE_BORDER,
            width=1,
        )
        initial = (replay_info.player_name.strip()[:1] or "?").upper()
        f_footer_b.draw(canvas, (fx + av_sz * 0.5, foot_cy), initial, white, anchor="mm")

    fx += av_sz + 12
    player_name = f_footer_b.truncate(replay_info.player_name or "Guest", 260)
    f_footer_b.draw(canvas, (fx, foot_cy), player_name, white, anchor="lm")

    sep_bullet = "   •   "
    sep_slash = " / "
    acc = replay_info.accuracy
    tokens: list[tuple[str, tuple[int, int, int], OsuFontRenderer]] = []
    if acc is not None:
        tokens.append((f"{acc:.2f}%", white, f_footer_b))
    if replay_info.max_combo > 0:
        if tokens:
            tokens.append((sep_bullet, (124, 130, 152), f_footer))
        tokens.append((f"{replay_info.max_combo}x", (222, 226, 240), f_footer))
    if (replay_info.n300 + replay_info.n100 + replay_info.n50 + replay_info.nmiss) > 0:
        if tokens:
            tokens.append((sep_bullet, (124, 130, 152), f_footer))
        tokens.append((str(replay_info.n300), OSU_BLUE1, f_footer))
        tokens.append((sep_slash, (124, 130, 152), f_footer))
        tokens.append((str(replay_info.n100), (136, 218, 32), f_footer))
        tokens.append((sep_slash, (124, 130, 152), f_footer))
        tokens.append((str(replay_info.n50), OSU_YELLOW, f_footer))
        tokens.append((sep_slash, (124, 130, 152), f_footer))
        miss_col = OSU_RED1 if replay_info.nmiss > 0 else (146, 152, 174)
        tokens.append((f"{replay_info.nmiss} miss", miss_col, f_footer))

    total_rw = sum(fn.measure(t) for t, _, fn in tokens)
    rx = right_edge - total_rw
    for t_str, t_col, fn in tokens:
        rx += fn.draw(canvas, (rx, foot_cy), t_str, t_col, anchor="lm")

    output_path.parent.mkdir(parents=True, exist_ok=True)
    canvas.convert("RGB").save(output_path, format="PNG", optimize=True)
    return output_path
