"""Загрузка и локальное кэширование аватарок игроков osu! по нику из .osr."""

from __future__ import annotations

import hashlib
import logging
import re
import time
import urllib.parse
from pathlib import Path

import aiohttp

logger = logging.getLogger(__name__)

USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) osu-lazer-render-bot/1.0"
DEFAULT_TTL_SECONDS = 6 * 3600  # 6 часов
MAX_AVATAR_BYTES = 10 * 1024 * 1024

_OG_IMAGE_RE = re.compile(r'property=["\']og:image["\'][^>]*content=["\']([^"\']+)["\']', re.IGNORECASE)
_OG_IMAGE_REV_RE = re.compile(r'content=["\']([^"\']+)["\'][^>]*property=["\']og:image["\']', re.IGNORECASE)
_APPY_URL_RE = re.compile(r"https://a\.ppy\.sh/\d+\?\d+\.[a-zA-Z0-9]+")
_USER_ID_RE = re.compile(r"/users/(\d+)")

_CONTENT_TYPE_EXT = {
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
}


class AvatarCache:
    """Скачивает аватарку игрока osu! и кэширует её в папке temp/avatars."""

    def __init__(self, cache_dir: Path, ttl_seconds: int = DEFAULT_TTL_SECONDS) -> None:
        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.ttl_seconds = ttl_seconds

    def _key(self, username: str) -> str:
        return hashlib.sha1(username.strip().lower().encode("utf-8")).hexdigest()[:16]

    def _find_cached(self, key: str) -> Path | None:
        for p in self.cache_dir.glob(f"{key}.*"):
            if p.is_file() and p.suffix.lower() != ".part" and p.stat().st_size > 100:
                return p
        return None

    async def get_avatar(self, username: str | None) -> Path | None:
        if not username or not username.strip():
            return None

        clean_name = username.strip()
        if clean_name.lower() in ("osu!", "autoplay", "guest"):
            return None

        key = self._key(clean_name)
        cached = self._find_cached(key)
        if cached is not None:
            age = time.time() - cached.stat().st_mtime
            if age < self.ttl_seconds:
                return cached

        try:
            downloaded = await self._fetch_from_osu(clean_name, key)
            if downloaded is not None:
                return downloaded
        except Exception as exc:
            logger.warning("Не удалось загрузить аватарку для %r: %s", clean_name, exc)

        # Если сеть недоступна — возвращаем устаревший кэш, если он есть
        return cached

    async def _fetch_from_osu(self, username: str, key: str) -> Path | None:
        profile_url = f"https://osu.ppy.sh/users/{urllib.parse.quote(username)}"
        timeout = aiohttp.ClientTimeout(total=12, sock_connect=6, sock_read=8)

        async with aiohttp.ClientSession(headers={"User-Agent": USER_AGENT}) as session:
            avatar_url: str | None = None
            async with session.get(profile_url, timeout=timeout, allow_redirects=True) as resp:
                if resp.status != 200:
                    return None
                final_url = str(resp.url)
                body = await resp.text(errors="ignore")

                m = _OG_IMAGE_RE.search(body) or _OG_IMAGE_REV_RE.search(body)
                if m and "a.ppy.sh/" in m.group(1):
                    avatar_url = m.group(1)
                else:
                    m2 = _APPY_URL_RE.search(body)
                    if m2:
                        avatar_url = m2.group(0)
                    else:
                        m_uid = _USER_ID_RE.search(final_url)
                        if m_uid:
                            avatar_url = f"https://a.ppy.sh/{m_uid.group(1)}"

            if not avatar_url or "avatar-guest" in avatar_url.lower():
                return None

            async with session.get(avatar_url, timeout=timeout, allow_redirects=True) as img_resp:
                if img_resp.status != 200:
                    return None
                ctype = (img_resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
                if not ctype.startswith("image/") or "svg" in ctype:
                    return None

                data = await img_resp.read()
                if len(data) < 100 or len(data) > MAX_AVATAR_BYTES:
                    return None

            ext = _CONTENT_TYPE_EXT.get(ctype, ".jpg")
            dest = self.cache_dir / f"{key}{ext}"
            part = self.cache_dir / f".{key}.part"
            part.write_bytes(data)

            # Удаляем старые файлы с другим расширением для того же игрока
            for old in self.cache_dir.glob(f"{key}.*"):
                if old != dest and old.is_file():
                    old.unlink(missing_ok=True)

            part.replace(dest)
            return dest
