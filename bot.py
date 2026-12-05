import asyncio
import logging
import math
import os
import re
import shutil
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Awaitable, Callable, Optional, Tuple

from dotenv import load_dotenv
from groq import AsyncGroq
from telegram import InputFile, Update
from telegram.error import BadRequest, NetworkError, RetryAfter, TelegramError
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from usage_tracker import LimitUsage, UsageTracker


# 1. Setup & Configuration ----------------------------------------------------
load_dotenv()

BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
GROQ_API_KEY = os.getenv("GROQ_API_KEY")
ALLOWED_USER_ID = os.getenv("ALLOWED_USER_ID")
GROQ_MODEL = "whisper-large-v3-turbo"
BOT_VERSION = "2.0.3"
__version__ = BOT_VERSION

CHUNK_SECONDS = 5 * 60
FINAL_CHUNK_GRACE_SECONDS = 30
TELEGRAM_DOWNLOAD_LIMIT_BYTES = 20_000_000
MAX_AUTOMATIC_LIMIT_WAIT_SECONDS = 70
GROQ_MAX_ATTEMPTS = 4
# One first try plus up to three silent retries for Telegram transfers.
TELEGRAM_MAX_ATTEMPTS = 4
TELEGRAM_RETRY_DELAYS = (2.0, 5.0, 10.0)
# The Local Bot API answers get_file only after it has fetched the whole file,
# which takes far longer than the library's 5-second default for large media.
TELEGRAM_FILE_TIMEOUT_SECONDS = 300
TELEGRAM_UPLOAD_TIMEOUT_SECONDS = 60
# Audio codecs that can be cut into chunks without re-encoding.
STREAM_COPY_EXTENSIONS = {"mp3": ".mp3", "aac": ".m4a", "opus": ".ogg", "vorbis": ".ogg"}
GROQ_UPLOAD_LIMIT_BYTES = 24_000_000
MEDIA_JOB_CONCURRENCY = 2
UPDATE_CONCURRENCY = 8

PROJECT_DIR = Path(__file__).resolve().parent
USAGE_DB_PATH = os.getenv(
    "USAGE_DB_PATH", str(PROJECT_DIR / "data" / "groq_usage.sqlite3")
)
DEFAULT_LANGUAGE = os.getenv("DEFAULT_LANGUAGE", "auto").strip().lower()
LANGUAGE_STATE_PATH = os.getenv(
    "LANGUAGE_STATE_PATH", str(PROJECT_DIR / "data" / "selected_language.txt")
)

# These optional settings make the bot ready for a separately installed local
# Telegram Bot API server, which removes Telegram's hosted 20 MB download cap.
TELEGRAM_LOCAL_MODE = os.getenv("TELEGRAM_LOCAL_MODE", "false").lower() in {
    "1",
    "true",
    "yes",
}
TELEGRAM_BASE_URL = os.getenv("TELEGRAM_BASE_URL", "http://127.0.0.1:8081/bot")
TELEGRAM_BASE_FILE_URL = os.getenv(
    "TELEGRAM_BASE_FILE_URL", "http://127.0.0.1:8081/file/bot"
)
TELEGRAM_LOCAL_DATA_DIR = Path(
    os.getenv("TELEGRAM_LOCAL_DATA_DIR", "/var/lib/telegram-bot-api")
).resolve()
LOCAL_CACHE_DELETE_HELPER = os.getenv(
    "LOCAL_CACHE_DELETE_HELPER", "/usr/local/libexec/zed-whisper-delete-cache"
)

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)
# HTTPX logs Telegram API URLs at INFO level, and those URLs contain the bot
# token. Keep request URLs out of application logs without hiding bot errors.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

if not BOT_TOKEN or not GROQ_API_KEY:
    logger.error("Error: Bot token or Groq API key missing in .env")
    raise SystemExit(1)

# Hidden SDK retries make local request accounting inaccurate. Every retry is
# performed explicitly below and atomically recorded before its HTTP request.
client = AsyncGroq(api_key=GROQ_API_KEY, max_retries=0)
usage_tracker = UsageTracker(USAGE_DB_PATH)
media_job_semaphore = asyncio.Semaphore(MEDIA_JOB_CONCURRENCY)


# 2. Security & Helper Functions ----------------------------------------------
class UsageLimitUnavailable(Exception):
    def __init__(self, wait_seconds: float):
        super().__init__(f"Groq capacity becomes available in {wait_seconds:.0f}s")
        self.wait_seconds = wait_seconds


class PrivacyCleanupError(Exception):
    """Raised when a Local Bot API media cache file cannot be removed."""


def is_authorized(update: Update) -> bool:
    """Check if the sender is the owner of the bot."""
    if not ALLOWED_USER_ID:
        return True
    user_id = update.effective_user.id
    return str(user_id) == str(ALLOWED_USER_ID)


def get_local_cache_path(file_path: object) -> Optional[str]:
    """Return an approved Local Bot API cache path without exposing its name."""
    if not TELEGRAM_LOCAL_MODE or not file_path:
        return None
    candidate = Path(str(file_path))
    if not candidate.is_absolute():
        return None
    resolved = candidate.resolve(strict=False)
    try:
        resolved.relative_to(TELEGRAM_LOCAL_DATA_DIR)
    except ValueError:
        return None
    return str(resolved)


async def cleanup_file(path: Optional[str], label: str = "temporary media") -> bool:
    """Immediately unlink a media file without logging its sensitive path."""
    if not path:
        return True
    try:
        Path(path).unlink(missing_ok=True)
        logger.info("Deleted %s", label)
        return True
    except OSError as exc:
        logger.error("Failed to delete %s (%s)", label, type(exc).__name__)
        return False


async def cleanup_local_cache(path: Optional[str]) -> bool:
    """Delete one validated Local Bot API cache file via the root helper."""
    if not path:
        return True
    process = await asyncio.create_subprocess_exec(
        "sudo",
        "-n",
        LOCAL_CACHE_DELETE_HELPER,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    await process.communicate(f"{path}\n".encode())
    if process.returncode == 0:
        logger.info("Deleted Local Bot API cached media")
        return True
    logger.error(
        "Failed to delete Local Bot API cached media (helper status=%s)",
        process.returncode,
    )
    return False


def format_duration(seconds: float) -> str:
    total_seconds = max(0, int(round(seconds)))
    hours, remainder = divmod(total_seconds, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours}h {minutes}m"
    if minutes:
        return f"{minutes}m {secs}s" if secs else f"{minutes}m"
    return f"{secs}s"


def progress_bar(used: float, limit: float, width: int = 12) -> str:
    ratio = 0.0 if limit <= 0 else min(1.0, max(0.0, used / limit))
    filled = min(width, int(math.floor(ratio * width)))
    return "█" * filled + "░" * (width - filled)


def reset_text(metric: LimitUsage) -> str:
    if metric.next_expiry_seconds is None:
        return "available now"
    return f"next capacity in {format_duration(metric.next_expiry_seconds)}"


def audio_metric_text(label: str, metric: LimitUsage) -> str:
    return (
        f"{label}\n"
        f"[{progress_bar(metric.used, metric.limit)}] "
        f"{format_duration(metric.used)} / {format_duration(metric.limit)}\n"
        f"Remaining: {format_duration(metric.remaining)} · {reset_text(metric)}"
    )


def request_metric_text(label: str, metric: LimitUsage) -> str:
    used = int(metric.used)
    limit = int(metric.limit)
    return (
        f"{label}\n"
        f"[{progress_bar(used, limit)}] {used:,} / {limit:,}\n"
        f"Remaining: {int(metric.remaining):,} · {reset_text(metric)}"
    )


async def telegram_retry(label: str, operation: Callable[[], Awaitable[object]]):
    """Run a Telegram call, silently retrying temporary network failures."""
    for attempt in range(1, TELEGRAM_MAX_ATTEMPTS + 1):
        try:
            return await operation()
        except (NetworkError, RetryAfter) as exc:
            # BadRequest subclasses NetworkError but will never succeed on retry.
            if isinstance(exc, BadRequest) or attempt >= TELEGRAM_MAX_ATTEMPTS:
                raise
            if isinstance(exc, RetryAfter):
                delay = float(exc.retry_after) + 0.5
            else:
                delay = TELEGRAM_RETRY_DELAYS[
                    min(attempt - 1, len(TELEGRAM_RETRY_DELAYS) - 1)
                ]
            logger.warning(
                "%s attempt %s/%s failed (%s); retrying",
                label,
                attempt,
                TELEGRAM_MAX_ATTEMPTS,
                type(exc).__name__,
            )
            await asyncio.sleep(delay)


async def best_effort(operation: Awaitable[object]):
    """Await a cosmetic Telegram update without letting it abort a job."""
    try:
        return await operation
    except TelegramError as exc:
        logger.warning("Skipped a status update (%s)", type(exc).__name__)
        return None


async def update_progress(progress_message, text: str) -> None:
    if progress_message:
        await best_effort(progress_message.edit_text(text))


def get_media_details(message) -> Tuple[object, str, str]:
    if message.voice:
        return message.voice, ".ogg", "voice note"
    if message.audio:
        suffix = Path(message.audio.file_name or "audio.mp3").suffix or ".mp3"
        return message.audio, suffix, "audio file"
    if message.video:
        suffix = Path(message.video.file_name or "video.mp4").suffix or ".mp4"
        return message.video, suffix, "video"
    if message.video_note:
        return message.video_note, ".mp4", "video note"
    raise ValueError("Unknown media type")


def transcription_filename(
    media: object,
    file_ext: str,
    media_label: str,
    now: Optional[datetime] = None,
) -> str:
    """Keep an uploaded media filename and append .txt to the full name."""
    original_name = getattr(media, "file_name", None)
    if original_name and str(original_name).strip():
        safe_name = Path(str(original_name).replace("\\", "/")).name
        if safe_name:
            return f"{safe_name}.txt"

    timestamp = (now or datetime.now()).strftime("%Y%m%d_%H%M%S")
    fallback_label = media_label.replace(" ", "_")
    return f"{fallback_label}_{timestamp}{file_ext}.txt"


async def probe_duration(path: str, fallback: Optional[float] = None) -> float:
    process = await asyncio.create_subprocess_exec(
        "ffprobe",
        "-v",
        "error",
        "-show_entries",
        "format=duration",
        "-of",
        "default=noprint_wrappers=1:nokey=1",
        path,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await process.communicate()
    if process.returncode == 0:
        try:
            duration = float(stdout.decode().strip())
            if duration > 0:
                return duration
        except ValueError:
            pass
    if fallback and fallback > 0:
        logger.warning("ffprobe failed; using Telegram duration: %s", stderr.decode())
        return float(fallback)
    raise RuntimeError(f"Could not determine media duration: {stderr.decode().strip()}")


def plan_chunk_durations(duration: float) -> list[float]:
    """Plan 5-minute chunks while allowing the final chunk up to 5m30s."""
    duration = max(0.0, float(duration))
    if duration <= 0:
        return []

    full_chunks = int(duration // CHUNK_SECONDS)
    remainder = duration - (full_chunks * CHUNK_SECONDS)

    if full_chunks == 0:
        return [duration]

    chunks = [float(CHUNK_SECONDS)] * full_chunks
    # Absorb up to 30 seconds into the last normal chunk. This prevents MP3
    # frame padding around exact 5-minute boundaries from becoming a tiny
    # extra Groq request, while keeping every planned chunk <= 5m30s.
    if remainder > 0.001:
        if remainder <= FINAL_CHUNK_GRACE_SECONDS:
            chunks[-1] += remainder
        else:
            chunks.append(remainder)
    return chunks


async def probe_audio_codec(path: str) -> str:
    process = await asyncio.create_subprocess_exec(
        "ffprobe",
        "-v",
        "error",
        "-select_streams",
        "a:0",
        "-show_entries",
        "stream=codec_name",
        "-of",
        "default=noprint_wrappers=1:nokey=1",
        path,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    stdout, _stderr = await process.communicate()
    return stdout.decode().strip().lower() if process.returncode == 0 else ""


def mp3_encode_args(input_path: str) -> list[str]:
    """FFmpeg arguments that normalize audio to a small mono MP3."""
    return [
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-i",
        input_path,
        "-map",
        "0:a:0",
        "-vn",
        "-ac",
        "1",
        "-ar",
        "16000",
        "-c:a",
        "libmp3lame",
        "-b:a",
        "32k",
        "-map_metadata",
        "-1",
    ]


def stream_copy_args(input_path: str) -> list[str]:
    """FFmpeg arguments that cut the existing audio stream without re-encoding."""
    return [
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-i",
        input_path,
        "-map",
        "0:a:0",
        "-vn",
        "-c:a",
        "copy",
        "-map_metadata",
        "-1",
    ]


async def run_ffmpeg(args: list[str]) -> None:
    process = await asyncio.create_subprocess_exec(
        *args,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )
    _stdout, stderr = await process.communicate()
    if process.returncode != 0:
        raise RuntimeError(f"ffmpeg could not process the media: {stderr.decode().strip()}")


async def _segment_media(
    base_args: list[str],
    output_directory: str,
    extension: str,
    chunk_durations: list[float],
) -> list[str]:
    output_pattern = str(Path(output_directory) / f"chunk_%04d{extension}")
    args = list(base_args)
    if len(chunk_durations) == 1:
        args.append(output_pattern.replace("%04d", "0000"))
    else:
        # Use explicit split times rather than FFmpeg's repeating segment_time.
        # Repeating segmentation can create a tiny extra file at EOF because of
        # encoder frame padding; explicit boundaries leave that padding in the
        # planned final chunk instead.
        cumulative = 0.0
        split_times = []
        for chunk_duration in chunk_durations[:-1]:
            cumulative += chunk_duration
            split_times.append(f"{cumulative:.3f}")
        args.extend([
            "-f",
            "segment",
            "-segment_times",
            ",".join(split_times),
            "-reset_timestamps",
            "1",
            output_pattern,
        ])

    await run_ffmpeg(args)

    chunks = sorted(
        str(path) for path in Path(output_directory).glob(f"chunk_*{extension}")
    )
    if len(chunks) != len(chunk_durations):
        raise RuntimeError(
            "ffmpeg produced an unexpected number of audio chunks "
            f"({len(chunks)} instead of {len(chunk_durations)})"
        )
    return chunks


def remove_chunks(output_directory: str) -> None:
    for path in Path(output_directory).glob("chunk_*"):
        path.unlink(missing_ok=True)


async def split_media(
    input_path: str,
    output_directory: str,
    chunk_durations: list[float],
) -> list[str]:
    """Split media into exactly the planned number of audio chunks.

    The existing audio stream is copied when possible, which is near instant.
    Anything else is re-encoded to MP3.
    """
    if not chunk_durations:
        raise ValueError("chunk_durations must contain at least one chunk")

    extension = STREAM_COPY_EXTENSIONS.get(await probe_audio_codec(input_path))
    if extension:
        try:
            chunks = await _segment_media(
                stream_copy_args(input_path),
                output_directory,
                extension,
                chunk_durations,
            )
            if all(
                0 < os.path.getsize(chunk) <= GROQ_UPLOAD_LIMIT_BYTES
                for chunk in chunks
            ):
                return chunks
            logger.warning("Copied chunks have unusable sizes; re-encoding")
        except RuntimeError:
            logger.warning("Fast audio split failed; re-encoding")
        remove_chunks(output_directory)

    return await _segment_media(
        mp3_encode_args(input_path), output_directory, ".mp3", chunk_durations
    )


async def transcribe_chunk(
    path: str,
    audio_seconds: float,
    wait_callback: Optional[Callable[[float], Awaitable[None]]] = None,
) -> str:
    """Transcribe one chunk, re-encoding it once if Groq rejects its format."""
    try:
        return await transcribe_file(path, audio_seconds, wait_callback)
    except Exception as exc:
        status_code = getattr(exc, "status_code", None)
        rejected = status_code == 400 or (
            isinstance(status_code, int) and status_code >= 500
        )
        # A chunk that is already a re-encoded MP3 has nothing left to normalize.
        if not rejected or (status_code == 400 and path.endswith(".mp3")):
            raise
        logger.warning("Groq rejected a chunk (status=%s); re-encoding it", status_code)
        source = Path(path)
        encoded = str(source.with_name(f"retry_{source.stem}.mp3"))
        try:
            await run_ffmpeg(mp3_encode_args(path) + [encoded])
            return await transcribe_file(encoded, audio_seconds, wait_callback)
        finally:
            if not await cleanup_file(encoded, "re-encoded audio chunk"):
                raise PrivacyCleanupError("Could not delete a re-encoded audio chunk")


def get_active_language() -> str:
    try:
        if os.path.exists(LANGUAGE_STATE_PATH):
            with open(LANGUAGE_STATE_PATH, "r", encoding="utf-8") as f:
                lang = f.read().strip().lower()
                if lang:
                    return lang
    except Exception:
        pass
    return DEFAULT_LANGUAGE or "auto"


def set_active_language(lang: str) -> None:
    clean_lang = lang.strip().lower()
    path = Path(LANGUAGE_STATE_PATH)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(clean_lang, encoding="utf-8")


async def _groq_transcription(filename: str, audio_bytes: bytes):
    lang = get_active_language()
    groq_lang = None if (not lang or lang == "auto") else lang
    return await client.audio.transcriptions.create(
        file=(filename, audio_bytes),
        model=GROQ_MODEL,
        response_format="json",
        language=groq_lang,
        temperature=0.0,
    )


async def transcribe_file(
    path: str,
    audio_seconds: float,
    wait_callback: Optional[Callable[[float], Awaitable[None]]] = None,
    retry_callback: Optional[Callable[[int, int, float], Awaitable[None]]] = None,
) -> str:
    """Atomically reserve, count, and send every real Groq HTTP attempt."""
    filename = os.path.basename(path)
    # Chunks are normalized to small 32 kbps MP3 files. Reading them directly
    # avoids keeping a blocking worker occupied across asynchronous retries.
    audio_bytes = Path(path).read_bytes()
    for attempt in range(1, GROQ_MAX_ATTEMPTS + 1):
        while True:
            wait_seconds = usage_tracker.reserve_attempt(audio_seconds)
            if wait_seconds <= 0:
                break
            if wait_seconds > MAX_AUTOMATIC_LIMIT_WAIT_SECONDS:
                raise UsageLimitUnavailable(wait_seconds)
            if wait_callback:
                await wait_callback(wait_seconds)
            await asyncio.sleep(wait_seconds + 0.25)

        try:
            transcription = await _groq_transcription(filename, audio_bytes)
            return transcription.text or ""
        except Exception as exc:
            retry_delay = groq_retry_delay(exc, attempt)
            if retry_delay is None or attempt >= GROQ_MAX_ATTEMPTS:
                raise
            status_code = getattr(exc, "status_code", None)
            logger.warning(
                "Groq transcription attempt %s/%s failed (status=%s); retrying",
                attempt,
                GROQ_MAX_ATTEMPTS,
                status_code or type(exc).__name__,
            )
            if retry_callback:
                await retry_callback(attempt + 1, GROQ_MAX_ATTEMPTS, retry_delay)
            await asyncio.sleep(retry_delay)

    raise RuntimeError("Groq transcription attempts exhausted")


def groq_retry_delay(exc: Exception, attempt: int) -> Optional[float]:
    """Return a bounded retry delay for transient Groq failures."""
    status_code = getattr(exc, "status_code", None)
    exception_name = type(exc).__name__
    retryable = (
        status_code == 429
        or (isinstance(status_code, int) and status_code >= 500)
        or exception_name in {"APIConnectionError", "APITimeoutError"}
    )
    if not retryable:
        return None

    response = getattr(exc, "response", None)
    headers = getattr(response, "headers", {}) if response is not None else {}
    try:
        retry_after = float(headers.get("retry-after", 0))
    except (TypeError, ValueError):
        retry_after = 0
    fallback_delays = (2.0, 5.0, 10.0)
    fallback = fallback_delays[min(max(0, attempt - 1), len(fallback_delays) - 1)]
    return min(MAX_AUTOMATIC_LIMIT_WAIT_SECONDS, max(retry_after, fallback))


# 3. Bot Command Handlers -----------------------------------------------------
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update):
        return
    await context.bot.send_message(
        chat_id=update.effective_chat.id,
        text=(
            "👋 I am ready! Send me a voice note, audio file, or video and I will "
            "transcribe it using Groq.\n\nUse /usage for hourly allowance, "
            "/usage_detailed for all limits, /language for language settings, "
            "or /version to see bot version and changelog."
        ),
    )


async def usage(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update):
        return
    snapshot = usage_tracker.snapshot()
    await update.message.reply_text(
        "🎧 Groq hourly audio usage\n\n"
        + audio_metric_text("Main limit: 2 hours per rolling hour", snapshot.audio_hour)
        + "\n\nUse /usage_detailed to see all four limits."
    )


async def usage_detailed(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update):
        return
    snapshot = usage_tracker.snapshot()
    tracking_since = datetime.fromtimestamp(snapshot.tracking_since).astimezone().strftime(
        "%Y-%m-%d %H:%M %Z"
    )
    sections = [
        "📊 Groq free-plan usage",
        audio_metric_text("🎧 Audio / hour (main)", snapshot.audio_hour),
        audio_metric_text("🗓 Audio / day", snapshot.audio_day),
        request_metric_text("⚡ Requests / minute", snapshot.requests_minute),
        request_metric_text("📨 Requests / day", snapshot.requests_day),
        (
            "Rolling windows update automatically as old requests expire.\n"
            f"Local tracking started: {tracking_since}"
        ),
    ]
    await update.message.reply_text("\n\n".join(sections))


async def language(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update):
        return
    current = get_active_language()
    args = context.args or []
    if not args:
        display_current = "Auto-detect (auto)" if current == "auto" else current.upper()
        help_text = (
            f"🌐 Current transcription language: *{display_current}*\n\n"
            "To change the language, use:\n"
            "• `/language auto` — Auto-detect language (default)\n"
            "• `/language ta` — Force Tamil (தமிழ்)\n"
            "• `/language en` — Force English\n"
            "• `/language <code>` — Any ISO-639-1 code (e.g. `si`, `hi`, `es`, `fr`)\n\n"
            "💡 *Tip for Tamil calls*: Forcing `/language ta` prevents Whisper "
            "from translating phone conversations with English tech jargon into English."
        )
        await update.message.reply_text(help_text, parse_mode="Markdown")
        return

    new_lang = args[0].strip().lower()
    if new_lang != "auto" and not (new_lang.isalnum() and 2 <= len(new_lang) <= 3):
        await update.message.reply_text(
            "❌ Invalid language code. Please specify `auto` or a 2-3 letter code like `ta`, `en`, `si`, `hi`.",
            parse_mode="Markdown",
        )
        return

    set_active_language(new_lang)
    if new_lang == "auto":
        msg = (
            "✅ Transcription language set to: *Auto-detect (auto)*\n\n"
            "Whisper will automatically detect the spoken language for each recording."
        )
    elif new_lang == "ta":
        msg = (
            "✅ Transcription language set to: *Tamil (ta - தமிழ்)*\n\n"
            "All incoming voice notes and audio will now be transcribed in Tamil."
        )
    else:
        msg = (
            f"✅ Transcription language set to: *{new_lang.upper()}*\n\n"
            f"All incoming audio will be transcribed in `{new_lang}`."
        )
    await update.message.reply_text(msg, parse_mode="Markdown")


def get_version_changelog(ver: str = BOT_VERSION) -> str:
    changelog_file = PROJECT_DIR / "CHANGELOG.md"
    if changelog_file.is_file():
        try:
            content = changelog_file.read_text(encoding="utf-8")
            pattern = re.compile(
                rf"^##\s+\[{re.escape(ver)}\][^\n]*\n(.*?)(?=^##\s+\[|\Z)",
                re.MULTILINE | re.DOTALL,
            )
            match = pattern.search(content)
            if match:
                return match.group(1).strip()
        except Exception:
            pass
    return (
        "### Added\n"
        "- /language [code|auto] command to configure or force transcription language (auto, ta, en, etc.).\n"
        "- Persistent language configuration stored in data/selected_language.txt surviving restarts.\n"
        "- Support for forcing Tamil (/language ta) to prevent Whisper from translating phone conversations.\n"
        "- /version command to view the running bot version and release changelog.\n"
        "- CHANGELOG.md to track version history and release notes."
    )


async def version(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update):
        return
    notes = get_version_changelog(BOT_VERSION)
    message = (
        f"🤖 Zed Whisper Telegram Bot\n"
        f"🔖 Version: v{BOT_VERSION}\n\n"
        f"📋 Changelog (v{BOT_VERSION}):\n\n"
        f"{notes}"
    )
    await update.message.reply_text(message)


async def send_failure(update: Update, progress_message, message: str) -> None:
    """Deliver a final failure notice, even if the status message cannot be edited."""
    if progress_message:
        try:
            await progress_message.edit_text(message)
            return
        except TelegramError:
            pass
    await telegram_retry("Telegram reply", lambda: update.message.reply_text(message))


async def handle_media(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Run up to two media jobs concurrently without blocking commands."""
    if not is_authorized(update):
        logger.warning(
            "Unauthorized access attempt from User ID: %s", update.effective_user.id
        )
        return

    queued_message = None
    if media_job_semaphore.locked():
        queued_message = await best_effort(
            update.message.reply_text(
                "⏳ Two recordings are already being processed. This one is queued."
            )
        )
    async with media_job_semaphore:
        if queued_message:
            await update_progress(
                queued_message, "▶️ Starting this queued recording now…"
            )
        await process_media(update, context)


async def process_media(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Receive voice/audio/video, transcribe it, and return the result."""

    await best_effort(
        context.bot.send_chat_action(chat_id=update.effective_chat.id, action="typing")
    )

    downloaded_path = None
    local_cache_path = None
    progress_message = None

    try:
        media, file_ext, media_label = get_media_details(update.message)
        declared_duration = float(getattr(media, "duration", 0) or 0)
        file_size = int(getattr(media, "file_size", 0) or 0)
        logger.info(
            "Processing %s from %s (duration=%ss, size=%s)",
            media_label,
            update.effective_user.first_name,
            declared_duration,
            file_size,
        )

        if (
            not TELEGRAM_LOCAL_MODE
            and file_size
            and file_size > TELEGRAM_DOWNLOAD_LIMIT_BYTES
        ):
            await update.message.reply_text(
                "❌ Telegram will not let this bot download files larger than 20 MB. "
                "Please send it as a compressed audio file/voice note, reduce the video "
                "size, or enable the Local Bot API server."
            )
            return

        if declared_duration > CHUNK_SECONDS:
            progress_message = await best_effort(
                update.message.reply_text("⬇️ Downloading long media…")
            )

        new_file = await telegram_retry(
            "Telegram file fetch",
            lambda: context.bot.get_file(
                media.file_id, read_timeout=TELEGRAM_FILE_TIMEOUT_SECONDS
            ),
        )
        local_cache_path = get_local_cache_path(new_file.file_path)
        if TELEGRAM_LOCAL_MODE and not local_cache_path:
            raise PrivacyCleanupError(
                "Local Bot API returned a media path outside its private data directory"
            )
        with tempfile.NamedTemporaryFile(suffix=file_ext, delete=False) as temp_file:
            downloaded_path = temp_file.name
        if local_cache_path:
            # PTB uses synchronous shutil.copyfile for Local Bot API paths.
            # Offload it so /usage remains responsive during large copies.
            await asyncio.to_thread(shutil.copyfile, local_cache_path, downloaded_path)
        else:
            await telegram_retry(
                "Telegram download",
                lambda: new_file.download_to_drive(
                    downloaded_path, read_timeout=TELEGRAM_FILE_TIMEOUT_SECONDS
                ),
            )

        duration = await probe_duration(downloaded_path, fallback=declared_duration)

        if duration <= CHUNK_SECONDS:
            # Keep the proven short-audio path unchanged: transcribe the
            # downloaded media directly and return a normal copyable message.
            # Both server-side copies are removed by the handler's finally
            # block immediately after the reply is sent.
            async def keep_typing(
                _attempt: int, _maximum: int, _delay: float
            ) -> None:
                await best_effort(
                    context.bot.send_chat_action(
                        chat_id=update.effective_chat.id, action="typing"
                    )
                )

            text_result = await transcribe_file(
                downloaded_path,
                duration,
                retry_callback=keep_typing,
            )
            if not text_result:
                await telegram_retry(
                    "Telegram reply",
                    lambda: update.message.reply_text("⚠️ Could not hear any speech."),
                )
            else:
                # Preserve the original short-media behavior: a copyable message.
                await telegram_retry(
                    "Telegram reply",
                    lambda: update.message.reply_text(
                        f"`{text_result}`", parse_mode="Markdown"
                    ),
                )
            if progress_message:
                await best_effort(progress_message.delete())
            return

        if local_cache_path:
            if not await cleanup_local_cache(local_cache_path):
                raise PrivacyCleanupError(
                    "Could not delete Telegram's cached long-media copy"
                )
            local_cache_path = None

        if progress_message is None:
            progress_message = await best_effort(
                update.message.reply_text("✂️ Preparing long media…")
            )
        else:
            await update_progress(progress_message, "✂️ Preparing long media…")

        if duration > UsageTracker.AUDIO_SECONDS_PER_HOUR:
            too_long = (
                "❌ This recording is longer than the bot’s two-hour per-job limit. "
                "Please send it as separate recordings no longer than two hours each."
            )
            if progress_message:
                await update_progress(progress_message, too_long)
            else:
                await update.message.reply_text(too_long)
            return

        chunk_durations = plan_chunk_durations(duration)
        estimated_parts = len(chunk_durations)

        # Reserve enough room conceptually before beginning so a long job never
        # transcribes only some chunks and then discovers the hourly/daily audio
        # or daily request allowance is exhausted. The per-minute request limit
        # is intentionally handled between chunks with short automatic pauses.
        while True:
            capacity_wait = usage_tracker.seconds_until_available(
                duration,
                None,
                estimated_parts,
                False,
            )
            if capacity_wait <= 0:
                break
            if capacity_wait > MAX_AUTOMATIC_LIMIT_WAIT_SECONDS:
                raise UsageLimitUnavailable(capacity_wait)
            await update_progress(
                progress_message,
                "⏸ Waiting for enough hourly Groq capacity to process the complete "
                f"recording: {format_duration(capacity_wait)}\n"
                "The bot will continue automatically."
            )
            await asyncio.sleep(capacity_wait + 0.25)

        with tempfile.TemporaryDirectory(prefix="whisper_chunks_") as chunk_directory:
            await update_progress(
                progress_message,
                f"✂️ Splitting {format_duration(duration)} into "
                f"{estimated_parts} ordered parts…"
            )
            chunks = await split_media(
                downloaded_path,
                chunk_directory,
                chunk_durations,
            )
            if not await cleanup_file(downloaded_path, "source working media"):
                raise PrivacyCleanupError(
                    "Could not delete source media after creating private chunks"
                )
            downloaded_path = None
            transcribed_parts = []

            for index, (chunk_path, chunk_duration) in enumerate(
                zip(chunks, chunk_durations),
                start=1,
            ):

                async def show_wait(wait_seconds: float, part=index) -> None:
                    await update_progress(
                        progress_message,
                        f"⏸ Rate-limit pause before part {part}/{len(chunks)}: "
                        f"{format_duration(wait_seconds)}\n"
                        "The bot will continue automatically.",
                    )

                snapshot = usage_tracker.snapshot()
                projected = min(
                    snapshot.audio_hour.limit,
                    snapshot.audio_hour.used + max(10.0, chunk_duration),
                )
                await update_progress(
                    progress_message,
                    f"🎙 Transcribing part {index}/{len(chunks)}…\n"
                    f"Completed: {index - 1}/{len(chunks)}\n"
                    f"Hourly audio: [{progress_bar(projected, snapshot.audio_hour.limit)}] "
                    f"{format_duration(projected)} / 2h"
                )
                try:
                    part_text = await transcribe_chunk(
                        chunk_path,
                        chunk_duration,
                        show_wait,
                    )
                finally:
                    chunk_deleted = await cleanup_file(
                        chunk_path, "processed audio chunk"
                    )
                    if not chunk_deleted:
                        raise PrivacyCleanupError(
                            "Could not delete a processed audio chunk"
                        )
                transcribed_parts.append(part_text)
                await update_progress(
                    progress_message,
                    f"✅ Transcribed part {index}/{len(chunks)}\n"
                    f"Completed: {index}/{len(chunks)}"
                )

            text_result = "\n\n".join(
                part.strip() for part in transcribed_parts if part.strip()
            )
            if not text_result:
                await telegram_retry(
                    "Telegram reply",
                    lambda: update.message.reply_text("⚠️ Could not hear any speech."),
                )
                return

            output_path = Path(chunk_directory) / "transcription.txt"
            output_path.write_text(text_result + "\n", encoding="utf-8")
            filename = transcription_filename(media, file_ext, media_label)
            document_bytes = output_path.read_bytes()
            await telegram_retry(
                "Telegram document upload",
                lambda: update.message.reply_document(
                    document=InputFile(document_bytes, filename=filename),
                    caption=(
                        f"✅ Transcription complete: {len(chunks)} ordered parts, "
                        f"{format_duration(duration)} total."
                    ),
                    read_timeout=TELEGRAM_UPLOAD_TIMEOUT_SECONDS,
                    write_timeout=TELEGRAM_UPLOAD_TIMEOUT_SECONDS,
                ),
            )
            await update_progress(
                progress_message,
                f"✅ Completed {len(chunks)}/{len(chunks)} parts and sent the text file.",
            )

    except UsageLimitUnavailable as exc:
        message = (
            "⏳ Groq’s rolling audio allowance does not currently have enough "
            f"capacity. Try again in about {format_duration(exc.wait_seconds)}. "
            "Use /usage for the live meter."
        )
        await send_failure(update, progress_message, message)
    except PrivacyCleanupError:
        logger.error("Privacy cleanup failed; transcription was aborted")
        message = (
            "❌ Privacy protection stopped this job because an audio file could not "
            "be deleted immediately. Processing has stopped."
        )
        await send_failure(update, progress_message, message)
    except Exception as exc:
        logger.error(
            "Media processing failed (%s, status=%s)",
            type(exc).__name__,
            getattr(exc, "status_code", "not-applicable"),
        )
        error_text = str(exc).lower()
        if "file is too big" in error_text or "file_too_big" in error_text:
            message = (
                "❌ Telegram could not deliver this file because it exceeds the hosted "
                "Bot API’s 20 MB download limit. Send compressed audio or enable the "
                "Local Bot API server."
            )
        elif getattr(exc, "status_code", None) == 429:
            message = (
                "⏳ Groq is rate-limiting the account. Every attempt was counted; "
                "please check /usage and try again after the shown reset time."
            )
        elif isinstance(getattr(exc, "status_code", None), int) and getattr(
            exc, "status_code"
        ) >= 500:
            message = (
                "❌ Groq is temporarily failing to process this audio even after "
                "retries. The audio has been deleted; please resend it shortly."
            )
        else:
            message = "❌ An error occurred during transcription."
        await send_failure(update, progress_message, message)
    finally:
        await cleanup_file(downloaded_path, "working media copy")
        await cleanup_local_cache(local_cache_path)


# 4. Main Execution -----------------------------------------------------------
def build_application():
    builder = (
        ApplicationBuilder()
        .token(BOT_TOKEN)
        .concurrent_updates(UPDATE_CONCURRENCY)
    )
    if TELEGRAM_LOCAL_MODE:
        builder = (
            builder.base_url(TELEGRAM_BASE_URL)
            .base_file_url(TELEGRAM_BASE_FILE_URL)
            .local_mode(True)
        )
    application = builder.build()

    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("usage", usage))
    application.add_handler(CommandHandler("usage_detailed", usage_detailed))
    application.add_handler(CommandHandler(["language", "lang"], language), group=1)
    application.add_handler(CommandHandler(["version", "changelog"], version), group=1)
    media_filter = filters.VOICE | filters.AUDIO | filters.VIDEO | filters.VIDEO_NOTE
    application.add_handler(MessageHandler(media_filter, handle_media))
    return application


if __name__ == "__main__":
    logger.info("Bot is polling...")
    build_application().run_polling()
