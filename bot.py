"""Telegram bot that transliterates forwarded or direct messages to Jyutping (webhook)."""

from __future__ import annotations

import asyncio
import logging
import os
import secrets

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
        "with Cantonese Jyutping, keeping non-Chinese text intact and highlighting "
        "each Chinese cluster with 【...】.\n\n"
        "Note: Replies are only private in DMs; group chats cannot hide bot replies "
        "from other members."
    )
    await update.effective_message.reply_text(help_text)


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Transliterate incoming DM messages (including forwarded messages)."""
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

    converted = transliterate_text(source_text, highlight=HIGHLIGHT)
    for chunk in _chunk_text(converted):
        await msg.reply_text(chunk, parse_mode=None)


def _required_env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise RuntimeError(f"Missing required environment variable: {name}")
    return value


def main() -> None:
    token = _required_env("TELEGRAM_BOT_TOKEN")
    port = int(os.environ.get("PORT", "10000"))

    # Render automatically provides RENDER_EXTERNAL_URL (e.g. https://your-bot.onrender.com).
    base_url = (
        os.environ.get("WEBHOOK_URL")
        or os.environ.get("RENDER_EXTERNAL_URL")
        or ""
    ).strip().rstrip("/")
    if not base_url:
        raise RuntimeError("Set WEBHOOK_URL or RENDER_EXTERNAL_URL for webhook mode.")

    # Secret token must only contain A-Z, a-z, 0-9, _ and - (Telegram requirement).
    webhook_secret = os.environ.get("WEBHOOK_SECRET", "").strip()
    if not webhook_secret:
        webhook_secret = secrets.token_urlsafe(32)
        logger.warning("WEBHOOK_SECRET not set; generated an ephemeral secret for this run.")

    url_path = "telegram/webhook"
    webhook_url = f"{base_url}/{url_path}"

    # Guard for Python 3.14+ event-loop rules.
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
        drop_pending_updates=True,
        allowed_updates=Update.ALL_TYPES,
    )


if __name__ == "__main__":
    main()
