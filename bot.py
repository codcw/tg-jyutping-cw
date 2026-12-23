"""Telegram bot that transliterates forwarded or direct messages to Jyutping."""

from __future__ import annotations

import logging
import os
from telegram import Update
from telegram.constants import ParseMode
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters

from transliterator import ClusterHighlight, transliterate_text

logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger("jyutping-bot")

# Telegram hard limit per message is 4096 UTF-16 code units; keep a safe margin.
MAX_MESSAGE_CHARS = 3900

HIGHLIGHT = ClusterHighlight(prefix="【", suffix="】")


def _extract_source_text(update: Update) -> str | None:
    """Extract text from a normal message or forwarded message."""
    msg = update.effective_message
    if msg is None:
        return None

    # Covers text messages and captions on forwarded media if present.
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

    # Enforce private-only behavior so replies aren't leaked into group chats.
    if chat.type != "private":
        return

    source_text = _extract_source_text(update)
    if not source_text:
        await msg.reply_text("No text found in that message to transliterate.")
        return

    converted = transliterate_text(source_text, highlight=HIGHLIGHT)
    for chunk in _chunk_text(converted):
        await msg.reply_text(chunk, parse_mode=None)


def main() -> None:
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    if not token:
        raise RuntimeError("Missing TELEGRAM_BOT_TOKEN environment variable.")

    app = Application.builder().token(token).build()

    app.add_handler(CommandHandler("start", start_command))
    app.add_handler(CommandHandler("help", start_command))
    # Handle all non-command text/caption messages in private chats (including forwards).
    app.add_handler(MessageHandler(filters.ChatType.PRIVATE & ~filters.COMMAND, handle_message))

    logger.info("Starting Jyutping bot polling loop...")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
