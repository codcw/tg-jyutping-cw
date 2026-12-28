"""Telegram bot that transliterates messages to Jyutping and sends Cantonese TTS (webhook)."""

from __future__ import annotations

import asyncio
import io
import logging
import os
import re
import secrets

import edge_tts
from edge_tts.exceptions import NoAudioReceived
from gtts import gTTS
from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters

from transliterator import ClusterHighlight, transliterate_text

logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger("jyutping-bot")

MAX_MESSAGE_CHARS = 3900
HIGHLIGHT = ClusterHighlight(prefix="【", suffix="】")

# If TTS_VOICE is set in Render, it will be tried first, then the other HK voices.
PRIMARY_VOICE = os.environ.get("TTS_VOICE", "zh-HK-HiuMaanNeural").strip()
FALLBACK_VOICES = [
    v
    for v in (PRIMARY_VOICE, "zh-HK-HiuGaaiNeural", "zh-HK-WanLungNeural")
    if v
]
# Deduplicate while preserving order
TTS_VOICES = list(dict.fromkeys(FALLBACK_VOICES))

# Matches contiguous Chinese characters
CHINESE_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]+")


def _extract_source_text(update: Update) -> str | None:
    """Extract text from a normal message or forwarded message."""
    msg = update.effective_message
    if msg is None:
        return None
    if msg.text:
        return msg.text
    if msg.caption:
        return msg.caption
    return None


def _extract_chinese_for_tts(text: str) -> str:
    """Pull out only the Chinese character segments, separated by a short pause."""
    segments = CHINESE_RE.findall(text)
    if not segments:
        return ""
    return "，".join(segments)


async def _synthesize_edge_tts(text: str, voice: str) -> io.BytesIO:
    """Generate MP3 audio bytes using edge-tts with built-in retries."""
    communicate = edge_tts.Communicate(
        text,
        voice=voice,
        max_retries=2,
        retry_delay=1.5,
    )
    audio_buffer = io.BytesIO()
    async for chunk in communicate.stream():
        if chunk["type"] == "audio":
            audio_buffer.write(chunk["data"])
    if audio_buffer.tell() == 0:
        raise NoAudioReceived("edge-tts returned empty audio buffer")
    audio_buffer.seek(0)
    audio_buffer.name = "cantonese.mp3"
    return audio_buffer


def _synthesize_gtts_sync(text: str) -> io.BytesIO:
    """Fallback Cantonese TTS using Google Translate (gTTS)."""
    audio_buffer = io.BytesIO()
    tts = gTTS(text=text, lang="yue")
    tts.write_to_fp(audio_buffer)
    audio_buffer.seek(0)
    audio_buffer.name = "cantonese.mp3"
    return audio_buffer


async def _synthesize_cantonese_tts(text: str) -> io.BytesIO:
    """Try edge-tts HK voices first; fall back to gTTS (yue) if Microsoft drops Render's IP."""
    last_err: Exception | None = None

    for voice in TTS_VOICES:
        try:
            return await _synthesize_edge_tts(text, voice)
        except Exception as err:
            last_err = err
            logger.warning("edge-tts voice %s failed (%s); trying next...", voice, type(err).__name__)

    logger.warning("All edge-tts voices failed (%s); falling back to gTTS (yue).", last_err)
    return await asyncio.to_thread(_synthesize_gtts_sync, text)


def _chunk_text(text: str, limit: int = MAX_MESSAGE_CHARS) -> list[str]:
    """Split long output cleanly by lines so Telegram never rejects oversized replies."""
    if len(text) <= limit:
        return [text]

    chunks: list[str] = []
    current: list[str] = []
    current_len = 0

    for line in text.splitlines(keepends=True):
        if current_len + len(line) > limit and current:
            chunks.append("".join(current))
            current = [line]
            current_len = len(line)
        else:
            current.append(line)
            current_len += len(line)

    if current:
        chunks.append("".join(current))
    return chunks


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Explain DM-only forwarding workflow."""
    if update.effective_message is None:
        return

    help_text = (
        "Forward any message to this DM (or paste text here) and I will reply "
        "with Cantonese Jyutping, highlighting each Chinese cluster with 【...】, "
        "plus a voice message reading the Chinese parts.\n\n"
        "Note: Replies are only private in DMs; group chats cannot hide bot replies "
        "from other members."
    )
    await update.effective_message.reply_text(help_text)


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Transliterate incoming DM messages and reply with Cantonese TTS."""
    msg = update.effective_message
    chat = update.effective_chat
    if msg is None or chat is None:
        return

    if chat.type != "private":
        return

    source_text = _extract_source_text(update)
    if not source_text:
        await msg.reply_text("No text found in that message to transliterate.")
        return

    # 1. Send Jyutping text reply
    converted = transliterate_text(source_text, highlight=HIGHLIGHT)
    for chunk in _chunk_text(converted):
        await msg.reply_text(chunk, parse_mode=None)

    # 2. Send Cantonese TTS voice message for the Chinese parts only
    chinese_text = _extract_chinese_for_tts(source_text)
    if chinese_text:
        try:
            audio = await _synthesize_cantonese_tts(chinese_text)
            await msg.reply_voice(voice=audio)
        except Exception:
            logger.exception("TTS generation failed")
            await msg.reply_text("Couldn't generate the voice message right now.")


def _required_env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise RuntimeError(f"Missing required environment variable: {name}")
    return value


def main() -> None:
    token = _required_env("TELEGRAM_BOT_TOKEN")
    port = int(os.environ.get("PORT", "10000"))

    base_url = (
        os.environ.get("WEBHOOK_URL")
        or os.environ.get("RENDER_EXTERNAL_URL")
        or ""
    ).strip().rstrip("/")
    if not base_url:
        raise RuntimeError("Set WEBHOOK_URL or RENDER_EXTERNAL_URL for webhook mode.")

    webhook_secret = os.environ.get("WEBHOOK_SECRET", "").strip()
    if not webhook_secret:
        webhook_secret = secrets.token_urlsafe(32)
        logger.warning("WEBHOOK_SECRET not set; generated an ephemeral secret for this run.")

    url_path = "telegram/webhook"
    webhook_url = f"{base_url}/{url_path}"

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)

    app = Application.builder().token(token).build()
    app.add_handler(CommandHandler("start", start_command))
    app.add_handler(CommandHandler("help", start_command))
    app.add_handler(MessageHandler(filters.ChatType.PRIVATE & ~filters.COMMAND, handle_message))

    logger.info("Starting webhook server on 0.0.0.0:%s -> %s", port, webhook_url)
    app.run_webhook(
        listen="0.0.0.0",
        port=port,
        url_path=url_path,
        webhook_url=webhook_url,
        secret_token=webhook_secret,
        drop_pending_updates=False,
        allowed_updates=Update.ALL_TYPES,
    )


if __name__ == "__main__":
    main()
