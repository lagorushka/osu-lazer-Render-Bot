"""Глобальные настройки бесед Telegram (например, режим авторендера при отправке .osr)."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


class ChatSettingsStore:
    """Хранит глобальные настройки для каждой беседы (chat_id) в JSON-файле."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._chats: dict[str, dict[str, Any]] = self._load()

    def _load(self) -> dict[str, dict[str, Any]]:
        if not self.path.exists():
            return {}
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            chats = raw.get("chats") if isinstance(raw, dict) else None
            if isinstance(chats, dict):
                return {str(k): v for k, v in chats.items() if isinstance(v, dict)}
        except Exception as exc:
            logger.warning("Не удалось прочитать настройки бесед %s: %s", self.path, exc)
        return {}

    def _save(self) -> None:
        payload = {"chats": self._chats}
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.path)

    def is_auto_render(self, chat_id: int) -> bool:
        """True — реплеи в беседе рендерятся автоматически; False — только при упоминании бота."""
        entry = self._chats.get(str(chat_id))
        if not entry or "auto_render" not in entry:
            return True
        return bool(entry["auto_render"])

    def set_auto_render(self, chat_id: int, enabled: bool) -> bool:
        key = str(chat_id)
        entry = self._chats.setdefault(key, {})
        entry["auto_render"] = bool(enabled)
        self._save()
        return entry["auto_render"]

    def toggle_auto_render(self, chat_id: int) -> bool:
        return self.set_auto_render(chat_id, not self.is_auto_render(chat_id))
