"""Парсер заголовка файлов реплеев osu! (.osr)."""

from __future__ import annotations

import lzma
import struct
from dataclasses import dataclass
from pathlib import Path

GAME_MODES = {
    0: "osu!",
    1: "osu!taiko",
    2: "osu!catch",
    3: "osu!mania",
}


@dataclass(slots=True)
class ReplayInfo:
    mode: int
    game_version: int
    beatmap_md5: str
    player_name: str
    replay_md5: str
    mods: int = 0
    duration_sec: float | None = None
    n300: int = 0
    n100: int = 0
    n50: int = 0
    ngeki: int = 0
    nkatu: int = 0
    nmiss: int = 0
    score: int = 0
    max_combo: int = 0
    perfect: bool = False

    @property
    def mode_name(self) -> str:
        return GAME_MODES.get(self.mode, f"mode_{self.mode}")

    @property
    def accuracy(self) -> float | None:
        if self.mode == 0:  # osu!
            total = self.n300 + self.n100 + self.n50 + self.nmiss
            if total <= 0:
                return None
            return (300 * self.n300 + 100 * self.n100 + 50 * self.n50) / (300 * total) * 100.0
        if self.mode == 1:  # taiko
            total = self.n300 + self.n100 + self.nmiss
            if total <= 0:
                return None
            return (self.n300 + 0.5 * self.n100) / total * 100.0
        if self.mode == 2:  # catch
            total = self.n300 + self.n100 + self.n50 + self.nkatu + self.nmiss
            if total <= 0:
                return None
            return (self.n300 + self.n100 + self.n50) / total * 100.0
        if self.mode == 3:  # mania
            total = self.ngeki + self.n300 + self.nkatu + self.n100 + self.n50 + self.nmiss
            if total <= 0:
                return None
            return (
                300 * (self.ngeki + self.n300) + 200 * self.nkatu + 100 * self.n100 + 50 * self.n50
            ) / (300 * total) * 100.0
        return None


def _read_uleb128(data: bytes, offset: int) -> tuple[int, int]:
    result = 0
    shift = 0
    while True:
        if offset >= len(data):
            raise ValueError("Неожиданный конец .osr при чтении ULEB128.")
        byte = data[offset]
        offset += 1
        result |= (byte & 0x7F) << shift
        if (byte & 0x80) == 0:
            return result, offset
        shift += 7
        if shift > 35:
            raise ValueError("Некорректное значение ULEB128 в .osr.")


def _read_osu_string(data: bytes, offset: int) -> tuple[str, int]:
    if offset >= len(data):
        raise ValueError("Неожиданный конец .osr при чтении строки.")
    flag = data[offset]
    offset += 1
    if flag == 0x00:
        return "", offset
    if flag != 0x0B:
        raise ValueError(f"Неожиданный маркер строки в .osr: 0x{flag:02x}")
    length, offset = _read_uleb128(data, offset)
    end = offset + length
    if end > len(data):
        raise ValueError("Длина строки выходит за пределы файла .osr.")
    return data[offset:end].decode("utf-8", errors="replace"), end


def _parse_lzma_replay_duration_sec(lzma_bytes: bytes, mods: int) -> float | None:
    """Распаковывает LZMA-кадры .osr и вычисляет реальную длительность реплея с учётом DT/HT."""
    if not lzma_bytes:
        return None
    try:
        text = lzma.decompress(lzma_bytes).decode("ascii", errors="ignore")
    except Exception:
        return None

    total_ms = 0
    for frame in text.split(","):
        if not frame:
            continue
        bar = frame.find("|")
        if bar <= 0:
            continue
        try:
            dt = int(frame[:bar])
        except ValueError:
            continue
        if dt == -12345:
            continue
        total_ms += dt

    if total_ms <= 0:
        return None

    # Учитываем DT (64) / NC (512) -> 1.5x быстрее, HT (256) -> 0.75x медленнее
    rate = 1.0
    if mods & (64 | 512):
        rate = 1.5
    elif mods & 256:
        rate = 0.75

    return max(5.0, (total_ms / 1000.0) / rate)


def parse_osr_header(replay_path: Path | str) -> ReplayInfo:
    """Извлекает базовые метаданные (включая MD5-хеш карты и длительность) из файла .osr."""
    path = Path(replay_path)
    data = path.read_bytes()

    if len(data) < 7:
        raise ValueError("Файл .osr слишком короткий или повреждён.")

    mode = data[0]
    (game_version,) = struct.unpack_from("<I", data, 1)
    offset = 5

    beatmap_md5, offset = _read_osu_string(data, offset)
    player_name, offset = _read_osu_string(data, offset)
    replay_md5, offset = _read_osu_string(data, offset)

    beatmap_md5 = beatmap_md5.strip().lower()
    if len(beatmap_md5) != 32 or any(c not in "0123456789abcdef" for c in beatmap_md5):
        raise ValueError(f"Некорректный MD5-хеш карты в .osr: {beatmap_md5!r}")

    mods = 0
    duration_sec: float | None = None
    n300 = n100 = n50 = ngeki = nkatu = nmiss = 0
    score = 0
    max_combo = 0
    perfect = False
    # 6 x uint16 (hits) + uint32 (score) + uint16 (combo) + uint8 (perfect) + uint32 (mods) = 23 байта
    if offset + 23 <= len(data):
        n300, n100, n50, ngeki, nkatu, nmiss, score, max_combo, perf_byte, mods = struct.unpack_from(
            "<HHHHHHIHBI", data, offset
        )
        perfect = bool(perf_byte)
        pos = offset + 23
        try:
            _, pos = _read_osu_string(data, pos)  # life bar graph
            pos += 8  # int64 timestamp
            if pos + 4 <= len(data):
                (replay_len,) = struct.unpack_from("<i", data, pos)
                pos += 4
                if replay_len > 0 and pos + replay_len <= len(data):
                    duration_sec = _parse_lzma_replay_duration_sec(data[pos : pos + replay_len], mods)
        except Exception:
            duration_sec = None

    return ReplayInfo(
        mode=mode,
        game_version=game_version,
        beatmap_md5=beatmap_md5,
        player_name=player_name,
        replay_md5=replay_md5.strip().lower(),
        mods=mods,
        duration_sec=duration_sec,
        n300=n300,
        n100=n100,
        n50=n50,
        ngeki=ngeki,
        nkatu=nkatu,
        nmiss=nmiss,
        score=score,
        max_combo=max_combo,
        perfect=perfect,
    )
