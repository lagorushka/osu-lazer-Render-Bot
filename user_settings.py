"""Персональные настройки рендера (громкость, курсор, dim, видео/сториборд) для каждого пользователя Telegram."""

from __future__ import annotations

import json
import logging
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# Порядок каналов как в osu!lazer: Общая, Музыка, Эффекты, Хитсаунды
VOLUME_CHANNELS = ("master", "music", "effects", "hitsounds")


@dataclass(slots=True)
class UserRenderSettings:
    master: int = 60
    music: int = 60
    effects: int = 60
    hitsounds: int = 60
    cursor_size: float = 1.0
    dim: int = 100
    storyboard: bool = False
    ignore_beatmap_skins: bool = False
    ignore_beatmap_colours: bool = False
    ignore_beatmap_hitsounds: bool = False
    logs_consent: bool | None = None


class UserSettingsStore:
    """Хранит персональные настройки каждого пользователя в JSON-файле."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._users: dict[str, dict[str, Any]] = self._load()

    def _load(self) -> dict[str, dict[str, Any]]:
        if not self.path.exists():
            return {}
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            users = raw.get("users") if isinstance(raw, dict) else None
            if isinstance(users, dict):
                return {str(k): v for k, v in users.items() if isinstance(v, dict)}
        except Exception as exc:
            logger.warning("Не удалось прочитать настройки %s: %s", self.path, exc)
        return {}

    def _save(self) -> None:
        payload = {"users": self._users}
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.path)

    def get(self, user_id: int) -> UserRenderSettings:
        defaults = UserRenderSettings()
        entry = self._users.get(str(user_id))
        if not entry:
            return defaults

        def _clamp_int(key: str, fallback: int, lo: int = 0, hi: int = 100) -> int:
            try:
                val = int(entry.get(key, fallback))
            except (TypeError, ValueError):
                val = fallback
            return max(lo, min(hi, val))

        try:
            cursor_val = round(float(entry.get("cursor_size", defaults.cursor_size)), 2)
        except (TypeError, ValueError):
            cursor_val = defaults.cursor_size
        cursor_val = max(0.1, min(2.0, cursor_val))

        sb_raw = entry.get("storyboard", defaults.storyboard)
        storyboard = bool(sb_raw)
        ignore_skins = bool(entry.get("ignore_beatmap_skins", defaults.ignore_beatmap_skins))
        ignore_colours = bool(entry.get("ignore_beatmap_colours", defaults.ignore_beatmap_colours))
        ignore_hitsounds = bool(entry.get("ignore_beatmap_hitsounds", defaults.ignore_beatmap_hitsounds))
        raw_consent = entry.get("logs_consent", None)
        logs_consent = bool(raw_consent) if raw_consent is not None else None

        return UserRenderSettings(
            master=_clamp_int("master", defaults.master),
            music=_clamp_int("music", defaults.music),
            effects=_clamp_int("effects", defaults.effects),
            hitsounds=_clamp_int("hitsounds", defaults.hitsounds),
            cursor_size=cursor_val,
            dim=_clamp_int("dim", defaults.dim),
            storyboard=storyboard,
            ignore_beatmap_skins=ignore_skins,
            ignore_beatmap_colours=ignore_colours,
            ignore_beatmap_hitsounds=ignore_hitsounds,
            logs_consent=logs_consent,
        )

    # Псевдоним для обратной совместимости
    get_audio = get

    def _store(self, user_id: int, cfg: UserRenderSettings) -> UserRenderSettings:
        self._users[str(user_id)] = asdict(cfg)
        self._save()
        return cfg

    def adjust_volume(self, user_id: int, channel: str, delta: int) -> UserRenderSettings:
        if channel not in VOLUME_CHANNELS:
            raise ValueError(f"Неизвестный канал громкости: {channel}")
        cur = self.get(user_id)
        setattr(cur, channel, max(0, min(100, getattr(cur, channel) + delta)))
        return self._store(user_id, cur)

    def set_volume(self, user_id: int, channel: str, value: int) -> UserRenderSettings:
        if channel not in VOLUME_CHANNELS:
            raise ValueError(f"Неизвестный канал громкости: {channel}")
        cur = self.get(user_id)
        setattr(cur, channel, max(0, min(100, int(value))))
        return self._store(user_id, cur)

    def reset_audio(self, user_id: int) -> UserRenderSettings:
        cur = self.get(user_id)
        defaults = UserRenderSettings()
        cur.master = defaults.master
        cur.music = defaults.music
        cur.effects = defaults.effects
        cur.hitsounds = defaults.hitsounds
        return self._store(user_id, cur)

    def adjust_cursor_size(self, user_id: int, delta: float) -> UserRenderSettings:
        cur = self.get(user_id)
        cur.cursor_size = max(0.1, min(2.0, round(cur.cursor_size + delta, 2)))
        return self._store(user_id, cur)

    def set_cursor_size(self, user_id: int, value: float) -> UserRenderSettings:
        cur = self.get(user_id)
        cur.cursor_size = max(0.1, min(2.0, round(float(value), 2)))
        return self._store(user_id, cur)

    def set_dim(self, user_id: int, value: int) -> UserRenderSettings:
        cur = self.get(user_id)
        cur.dim = max(0, min(100, int(value)))
        return self._store(user_id, cur)

    def toggle_storyboard(self, user_id: int) -> UserRenderSettings:
        cur = self.get(user_id)
        cur.storyboard = not cur.storyboard
        return self._store(user_id, cur)

    def toggle_ignore_beatmap_skins(self, user_id: int) -> UserRenderSettings:
        cur = self.get(user_id)
        cur.ignore_beatmap_skins = not cur.ignore_beatmap_skins
        return self._store(user_id, cur)

    def toggle_ignore_beatmap_colours(self, user_id: int) -> UserRenderSettings:
        cur = self.get(user_id)
        cur.ignore_beatmap_colours = not cur.ignore_beatmap_colours
        return self._store(user_id, cur)

    def toggle_ignore_beatmap_hitsounds(self, user_id: int) -> UserRenderSettings:
        cur = self.get(user_id)
        cur.ignore_beatmap_hitsounds = not cur.ignore_beatmap_hitsounds
        return self._store(user_id, cur)

    def set_logs_consent(self, user_id: int, consent: bool) -> UserRenderSettings:
        cur = self.get(user_id)
        cur.logs_consent = bool(consent)
        return self._store(user_id, cur)

    def has_detailed_logs_consent(self, user_id: int | None) -> bool:
        if user_id is None:
            return False
        return self.get(user_id).logs_consent is True
