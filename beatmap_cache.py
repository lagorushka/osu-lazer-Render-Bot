"""Загрузка карт osu! (.osz) по MD5-хешу с зеркал, веб-данные для карточки и локальный кэш."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import shutil
import time
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable

import aiohttp

logger = logging.getLogger(__name__)

DEFAULT_MAX_CACHE_BYTES = 5 * 1024 * 1024 * 1024  # 5 GiB
USER_AGENT = "osu-lazer-render-bot/1.0 (+https://github.com/ppy/osu)"

_INVALID_FILENAME_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')
_MULTISPACE_RE = re.compile(r"\s+")


@dataclass(slots=True)
class BeatmapLookupResult:
    beatmapset_id: int
    beatmap_id: int | None = None
    artist: str = ""
    title: str = ""
    creator: str = ""
    version: str = ""
    cs: float | None = None
    ar: float | None = None
    od: float | None = None
    hp: float | None = None
    bpm: float | None = None
    length_sec: float | None = None
    object_count: int = 0
    difficulty_rating: float | None = None
    cover_url: str | None = None
    mirror: str = ""

    @property
    def display_name(self) -> str:
        if self.artist and self.title:
            return f"{self.artist} - {self.title}"
        if self.title:
            return self.title
        return f"Beatmapset #{self.beatmapset_id}"


@dataclass(slots=True)
class CacheResult:
    osz_path: Path | None
    from_cache: bool = False
    mirror: str | None = None
    beatmapset_id: int | None = None
    display_name: str | None = None
    evicted_files: list[str] = field(default_factory=list)
    error: str | None = None


def _sanitize_filename(text: str, max_len: int = 120) -> str:
    cleaned = _INVALID_FILENAME_RE.sub(" ", text)
    cleaned = _MULTISPACE_RE.sub(" ", cleaned).strip(" .")
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len].rstrip(" .")
    return cleaned


def _build_osz_filename(beatmapset_id: int, artist: str, title: str) -> str:
    parts = [str(beatmapset_id)]
    if artist:
        parts.append(artist)
    if title:
        parts.append(title)
    base = _sanitize_filename(" - ".join(parts), max_len=140)
    if not base:
        base = str(beatmapset_id)
    return f"{base}.osz"


def _parse_osu_metadata(content: bytes) -> tuple[str, str]:
    """Извлекает Artist и Title из секции [Metadata] файла .osu."""
    artist = ""
    title = ""
    in_metadata = False
    for raw_line in content.decode("utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("//"):
            continue
        if line.startswith("[") and line.endswith("]"):
            if in_metadata:
                break
            in_metadata = line.lower() == "[metadata]"
            continue
        if not in_metadata or ":" not in line:
            continue
        key, value = line.split(":", 1)
        key_l = key.strip().lower()
        val = value.strip()
        if key_l == "artist" and not artist:
            artist = val
        elif key_l == "title" and not title:
            title = val
        if artist and title:
            break
    return artist, title


def _extract_osz_info(osz_path: Path, preferred_md5: str | None = None) -> tuple[set[str], str, str]:
    """Проверяет целостность .osz (ZIP) и возвращает (md5s, artist, title) из .osu внутри."""
    md5s: set[str] = set()
    artist = ""
    title = ""
    preferred_md5 = preferred_md5.lower() if preferred_md5 else None

    with zipfile.ZipFile(osz_path, "r") as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            if info.filename.lower().endswith(".osu"):
                content = zf.read(info)
                file_md5 = hashlib.md5(content).hexdigest().lower()
                md5s.add(file_md5)
                if (not artist and not title) or (preferred_md5 and file_md5 == preferred_md5):
                    a, t = _parse_osu_metadata(content)
                    if a or t:
                        artist, title = a, t
    if not md5s:
        raise ValueError("Архив .osz не содержит ни одного файла .osu.")
    return md5s, artist, title


def _extract_lookup_from_payload(
    data: Any,
    md5: str,
    mirror_name: str,
) -> BeatmapLookupResult | None:
    """Универсально извлекает beatmapset_id, artist и title из JSON разных зеркал."""
    md5 = md5.lower()

    def _to_float(val: Any) -> float | None:
        if val is None or val == "":
            return None
        try:
            return float(val)
        except (TypeError, ValueError):
            return None

    def _to_int(val: Any) -> int | None:
        if val is None or val == "":
            return None
        try:
            res = int(val)
            return res if res > 0 else None
        except (TypeError, ValueError):
            return None

    def _from_beatmap_obj(obj: dict[str, Any]) -> BeatmapLookupResult | None:
        bm_set = (
            obj.get("beatmapset")
            if isinstance(obj.get("beatmapset"), dict)
            else (obj.get("set") if isinstance(obj.get("set"), dict) else {})
        )
        bm_entry: dict[str, Any] = obj
        set_id = (
            obj.get("beatmapset_id")
            or bm_set.get("id")
            or obj.get("SetID")
            or obj.get("set_id")
        )
        # Если объект сам является beatmapset (как в ответе Nerinyan /search)
        if not set_id and isinstance(obj.get("beatmaps"), list):
            bm_set = obj
            for bm in obj["beatmaps"]:
                if isinstance(bm, dict) and str(bm.get("checksum", "")).lower() == md5:
                    bm_entry = bm
                    set_id = bm.get("beatmapset_id") or obj.get("id")
                    break
            if not set_id and obj.get("id"):
                # Подходит только если список beatmaps пуст или checksum не возвращён
                if not any(isinstance(b, dict) and b.get("checksum") for b in obj["beatmaps"]):
                    set_id = obj.get("id")
                    if obj["beatmaps"] and isinstance(obj["beatmaps"][0], dict):
                        bm_entry = obj["beatmaps"][0]

        set_id_int = _to_int(set_id)
        if set_id_int is None:
            return None

        bm_id_int = _to_int(
            bm_entry.get("id")
            if bm_entry is not bm_set
            else bm_entry.get("beatmap_id")
        ) or _to_int(obj.get("beatmap_id"))

        artist = str(
            bm_set.get("artist")
            or obj.get("artist")
            or obj.get("Artist")
            or ""
        ).strip()
        title = str(
            bm_set.get("title")
            or obj.get("title")
            or obj.get("Title")
            or ""
        ).strip()
        creator = str(
            bm_set.get("creator")
            or obj.get("creator")
            or obj.get("Creator")
            or ""
        ).strip()
        version = str(
            bm_entry.get("version")
            or obj.get("version")
            or obj.get("DiffName")
            or ""
        ).strip()

        covers = bm_set.get("covers") if isinstance(bm_set.get("covers"), dict) else {}
        cover_url = (
            covers.get("list@2x")
            or covers.get("card@2x")
            or covers.get("cover@2x")
            or covers.get("list")
            or f"https://assets.ppy.sh/beatmaps/{set_id_int}/covers/list@2x.jpg"
        )

        obj_count = 0
        for k in ("count_circles", "count_sliders", "count_spinners"):
            v = _to_int(bm_entry.get(k))
            if v:
                obj_count += v

        return BeatmapLookupResult(
            beatmapset_id=set_id_int,
            beatmap_id=bm_id_int,
            artist=artist,
            title=title,
            creator=creator,
            version=version,
            cs=_to_float(bm_entry.get("cs")),
            ar=_to_float(bm_entry.get("ar")),
            od=_to_float(bm_entry.get("accuracy") if bm_entry.get("accuracy") is not None else bm_entry.get("od")),
            hp=_to_float(bm_entry.get("drain") if bm_entry.get("drain") is not None else bm_entry.get("hp")),
            bpm=_to_float(bm_entry.get("bpm") if bm_entry.get("bpm") is not None else bm_set.get("bpm")),
            length_sec=_to_float(bm_entry.get("hit_length") or bm_entry.get("total_length")),
            object_count=obj_count,
            difficulty_rating=_to_float(bm_entry.get("difficulty_rating")),
            cover_url=str(cover_url) if cover_url else None,
            mirror=mirror_name,
        )

    if isinstance(data, dict):
        # Иногда API оборачивает ответ в {"beatmap": ...} или {"data": ...}
        for key in ("beatmap", "data"):
            nested = data.get(key)
            if isinstance(nested, (dict, list)):
                res = _extract_lookup_from_payload(nested, md5, mirror_name)
                if res is not None:
                    return res
        return _from_beatmap_obj(data)

    if isinstance(data, list):
        # Сначала ищем точное совпадение по checksum/md5
        for item in data:
            if not isinstance(item, dict):
                continue
            if str(item.get("checksum") or item.get("md5") or "").lower() == md5:
                res = _from_beatmap_obj(item)
                if res is not None:
                    return res
            beatmaps = item.get("beatmaps")
            if isinstance(beatmaps, list):
                for bm in beatmaps:
                    if isinstance(bm, dict) and str(bm.get("checksum") or bm.get("md5") or "").lower() == md5:
                        res = _from_beatmap_obj(item)
                        if res is not None:
                            return res
        # Если в списке один элемент без явного checksum — попробуем его
        if len(data) == 1 and isinstance(data[0], dict):
            return _from_beatmap_obj(data[0])

    return None


class BeatmapMirrorCache:
    """Управляет скачиванием .osz без видео с зеркал и кэшем в папке temp с лимитом размера."""

    def __init__(
        self,
        temp_dir: Path,
        work_dir: Path,
        index_path: Path,
        max_cache_bytes: int = DEFAULT_MAX_CACHE_BYTES,
    ) -> None:
        self.temp_dir = Path(temp_dir)
        self.work_dir = Path(work_dir)
        self.index_path = Path(index_path)
        self.max_cache_bytes = max_cache_bytes
        self._lock = asyncio.Lock()

        self.temp_dir.mkdir(parents=True, exist_ok=True)
        self.work_dir.mkdir(parents=True, exist_ok=True)

        self._index: dict[str, dict[str, Any]] = self._load_index()
        self._sync_index_with_disk()

    def _load_index(self) -> dict[str, dict[str, Any]]:
        if not self.index_path.exists():
            return {}
        try:
            raw = json.loads(self.index_path.read_text(encoding="utf-8"))
            files = raw.get("files") if isinstance(raw, dict) else None
            if isinstance(files, dict):
                return {str(k): v for k, v in files.items() if isinstance(v, dict)}
        except Exception as exc:
            logger.warning("Не удалось прочитать индекс кэша %s: %s", self.index_path, exc)
        return {}

    def _save_index(self) -> None:
        payload = {"files": self._index}
        tmp_path = self.index_path.with_suffix(".json.tmp")
        tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp_path.replace(self.index_path)

    def _sync_index_with_disk(self) -> None:
        """Синхронизирует индекс с реальными .osz файлами в папке temp."""
        changed = False
        existing_files = {p.name: p for p in self.temp_dir.glob("*.osz") if p.is_file()}

        # Удаляем из индекса записи для файлов, которых больше нет на диске
        for fname in list(self._index.keys()):
            if fname not in existing_files:
                del self._index[fname]
                changed = True

        # Индексируем .osz файлы в temp, которых ещё нет в индексе
        for fname, path in existing_files.items():
            stat = path.stat()
            entry = self._index.get(fname)
            if entry is None:
                try:
                    md5s_set, artist, title = _extract_osz_info(path)
                    md5s = sorted(md5s_set)
                except Exception:
                    md5s = []
                    artist, title = "", path.stem
                # Пробуем достать beatmapset_id из начала имени файла, если оно вида "12345 - ..."
                match = re.match(r"^(\d+)\b", fname)
                bm_set_id = int(match.group(1)) if match else None
                self._index[fname] = {
                    "beatmapset_id": bm_set_id,
                    "artist": artist,
                    "title": title or path.stem,
                    "md5s": md5s,
                    "downloaded_at": stat.st_mtime,
                    "size": stat.st_size,
                    "mirror": "local",
                }
                changed = True
            elif entry.get("size") != stat.st_size:
                entry["size"] = stat.st_size
                changed = True

        if changed:
            self._save_index()

    def get_cache_stats(self) -> tuple[int, int]:
        """Возвращает (количество_файлов, суммарный_размер_в_байтах) в папке temp."""
        count = 0
        total = 0
        for p in self.temp_dir.glob("*.osz"):
            if p.is_file():
                count += 1
                total += p.stat().st_size
        return count, total

    def _find_cached_by_md5(self, md5: str) -> tuple[str, dict[str, Any], Path] | None:
        md5 = md5.lower()
        for fname, entry in self._index.items():
            md5s = entry.get("md5s") or []
            if md5 in md5s:
                path = self.temp_dir / fname
                if path.is_file():
                    return fname, entry, path
        return None

    def _find_cached_by_set_id(self, beatmapset_id: int) -> tuple[str, dict[str, Any], Path] | None:
        for fname, entry in self._index.items():
            if entry.get("beatmapset_id") == beatmapset_id:
                path = self.temp_dir / fname
                if path.is_file():
                    return fname, entry, path
        return None

    def _evict_oldest_for_size(self, needed_bytes: int, exclude_filename: str | None = None) -> list[str]:
        """Удаляет самые старые по дате скачивания .osz из temp, чтобы уложиться в max_cache_bytes."""
        items: list[tuple[float, str, Path, int]] = []
        total_bytes = 0

        for path in self.temp_dir.glob("*.osz"):
            if not path.is_file():
                continue
            fname = path.name
            if exclude_filename and fname == exclude_filename:
                continue
            size = path.stat().st_size
            entry = self._index.get(fname)
            downloaded_at = float(entry["downloaded_at"]) if entry and "downloaded_at" in entry else path.stat().st_mtime
            items.append((downloaded_at, fname, path, size))
            total_bytes += size

        if total_bytes + needed_bytes <= self.max_cache_bytes:
            return []

        # FIFO: удаляем самые старые скачанные карты первыми
        items.sort(key=lambda x: (x[0], x[1]))
        evicted: list[str] = []

        for _, fname, path, size in items:
            if total_bytes + needed_bytes <= self.max_cache_bytes:
                break
            try:
                path.unlink(missing_ok=True)
                self._index.pop(fname, None)
                total_bytes -= size
                evicted.append(fname)
                logger.info("Кэш > %.2f ГБ: удалена старая карта %s (%.1f МБ)", self.max_cache_bytes / (1024**3), fname, size / (1024**2))
            except OSError as exc:
                logger.warning("Не удалось удалить старую карту %s: %s", fname, exc)

        if evicted:
            self._save_index()

        return evicted

    async def _lookup_md5_on_mirrors(
        self,
        session: aiohttp.ClientSession,
        md5: str,
    ) -> tuple[BeatmapLookupResult | None, list[str]]:
        """Ищет beatmapset_id по MD5-хешу на Mino, Nerinyan и osu.direct."""
        endpoints: list[tuple[str, str]] = [
            ("Mino", f"https://catboy.best/api/v2/md5/{md5}"),
            ("osu.direct", f"https://osu.direct/api/v2/md5/{md5}"),
            ("Nerinyan", f"https://api.nerinyan.moe/search?q={md5}"),
        ]
        errors: list[str] = []

        for mirror_name, url in endpoints:
            try:
                async with session.get(url, timeout=aiohttp.ClientTimeout(total=15)) as resp:
                    if resp.status != 200:
                        errors.append(f"{mirror_name}: HTTP {resp.status}")
                        continue
                    data = await resp.json(content_type=None)
                    result = _extract_lookup_from_payload(data, md5, mirror_name)
                    if result is not None:
                        return result, errors
                    errors.append(f"{mirror_name}: карта не найдена в ответе")
            except Exception as exc:
                errors.append(f"{mirror_name}: {exc}")

        return None, errors

    async def _download_osz_from_url(
        self,
        session: aiohttp.ClientSession,
        url: str,
        dest_path: Path,
    ) -> None:
        timeout = aiohttp.ClientTimeout(total=180, sock_connect=15, sock_read=30)
        async with session.get(url, timeout=timeout, allow_redirects=True) as resp:
            if resp.status != 200:
                raise RuntimeError(f"HTTP {resp.status}")

            content_type = (resp.headers.get("Content-Type") or "").lower()
            if "text/html" in content_type or "application/json" in content_type:
                raise RuntimeError(f"неожиданный Content-Type: {content_type}")

            bytes_written = 0
            with dest_path.open("wb") as f:
                async for chunk in resp.content.iter_chunked(65536):
                    if not chunk:
                        continue
                    f.write(chunk)
                    bytes_written += len(chunk)

            if bytes_written < 512:
                raise RuntimeError(f"слишком маленький файл ({bytes_written} Б)")

    async def find_cached(self, beatmap_md5: str) -> CacheResult | None:
        """Быстро проверяет наличие карты в локальном кэше temp по MD5."""
        md5 = beatmap_md5.strip().lower()
        async with self._lock:
            self._sync_index_with_disk()
            cached = self._find_cached_by_md5(md5)
            if cached is None:
                return None
            _, entry, path = cached
            artist = entry.get("artist") or ""
            title = entry.get("title") or path.stem
            display = f"{artist} - {title}" if artist and title else title
            return CacheResult(
                osz_path=path,
                from_cache=True,
                mirror=entry.get("mirror"),
                beatmapset_id=entry.get("beatmapset_id"),
                display_name=display,
            )

    async def lookup_beatmap(self, beatmap_md5: str) -> tuple[BeatmapLookupResult | None, list[str]]:
        """Ищет метаданные карты по MD5 через зеркала (Mino -> osu.direct -> Nerinyan)."""
        md5 = beatmap_md5.strip().lower()
        headers = {"User-Agent": USER_AGENT}
        async with aiohttp.ClientSession(headers=headers) as session:
            return await self._lookup_md5_on_mirrors(session, md5)

    async def fetch_web_beatmap_assets(
        self,
        lookup: BeatmapLookupResult,
    ) -> tuple[bytes | None, bytes | None]:
        """
        Параллельно скачивает лёгкий файл .osu с osu.ppy.sh (для точного расчёта звёзд и метаданных)
        и обложку с assets.ppy.sh — занимает ~0.4–0.9 с до скачивания полного .osz.
        """
        headers = {"User-Agent": USER_AGENT}

        async def _fetch_osu(session: aiohttp.ClientSession) -> bytes | None:
            if not lookup.beatmap_id:
                return None
            urls = [
                f"https://osu.ppy.sh/osu/{lookup.beatmap_id}",
                f"https://catboy.best/osu/{lookup.beatmap_id}",
            ]
            for url in urls:
                try:
                    async with session.get(url, timeout=aiohttp.ClientTimeout(total=10)) as resp:
                        if resp.status != 200:
                            continue
                        data = await resp.read()
                        if len(data) >= 64 and b"osu file format" in data[:128]:
                            return data
                except Exception:
                    continue
            return None

        async def _fetch_cover(session: aiohttp.ClientSession) -> bytes | None:
            urls: list[str] = []
            if lookup.cover_url:
                urls.append(lookup.cover_url)
            set_id = lookup.beatmapset_id
            for fallback in (
                f"https://assets.ppy.sh/beatmaps/{set_id}/covers/list@2x.jpg",
                f"https://assets.ppy.sh/beatmaps/{set_id}/covers/card@2x.jpg",
                f"https://assets.ppy.sh/beatmaps/{set_id}/covers/cover@2x.jpg",
            ):
                if fallback not in urls:
                    urls.append(fallback)
            for url in urls:
                try:
                    async with session.get(url, timeout=aiohttp.ClientTimeout(total=8)) as resp:
                        if resp.status != 200:
                            continue
                        ct = (resp.headers.get("Content-Type") or "").lower()
                        if ct and "image" not in ct:
                            continue
                        data = await resp.read()
                        if len(data) >= 512:
                            return data
                except Exception:
                    continue
            return None

        async with aiohttp.ClientSession(headers=headers) as session:
            osu_bytes, bg_bytes = await asyncio.gather(
                _fetch_osu(session),
                _fetch_cover(session),
            )
            return osu_bytes, bg_bytes

    async def ensure_beatmap(
        self,
        beatmap_md5: str,
        on_status: Callable[[str], Awaitable[None]] | None = None,
        pre_lookup: BeatmapLookupResult | None = None,
    ) -> CacheResult:
        """
        Гарантирует наличие .osz в папке temp (берёт из кэша или скачивает с зеркал).
        При превышении лимита 5 ГБ удаляет самые старые скачанные карты.
        """
        md5 = beatmap_md5.strip().lower()

        async def _notify(msg: str) -> None:
            if on_status is not None:
                try:
                    await on_status(msg)
                except Exception:
                    pass

        async with self._lock:
            self._sync_index_with_disk()

            # 1. Быстрая проверка локального кэша по MD5
            cached = self._find_cached_by_md5(md5)
            if cached is not None:
                _, entry, path = cached
                artist = entry.get("artist") or ""
                title = entry.get("title") or path.stem
                display = f"{artist} - {title}" if artist and title else title
                return CacheResult(
                    osz_path=path,
                    from_cache=True,
                    mirror=entry.get("mirror"),
                    beatmapset_id=entry.get("beatmapset_id"),
                    display_name=display,
                )

            # 2. Поиск beatmapset_id по MD5 на зеркалах (или используем уже найденный pre_lookup)
            headers = {"User-Agent": USER_AGENT}
            async with aiohttp.ClientSession(headers=headers) as session:
                if pre_lookup is not None:
                    lookup = pre_lookup
                    lookup_errors: list[str] = []
                else:
                    lookup, lookup_errors = await self._lookup_md5_on_mirrors(session, md5)
                if lookup is None:
                    return CacheResult(
                        osz_path=None,
                        error="Карта не найдена на зеркалах (" + "; ".join(lookup_errors) + ")",
                    )

                # Проверяем, не лежит ли этот beatmapset уже в кэше (например, для другой сложности)
                cached_set = self._find_cached_by_set_id(lookup.beatmapset_id)
                if cached_set is not None:
                    fname, entry, path = cached_set
                    md5s = set(entry.get("md5s") or [])
                    if md5 in md5s:
                        return CacheResult(
                            osz_path=path,
                            from_cache=True,
                            mirror=entry.get("mirror"),
                            beatmapset_id=lookup.beatmapset_id,
                            display_name=lookup.display_name,
                        )

                # 3. Скачивание .osz (включая видео/сториборды) с зеркал (Mino -> Nerinyan -> osu.direct)
                download_mirrors: list[tuple[str, str]] = [
                    ("Mino", f"https://catboy.best/d/{lookup.beatmapset_id}"),
                    ("Nerinyan", f"https://api.nerinyan.moe/d/{lookup.beatmapset_id}"),
                    ("osu.direct", f"https://osu.direct/api/d/{lookup.beatmapset_id}"),
                ]

                dl_errors: list[str] = []
                best_part_path: Path | None = None
                best_mirror: str | None = None
                best_md5s: set[str] = set()
                best_artist = lookup.artist
                best_title = lookup.title
                matched_exact_md5 = False

                await _notify(f"Скачиваю битмап «{lookup.display_name}» с зеркал...")

                try:
                    for mirror_name, url in download_mirrors:
                        part_path = self.work_dir / f".dl_{lookup.beatmapset_id}_{mirror_name}_{int(time.time() * 1000)}.osz.part"
                        try:
                            await self._download_osz_from_url(session, url, part_path)
                            extracted_md5s, osu_artist, osu_title = await asyncio.to_thread(
                                _extract_osz_info, part_path, md5
                            )
                        except Exception as exc:
                            part_path.unlink(missing_ok=True)
                            dl_errors.append(f"{mirror_name}: {exc}")
                            continue

                        resolved_artist = lookup.artist or osu_artist
                        resolved_title = lookup.title or osu_title

                        if md5 in extracted_md5s:
                            # Точное совпадение MD5 сложности внутри скачанного .osz
                            if best_part_path is not None:
                                best_part_path.unlink(missing_ok=True)
                            best_part_path = part_path
                            best_mirror = mirror_name
                            best_md5s = extracted_md5s
                            best_artist = resolved_artist
                            best_title = resolved_title
                            matched_exact_md5 = True
                            break

                        # Карта скачалась валидно, но MD5 чуть отличается (например, устаревший кэш на зеркале) —
                        # сохраним как запасной вариант и попробуем следующее зеркало.
                        dl_errors.append(f"{mirror_name}: архив без точного совпадения MD5")
                        if best_part_path is None:
                            best_part_path = part_path
                            best_mirror = mirror_name
                            best_md5s = extracted_md5s
                            best_artist = resolved_artist
                            best_title = resolved_title
                        else:
                            part_path.unlink(missing_ok=True)

                    if best_part_path is None:
                        return CacheResult(
                            osz_path=None,
                            beatmapset_id=lookup.beatmapset_id,
                            display_name=lookup.display_name,
                            error="Не удалось скачать .osz с зеркал (" + "; ".join(dl_errors) + ")",
                        )

                    # 4. Проверка лимита кэша (5 ГБ) и удаление самых старых скачанных карт
                    new_size = best_part_path.stat().st_size
                    target_filename = _build_osz_filename(
                        lookup.beatmapset_id, best_artist, best_title
                    )
                    target_path = self.temp_dir / target_filename

                    evicted = self._evict_oldest_for_size(
                        needed_bytes=new_size,
                        exclude_filename=target_filename,
                    )

                    if target_path.exists():
                        target_path.unlink(missing_ok=True)
                    shutil.move(str(best_part_path), str(target_path))
                    best_part_path = None  # уже перемещён

                    all_md5s = set(best_md5s)
                    if matched_exact_md5:
                        all_md5s.add(md5)

                    display_name = (
                        f"{best_artist} - {best_title}"
                        if best_artist and best_title
                        else (best_title or lookup.display_name)
                    )

                    self._index[target_filename] = {
                        "beatmapset_id": lookup.beatmapset_id,
                        "artist": best_artist,
                        "title": best_title,
                        "md5s": sorted(all_md5s),
                        "downloaded_at": time.time(),
                        "size": new_size,
                        "mirror": best_mirror or lookup.mirror,
                    }
                    self._save_index()

                    return CacheResult(
                        osz_path=target_path,
                        from_cache=False,
                        mirror=best_mirror,
                        beatmapset_id=lookup.beatmapset_id,
                        display_name=display_name,
                        evicted_files=evicted,
                    )
                finally:
                    if best_part_path is not None:
                        best_part_path.unlink(missing_ok=True)
