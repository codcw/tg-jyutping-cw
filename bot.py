"""Telegram bot with / health check (200 OK) and /telegram/webhook (Starlette + Uvicorn)."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import io
import logging
import os
import re
import secrets

import edge_tts
from edge_tts.exceptions import NoAudioReceived
from gtts import gTTS
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import PlainTextResponse, Response
from starlette.routing import Route
from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters
import uvicorn

from transliterator import ClusterHighlight, transliterate_text

logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger("jyutping-bot")

MAX_MESSAGE_CHARS = 3900
HIGHLIGHT = ClusterHighlight(prefix="【", suffix="】")

PRIMARY_VOICE = os.environ.get("TTS_VOICE", "zh-HK-HiuMaanNeural").strip()
TTS_VOICES = list(
    dict.fromkeys(
        v for v in (PRIMARY_VOICE, "zh-HK-HiuGaaiNeural", "zh-HK-WanLungNeural") if v
    )
)
CHINESE_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]+")


def _extract_source_text(update: Update) -> str | None:
    msg = update.effective_message
    if msg is None:
        return None
    return msg.text or msg.caption


def _extract_chinese_for_tts(text: str) -> str:
    segments = CHINESE_RE.findall(text)
    return "，".join(segments) if segments else ""


async def _synthesize_edge_tts(text: str, voice: str) -> io.BytesIO:
    communicate = edge_tts.Communicate(text, voice=voice, max_retries=2, retry_delay=1.5)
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
    audio_buffer = io.BytesIO()
    gTTS(text=text, lang="yue").write_to_fp(audio_buffer)
    audio_buffer.seek(0)
    audio_buffer.name = "cantonese.mp3"
    return audio_buffer


async def _synthesize_cantonese_tts(text: str) -> io.BytesIO:
    last_err: Exception | None = None
    for voice in TTS_VOICES:
        try:
            return await _synthesize_edge_tts(text, voice)
        except Exception as err:
            last_err = err
            logger.warning("edge-tts voice %s failed (%s)", voice, type(err).__name__)
    logger.warning("Falling back to gTTS (yue): %s", last_err)
    return await asyncio.to_thread(_synthesize_gtts_sync, text)


def _chunk_text(text: str, limit: int = MAX_MESSAGE_CHARS) -> list[str]:
    if len(text) <= limit:
        return [text]
    chunks, current, current_len = [], [], 0
    for line in text.splitlines(keepends=True):
        if current_len + len(line) > limit and current:
            chunks.append("".join(current))
            current, current_len = [line], len(line)
        else:
            current.append(line)
            current_len += len(line)
    if current:
        chunks.append("".join(current))
    return chunks


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_message is None:
        return
    await update.effective_message.reply_text(
        "Forward any message to this DM (or paste text here) for Jyutping + Cantonese TTS."
    )


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    chat = update.effective_chat
    if msg is None or chat is None or chat.type != "private":
        return

    source_text = _extract_source_text(update)
    if not source_text:
        await msg.reply_text("No text found in that message to transliterate.")
        return

    converted = transliterate_text(source_text, highlight=HIGHLIGHT)
    for chunk in _chunk_text(converted):
        await msg.reply_text(chunk, parse_mode=None)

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
        os.environ.get("WEBHOOK_URL") or os.environ.get("RENDER_EXTERNAL_URL") or ""
    ).strip().rstrip("/")
    if not base_url:
        raise RuntimeError("Set WEBHOOK_URL or RENDER_EXTERNAL_URL for webhook mode.")

    webhook_secret = os.environ.get("WEBHOOK_SECRET", "").strip() or secrets.token_urlsafe(32)
    webhook_url = f"{base_url}/telegram/webhook"

    ptb_app = Application.builder().token(token).updater(None).build()
    ptb_app.add_handler(CommandHandler("start", start_command))
    ptb_app.add_handler(CommandHandler("help", start_command))
    ptb_app.add_handler(MessageHandler(filters.ChatType.PRIVATE & ~filters.COMMAND, handle_message))

    async def health(request: Request) -> PlainTextResponse:
        return PlainTextResponse("ok", status_code=200)

    async def telegram_webhook(request: Request) -> Response:
        header_secret = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
        if not secrets.compare_digest(header_secret, webhook_secret):
            return Response(status_code=403)
        payload = await request.json()
        update = Update.de_json(payload, ptb_app.bot)
        await ptb_app.process_update(update)
        return Response(status_code=200)

    @asynccontextmanager
    async def lifespan(app: Starlette):
        await ptb_app.initialize()
        await ptb_app.bot.set_webhook(
            url=webhook_url,
            secret_token=webhook_secret,
            drop_pending_updates=False,
            allowed_updates=Update.ALL_TYPES,
        )
        await ptb_app.start()
        logger.info("Webhook active at %s", webhook_url)
        try:
            yield
        finally:
            await ptb_app.stop()
            await ptb_app.shutdown()

    web_app = Starlette(
        routes=[
            Route("/", health, methods=["GET", "HEAD"]),
            Route("/telegram/webhook", telegram_webhook, methods=["POST"]),
        ],
        lifespan=lifespan,
    )

    uvicorn.run(web_app, host="0.0.0.0", port=port, log_level="info")


if __name__ == "__main__":
    main()
