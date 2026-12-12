import asyncio
import json
import logging
import os
import subprocess
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from aiogram import Bot, Dispatcher, F
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandObject
from aiogram.types import (
    BotCommand,
    BotCommandScopeChat,
    BotCommandScopeDefault,
    CallbackQuery,
    Chat,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
)

from avatar_cache import AvatarCache
from beatmap_cache import BeatmapMirrorCache, CacheResult
from beatmap_card import BeatmapStats, extract_beatmap_stats_from_osz, parse_osu_bytes, render_beatmap_card
from chat_settings import ChatSettingsStore
from osr_parser import ReplayInfo, parse_osr_header
from skin_repo import LAZER_DEFAULT_SKINS, LAZER_DEFAULT_SKINS_BY_KEY, SkinRepository
from user_settings import UserSettingsStore

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)

def _load_dotenv(env_path: Path) -> None:
    """Загружает переменные окружения из .env без внешних зависимостей."""
    if not env_path.is_file():
        return
    try:
        for raw_line in env_path.read_text(encoding="utf-8-sig").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("export "):
                line = line[7:].strip()
            if "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip()
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
                value = value[1:-1]
            if key:
                os.environ.setdefault(key, value)
    except Exception as exc:
        logging.warning("Не удалось прочитать %s: %s", env_path, exc)


_BASE_DIR = Path(__file__).resolve().parent
_load_dotenv(_BASE_DIR / ".env")

# === НАСТРОЙКИ (читаются из .env / переменных окружения) ===
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
if not BOT_TOKEN:
    raise RuntimeError(
        "Не задан BOT_TOKEN. Скопируй .env.example в .env и укажи токен бота от @BotFather."
    )

BOT_DIR = Path(os.getenv("BOT_DIR", "").strip() or _BASE_DIR)
OSU_RELEASE_DIR = Path(
    os.getenv("OSU_RELEASE_DIR", "").strip()
    or (BOT_DIR.parent / "osu" / "osu.Desktop" / "bin" / "Release")
)

def _env_int(name: str, default: int, lo: int, hi: int) -> int:
    try:
        val = int(os.getenv(name, str(default)).strip())
    except ValueError:
        val = default
    return max(lo, min(hi, val))


# Изолированный профиль отдельного рендер-клиента osu!lazer (%AppData%\<RENDER_PROFILE_NAME>).
# Не трогает настройки, аудиоустройство, скины и базу основного клиента osu!lazer.
RENDER_PROFILE_NAME = os.getenv("RENDER_PROFILE_NAME", "osu-bot-render").strip() or "osu-bot-render"

# Параметры качества и скорости оффлайн-движка RenderEngine v2 (задаются в .env)
OFFLINE_WIDTH = _env_int("OFFLINE_WIDTH", 1280, 640, 3840) & ~1
OFFLINE_HEIGHT = _env_int("OFFLINE_HEIGHT", 720, 360, 2160) & ~1
OFFLINE_FPS = _env_int("OFFLINE_FPS", 60, 30, 240)
OFFLINE_CRF = _env_int("OFFLINE_CRF", 18, 14, 32)
OFFLINE_PRESET = os.getenv("OFFLINE_PRESET", "medium").strip().lower() or "medium"
OFFLINE_ENCODER = os.getenv("OFFLINE_ENCODER", "auto").strip().lower() or "auto"
AUDIO_BITRATE_KBPS = _env_int("AUDIO_BITRATE_KBPS", 160, 96, 320)

WORK_DIR = BOT_DIR / "work"
WORK_DIR.mkdir(parents=True, exist_ok=True)

# Папка со скачанными с зеркал картами (.osz) и лимит кэша
TEMP_DIR = BOT_DIR / "temp"
TEMP_DIR.mkdir(parents=True, exist_ok=True)
CACHE_INDEX_PATH = BOT_DIR / "beatmap_cache.json"
MAX_CACHE_BYTES = _env_int("MAX_CACHE_GB", 5, 1, 200) * 1024 * 1024 * 1024

beatmap_cache = BeatmapMirrorCache(
    temp_dir=TEMP_DIR,
    work_dir=WORK_DIR,
    index_path=CACHE_INDEX_PATH,
    max_cache_bytes=MAX_CACHE_BYTES,
)

avatar_cache = AvatarCache(TEMP_DIR / "avatars")

# Репозиторий персональных скинов пользователей (.osk)
SKINS_DIR = BOT_DIR / "skins"
SKINS_DIR.mkdir(parents=True, exist_ok=True)
SKINS_INDEX_PATH = BOT_DIR / "skins_index.json"

skin_repo = SkinRepository(
    skins_dir=SKINS_DIR,
    work_dir=WORK_DIR,
    index_path=SKINS_INDEX_PATH,
)

USER_SETTINGS_PATH = BOT_DIR / "user_settings.json"
user_settings = UserSettingsStore(USER_SETTINGS_PATH)

CHAT_SETTINGS_PATH = BOT_DIR / "chat_settings.json"
chat_settings = ChatSettingsStore(CHAT_SETTINGS_PATH)

# === ВЕТКИ ДОСТУПА (dev / user) ===
try:
    DEV_USER_ID = int(os.getenv("DEV_USER_ID", "0").strip() or "0")
except ValueError:
    DEV_USER_ID = 0

BOT_ID: int | None = None
BOT_USERNAME: str = ""


def is_dev(user_id: int | None) -> bool:
    return DEV_USER_ID > 0 and user_id == DEV_USER_ID


def is_group_settings_owner(user_id: int | None) -> bool:
    """Глобальные настройки беседы может менять только владелец бота (DEV_USER_ID из .env)."""
    return is_dev(user_id)


def is_group_chat(chat: Chat | None) -> bool:
    return chat is not None and chat.type in ("group", "supergroup")


def is_bot_mentioned(message: Message) -> bool:
    """Проверяет, отмечен ли бот (@username или text_mention) в тексте или подписи сообщения."""
    target_username = BOT_USERNAME.lower()

    for content, entities in (
        (message.text, message.entities),
        (message.caption, message.caption_entities),
    ):
        if not content:
            continue

        if entities:
            for ent in entities:
                if ent.type == "mention" and target_username:
                    try:
                        raw_mention = ent.extract_from(content)
                    except Exception:
                        raw_mention = content[ent.offset : ent.offset + ent.length]
                    if raw_mention.lstrip("@").lower() == target_username:
                        return True
                elif ent.type == "text_mention" and ent.user is not None:
                    if BOT_ID is not None and ent.user.id == BOT_ID:
                        return True
                    if target_username and (ent.user.username or "").lower() == target_username:
                        return True
                elif ent.type == "bot_command" and target_username:
                    try:
                        raw_cmd = ent.extract_from(content)
                    except Exception:
                        raw_cmd = content[ent.offset : ent.offset + ent.length]
                    if raw_cmd.lower().endswith(f"@{target_username}"):
                        return True

        # Запасная проверка по тексту с границами слова (если entities отсутствуют)
        if target_username:
            needle = f"@{target_username}"
            low = content.lower()
            start = 0
            while True:
                idx = low.find(needle, start)
                if idx < 0:
                    break
                end_idx = idx + len(needle)
                left_ok = idx == 0 or not (low[idx - 1].isalnum() or low[idx - 1] == "_")
                right_ok = end_idx == len(low) or not (low[end_idx].isalnum() or low[end_idx] == "_")
                if left_ok and right_ok:
                    return True
                start = end_idx

    return False


USER_COMMANDS = [
    BotCommand(command="settings", description="⚙️ Настройки (скины, звук, графика)"),
    BotCommand(command="queue", description="📋 Текущая очередь рендеров"),
    BotCommand(command="help", description="❓ Помощь"),
]

DEV_ONLY_COMMANDS = [
    BotCommand(command="autorender", description="🌐 [dev] Режим авторендера в беседе"),
    BotCommand(command="logs", description="📊 [dev] Логи активности и уведомления"),
    BotCommand(command="skin", description="🎨 [dev] Выбрать или удалить скин"),
    BotCommand(command="skin_url", description="🔗 [dev] Загрузить .osk скин по ссылке"),
    BotCommand(command="skins", description="📁 [dev] Все скины на сервере"),
    BotCommand(command="cache", description="💾 [dev] Состояние кэша карт (temp)"),
]

DEV_LOG_FILE = BOT_DIR / "bot_events.log"
DEV_CONFIG_PATH = BOT_DIR / "dev_config.json"


def _load_dev_config() -> dict[str, bool]:
    defaults = {"notify_enabled": True, "notify_self": False}
    if not DEV_CONFIG_PATH.exists():
        return defaults
    try:
        raw = json.loads(DEV_CONFIG_PATH.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            return {
                "notify_enabled": bool(raw.get("notify_enabled", True)),
                "notify_self": bool(raw.get("notify_self", False)),
            }
    except Exception:
        pass
    return defaults


def _save_dev_config() -> None:
    try:
        tmp = DEV_CONFIG_PATH.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(dev_config, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(DEV_CONFIG_PATH)
    except Exception as exc:
        logging.warning("Не удалось сохранить dev_config: %s", exc)


dev_config: dict[str, bool] = _load_dev_config()

DEV_COMMANDS = [
    USER_COMMANDS[0],
    USER_COMMANDS[1],
    *DEV_ONLY_COMMANDS,
    USER_COMMANDS[2],
]

BTN_SETTINGS = "⚙️ Настройки"

MAIN_MENU_KB = ReplyKeyboardMarkup(
    keyboard=[[KeyboardButton(text=BTN_SETTINGS)]],
    resize_keyboard=True,
    input_field_placeholder="Скинь .osr реплей или открой ⚙️ Настройки",
)

# Порядок каналов: Общий -> Музыка -> Эффекты -> Хитсаунды
CHANNEL_LABELS = {
    "master": ("🔊", "Общий"),
    "music": ("🎵", "Музыка"),
    "effects": ("✨", "Эффекты"),
    "hitsounds": ("🥁", "Хитсаунды"),
}

# Состояние ожидания ввода от пользователя:
# user_id -> {"type": "skin_upload" | "vol_channel" | "vol_all" | "dim" | "cursor", ...}
pending_actions: dict[int, dict[str, str]] = {}
consent_prompted_users: set[int] = set()


def has_detailed_logs(user_id: int | None) -> bool:
    """True, если пользователь дал согласие на подробные логи (или это ветка dev)."""
    if user_id is None:
        return False
    return is_dev(user_id) or user_settings.has_detailed_logs_consent(user_id)


def build_logs_consent_prompt(user_id: int) -> tuple[str, InlineKeyboardMarkup]:
    text = (
        "📊 Согласие на сбор логов активности\n\n"
        "Вы согласны, чтобы бот собирал подробные логи вашей активности "
        "(название реплея, карта, скин, параметры и результаты рендера) "
        "для улучшения бота и исправления багов?\n\n"
        "• ✅ Да — собираются подробные логи\n"
        "• ❌ Нет — фиксируется только факт использования бота (без деталей)\n\n"
        "Изменить выбор можно в любой момент в «⚙️ Настройки»."
    )
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="✅ Да", callback_data=f"consent:{user_id}:yes"),
                InlineKeyboardButton(text="❌ Нет", callback_data=f"consent:{user_id}:no"),
            ]
        ]
    )
    return text, kb


async def maybe_prompt_logs_consent(message: Message) -> None:
    """Один раз спрашивает у нового пользователя разрешение на сбор подробных логов."""
    user = message.from_user
    if user is None or is_dev(user.id):
        return
    if user.id in consent_prompted_users:
        return
    if user_settings.get(user.id).logs_consent is not None:
        return

    consent_prompted_users.add(user.id)
    text, kb = build_logs_consent_prompt(user.id)
    try:
        await message.reply(text, reply_markup=kb)
    except Exception:
        pass

# Целевой лимит размера видео для Telegram (в МБ, жёсткий потолок Telegram = 50 МБ)
TELEGRAM_LIMIT_MB = 48.0
TARGET_ENCODE_MB = 44.0
MAX_VIDEO_BITRATE_KBPS = 4500
MIN_VIDEO_BITRATE_KBPS = 450

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()


@dataclass
class RenderJob:
    job_id: str
    message: Message
    status_message: Message | None
    filename: str
    replay_path: Path
    replay_info: ReplayInfo
    requester_label: str
    created_at: float
    dev_log_message: Message | None = None
    dev_log_header: str = ""
    detailed_logs: bool = False


def format_user_label(message: Message) -> str:
    user = message.from_user
    if user is None:
        return "неизвестный пользователь"
    name_parts: list[str] = []
    if user.username:
        name_parts.append(f"@{user.username}")
    if user.full_name:
        name_parts.append(user.full_name)
    label = " / ".join(name_parts) if name_parts else f"user_{user.id}"
    return f"{label} (id={user.id})"


def format_chat_label(message: Message) -> str:
    chat = message.chat
    if chat.type == "private":
        return "ЛС"
    title = chat.title or f"chat_{chat.id}"
    return f"{chat.type} «{title}» (id={chat.id})"


def append_event_log(entry: str) -> None:
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{ts}] {entry}"
    logging.info("EVENT: %s", entry)
    try:
        with DEV_LOG_FILE.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception as exc:
        logging.warning("Не удалось записать событие в %s: %s", DEV_LOG_FILE, exc)


def read_recent_event_logs(limit: int = 12) -> list[str]:
    if not DEV_LOG_FILE.exists():
        return []
    try:
        lines = DEV_LOG_FILE.read_text(encoding="utf-8", errors="replace").splitlines()
        return lines[-limit:]
    except Exception:
        return []


async def notify_dev(
    text: str,
    *,
    actor_id: int | None = None,
    edit_message: Message | None = None,
) -> Message | None:
    """Отправляет или обновляет уведомление в личном чате ветки dev (DEV_USER_ID)."""
    if DEV_USER_ID <= 0 or not dev_config.get("notify_enabled", True):
        return edit_message
    if actor_id is not None and is_dev(actor_id) and not dev_config.get("notify_self", False):
        return edit_message

    try:
        if edit_message is not None:
            try:
                await bot.edit_message_text(
                    chat_id=DEV_USER_ID,
                    message_id=edit_message.message_id,
                    text=text,
                )
                return edit_message
            except TelegramBadRequest as exc:
                if "message is not modified" in str(exc).lower():
                    return edit_message
        return await bot.send_message(chat_id=DEV_USER_ID, text=text)
    except Exception as exc:
        logging.warning("Не удалось отправить dev-уведомление: %s", exc)
        return edit_message


def build_dev_logs_view() -> tuple[str, InlineKeyboardMarkup]:
    notify_state = "Вкл" if dev_config.get("notify_enabled", True) else "Выкл"
    self_state = "Вкл" if dev_config.get("notify_self", False) else "Выкл"
    recent = read_recent_event_logs(10)

    lines = [
        "📊 Логи активности (ветка dev)",
        f"🔔 Уведомления в ЛС: {notify_state}",
        f"👤 Уведомлять о своих действиях: {self_state}",
        f"📄 Файл логов: {DEV_LOG_FILE}",
        "",
    ]
    if recent:
        lines.append("Последние события:")
        lines.extend(recent)
    else:
        lines.append("Событий пока нет.")

    text = "\n".join(lines)
    if len(text) > 3900:
        text = text[:3880] + "\n..."

    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=f"🔔 Уведомления: {notify_state}", callback_data="devlog:toggle_notify")],
            [InlineKeyboardButton(text=f"👤 Свои действия: {self_state}", callback_data="devlog:toggle_self")],
            [
                InlineKeyboardButton(text="🔄 Обновить", callback_data="devlog:refresh"),
                InlineKeyboardButton(text="❌ Закрыть", callback_data="devlog:close"),
            ],
        ]
    )
    return text, kb


render_queue: asyncio.Queue[RenderJob] = asyncio.Queue()
queued_jobs: list[RenderJob] = []
active_job: RenderJob | None = None
_job_seq = 0


def calc_target_video_bitrate_kbps(
    duration_sec: float | None,
    target_mb: float = TARGET_ENCODE_MB,
    audio_kbps: int = AUDIO_BITRATE_KBPS,
) -> int:
    """Подбирает максимально стабильный видеобитрейт для 720p60 под лимит target_mb."""
    if not duration_sec or duration_sec <= 0:
        return 3000
    total_kbps = (target_mb * 8.0 * 1024.0) / duration_sec
    video_kbps = int(total_kbps - audio_kbps - 64)
    return max(MIN_VIDEO_BITRATE_KBPS, min(MAX_VIDEO_BITRATE_KBPS, video_kbps))


async def probe_video_metadata(video_path: Path) -> tuple[float | None, int, int]:
    """Возвращает (duration_sec, width, height) через ffprobe для корректного стриминга в Telegram."""
    try:
        proc = await asyncio.create_subprocess_exec(
            "ffprobe",
            "-v", "error",
            "-select_streams", "v:0",
            "-show_entries", "stream=width,height:format=duration",
            "-of", "default=noprint_wrappers=1",
            str(video_path),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=10)
        text = out.decode("utf-8", errors="ignore")
        width = OFFLINE_WIDTH
        height = OFFLINE_HEIGHT
        duration: float | None = None
        for line in text.splitlines():
            if "=" not in line:
                continue
            k, v = line.strip().split("=", 1)
            if k == "width" and v.isdigit():
                width = int(v)
            elif k == "height" and v.isdigit():
                height = int(v)
            elif k == "duration":
                try:
                    val = float(v)
                    if val > 0:
                        duration = val
                except ValueError:
                    pass
        return duration, width, height
    except Exception:
        return None, OFFLINE_WIDTH, OFFLINE_HEIGHT


async def extract_video_thumbnail(video_path: Path, thumb_path: Path, duration: float | None) -> Path | None:
    """Генерирует JPEG-превью (<= 320px, < 200 КБ) для мгновенной прогрузки видео в Telegram."""
    thumb_path.unlink(missing_ok=True)
    seek_sec = 1.0 if (duration is None or duration >= 2.0) else 0.2
    try:
        proc = await asyncio.create_subprocess_exec(
            "ffmpeg", "-y", "-loglevel", "error",
            "-ss", f"{seek_sec:.2f}",
            "-i", str(video_path),
            "-frames:v", "1",
            "-vf", "scale=320:-2",
            "-q:v", "4",
            str(thumb_path),
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        await asyncio.wait_for(proc.communicate(), timeout=10)
        if proc.returncode == 0 and thumb_path.exists() and 0 < thumb_path.stat().st_size <= 195 * 1024:
            return thumb_path
    except Exception:
        pass
    thumb_path.unlink(missing_ok=True)
    return None


async def compress_video_to_limit(video_path: Path, target_mb: float = 43.0) -> bool:
    """Дожимает видео под лимит Telegram (46 МБ), если первый проход превысил порог."""
    duration, _, _ = await probe_video_metadata(video_path)
    if not duration:
        return False

    vbitrate = calc_target_video_bitrate_kbps(duration, target_mb=target_mb)
    tmp_out = video_path.with_name(f".reenc_{video_path.name}")
    tmp_out.unlink(missing_ok=True)

    encoder_variants = [
        [
            "-c:v", "libx264", "-preset", "medium", "-threads", "0",
            "-profile:v", "high", "-level:v", "4.1",
            "-g", str(OFFLINE_FPS * 2), "-keyint_min", str(OFFLINE_FPS), "-sc_threshold", "40", "-bf", "2",
            "-x264-params", "aq-mode=2:aq-strength=1.0",
            "-b:v", f"{vbitrate}k", "-maxrate", f"{int(vbitrate * 1.15)}k", "-bufsize", f"{vbitrate * 3}k",
        ],
        [
            "-c:v", "h264_amf", "-quality", "quality", "-vbaq", "1",
            "-bf", "2", "-max_b_frames", "2", "-bf_ref", "1",
            "-profile:v", "high", "-level:v", "4.1", "-g", str(OFFLINE_FPS * 2),
            "-rc", "vbr_peak", "-b:v", f"{vbitrate}k", "-maxrate", f"{int(vbitrate * 1.15)}k",
        ],
    ]

    try:
        for codec_args in encoder_variants:
            cmd = [
                "ffmpeg", "-y", "-loglevel", "warning",
                "-i", str(video_path),
                *codec_args,
                "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-b:a", f"{AUDIO_BITRATE_KBPS}k",
                "-movflags", "+faststart",
                str(tmp_out),
            ]
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
            )
            await proc.communicate()
            if proc.returncode == 0 and tmp_out.exists() and tmp_out.stat().st_size > 0:
                tmp_out.replace(video_path)
                return True
            tmp_out.unlink(missing_ok=True)
    finally:
        tmp_out.unlink(missing_ok=True)

    return False


def find_osu_exe() -> Path | None:
    """Автоматически находит собранный osu!.exe внутри папки Release."""
    return next(OSU_RELEASE_DIR.rglob("osu!.exe"), None)


async def calculate_star_rating(
    osu_exe: Path,
    osu_bytes: bytes | None,
    mode: int,
    mods_bitmask: int,
    job_id: str,
) -> float | None:
    """Вычисляет официальную звёздность (Star Rating) с учётом модов через встроенный DifficultyCalculator osu!lazer."""
    if not osu_bytes:
        return None
    tmp_osu = WORK_DIR / f".sr_{job_id}.osu"
    tmp_out = WORK_DIR / f".sr_{job_id}.txt"
    try:
        tmp_osu.write_bytes(osu_bytes)
        tmp_out.unlink(missing_ok=True)
        cmd = [
            str(osu_exe),
            f"--calc-sr={tmp_osu}",
            f"--calc-mode={mode}",
            f"--calc-mods={mods_bitmask}",
            f"--calc-sr-out={tmp_out}",
        ]
        await asyncio.to_thread(
            subprocess.run,
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=10,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if tmp_out.is_file():
            val = float(tmp_out.read_text(encoding="utf-8", errors="ignore").strip())
            return val if val > 0 else None
        return None
    except Exception as exc:
        logging.warning("Не удалось посчитать Star Rating: %s", exc)
        return None
    finally:
        tmp_osu.unlink(missing_ok=True)
        tmp_out.unlink(missing_ok=True)


def _bot_mention_label() -> str:
    return f"@{BOT_USERNAME}" if BOT_USERNAME else "@бота"


def build_group_autorender_view(chat_id: int) -> tuple[str, InlineKeyboardMarkup]:
    auto_on = chat_settings.is_auto_render(chat_id)
    mention = _bot_mention_label()
    mode_text = (
        "✅ Автоматически (сразу при отправке .osr)"
        if auto_on
        else f"📣 Только по упоминанию ({mention})"
    )
    text = (
        "🌐 Глобальные настройки беседы\n\n"
        f"Режим рендера в этой беседе: {mode_text}\n\n"
        "• ✅ Авторендер Вкл — любой .osr в беседе рендерится сразу.\n"
        f"• 📣 Авторендер Выкл — бот рендерит .osr только если отметить {mention} "
        "в подписи к файлу или ответом на сообщение с .osr.\n\n"
        "ℹ️ В личных сообщениях реплеи всегда рендерятся автоматически."
    )
    btn_label = (
        "🌐 Авторендер в беседе: Вкл"
        if auto_on
        else "📣 Авторендер в беседе: Выкл (по @)"
    )
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=btn_label, callback_data=f"grp:{chat_id}:toggle_auto")],
            [InlineKeyboardButton(text="❌ Закрыть", callback_data=f"grp:{chat_id}:close")],
        ]
    )
    return text, kb


def build_settings_view(user_id: int, chat: Chat | None = None) -> tuple[str, InlineKeyboardMarkup]:
    active_skin = skin_repo.get_active_skin(user_id)
    cfg = user_settings.get(user_id)
    sb_state = "Вкл" if cfg.storyboard else "Выкл"
    ignore_skins_state = "Вкл" if cfg.ignore_beatmap_skins else "Выкл"
    ignore_colours_state = "Вкл" if cfg.ignore_beatmap_colours else "Выкл"
    ignore_hs_state = "Вкл" if cfg.ignore_beatmap_hitsounds else "Выкл"
    logs_state = "Подробные" if cfg.logs_consent is True else "Минимальные"

    group_line = ""
    group_auto_on = True
    in_group = is_group_chat(chat)
    if in_group and chat is not None:
        group_auto_on = chat_settings.is_auto_render(chat.id)
        group_mode_str = "Авторендер" if group_auto_on else f"По упоминанию ({_bot_mention_label()})"
        group_line = f"🌐 Режим беседы: {group_mode_str}\n"

    text = (
        "⚙️ Настройки рендера\n\n"
        f"🎨 Скин: {active_skin.display_name}\n"
        f"🔊 Звук: Общий {cfg.master}% | Музыка {cfg.music}% | "
        f"Эффекты {cfg.effects}% | Хитсаунды {cfg.hitsounds}%\n"
        f"🥁 Игнор хитсаундов карты: {ignore_hs_state}\n"
        f"🖱️ Курсор: {cfg.cursor_size:.2f}x | 🌑 Dim: {cfg.dim}%\n"
        f"🎬 Видео / сториборд: {sb_state}\n"
        f"🎨 Игнор скинов карт: {ignore_skins_state} | 🌈 Игнор цветов карт: {ignore_colours_state}\n"
        f"📊 Сбор логов: {logs_state}\n"
        f"{group_line}\n"
        "Выбери раздел:"
    )

    rows = [
        [InlineKeyboardButton(text="🎨 Скины", callback_data=f"cfg:{user_id}:skins")],
        [InlineKeyboardButton(text="🔊 Звук", callback_data=f"cfg:{user_id}:sound")],
        [InlineKeyboardButton(text="🖼️ Графика", callback_data=f"cfg:{user_id}:graphics")],
        [InlineKeyboardButton(text=f"📊 Подробные логи: {'Вкл' if cfg.logs_consent is True else 'Выкл'}", callback_data=f"cfg:{user_id}:lconsent")],
    ]
    # Глобальный тумблер беседы доступен только в беседах и только владельцу бота (DEV_USER_ID)
    if in_group and is_group_settings_owner(user_id):
        toggle_label = (
            "🌐 Авторендер в беседе: Вкл"
            if group_auto_on
            else "📣 Авторендер в беседе: Выкл (по @)"
        )
        rows.append([InlineKeyboardButton(text=toggle_label, callback_data=f"cfg:{user_id}:gauto")])
    rows.append([InlineKeyboardButton(text="❌ Закрыть", callback_data=f"cfg:{user_id}:close")])

    return text, InlineKeyboardMarkup(inline_keyboard=rows)


def build_sound_view(user_id: int) -> tuple[str, InlineKeyboardMarkup]:
    cfg = user_settings.get(user_id)
    ignore_hs_state = "Вкл" if cfg.ignore_beatmap_hitsounds else "Выкл"

    text = (
        "🔊 Настройки звука\n\n"
        f"🎚️ Громкость: Общий {cfg.master}% | Музыка {cfg.music}% | "
        f"Эффекты {cfg.effects}% | Хитсаунды {cfg.hitsounds}%\n"
        f"🥁 Игнорировать хитсаунды карты: {ignore_hs_state}\n\n"
        "Выбери параметр:"
    )

    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🎚️ Громкость", callback_data=f"cfg:{user_id}:volume")],
            [InlineKeyboardButton(text=f"🥁 Игнорировать хитсаунды карты: {ignore_hs_state}", callback_data=f"cfg:{user_id}:ibh")],
            [InlineKeyboardButton(text="⬅️ Назад в настройки", callback_data=f"cfg:{user_id}:home")],
        ]
    )
    return text, kb


def build_volume_view(user_id: int) -> tuple[str, InlineKeyboardMarkup]:
    audio = user_settings.get(user_id)

    text = (
        "🎚️ Громкость\n\n"
        f"🔊 Общий: {audio.master}%\n"
        f"🎵 Музыка: {audio.music}%\n"
        f"✨ Эффекты: {audio.effects}%\n"
        f"🥁 Хитсаунды: {audio.hitsounds}%\n\n"
        "Нажми на нужный канал, чтобы ввести значение от 0 до 100."
    )

    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text=f"🔊 Общий: {audio.master}%", callback_data=f"cfg:{user_id}:vm:master"),
                InlineKeyboardButton(text=f"🎵 Музыка: {audio.music}%", callback_data=f"cfg:{user_id}:vm:music"),
            ],
            [
                InlineKeyboardButton(text=f"✨ Эффекты: {audio.effects}%", callback_data=f"cfg:{user_id}:vm:effects"),
                InlineKeyboardButton(text=f"🥁 Хитсаунды: {audio.hitsounds}%", callback_data=f"cfg:{user_id}:vm:hitsounds"),
            ],
            [
                InlineKeyboardButton(text="🔄 Сбросить (60/60/60/60)", callback_data=f"cfg:{user_id}:vreset"),
                InlineKeyboardButton(text="⬅️ Назад в звук", callback_data=f"cfg:{user_id}:sound"),
            ],
        ]
    )
    return text, kb


def build_graphics_view(user_id: int) -> tuple[str, InlineKeyboardMarkup]:
    cfg = user_settings.get(user_id)
    sb_state = "Вкл" if cfg.storyboard else "Выкл"
    ignore_skins_state = "Вкл" if cfg.ignore_beatmap_skins else "Выкл"
    ignore_colours_state = "Вкл" if cfg.ignore_beatmap_colours else "Выкл"

    text = (
        "🖼️ Настройки графики\n\n"
        f"🖱️ Размер курсора: {cfg.cursor_size:.2f}x\n"
        f"🌑 Затемнение фона (Dim): {cfg.dim}%\n"
        f"🎬 Видео / сториборд: {sb_state}\n"
        f"🎨 Игнорировать скины карт: {ignore_skins_state}\n"
        f"🌈 Игнорировать цвета карт: {ignore_colours_state}\n\n"
        "Выбери параметр:"
    )

    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=f"🖱️ Размер курсора: {cfg.cursor_size:.2f}x", callback_data=f"cfg:{user_id}:cm")],
            [InlineKeyboardButton(text=f"🌑 Затемнение (Dim): {cfg.dim}%", callback_data=f"cfg:{user_id}:dim")],
            [InlineKeyboardButton(text=f"🎬 Видео / сториборд: {sb_state}", callback_data=f"cfg:{user_id}:sb")],
            [InlineKeyboardButton(text=f"🎨 Игнорировать скины карт: {ignore_skins_state}", callback_data=f"cfg:{user_id}:ibs")],
            [InlineKeyboardButton(text=f"🌈 Игнорировать цвета карт: {ignore_colours_state}", callback_data=f"cfg:{user_id}:ibc")],
            [InlineKeyboardButton(text="⬅️ Назад в настройки", callback_data=f"cfg:{user_id}:home")],
        ]
    )
    return text, kb


def build_skins_view(user_id: int) -> tuple[str, InlineKeyboardMarkup]:
    active = skin_repo.get_active_skin(user_id)
    skins = skin_repo.list_user_skins(user_id)

    lines = [
        "🎨 Скины (индивидуально для твоих реплеев)",
        f"Активный сейчас: {active.display_name}",
        "",
    ]
    if skins:
        lines.append("Нажми на скин, чтобы применить его, добавь новый или выбери из стандартных скинов osu!lazer:")
    else:
        lines.append(
            "Своих скинов пока нет — используется стандартный Yugen.\n"
            "Нажми «➕ Добавить свой скин» или открой «📦 Стандартные скины»."
        )

    rows: list[list[InlineKeyboardButton]] = [
        [InlineKeyboardButton(text="➕ Добавить свой скин", callback_data=f"cfg:{user_id}:skin_add")]
    ]

    for idx, s in enumerate(skins, start=1):
        prefix = "✅ " if s.is_active else "🎨 "
        size_mb = s.size_bytes / (1024 * 1024)
        title = s.path.stem
        if len(title) > 36:
            title = title[:33] + "..."
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"{prefix}{title} ({size_mb:.1f} МБ)",
                    callback_data=f"cfg:{user_id}:skin:{idx}",
                )
            ]
        )

    yugen_mark = "✅ " if active.active_key == "default" else ""
    builtin_mark = "✅ " if active.active_key in LAZER_DEFAULT_SKINS_BY_KEY else ""
    rows.append([InlineKeyboardButton(text=f"{yugen_mark}Yugen (по умолчанию)", callback_data=f"cfg:{user_id}:skin:default")])
    rows.append([InlineKeyboardButton(text=f"{builtin_mark}📦 Стандартные скины", callback_data=f"cfg:{user_id}:skins_default")])
    rows.append([InlineKeyboardButton(text="⬅️ Назад в настройки", callback_data=f"cfg:{user_id}:home")])

    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)


def build_default_skins_view(user_id: int) -> tuple[str, InlineKeyboardMarkup]:
    active = skin_repo.get_active_skin(user_id)

    text = (
        "📦 Стандартные скины osu!lazer\n"
        f"Активный сейчас: {active.display_name}\n\n"
        "Выбери встроенный скин:"
    )

    rows: list[list[InlineKeyboardButton]] = []
    for spec in LAZER_DEFAULT_SKINS:
        mark = "✅ " if active.active_key == spec.key else ""
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"{mark}{spec.button_label}",
                    callback_data=f"cfg:{user_id}:skin_def:{spec.key}",
                )
            ]
        )
    rows.append([InlineKeyboardButton(text="⬅️ Назад к скинам", callback_data=f"cfg:{user_id}:skins")])

    return text, InlineKeyboardMarkup(inline_keyboard=rows)


def build_manual_volume_prompt(user_id: int, channel: str) -> tuple[str, InlineKeyboardMarkup]:
    audio = user_settings.get(user_id)
    icon, label = CHANNEL_LABELS[channel]
    cur = getattr(audio, channel)
    text = (
        f"✏️ Ввод громкости: {icon} {label} (сейчас {cur}%)\n\n"
        "Напиши в чат целое число от 0 до 100 (например: 35 или 50)."
    )
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="❌ Отмена", callback_data=f"cfg:{user_id}:cancel_input")]
        ]
    )
    return text, kb


@dp.message(Command("start", "help"))
async def cmd_help(message: Message):
    uid = message.from_user.id if message.from_user is not None else None
    text = (
        "Привет! 👋\n"
        "Кидай реплей, а я тебе его сгенерирую видео ✨\n\n"
        "‼️ Также ты можешь изменить поведение рендера в <b>⚙️ Настройках</b> или через /settings"
    )
    await message.reply(text, reply_markup=MAIN_MENU_KB, parse_mode="HTML")

    if message.text and message.text.strip().lower().startswith("/start"):
        user_label = format_user_label(message)
        if has_detailed_logs(uid):
            chat_label = format_chat_label(message)
            append_event_log(f"START | {user_label} | {chat_label}")
            await notify_dev(
                f"👋 [LOG] Пользователь запустил бота (/start)\n"
                f"👤 Кто: {user_label}\n"
                f"💬 Чат: {chat_label}",
                actor_id=uid,
            )
        else:
            append_event_log(f"USE | {user_label} | /start")
            await notify_dev(
                f"👋 [LOG] Пользователь пользуется ботом\n"
                f"👤 Кто: {user_label}\n"
                f"📌 Действие: открыл бота (/start)",
                actor_id=uid,
            )
        await maybe_prompt_logs_consent(message)


@dp.callback_query(F.data.startswith("consent:"))
async def handle_logs_consent_callback(callback: CallbackQuery):
    if callback.from_user is None or callback.message is None or not callback.data:
        return
    parts = callback.data.split(":")
    if len(parts) != 3:
        await callback.answer()
        return

    try:
        owner_id = int(parts[1])
    except ValueError:
        await callback.answer()
        return

    if callback.from_user.id != owner_id:
        await callback.answer("Этот запрос предназначен для другого пользователя.", show_alert=True)
        return

    choice = parts[2]
    uid = callback.from_user.id
    agreed = choice == "yes"
    user_settings.set_logs_consent(uid, agreed)
    consent_prompted_users.discard(uid)

    if agreed:
        reply_text = (
            "✅ Спасибо! Вы разрешили сбор подробных логов активности для улучшения бота и исправления багов.\n"
            "Изменить выбор можно в любой момент в «⚙️ Настройки»."
        )
        ans = "Включены подробные логи"
    else:
        reply_text = (
            "👌 Хорошо! Подробные логи отключены — будет фиксироваться только сам факт использования бота без деталей.\n"
            "Изменить выбор можно в любой момент в «⚙️ Настройки»."
        )
        ans = "Включены минимальные логи"

    try:
        await callback.message.edit_text(reply_text)
    except TelegramBadRequest:
        pass
    await callback.answer(ans)

    name_parts = []
    if callback.from_user.username:
        name_parts.append(f"@{callback.from_user.username}")
    if callback.from_user.full_name:
        name_parts.append(callback.from_user.full_name)
    who = f"{' / '.join(name_parts) or f'user_{uid}'} (id={uid})"
    mode_str = "Да (подробные логи)" if agreed else "Нет (минимальные логи)"
    append_event_log(f"CONSENT | {who} | {mode_str}")
    await notify_dev(
        f"📊 [LOG] Выбор согласия на логи\n"
        f"👤 Кто: {who}\n"
        f"📌 Ответ: {mode_str}",
        actor_id=uid,
    )


@dp.message(Command("settings"))
@dp.message(F.text == BTN_SETTINGS)
async def cmd_settings(message: Message):
    if message.from_user is None:
        return
    pending_actions.pop(message.from_user.id, None)
    text, kb = build_settings_view(message.from_user.id, chat=message.chat)
    await message.reply(text, reply_markup=kb)
    await maybe_prompt_logs_consent(message)


@dp.callback_query(F.data.startswith("cfg:"))
async def handle_settings_callback(callback: CallbackQuery):
    if callback.from_user is None or callback.message is None or not callback.data:
        return

    parts = callback.data.split(":")
    if len(parts) < 3:
        await callback.answer()
        return

    try:
        owner_id = int(parts[1])
    except ValueError:
        await callback.answer()
        return

    if callback.from_user.id != owner_id:
        await callback.answer("Это настройки другого пользователя. Открой свои через /settings.", show_alert=True)
        return

    action = parts[2]
    uid = callback.from_user.id
    username = callback.from_user.username
    full_name = callback.from_user.full_name

    async def _edit(text: str, kb: InlineKeyboardMarkup) -> None:
        try:
            await callback.message.edit_text(text, reply_markup=kb)
        except TelegramBadRequest as exc:
            if "message is not modified" not in str(exc).lower():
                raise

    if action == "close":
        pending_actions.pop(uid, None)
        try:
            await callback.message.delete()
        except Exception:
            await callback.answer("Закрыто")
        return

    if action == "cancel_input":
        prev = pending_actions.pop(uid, None)
        prev_type = prev.get("type") if prev else ""
        if prev_type == "skin_upload":
            text, kb = build_skins_view(uid)
        elif prev_type in ("vol_channel", "vol_all"):
            text, kb = build_volume_view(uid)
        elif prev_type in ("dim", "cursor"):
            text, kb = build_graphics_view(uid)
        else:
            text, kb = build_settings_view(uid, chat=callback.message.chat)
        await _edit(text, kb)
        await callback.answer("Отменено")
        return

    if action == "home":
        pending_actions.pop(uid, None)
        text, kb = build_settings_view(uid, chat=callback.message.chat)
        await _edit(text, kb)
        await callback.answer()
        return

    if action == "skins":
        pending_actions.pop(uid, None)
        text, kb = build_skins_view(uid)
        await _edit(text, kb)
        await callback.answer()
        return

    if action == "skins_default":
        pending_actions.pop(uid, None)
        text, kb = build_default_skins_view(uid)
        await _edit(text, kb)
        await callback.answer()
        return

    if action == "sound":
        pending_actions.pop(uid, None)
        text, kb = build_sound_view(uid)
        await _edit(text, kb)
        await callback.answer()
        return

    if action == "volume":
        pending_actions.pop(uid, None)
        text, kb = build_volume_view(uid)
        await _edit(text, kb)
        await callback.answer()
        return

    if action == "ibh":
        cfg = user_settings.toggle_ignore_beatmap_hitsounds(uid)
        text, kb = build_sound_view(uid)
        await _edit(text, kb)
        await callback.answer(
            f"Игнорировать хитсаунды карты: {'Вкл' if cfg.ignore_beatmap_hitsounds else 'Выкл'}"
        )
        return

    if action == "graphics":
        pending_actions.pop(uid, None)
        text, kb = build_graphics_view(uid)
        await _edit(text, kb)
        await callback.answer()
        return

    if action == "skin_add":
        pending_actions[uid] = {"type": "skin_upload"}
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="❌ Отмена", callback_data=f"cfg:{uid}:cancel_input")]
            ]
        )
        await _edit(
            "➕ Добавление своего скина\n\n"
            "Отправь прямо в чат:\n"
            "• файл .osk (до 20 МБ), ИЛИ\n"
            "• прямую ссылку на .osk (Google Drive / Dropbox / сайт, до 250 МБ).\n\n"
            "Скин сохранится в твою личную папку в skins и сразу применится для твоих реплеев.",
            kb,
        )
        await callback.answer("Жду .osk файл или ссылку в чате")
        return

    if action == "skin" and len(parts) >= 4:
        selector = parts[3]
        try:
            selected = await skin_repo.select_user_skin(uid, username, full_name, selector)
            text, kb = build_skins_view(uid)
            await _edit(text, kb)
            await callback.answer(f"Применён скин: {selected.display_name}")
        except Exception as exc:
            await callback.answer(str(exc), show_alert=True)
        return

    if action == "skin_def" and len(parts) >= 4:
        selector = parts[3]
        try:
            selected = await skin_repo.select_user_skin(uid, username, full_name, selector)
            text, kb = build_default_skins_view(uid)
            await _edit(text, kb)
            await callback.answer(f"Применён скин: {selected.display_name}")
        except Exception as exc:
            await callback.answer(str(exc), show_alert=True)
        return

    if action == "vm" and len(parts) >= 4:
        channel = parts[3]
        if channel in CHANNEL_LABELS:
            pending_actions[uid] = {"type": "vol_channel", "channel": channel}
            text, kb = build_manual_volume_prompt(uid, channel)
            await _edit(text, kb)
            await callback.answer("Напиши число от 0 до 100 в чат")
            return

    if action == "vreset":
        pending_actions.pop(uid, None)
        user_settings.reset_audio(uid)
        text, kb = build_volume_view(uid)
        await _edit(text, kb)
        await callback.answer("Звук сброшен на 60 / 60 / 60 / 60.")
        return

    if action == "cm":
        cfg = user_settings.get(uid)
        pending_actions[uid] = {"type": "cursor"}
        kb = InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="❌ Отмена", callback_data=f"cfg:{uid}:cancel_input")]]
        )
        await _edit(
            f"🖱️ Размер курсора (сейчас {cfg.cursor_size:.2f}x)\n\n"
            "Напиши в чат число от 0.1 до 2.0 (например: 0.85 или 1.2).",
            kb,
        )
        await callback.answer("Напиши размер курсора (0.1–2.0) в чат")
        return

    if action == "dim":
        cfg = user_settings.get(uid)
        pending_actions[uid] = {"type": "dim"}
        kb = InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="❌ Отмена", callback_data=f"cfg:{uid}:cancel_input")]]
        )
        await _edit(
            f"🌑 Затемнение фона / Background Dim (сейчас {cfg.dim}%)\n\n"
            "Напиши в чат целое число от 0 до 100 (например: 100 или 85).",
            kb,
        )
        await callback.answer("Напиши значение Dim (0–100) в чат")
        return

    if action == "sb":
        cfg = user_settings.toggle_storyboard(uid)
        text, kb = build_graphics_view(uid)
        await _edit(text, kb)
        await callback.answer(f"Видео / сториборд: {'Вкл' if cfg.storyboard else 'Выкл'}")
        return

    if action == "ibs":
        cfg = user_settings.toggle_ignore_beatmap_skins(uid)
        text, kb = build_graphics_view(uid)
        await _edit(text, kb)
        await callback.answer(
            f"Игнорировать скины карт: {'Вкл' if cfg.ignore_beatmap_skins else 'Выкл'}"
        )
        return

    if action == "ibc":
        cfg = user_settings.toggle_ignore_beatmap_colours(uid)
        text, kb = build_graphics_view(uid)
        await _edit(text, kb)
        await callback.answer(
            f"Игнорировать цвета карт: {'Вкл' if cfg.ignore_beatmap_colours else 'Выкл'}"
        )
        return

    if action == "lconsent":
        cur = user_settings.get(uid)
        new_val = not (cur.logs_consent is True)
        user_settings.set_logs_consent(uid, new_val)
        consent_prompted_users.discard(uid)
        text, kb = build_settings_view(uid, chat=callback.message.chat)
        await _edit(text, kb)
        await callback.answer(
            "Подробные логи: Вкл" if new_val else "Подробные логи: Выкл (минимальные)"
        )
        return

    if action == "gauto":
        if not is_group_chat(callback.message.chat):
            await callback.answer("В личных сообщениях рендер всегда автоматический.", show_alert=True)
            return
        if not is_group_settings_owner(callback.from_user.id):
            await callback.answer("⛔ Глобальные настройки беседы может менять только владелец бота.", show_alert=True)
            return
        new_auto = chat_settings.toggle_auto_render(callback.message.chat.id)
        text, kb = build_settings_view(uid, chat=callback.message.chat)
        await _edit(text, kb)
        await callback.answer(
            "Авторендер в беседе: Вкл" if new_auto else "Авторендер в беседе: Выкл (только по упоминанию)"
        )
        return

    await callback.answer()


@dp.message(Command("autorender"))
async def cmd_autorender(message: Message, command: CommandObject):
    if message.from_user is None or not is_group_settings_owner(message.from_user.id):
        return
    if not is_group_chat(message.chat):
        await message.reply(
            "ℹ️ Тумблер авторендера работает только в беседах — в личных сообщениях реплеи всегда рендерятся автоматически."
        )
        return

    arg = (command.args or "").strip().lower()
    if arg in ("on", "1", "true", "yes", "вкл", "да"):
        chat_settings.set_auto_render(message.chat.id, True)
    elif arg in ("off", "0", "false", "no", "выкл", "нет"):
        chat_settings.set_auto_render(message.chat.id, False)

    text, kb = build_group_autorender_view(message.chat.id)
    await message.reply(text, reply_markup=kb)


@dp.callback_query(F.data.startswith("grp:"))
async def handle_group_settings_callback(callback: CallbackQuery):
    if callback.from_user is None or callback.message is None or not callback.data:
        return
    if not is_group_settings_owner(callback.from_user.id):
        await callback.answer("⛔ Глобальные настройки беседы может менять только владелец бота.", show_alert=True)
        return

    parts = callback.data.split(":")
    if len(parts) != 3:
        await callback.answer()
        return

    try:
        target_chat_id = int(parts[1])
    except ValueError:
        await callback.answer()
        return

    action = parts[2]
    if action == "close":
        try:
            await callback.message.delete()
        except Exception:
            await callback.answer("Закрыто")
        return

    if action == "toggle_auto":
        if not is_group_chat(callback.message.chat) or callback.message.chat.id != target_chat_id:
            await callback.answer("Эта настройка работает только в беседе.", show_alert=True)
            return
        new_auto = chat_settings.toggle_auto_render(target_chat_id)
        text, kb = build_group_autorender_view(target_chat_id)
        try:
            await callback.message.edit_text(text, reply_markup=kb)
        except TelegramBadRequest as exc:
            if "message is not modified" not in str(exc).lower():
                raise
        await callback.answer(
            "Авторендер в беседе: Вкл" if new_auto else "Авторендер в беседе: Выкл (только по упоминанию)"
        )
        return

    await callback.answer()


@dp.message(Command("logs"))
async def cmd_logs(message: Message):
    if message.from_user is None or not is_dev(message.from_user.id):
        return
    text, kb = build_dev_logs_view()
    await message.reply(text, reply_markup=kb)


@dp.callback_query(F.data.startswith("devlog:"))
async def handle_devlog_callback(callback: CallbackQuery):
    if callback.from_user is None or callback.message is None or not callback.data:
        return
    if not is_dev(callback.from_user.id):
        await callback.answer()
        return

    action = callback.data.split(":", 1)[1]
    if action == "close":
        try:
            await callback.message.delete()
        except Exception:
            await callback.answer("Закрыто")
        return

    if action == "toggle_notify":
        dev_config["notify_enabled"] = not dev_config.get("notify_enabled", True)
        _save_dev_config()
    elif action == "toggle_self":
        dev_config["notify_self"] = not dev_config.get("notify_self", False)
        _save_dev_config()

    text, kb = build_dev_logs_view()
    try:
        await callback.message.edit_text(text, reply_markup=kb)
    except TelegramBadRequest as exc:
        if "message is not modified" not in str(exc).lower():
            raise
    await callback.answer()


@dp.message(Command("cache"))
async def cmd_cache(message: Message):
    if message.from_user is None or not is_dev(message.from_user.id):
        return
    count, total_bytes = beatmap_cache.get_cache_stats()
    used_gb = total_bytes / (1024 ** 3)
    limit_gb = MAX_CACHE_BYTES / (1024 ** 3)
    await message.reply(
        f"Папка кэша карт: {TEMP_DIR}\n"
        f"Скачано карт: {count}\n"
        f"Занято: {used_gb:.2f} / {limit_gb:.0f} ГБ"
    )


@dp.message(Command("queue"))
async def cmd_queue(message: Message):
    if active_job is None and not queued_jobs:
        await message.reply("Очередь рендеров сейчас пуста — можно кидать .osr!")
        return

    lines = ["📋 Очередь рендеров:"]
    if active_job is not None:
        elapsed = int(time.time() - active_job.created_at)
        lines.append(f"▶️ Сейчас рендерится: {active_job.filename} ({active_job.requester_label}, {elapsed} сек)")
    if queued_jobs:
        lines.append("\nВ ожидании:")
        for idx, job in enumerate(queued_jobs, start=1):
            lines.append(f"{idx}. {job.filename} ({job.requester_label})")
    await message.reply("\n".join(lines))


@dp.message(Command("skin"))
async def cmd_skin(message: Message, command: CommandObject):
    if message.from_user is None or not is_dev(message.from_user.id):
        return
    uid = message.from_user.id
    username = message.from_user.username
    full_name = message.from_user.full_name
    args = (command.args or "").strip()

    if not args:
        text, kb = build_skins_view(uid)
        await message.reply(text, reply_markup=kb)
        return

    parts = args.split(maxsplit=1)
    if parts[0].lower() in ("delete", "del", "rm", "remove", "удалить"):
        if len(parts) < 2 or not parts[1].strip():
            await message.reply("Укажи номер или имя скина: /skin delete <номер или имя>")
            return
        try:
            removed = await skin_repo.delete_user_skin(uid, parts[1].strip())
            await message.reply(f"Скин «{removed}» удалён.")
        except Exception as exc:
            await message.reply(str(exc))
        return

    try:
        selected = await skin_repo.select_user_skin(uid, username, full_name, args)
        await message.reply(f"Активный скин изменён на: {selected.display_name}")
    except Exception as exc:
        await message.reply(str(exc))


@dp.message(Command("skin_url"))
async def cmd_skin_url(message: Message, command: CommandObject):
    if message.from_user is None or not is_dev(message.from_user.id):
        return
    url = (command.args or "").strip()
    if not url:
        await message.reply(
            "Использование: /skin_url <прямая ссылка на .osk>\n"
            "Поддерживаются прямые ссылки, Google Drive и Dropbox (до 250 МБ)."
        )
        return

    status = await message.reply("Скачиваю скин по ссылке...")
    try:
        dest, display_name = await skin_repo.download_skin_from_url(
            user_id=message.from_user.id,
            username=message.from_user.username,
            full_name=message.from_user.full_name,
            url=url,
        )
        size_mb = dest.stat().st_size / (1024 * 1024)
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="⚙️ Открыть настройки", callback_data=f"cfg:{message.from_user.id}:home")]
            ]
        )
        await status.edit_text(
            f"Скин «{display_name}» ({size_mb:.1f} МБ) сохранён и установлен для твоих реплеев!",
            reply_markup=kb,
        )
    except Exception as exc:
        await status.edit_text(f"Не удалось загрузить скин: {exc}")


@dp.message(Command("skins"))
async def cmd_skins(message: Message):
    if message.from_user is None or not is_dev(message.from_user.id):
        return
    hosted = skin_repo.list_all_hosted_skins()
    if not hosted:
        await message.reply(f"Репозиторий скинов ({SKINS_DIR}) пока пуст.")
        return

    lines = [f"Репозиторий скинов ({SKINS_DIR}):"]
    for display_name, active, skins in hosted:
        lines.append(f"\n👤 {display_name} (активен: {active})")
        for s in skins:
            mark = " ✅" if s.is_active else ""
            size_mb = s.size_bytes / (1024 * 1024)
            lines.append(f"  • {s.filename} ({size_mb:.1f} МБ){mark}")
    await message.reply("\n".join(lines))


async def handle_skin_upload(message: Message):
    if message.from_user is None or message.document is None:
        return
    doc = message.document
    filename = doc.file_name or "skin.osk"

    if doc.file_size and doc.file_size > 20 * 1024 * 1024:
        await message.reply(
            f"Файл «{filename}» весит {doc.file_size / (1024 * 1024):.1f} МБ — "
            "Telegram Bot API не позволяет ботам скачивать файлы тяжелее 20 МБ.\n"
            "Залей скин на Google Drive / Dropbox / хостинг, нажми "
            "«⚙️ Настройки» → «🎨 Скины» → «➕ Добавить свой скин» и отправь прямую ссылку в чат."
        )
        return

    status = await message.reply(f"Загружаю скин «{filename}»...")
    temp_path = WORK_DIR / f".skin_tg_{message.from_user.id}_{int(time.time() * 1000)}.osk.part"
    try:
        try:
            file_info = await bot.get_file(doc.file_id)
            await bot.download_file(file_info.file_path, destination=temp_path)
        except TelegramBadRequest as exc:
            if "file is too big" in str(exc).lower():
                await status.edit_text(
                    "Telegram не даёт боту скачать файл > 20 МБ.\n"
                    "Нажми «⚙️ Настройки» → «🎨 Скины» → «➕ Добавить свой скин» и отправь прямую ссылку на .osk."
                )
                return
            raise

        dest, display_name = await skin_repo.save_uploaded_skin(
            user_id=message.from_user.id,
            username=message.from_user.username,
            full_name=message.from_user.full_name,
            temp_file=temp_path,
            original_filename=filename,
        )
        size_mb = dest.stat().st_size / (1024 * 1024)
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="⚙️ Открыть настройки", callback_data=f"cfg:{message.from_user.id}:home")]
            ]
        )
        await status.edit_text(
            f"Скин «{display_name}» ({size_mb:.1f} МБ) сохранён в skins и активирован для твоих реплеев!",
            reply_markup=kb,
        )
        user_label = format_user_label(message)
        if has_detailed_logs(message.from_user.id):
            chat_label = format_chat_label(message)
            append_event_log(f"SKIN_FILE | {user_label} | {chat_label} | {display_name} ({size_mb:.1f} MB)")
            await notify_dev(
                f"🎨 [LOG] Загружен скин (.osk файл)\n"
                f"👤 Кто: {user_label}\n"
                f"💬 Чат: {chat_label}\n"
                f"📦 Скин: {display_name} ({size_mb:.1f} МБ)",
                actor_id=message.from_user.id,
            )
        else:
            append_event_log(f"USE | {user_label} | загрузил скин")
            await notify_dev(
                f"🎨 [LOG] Пользователь пользуется ботом\n"
                f"👤 Кто: {user_label}\n"
                f"📌 Действие: загрузил скин",
                actor_id=message.from_user.id,
            )
    except Exception as exc:
        await status.edit_text(f"Не удалось сохранить скин: {exc}")
    finally:
        temp_path.unlink(missing_ok=True)


@dp.message(F.document)
async def handle_document(message: Message):
    doc = message.document
    filename = doc.file_name or ""
    ext = Path(filename).suffix.lower()

    if ext == ".osk":
        # Скин сохраняется и применяется ТОЛЬКО если пользователь нажал «➕ Добавить свой скин»
        if message.from_user is None:
            return
        state = pending_actions.get(message.from_user.id)
        if not state or state.get("type") != "skin_upload":
            return
        pending_actions.pop(message.from_user.id, None)
        await handle_skin_upload(message)
        return

    # Игнорируем все файлы в беседе, кроме .osr (и .osk в режиме добавления)
    if ext != ".osr":
        return

    # В беседах учитываем тумблер авторендера (в личных сообщениях рендер всегда автоматический)
    if is_group_chat(message.chat) and not chat_settings.is_auto_render(message.chat.id):
        if not is_bot_mentioned(message):
            return

    await handle_replay(message)


@dp.message(F.text)
async def handle_pending_text_input(message: Message):
    if message.from_user is None or not message.text:
        return

    # В беседе можно отметить бота (@username) ответом на сообщение с .osr — запустим его рендер
    if (
        is_group_chat(message.chat)
        and message.reply_to_message is not None
        and message.reply_to_message.document is not None
        and is_bot_mentioned(message)
    ):
        reply_doc_name = message.reply_to_message.document.file_name or ""
        if Path(reply_doc_name).suffix.lower() == ".osr":
            await handle_replay(message, doc_message=message.reply_to_message)
            return

    uid = message.from_user.id
    state = pending_actions.get(uid)
    if not state:
        return

    raw_text = message.text.strip()
    if raw_text.startswith("/"):
        return

    action_type = state.get("type")

    if action_type == "skin_upload":
        if not raw_text.lower().startswith(("http://", "https://")):
            await message.reply(
                "Отправь файл .osk или прямую ссылку (начинающуюся с http:// или https://).\n"
                "Чтобы выйти из режима добавления, нажми «❌ Отмена» выше."
            )
            return

        pending_actions.pop(uid, None)
        status = await message.reply("Скачиваю скин по ссылке...")
        try:
            dest, display_name = await skin_repo.download_skin_from_url(
                user_id=uid,
                username=message.from_user.username,
                full_name=message.from_user.full_name,
                url=raw_text,
            )
            size_mb = dest.stat().st_size / (1024 * 1024)
            kb = InlineKeyboardMarkup(
                inline_keyboard=[
                    [InlineKeyboardButton(text="🎨 Открыть скины", callback_data=f"cfg:{uid}:skins")],
                    [InlineKeyboardButton(text="⚙️ Открыть настройки", callback_data=f"cfg:{uid}:home")],
                ]
            )
            await status.edit_text(
                f"Скин «{display_name}» ({size_mb:.1f} МБ) сохранён в skins и применён для твоих реплеев!",
                reply_markup=kb,
            )
            user_label = format_user_label(message)
            if has_detailed_logs(uid):
                chat_label = format_chat_label(message)
                append_event_log(f"SKIN_URL | {user_label} | {chat_label} | {display_name} ({size_mb:.1f} MB)")
                await notify_dev(
                    f"🎨 [LOG] Загружен скин (по ссылке)\n"
                    f"👤 Кто: {user_label}\n"
                    f"💬 Чат: {chat_label}\n"
                    f"📦 Скин: {display_name} ({size_mb:.1f} МБ)",
                    actor_id=uid,
                )
            else:
                append_event_log(f"USE | {user_label} | загрузил скин")
                await notify_dev(
                    f"🎨 [LOG] Пользователь пользуется ботом\n"
                    f"👤 Кто: {user_label}\n"
                    f"📌 Действие: загрузил скин",
                    actor_id=uid,
                )
        except Exception as exc:
            await status.edit_text(f"Не удалось загрузить скин: {exc}")
        return

    if action_type == "vol_channel":
        channel = state.get("channel", "")
        cleaned = raw_text.rstrip("%").strip()
        if not cleaned.isdigit() or not (0 <= int(cleaned) <= 100):
            icon, label = CHANNEL_LABELS.get(channel, ("🔊", channel))
            await message.reply(
                f"Нужно целое число от 0 до 100 для «{icon} {label}» (например: 45)."
            )
            return

        val = int(cleaned)
        pending_actions.pop(uid, None)
        user_settings.set_volume(uid, channel, val)
        text, kb = build_volume_view(uid)
        await message.reply(text, reply_markup=kb)
        return

    if action_type == "dim":
        cleaned = raw_text.rstrip("%").strip()
        if not cleaned.isdigit() or not (0 <= int(cleaned) <= 100):
            await message.reply("Нужно целое число от 0 до 100 для затемнения фона (Dim), например: 100 или 85.")
            return

        pending_actions.pop(uid, None)
        user_settings.set_dim(uid, int(cleaned))
        text, kb = build_graphics_view(uid)
        await message.reply(text, reply_markup=kb)
        return

    if action_type == "cursor":
        cleaned = raw_text.lower().rstrip("xх").strip().replace(",", ".")
        try:
            val = float(cleaned)
        except ValueError:
            val = -1.0
        if not (0.1 <= val <= 2.0):
            await message.reply("Нужно число от 0.1 до 2.0 для размера курсора, например: 0.85 или 1.2.")
            return

        pending_actions.pop(uid, None)
        user_settings.set_cursor_size(uid, val)
        text, kb = build_graphics_view(uid)
        await message.reply(text, reply_markup=kb)
        return


async def handle_replay(message: Message, doc_message: Message | None = None):
    global _job_seq
    source_doc_msg = doc_message or message
    doc = source_doc_msg.document
    if doc is None:
        return
    filename = doc.file_name or "replay.osr"

    osu_exe = find_osu_exe()
    if osu_exe is None:
        await message.reply("Не найден собранный osu!.exe в папке Release.")
        return

    _job_seq += 1
    job_id = f"lazer_{int(time.time())}_{_job_seq}"
    replay_path = WORK_DIR / f"{job_id}.osr"

    status: Message | None = None
    try:
        file_info = await bot.get_file(doc.file_id)
        await bot.download_file(file_info.file_path, destination=replay_path)
        replay_info = parse_osr_header(replay_path)
    except Exception as exc:
        replay_path.unlink(missing_ok=True)
        await message.reply(f"Не удалось прочитать файл реплея (.osr): {exc}")
        actor_uid = message.from_user.id if message.from_user is not None else None
        user_label = format_user_label(message)
        if has_detailed_logs(actor_uid):
            chat_label = format_chat_label(message)
            append_event_log(f"REPLAY_BAD | {user_label} | {chat_label} | {filename} | {exc}")
            await notify_dev(
                f"⚠️ [LOG] Ошибка чтения .osr\n"
                f"👤 Кто: {user_label}\n"
                f"💬 Чат: {chat_label}\n"
                f"📄 Файл: {filename}\n"
                f"❌ Причина: {exc}",
                actor_id=actor_uid,
            )
        else:
            append_event_log(f"USE | {user_label} | кинул реплей (ошибка чтения)")
            await notify_dev(
                f"📥 [LOG] Пользователь пользуется ботом\n"
                f"👤 Кто: {user_label}\n"
                f"📌 Действие: кинул реплей (не прочитан)",
                actor_id=actor_uid,
            )
        return

    actor_uid = message.from_user.id if message.from_user is not None else None
    detailed = has_detailed_logs(actor_uid)

    if message.from_user is not None:
        requester_label = f"@{message.from_user.username}" if message.from_user.username else message.from_user.full_name
    else:
        requester_label = "неизвестно"

    user_label = format_user_label(message)
    chat_label = format_chat_label(message)
    if detailed:
        dev_header = (
            f"📥 [LOG] Реплей\n"
            f"👤 Кто: {user_label}\n"
            f"💬 Чат: {chat_label}\n"
            f"📄 Файл: {filename}\n"
            f"🎮 Игрок: {replay_info.player_name or '—'} | Режим: {replay_info.mode_name}"
        )
    else:
        dev_header = (
            f"📥 [LOG] Пользователь пользуется ботом\n"
            f"👤 Кто: {user_label}"
        )

    job = RenderJob(
        job_id=job_id,
        message=message,
        status_message=status,
        filename=filename,
        replay_path=replay_path,
        replay_info=replay_info,
        requester_label=requester_label,
        created_at=time.time(),
        dev_log_header=dev_header,
        detailed_logs=detailed,
    )

    queued_jobs.append(job)
    pos = len(queued_jobs) + (1 if active_job is not None else 0)
    if active_job is not None or len(queued_jobs) > 1:
        job.status_message = await message.reply(
            f"⏳ В очереди (#{pos})..."
        )
        queue_state = f"⏳ В очереди (#{pos})" if detailed else "кинул реплей (⏳ в очереди)"
    else:
        queue_state = "⏳ Принят, подготовка..." if detailed else "кинул реплей"

    if detailed:
        append_event_log(
            f"REPLAY_IN | {user_label} | {chat_label} | {filename} | player={replay_info.player_name} | mode={replay_info.mode_name}"
        )
        state_prefix = "Статус"
    else:
        append_event_log(f"USE | {user_label} | кинул реплей")
        state_prefix = "Действие"

    job.dev_log_message = await notify_dev(
        f"{dev_header}\n📌 {state_prefix}: {queue_state}",
        actor_id=actor_uid,
    )

    await maybe_prompt_logs_consent(message)
    await render_queue.put(job)


async def _run_offline_render(
    osu_args: list[str],
    video_path: Path,
    error_flag: Path,
    vbitrate_kbps: int,
    abitrate_kbps: int,
    width: int,
    height: int,
) -> tuple[bool, str | None]:
    """Запускает оффлайн-движок RenderEngine v2 внутри osu!lazer."""
    offline_args = [
        *osu_args,
        f"--offline-output={video_path}",
        f"--offline-fps={OFFLINE_FPS}",
        f"--offline-width={width}",
        f"--offline-height={height}",
        f"--offline-crf={OFFLINE_CRF}",
        f"--offline-preset={OFFLINE_PRESET}",
        f"--offline-encoder={OFFLINE_ENCODER}",
        f"--offline-vbitrate={vbitrate_kbps}",
        f"--offline-abitrate={abitrate_kbps}",
    ]

    startupinfo = subprocess.STARTUPINFO()
    startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    startupinfo.wShowWindow = 4  # SW_SHOWNOACTIVATE

    osu_proc = await asyncio.create_subprocess_exec(
        *offline_args,
        startupinfo=startupinfo,
    )

    deadline = time.monotonic() + 600
    while osu_proc.returncode is None:
        if error_flag.exists():
            reason = error_flag.read_text(encoding="utf-8", errors="replace").strip()
            await osu_proc.wait()
            return False, f"FATAL:{reason}"

        if time.monotonic() > deadline:
            osu_proc.terminate()
            return False, "Превышено время оффлайн-рендера."

        await asyncio.sleep(0.2)

    await osu_proc.wait()

    if error_flag.exists():
        reason = error_flag.read_text(encoding="utf-8", errors="replace").strip()
        return False, f"FATAL:{reason}"

    if video_path.exists() and video_path.stat().st_size > 0:
        return True, None

    return False, f"Оффлайн-рендер завершился без выходного видео (код {osu_proc.returncode})."


async def process_render_job(job: RenderJob):
    osu_exe = find_osu_exe()
    if osu_exe is None:
        if job.status_message is not None:
            await job.status_message.edit_text("Не найден собранный osu!.exe в папке Release.")
        else:
            await job.message.reply("Не найден собранный osu!.exe в папке Release.")
        return

    replay_path = job.replay_path
    replay_info = job.replay_info
    started_flag = Path(f"{replay_path}.started")
    error_flag = Path(f"{replay_path}.error")
    video_path = WORK_DIR / f"{job.job_id}.mp4"
    thumb_path = WORK_DIR / f"{job.job_id}.thumb.jpg"
    card_path = WORK_DIR / f"{job.job_id}.card.png"
    message = job.message
    status = job.status_message
    status_is_photo = False

    last_status_text = ""
    actor_uid = message.from_user.id if message.from_user is not None else None

    async def update_dev_log(detailed_line: str, minimal_line: str) -> None:
        if not job.dev_log_header:
            return
        if job.detailed_logs:
            body = f"{job.dev_log_header}\n📌 Статус: {detailed_line}"
        else:
            body = f"{job.dev_log_header}\n📌 Действие: {minimal_line}"
        job.dev_log_message = await notify_dev(
            body,
            actor_id=actor_uid,
            edit_message=job.dev_log_message,
        )

    card_beatmap_id: int | None = None
    card_beatmapset_id: int | None = None

    def build_card_caption(status_line: str | None) -> str:
        blocks: list[str] = []
        if replay_info.player_name:
            blocks.append(f"Игрок: {replay_info.player_name}")
        if card_beatmap_id and card_beatmap_id > 0:
            blocks.append(f"Ссылка на карту: https://osu.ppy.sh/b/{card_beatmap_id}")
        elif card_beatmapset_id and card_beatmapset_id > 0:
            blocks.append(f"Ссылка на карту: https://osu.ppy.sh/s/{card_beatmapset_id}")
        if status_line:
            blocks.append(status_line)
        return "\n\n".join(blocks)

    async def update_status(text: str | None) -> None:
        nonlocal status, last_status_text
        rendered = build_card_caption(text) if status_is_photo else (text or "")
        if rendered != last_status_text:
            last_status_text = rendered
            try:
                if status is None:
                    if rendered:
                        status = await message.reply(rendered)
                elif status_is_photo:
                    await status.edit_caption(caption=rendered)
                else:
                    await status.edit_text(rendered)
            except Exception:
                pass

    async def send_card_as_status(
        bm_stats: BeatmapStats,
        sr_val: float | None,
        status_line: str,
        *,
        beatmap_id: int | None = None,
        beatmapset_id: int | None = None,
    ) -> bool:
        nonlocal status, status_is_photo, last_status_text, card_beatmap_id, card_beatmapset_id
        card_beatmap_id = bm_stats.beatmap_id or beatmap_id or card_beatmap_id
        card_beatmapset_id = bm_stats.beatmapset_id or beatmapset_id or card_beatmapset_id
        caption = build_card_caption(status_line)
        try:
            generated_card = await asyncio.to_thread(
                render_beatmap_card,
                bm_stats,
                replay_info,
                card_path,
                avatar_path=avatar_path,
                star_rating=sr_val,
            )
            if generated_card is not None and generated_card.is_file():
                photo_msg = await message.reply_photo(
                    photo=FSInputFile(generated_card),
                    caption=caption,
                )
                if status is not None:
                    try:
                        await status.delete()
                    except Exception:
                        pass
                status = photo_msg
                status_is_photo = True
                last_status_text = caption
                return True
        except Exception as exc:
            logging.warning("Не удалось создать/отправить карточку карты: %s", exc)
        return False

    try:
        t_start = time.monotonic()

        sender_uid = message.from_user.id if message.from_user is not None else 0
        active_skin = skin_repo.get_active_skin(sender_uid)
        render_cfg = user_settings.get(sender_uid)

        avatar_task = asyncio.create_task(avatar_cache.get_avatar(replay_info.player_name))
        cached_result = await beatmap_cache.find_cached(replay_info.beatmap_md5)
        avatar_path: Path | None = None

        card_sent = False
        if cached_result is not None and cached_result.osz_path is not None:
            # Карта уже в локальном кэше — сразу показываем карточку и переходим к рендеру
            cache_result = cached_result
            render_status_line = "Идёт рендеринг..."
            try:
                bm_stats, avatar_path = await asyncio.gather(
                    asyncio.to_thread(
                        extract_beatmap_stats_from_osz,
                        cache_result.osz_path,
                        replay_info.beatmap_md5,
                    ),
                    avatar_task,
                )
                if bm_stats is not None:
                    sr_val = await calculate_star_rating(
                        osu_exe=osu_exe,
                        osu_bytes=bm_stats.osu_bytes,
                        mode=replay_info.mode,
                        mods_bitmask=replay_info.mods,
                        job_id=job.job_id,
                    )
                    card_sent = await send_card_as_status(
                        bm_stats,
                        sr_val,
                        render_status_line,
                        beatmapset_id=cache_result.beatmapset_id,
                    )
            except Exception as exc:
                logging.warning("Ошибка подготовки карточки из кэша: %s", exc)
                if avatar_path is None:
                    try:
                        avatar_path = await avatar_task
                    except Exception:
                        avatar_path = None
            if not card_sent:
                await update_status(render_status_line)
        else:
            # Карты нет в кэше: сначала достаём инфу и обложку с сайта osu! / зеркал и сразу показываем карточку,
            # затем скачиваем .osz и редактируем подпись той же карточки на рендеринг
            (lookup, lookup_errors), avatar_path = await asyncio.gather(
                beatmap_cache.lookup_beatmap(replay_info.beatmap_md5),
                avatar_task,
            )
            if lookup is not None:
                bm_stats: BeatmapStats | None = None
                sr_val: float | None = None
                try:
                    web_osu_bytes, web_bg_bytes = await beatmap_cache.fetch_web_beatmap_assets(lookup)
                    if web_osu_bytes is not None:
                        bm_stats = await asyncio.to_thread(parse_osu_bytes, web_osu_bytes, web_bg_bytes)
                        if not lookup.artist and bm_stats.artist:
                            lookup.artist = bm_stats.artist
                        if not lookup.title and bm_stats.title:
                            lookup.title = bm_stats.title
                    elif lookup.title or lookup.artist or lookup.version:
                        bm_stats = BeatmapStats(
                            title=lookup.title or f"Beatmapset #{lookup.beatmapset_id}",
                            artist=lookup.artist or "Unknown Artist",
                            creator=lookup.creator or "Unknown",
                            version=lookup.version or "Normal",
                            cs=lookup.cs if lookup.cs is not None else 4.0,
                            ar=lookup.ar if lookup.ar is not None else 5.0,
                            od=lookup.od if lookup.od is not None else 5.0,
                            hp=lookup.hp if lookup.hp is not None else 5.0,
                            bpm=lookup.bpm if lookup.bpm is not None else 120.0,
                            bpm_min=lookup.bpm if lookup.bpm is not None else 120.0,
                            bpm_max=lookup.bpm if lookup.bpm is not None else 120.0,
                            length_sec=lookup.length_sec if lookup.length_sec is not None else 0.0,
                            object_count=lookup.object_count,
                            beatmap_id=lookup.beatmap_id,
                            beatmapset_id=lookup.beatmapset_id,
                            bg_bytes=web_bg_bytes,
                            osu_bytes=None,
                        )

                    if bm_stats is not None:
                        if bm_stats.osu_bytes is not None:
                            sr_val = await calculate_star_rating(
                                osu_exe=osu_exe,
                                osu_bytes=bm_stats.osu_bytes,
                                mode=replay_info.mode,
                                mods_bitmask=replay_info.mods,
                                job_id=job.job_id,
                            )
                        elif replay_info.mods == 0 and lookup.difficulty_rating:
                            sr_val = lookup.difficulty_rating
                except Exception as exc:
                    logging.warning("Ошибка получения веб-данных карты для карточки: %s", exc)

                download_status_line = "Скачиваю карту с зеркал..."

                if bm_stats is not None:
                    card_sent = await send_card_as_status(
                        bm_stats,
                        sr_val,
                        download_status_line,
                        beatmap_id=lookup.beatmap_id,
                        beatmapset_id=lookup.beatmapset_id,
                    )
                if not card_sent:
                    await update_status(download_status_line)

                cache_result = await beatmap_cache.ensure_beatmap(
                    replay_info.beatmap_md5,
                    pre_lookup=lookup,
                )
            else:
                cache_result = CacheResult(
                    osz_path=None,
                    error="Карта не найдена на зеркалах (" + "; ".join(lookup_errors) + ")",
                )

        est_duration = (replay_info.duration_sec + 11.0) if replay_info.duration_sec else None
        target_abitrate = AUDIO_BITRATE_KBPS
        target_vbitrate = calc_target_video_bitrate_kbps(est_duration, target_mb=TARGET_ENCODE_MB, audio_kbps=target_abitrate)
        render_w, render_h = OFFLINE_WIDTH, OFFLINE_HEIGHT

        osu_args = [
            str(osu_exe),
            "--render-client",
            f"--profile-name={RENDER_PROFILE_NAME}",
            f"--auto-replay={replay_path}",
            f"--auto-beatmap-md5={replay_info.beatmap_md5}",
            f"--auto-skin={active_skin.cli_value}",
            f"--auto-vol-master={render_cfg.master}",
            f"--auto-vol-music={render_cfg.music}",
            f"--auto-vol-effect={render_cfg.effects}",
            f"--auto-vol-hitsound={render_cfg.hitsounds}",
            f"--auto-dim={render_cfg.dim}",
            f"--auto-cursor-size={render_cfg.cursor_size:.2f}",
            f"--auto-storyboard={1 if render_cfg.storyboard else 0}",
            f"--auto-ignore-beatmap-skins={1 if render_cfg.ignore_beatmap_skins else 0}",
            f"--auto-ignore-beatmap-colours={1 if render_cfg.ignore_beatmap_colours else 0}",
            f"--auto-ignore-beatmap-hitsounds={1 if render_cfg.ignore_beatmap_hitsounds else 0}",
        ]
        if cache_result.osz_path is not None:
            osu_args.append(f"--auto-beatmap={cache_result.osz_path}")
        if avatar_path is not None:
            osu_args.append(f"--auto-avatar={avatar_path}")
            if replay_info.player_name:
                osu_args.append(f"--auto-avatar-user={replay_info.player_name}")

        if cache_result.osz_path is not None:
            map_label = cache_result.display_name or cache_result.osz_path.stem
            render_status_line = "Идёт рендеринг..."

            # Если карточка ещё не была показана на веб-этапе — строим её из скачанного .osz
            if not card_sent:
                try:
                    bm_stats = await asyncio.to_thread(
                        extract_beatmap_stats_from_osz,
                        cache_result.osz_path,
                        replay_info.beatmap_md5,
                    )
                    if bm_stats is not None:
                        sr_val = await calculate_star_rating(
                            osu_exe=osu_exe,
                            osu_bytes=bm_stats.osu_bytes,
                            mode=replay_info.mode,
                            mods_bitmask=replay_info.mods,
                            job_id=job.job_id,
                        )
                        card_sent = await send_card_as_status(
                            bm_stats,
                            sr_val,
                            render_status_line,
                            beatmapset_id=cache_result.beatmapset_id,
                        )
                except Exception as exc:
                    logging.warning("Не удалось создать/отправить карточку из .osz: %s", exc)

            # Редактируем подпись карточки (или текстового статуса) на «Идёт рендеринг...»
            await update_status(render_status_line)
            if job.detailed_logs:
                append_event_log(
                    f"RENDER_START | {format_user_label(message)} | {job.filename} | map={map_label} | skin={active_skin.display_name}"
                )
            else:
                append_event_log(f"USE | {format_user_label(message)} | рендерит реплей")
            await update_dev_log(
                f"⚡ Рендерится (карта: {map_label}, скин: {active_skin.display_name})",
                "рендерит реплей ⚡",
            )
        else:
            await update_status("Не удалось скачать карту с зеркал")
            if job.detailed_logs:
                append_event_log(
                    f"RENDER_START | {format_user_label(message)} | {job.filename} | map=local | skin={active_skin.display_name}"
                )
            else:
                append_event_log(f"USE | {format_user_label(message)} | рендерит реплей")
            await update_dev_log(
                f"⚡ Рендерится (локальная карта, скин: {active_skin.display_name})",
                "рендерит реплей ⚡",
            )

        ok, err_msg = await _run_offline_render(
            osu_args=osu_args,
            video_path=video_path,
            error_flag=error_flag,
            vbitrate_kbps=target_vbitrate,
            abitrate_kbps=target_abitrate,
            width=render_w,
            height=render_h,
        )

        if not ok:
            reason = (err_msg or "неизвестная ошибка").removeprefix("FATAL:")
            if cache_result.osz_path is None:
                await update_status("Не удалось скачать карту с зеркал")
                if cache_result.error:
                    reason = f"{reason} | {cache_result.error}"
            else:
                await update_status(f"Не удалось отрендерить реплей: {reason}")
            if job.detailed_logs:
                append_event_log(f"RENDER_FAIL | {format_user_label(message)} | {job.filename} | {reason}")
            else:
                append_event_log(f"USE | {format_user_label(message)} | ошибка рендера")
            await update_dev_log(f"❌ Ошибка: {reason[:300]}", "ошибка рендера ❌")
            return

        size_mb = video_path.stat().st_size / (1024 * 1024)
        if size_mb > TELEGRAM_LIMIT_MB:
            compressed = await compress_video_to_limit(video_path, target_mb=43.0)
            size_mb = video_path.stat().st_size / (1024 * 1024)
            if not compressed or size_mb > 49.5:
                await update_status(
                    f"Видео получилось {size_mb:.1f} МБ и не удалось ужать его ниже лимита Telegram (50 МБ)."
                )
                if job.detailed_logs:
                    append_event_log(f"RENDER_TOO_BIG | {format_user_label(message)} | {job.filename} | {size_mb:.1f} MB")
                else:
                    append_event_log(f"USE | {format_user_label(message)} | ошибка рендера")
                await update_dev_log(f"❌ Не удалось ужать видео ({size_mb:.1f} МБ)", "ошибка рендера ❌")
                return

        render_elapsed = time.monotonic() - t_start
        vid_dur, vid_w, vid_h = await probe_video_metadata(video_path)
        thumb_file = await extract_video_thumbnail(video_path, thumb_path, vid_dur)
        speed_note = f" ({vid_dur:.0f}с видео за {render_elapsed:.0f}с, {vid_w}x{vid_h})" if vid_dur else f" (за {render_elapsed:.0f}с, {vid_w}x{vid_h})"

        await update_status("Отправляю видео...")
        player_line = (
            f"Рендер игрока: {replay_info.player_name}"
            if replay_info.player_name
            else "Рендер готов"
        )
        video_caption = f"{player_line}\nСкин: {active_skin.display_name}"
        reply_kwargs = {
            "video": FSInputFile(video_path),
            "caption": video_caption,
            "supports_streaming": True,
            "width": vid_w,
            "height": vid_h,
            "request_timeout": 300,
        }
        if vid_dur:
            reply_kwargs["duration"] = max(1, int(round(vid_dur)))
        if thumb_file is not None:
            reply_kwargs["thumbnail"] = FSInputFile(thumb_file)

        await message.reply_video(**reply_kwargs)
        if status is not None:
            if status_is_photo:
                await update_status(None)
            else:
                try:
                    await status.delete()
                except Exception:
                    pass
        if job.detailed_logs:
            append_event_log(
                f"RENDER_DONE | {format_user_label(message)} | {job.filename} | {size_mb:.1f} MB{speed_note}"
            )
        else:
            append_event_log(f"USE | {format_user_label(message)} | рендер завершён")
        await update_dev_log(f"✅ Готово ({size_mb:.1f} МБ{speed_note})", "рендер завершён ✅")

    except Exception as exc:
        logging.exception("Ошибка при обработке рендера %s", job.job_id)
        await update_status(f"Внутренняя ошибка рендера: {exc}")
        if job.detailed_logs:
            append_event_log(f"RENDER_EXC | {format_user_label(message)} | {job.filename} | {exc}")
        else:
            append_event_log(f"USE | {format_user_label(message)} | ошибка рендера")
        await update_dev_log(f"❌ Исключение: {exc}", "ошибка рендера ❌")
    finally:
        for temp_file in (replay_path, started_flag, error_flag, video_path, thumb_path, card_path):
            temp_file.unlink(missing_ok=True)


async def render_worker():
    global active_job
    while True:
        job = await render_queue.get()
        try:
            if job in queued_jobs:
                queued_jobs.remove(job)
            active_job = job
            await process_render_job(job)
        finally:
            active_job = None
            render_queue.task_done()


async def main():
    global BOT_ID, BOT_USERNAME
    me = await bot.get_me()
    BOT_ID = me.id
    BOT_USERNAME = (me.username or "").lower()
    # Ветка user — команды по умолчанию для всех пользователей
    await bot.set_my_commands(USER_COMMANDS, scope=BotCommandScopeDefault())
    # Ветка dev — расширенный список команд только в личном чате владельца
    if DEV_USER_ID > 0:
        try:
            await bot.set_my_commands(DEV_COMMANDS, scope=BotCommandScopeChat(chat_id=DEV_USER_ID))
        except Exception as exc:
            logging.warning("Не удалось назначить dev-команды для %s: %s", DEV_USER_ID, exc)
    worker_task = asyncio.create_task(render_worker())
    print("Рендер-бот osu!lazer (оффлайн-движок + очередь) запущен! Жду .osr в чате. Остановка: Ctrl+C")
    try:
        await dp.start_polling(bot)
    finally:
        worker_task.cancel()


if __name__ == "__main__":
    asyncio.run(main())