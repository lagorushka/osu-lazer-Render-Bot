"""Репозиторий персональных скинов пользователей (.osk) в папке skins/."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import shutil
import time
import urllib.parse
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import aiohttp

logger = logging.getLogger(__name__)

MAX_SKIN_DOWNLOAD_BYTES = 250 * 1024 * 1024  # 250 МБ максимум на один скин по ссылке
USER_AGENT = "osu-lazer-render-bot/1.0"

_INVALID_NAME_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')
_MULTISPACE_RE = re.compile(r"\s+")
_GDRIVE_FILE_RE = re.compile(r"drive\.google\.com/(?:file/d/|open\?id=)([a-zA-Z0-9_-]+)")


@dataclass(frozen=True, slots=True)
class BuiltinSkinDef:
    """Описание стандартного встроенного скина osu!lazer."""

    key: str
    cli_value: str
    button_label: str
    display_name: str
    aliases: tuple[str, ...]


LAZER_DEFAULT_SKINS: tuple[BuiltinSkinDef, ...] = (
    BuiltinSkinDef(
        key="argon",
        cli_value="argon",
        button_label='osu! "argon" (2022)',
        display_name="Argon (2022)",
        aliases=("argon", "аргон"),
    ),
    BuiltinSkinDef(
        key="argon_pro",
        cli_value="argon_pro",
        button_label='osu! "argon" pro (2022)',
        display_name="Argon Pro (2022)",
        aliases=("argon_pro", "argon-pro", "argonpro", "argon pro", "аргон про"),
    ),
    BuiltinSkinDef(
        key="triangles",
        cli_value="triangles",
        button_label='osu! "triangles" (2017)',
        display_name="Triangles (2017)",
        aliases=("triangles", "трианглс", "треугольники"),
    ),
    BuiltinSkinDef(
        key="classic",
        cli_value="classic",
        button_label='osu! "classic" (2013)',
        display_name="Classic (2013)",
        aliases=("classic", "классик", "классика"),
    ),
    BuiltinSkinDef(
        key="retro",
        cli_value="retro",
        button_label='osu! "retro" (2008)',
        display_name="Retro (2008)",
        aliases=("retro", "ретро"),
    ),
)

LAZER_DEFAULT_SKINS_BY_KEY: dict[str, BuiltinSkinDef] = {s.key: s for s in LAZER_DEFAULT_SKINS}


@dataclass(slots=True)
class ActiveSkinSelection:
    """Аргумент для --auto-skin и человекочитаемое имя скина."""

    cli_value: str  # путь к .osk, либо ключ встроенного скина lazer (argon/argon_pro/triangles/classic/retro)
    display_name: str
    path: Path | None = None
    active_key: str = "default"  # "default" (Yugen), ключ встроенного скина lazer, либо имя файла .osk


@dataclass(slots=True)
class UserSkinEntry:
    filename: str
    path: Path
    size_bytes: int
    is_active: bool


def _sanitize_name(text: str, max_len: int = 80) -> str:
    cleaned = _INVALID_NAME_RE.sub("_", text)
    cleaned = _MULTISPACE_RE.sub(" ", cleaned).strip(" ._")
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len].rstrip(" ._")
    return cleaned


def _validate_osk_archive(path: Path) -> str | None:
    """Проверяет, что файл — валидный ZIP (.osk), и при наличии возвращает Name из skin.ini."""
    if not zipfile.is_zipfile(path):
        raise ValueError("Файл не является корректным ZIP/.osk архивом.")

    skin_ini_name: str | None = None
    with zipfile.ZipFile(path, "r") as zf:
        entries = [i for i in zf.infolist() if not i.is_dir()]
        if not entries:
            raise ValueError("Архив .osk пустой.")

        for info in entries:
            if Path(info.filename).name.lower() == "skin.ini":
                try:
                    raw = zf.read(info).decode("utf-8", errors="replace")
                    for line in raw.splitlines():
                        if ":" in line:
                            k, v = line.split(":", 1)
                            if k.strip().lower() == "name" and v.strip():
                                skin_ini_name = v.strip()
                                break
                except Exception:
                    pass
                break

    return skin_ini_name


def _normalize_download_url(url: str) -> str:
    url = url.strip()
    m = _GDRIVE_FILE_RE.search(url)
    if m:
        file_id = m.group(1)
        return f"https://drive.google.com/uc?export=download&confirm=t&id={file_id}"

    parsed = urllib.parse.urlsplit(url)
    if "dropbox.com" in parsed.netloc.lower():
        qs = urllib.parse.parse_qs(parsed.query)
        qs["dl"] = ["1"]
        new_query = urllib.parse.urlencode(qs, doseq=True)
        return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, parsed.path, new_query, ""))

    return url


def _extract_filename_from_response(resp: aiohttp.ClientResponse, url: str) -> str:
    cd = resp.headers.get("Content-Disposition") or ""
    # filename*=UTF-8''...
    m_star = re.search(r"filename\*\s*=\s*UTF-8''([^;]+)", cd, flags=re.IGNORECASE)
    if m_star:
        return urllib.parse.unquote(m_star.group(1).strip().strip('"'))

    m_plain = re.search(r'filename\s*=\s*"?([^";]+)"?', cd, flags=re.IGNORECASE)
    if m_plain:
        return m_plain.group(1).strip()

    path_name = Path(urllib.parse.unquote(urllib.parse.urlsplit(url).path)).name
    return path_name or "skin.osk"


class SkinRepository:
    """Хранилище персональных скинов пользователей в D:\\dev\\tg-bot\\skins."""

    def __init__(self, skins_dir: Path, work_dir: Path, index_path: Path) -> None:
        self.skins_dir = Path(skins_dir)
        self.work_dir = Path(work_dir)
        self.index_path = Path(index_path)
        self._lock = asyncio.Lock()

        self.skins_dir.mkdir(parents=True, exist_ok=True)
        self.work_dir.mkdir(parents=True, exist_ok=True)

        self._users: dict[str, dict[str, Any]] = self._load_index()

    def _load_index(self) -> dict[str, dict[str, Any]]:
        if not self.index_path.exists():
            return {}
        try:
            raw = json.loads(self.index_path.read_text(encoding="utf-8"))
            users = raw.get("users") if isinstance(raw, dict) else None
            if isinstance(users, dict):
                return {str(k): v for k, v in users.items() if isinstance(v, dict)}
        except Exception as exc:
            logger.warning("Не удалось прочитать индекс скинов %s: %s", self.index_path, exc)
        return {}

    def _save_index(self) -> None:
        payload = {"users": self._users}
        tmp = self.index_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.index_path)

    def _ensure_user_entry(self, user_id: int, username: str | None, full_name: str | None) -> tuple[dict[str, Any], Path]:
        uid = str(user_id)
        display = f"@{username}" if username else (full_name or f"user_{uid}")
        entry = self._users.get(uid)

        if entry is None:
            safe_tag = _sanitize_name(username or full_name or "", max_len=32)
            folder_name = f"{uid}_{safe_tag}" if safe_tag else uid
            entry = {
                "display_name": display,
                "folder": folder_name,
                "active_skin": "default",
            }
            self._users[uid] = entry
            self._save_index()
        else:
            if display and entry.get("display_name") != display:
                entry["display_name"] = display
                self._save_index()

        user_dir = self.skins_dir / entry["folder"]
        user_dir.mkdir(parents=True, exist_ok=True)
        return entry, user_dir

    def list_user_skins(self, user_id: int) -> list[UserSkinEntry]:
        entry = self._users.get(str(user_id))
        if not entry:
            return []
        user_dir = self.skins_dir / entry["folder"]
        if not user_dir.exists():
            return []
        active = entry.get("active_skin") or "default"
        files = sorted(
            (p for p in user_dir.glob("*.osk") if p.is_file()),
            key=lambda p: p.name.lower(),
        )
        return [
            UserSkinEntry(
                filename=p.name,
                path=p,
                size_bytes=p.stat().st_size,
                is_active=(p.name == active),
            )
            for p in files
        ]

    def find_default_skin_file(self) -> Path | None:
        """Ищет стандартный общий скин (Yugen) в корне папки skins/."""
        for p in sorted(self.skins_dir.glob("*.osk"), key=lambda x: x.name.lower()):
            if p.is_file() and "yugen" in p.name.lower():
                return p
        return None

    def _default_selection(self) -> ActiveSkinSelection:
        yugen = self.find_default_skin_file()
        if yugen is not None:
            return ActiveSkinSelection(
                cli_value=str(yugen),
                display_name="Yugen (стандартный)",
                path=yugen,
                active_key="default",
            )
        return ActiveSkinSelection(
            cli_value="default",
            display_name="Argon (стандартный)",
            active_key="default",
        )

    def get_active_skin(self, user_id: int) -> ActiveSkinSelection:
        entry = self._users.get(str(user_id))
        if not entry:
            return self._default_selection()

        active = str(entry.get("active_skin") or "default")
        if active == "default":
            return self._default_selection()
        builtin = LAZER_DEFAULT_SKINS_BY_KEY.get(active)
        if builtin is not None:
            return ActiveSkinSelection(
                cli_value=builtin.cli_value,
                display_name=f"{builtin.display_name} (стандартный)",
                active_key=builtin.key,
            )

        skin_path = self.skins_dir / entry["folder"] / active
        if skin_path.is_file():
            return ActiveSkinSelection(
                cli_value=str(skin_path),
                display_name=skin_path.stem,
                path=skin_path,
                active_key=active,
            )

        # Если файл скина был удалён вручную с диска — безопасно сбрасываем на default (Yugen)
        entry["active_skin"] = "default"
        self._save_index()
        return self._default_selection()

    async def save_uploaded_skin(
        self,
        user_id: int,
        username: str | None,
        full_name: str | None,
        temp_file: Path,
        original_filename: str,
    ) -> tuple[Path, str]:
        """Проверяет .osk, сохраняет в папку пользователя в skins/ и делает его активным."""
        skin_ini_name = await asyncio.to_thread(_validate_osk_archive, temp_file)

        stem = Path(original_filename).stem if original_filename else ""
        chosen_base = _sanitize_name(stem or skin_ini_name or f"skin_{int(time.time())}", max_len=90)
        if not chosen_base:
            chosen_base = f"skin_{int(time.time())}"
        final_filename = f"{chosen_base}.osk"

        async with self._lock:
            entry, user_dir = self._ensure_user_entry(user_id, username, full_name)
            dest = user_dir / final_filename
            if dest.exists():
                dest.unlink(missing_ok=True)
            shutil.move(str(temp_file), str(dest))
            entry["active_skin"] = final_filename
            self._save_index()

        return dest, (skin_ini_name or dest.stem)

    async def download_skin_from_url(
        self,
        user_id: int,
        username: str | None,
        full_name: str | None,
        url: str,
    ) -> tuple[Path, str]:
        """Скачивает .osk по прямой ссылке (в т.ч. Google Drive / Dropbox), валидирует и активирует."""
        dl_url = _normalize_download_url(url)
        if not dl_url.lower().startswith(("http://", "https://")):
            raise ValueError("Ссылка должна начинаться с http:// или https://")

        part_path = self.work_dir / f".skin_dl_{user_id}_{int(time.time() * 1000)}.osk.part"
        try:
            timeout = aiohttp.ClientTimeout(total=300, sock_connect=15, sock_read=30)
            async with aiohttp.ClientSession(headers={"User-Agent": USER_AGENT}) as session:
                async with session.get(dl_url, timeout=timeout, allow_redirects=True) as resp:
                    if resp.status != 200:
                        raise RuntimeError(f"Сервер вернул HTTP {resp.status}")

                    content_type = (resp.headers.get("Content-Type") or "").lower()
                    if "text/html" in content_type:
                        raise RuntimeError(
                            "По ссылке открылась HTML-страница, а не .osk файл "
                            "(проверь, что ссылка ведёт на прямое скачивание и открыт доступ)."
                        )

                    filename = _extract_filename_from_response(resp, str(resp.url))
                    written = 0
                    with part_path.open("wb") as f:
                        async for chunk in resp.content.iter_chunked(65536):
                            if not chunk:
                                continue
                            written += len(chunk)
                            if written > MAX_SKIN_DOWNLOAD_BYTES:
                                raise RuntimeError(
                                    f"Размер скина превышает лимит {MAX_SKIN_DOWNLOAD_BYTES // (1024 * 1024)} МБ."
                                )
                            f.write(chunk)

                    if written < 256:
                        raise RuntimeError("Скачанный файл слишком маленький или пустой.")

            return await self.save_uploaded_skin(
                user_id=user_id,
                username=username,
                full_name=full_name,
                temp_file=part_path,
                original_filename=filename,
            )
        finally:
            part_path.unlink(missing_ok=True)

    async def select_user_skin(
        self,
        user_id: int,
        username: str | None,
        full_name: str | None,
        selector: str,
    ) -> ActiveSkinSelection:
        """Выбирает скин пользователя по 'default', 'classic', номеру из списка или имени."""
        sel = selector.strip()
        sel_l = sel.lower()

        async with self._lock:
            entry, _ = self._ensure_user_entry(user_id, username, full_name)

            if sel_l in ("default", "yugen", "сброс", "стандарт"):
                entry["active_skin"] = "default"
                self._save_index()
                return self._default_selection()

            for builtin in LAZER_DEFAULT_SKINS:
                if sel_l == builtin.key or sel_l in builtin.aliases:
                    entry["active_skin"] = builtin.key
                    self._save_index()
                    return ActiveSkinSelection(
                        cli_value=builtin.cli_value,
                        display_name=f"{builtin.display_name} (стандартный)",
                        active_key=builtin.key,
                    )

            skins = self.list_user_skins(user_id)
            if not skins:
                raise ValueError("У тебя ещё нет загруженных скинов. Нажми «⚙️ Настройки» → «🎨 Скины» → «➕ Добавить свой скин».")

            chosen: UserSkinEntry | None = None
            if sel.isdigit():
                idx = int(sel) - 1
                if 0 <= idx < len(skins):
                    chosen = skins[idx]
            else:
                for s in skins:
                    if s.filename.lower() == sel_l or s.path.stem.lower() == sel_l:
                        chosen = s
                        break
                if chosen is None:
                    for s in skins:
                        if sel_l in s.filename.lower():
                            chosen = s
                            break

            if chosen is None:
                raise ValueError(f"Скин '{selector}' не найден среди твоих скинов. Посмотри список через /skin.")

            entry["active_skin"] = chosen.filename
            self._save_index()
            return ActiveSkinSelection(
                cli_value=str(chosen.path),
                display_name=chosen.path.stem,
                path=chosen.path,
                active_key=chosen.filename,
            )

    async def delete_user_skin(self, user_id: int, selector: str) -> str:
        """Удаляет скин пользователя с диска."""
        sel = selector.strip()
        sel_l = sel.lower()

        async with self._lock:
            entry = self._users.get(str(user_id))
            if not entry:
                raise ValueError("У тебя нет загруженных скинов.")

            skins = self.list_user_skins(user_id)
            chosen: UserSkinEntry | None = None
            if sel.isdigit():
                idx = int(sel) - 1
                if 0 <= idx < len(skins):
                    chosen = skins[idx]
            else:
                for s in skins:
                    if s.filename.lower() == sel_l or s.path.stem.lower() == sel_l or sel_l in s.filename.lower():
                        chosen = s
                        break

            if chosen is None:
                raise ValueError(f"Скин '{selector}' не найден.")

            chosen.path.unlink(missing_ok=True)
            if entry.get("active_skin") == chosen.filename:
                entry["active_skin"] = "default"
            self._save_index()
            return chosen.filename

    def list_all_hosted_skins(self) -> list[tuple[str, str, list[UserSkinEntry]]]:
        """Возвращает сводку по всем пользователям и их скинам для команды /skins."""
        result: list[tuple[str, str, list[UserSkinEntry]]] = []
        for uid, entry in sorted(self._users.items(), key=lambda kv: str(kv[1].get("display_name", kv[0])).lower()):
            skins = self.list_user_skins(int(uid))
            active = str(entry.get("active_skin") or "default")
            if skins or active not in ("default",):
                result.append((str(entry.get("display_name") or uid), active, skins))
        return result
