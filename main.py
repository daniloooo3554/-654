import os
import re
import logging
from decimal import Decimal, InvalidOperation

import httpx
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application, CommandHandler, CallbackQueryHandler,
    MessageHandler, ContextTypes, filters,
)

BOT_TOKEN = os.getenv("BOT_TOKEN")
TONCENTER_API_KEY = os.getenv("TONCENTER_API_KEY", "").strip()
TONCENTER_URL = "https://toncenter.com/api/v2"

logging.basicConfig(
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    level=logging.INFO,
)
log = logging.getLogger("seedcheck")

# Friendly TON addresses are normally 48 chars and start with EQ/UQ (or other
# workchain/bounceable variants). Raw addresses look like 0:<64 hex chars>.
FRIENDLY_RE = re.compile(r"^[A-Za-z0-9_-]{48}$")
RAW_RE = re.compile(r"^-?\d+:[0-9a-fA-F]{64}$")


def is_public_ton_address(value: str) -> bool:
    value = value.strip()
    return bool(FRIENDLY_RE.fullmatch(value) or RAW_RE.fullmatch(value))


def menu_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🔍 Оценить кошелёк", callback_data="rate")],
        [InlineKeyboardButton("📊 Что входит в оценку?", callback_data="about")],
        [InlineKeyboardButton("🔐 Безопасность", callback_data="security")],
    ])


async def toncenter_get(path: str, params: dict):
    headers = {}
    if TONCENTER_API_KEY:
        headers["X-API-Key"] = TONCENTER_API_KEY
    async with httpx.AsyncClient(timeout=20) as client:
        response = await client.get(
            f"{TONCENTER_URL}/{path}",
            params=params,
            headers=headers,
        )
        response.raise_for_status()
        data = response.json()
    if not data.get("ok"):
        raise RuntimeError(data.get("error") or "TON API вернул ошибку")
    return data.get("result")


async def analyze_wallet(address: str):
    info = await toncenter_get("getAddressInformation", {"address": address})

    state = str(info.get("state", "unknown")).lower()
    balance_raw = info.get("balance", "0")
    try:
        balance_ton = Decimal(str(balance_raw)) / Decimal("1000000000")
    except (InvalidOperation, TypeError):
        balance_ton = Decimal("0")

    last_tx = info.get("last_transaction_id") or {}
    has_last_tx = bool(last_tx and last_tx.get("lt"))

    # This is a transparent activity/data-availability indicator, NOT a
    # security audit and NOT a judgment of whether funds are safe.
    score = 20  # API returned account data for this address
    if state == "active":
        score += 35
    elif state in ("uninit", "frozen"):
        score += 10
    if has_last_tx:
        score += 25
    if balance_ton > 0:
        score += 20

    state_ru = {
        "active": "активен",
        "uninit": "не инициализирован",
        "frozen": "заморожен",
    }.get(state, state)

    return {
        "score": min(score, 100),
        "state": state_ru,
        "balance": balance_ton,
        "has_last_tx": has_last_tx,
    }


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data["waiting_for_address"] = False
    await update.message.reply_text(
        "👋 Привет! Это SeedCheck AI — сервис анализа публичных TON-кошельков.\n\n"
        "🔍 Бот проверяет открытый адрес и показывает информационный индекс "
        "активности от 0 до 100.\n\n"
        "⚠️ Никогда не отправляй сид-фразу, приватный ключ, пароль или код подтверждения.",
        reply_markup=menu_keyboard(),
    )


async def rate_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data["waiting_for_address"] = True
    await update.message.reply_text(
        "📨 Отправь публичный TON-адрес кошелька.\n\n"
        "Подойдут адреса формата EQ… / UQ… или 0:…\n"
        "Не отправляй 12/24 секретных слова или приватный ключ."
    )


async def buttons(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    if query.data == "rate":
        context.user_data["waiting_for_address"] = True
        await query.message.reply_text(
            "📨 Отправь публичный TON-адрес кошелька (EQ… / UQ… или 0:…).\n"
            "Секретные слова и приватные ключи не нужны."
        )
    elif query.data == "about":
        await query.message.reply_text(
            "📊 Индекс складывается из доступности данных аккаунта, его состояния, "
            "наличия последней транзакции и ненулевого баланса.\n\n"
            "Это простой информационный показатель активности, а не аудит "
            "безопасности, не оценка надёжности владельца и не финансовая рекомендация."
        )
    elif query.data == "security":
        await query.message.reply_text(
            "🔐 Правило безопасности:\n"
            "SeedCheck AI не запрашивает и не принимает сид-фразы, приватные ключи, "
            "пароли или коды подтверждения.\n\n"
            "Если любой бот просит эти данные — не отправляй их."
        )


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = (update.message.text or "").strip()

    if not context.user_data.get("waiting_for_address"):
        await update.message.reply_text(
            "Выбери действие в меню или отправь команду /rate.",
            reply_markup=menu_keyboard(),
        )
        return

    if not is_public_ton_address(text):
        await update.message.reply_text(
            "❌ Не похоже на публичный TON-адрес.\n"
            "Пришли адрес формата EQ… / UQ… или 0:… .\n"
            "Сид-фразу отправлять нельзя."
        )
        return

    context.user_data["waiting_for_address"] = False
    status = await update.message.reply_text("⏳ Получаю открытые данные TON-кошелька…")

    try:
        result = await analyze_wallet(text)
        tx_text = "есть" if result["has_last_tx"] else "не обнаружена"
        balance_text = f"{result['balance']:.9f}".rstrip("0").rstrip(".")
        await status.edit_text(
            "📊 Результат анализа\n\n"
            f"Адрес: `{text}`\n"
            f"Индекс активности: **{result['score']}/100**\n"
            f"Состояние аккаунта: **{result['state']}**\n"
            f"Баланс на момент запроса: **{balance_text} TON**\n"
            f"Последняя транзакция: **{tx_text}**\n\n"
            "⚠️ Это автоматический информационный индекс по публичным данным. "
            "Он не проверяет безопасность сид-фразы или смарт-контрактов и "
            "не гарантирует сохранность средств.",
            parse_mode="Markdown",
            reply_markup=menu_keyboard(),
        )
    except httpx.HTTPStatusError as exc:
        log.warning("TON API HTTP error: %s", exc)
        await status.edit_text(
            "⚠️ TON API временно не ответил или ограничил запросы. "
            "Попробуй позже."
        )
    except Exception:
        log.exception("Wallet analysis failed")
        await status.edit_text(
            "⚠️ Не удалось получить данные по этому адресу. "
            "Проверь адрес и попробуй позже."
        )


def main():
    if not BOT_TOKEN:
        raise RuntimeError("Не задана переменная окружения BOT_TOKEN")

    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("rate", rate_command))
    app.add_handler(CallbackQueryHandler(buttons))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))
    log.info("SeedCheck AI запущен")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
