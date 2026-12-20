# -*- coding: utf-8 -*-
"""Простой Telegram-бот (long polling) для запуска мини-приложения.

Запуск:  python bot.py
Требуется BOT_TOKEN и WEBAPP_URL (HTTPS) в .env.
"""
from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path

import httpx
from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parent / ".env")

logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | bot | %(message)s")
log = logging.getLogger("nutrition.bot")

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
WEBAPP_URL = os.getenv("WEBAPP_URL", "").strip()
API = f"https://api.telegram.org/bot{BOT_TOKEN}"

TEXTS = {
    "ru": (
        "Привет, {name}! 👋\n\n"
        "🍎 <b>Считай Калории</b> — дневник питания с ИИ-разбором блюд.\n\n"
        "• КБЖУ и норма по формуле Миффлина-Сан Жеора\n"
        "• Умный ввод: «овсянка 200 г, два яйца и капучино»\n"
        "• Вода, вес, серия дней и статистика\n\n"
        "Нажми кнопку ниже, чтобы открыть дневник 👇"
    ),
    "en": (
        "Hi, {name}! 👋\n\n"
        "🍎 <b>Calorie Tracker</b> — nutrition diary with AI food parsing.\n\n"
        "Tap the button below to open the app 👇"
    ),
}

KEYBOARD = {
    "ru": {"text": "🍎 Открыть дневник", "web_app": {"url": WEBAPP_URL}},
    "en": {"text": "🍎 Open diary", "web_app": {"url": WEBAPP_URL}},
}


async def send_message(client: httpx.AsyncClient, chat_id: int, text: str, lang: str) -> None:
    payload = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "reply_markup": {"inline_keyboard": [[KEYBOARD.get(lang, KEYBOARD["ru"])]]},
    }
    r = await client.post(f"{API}/sendMessage", json=payload)
    if r.status_code >= 400:
        log.warning("sendMessage failed: %s", r.text[:200])


async def handle_update(client: httpx.AsyncClient, update: dict) -> None:
    msg = update.get("message") or update.get("edited_message")
    if not msg:
        return
    chat_id = msg["chat"]["id"]
    user = msg.get("from") or {}
    lang = "ru" if (user.get("language_code") or "ru").startswith("ru") else "en"
    text = (msg.get("text") or "").strip()
    name = user.get("first_name") or "друг"

    if text.startswith("/start") or text.startswith("/help") or text.startswith("/app"):
        await send_message(client, chat_id, TEXTS[lang].format(name=name), lang)
    elif (msg.get("chat") or {}).get("type") == "private":
        await send_message(client, chat_id, TEXTS[lang].format(name=name), lang)


async def main() -> None:
    if not BOT_TOKEN:
        raise SystemExit("BOT_TOKEN не задан в .env")
    if not WEBAPP_URL.startswith("https://"):
        raise SystemExit("WEBAPP_URL должен быть публичным HTTPS-адресом (например, из ngrok/cloudflared)")
    me = None
    async with httpx.AsyncClient(timeout=httpx.Timeout(40.0, connect=10.0)) as client:
        r = await client.get(f"{API}/getMe")
        if r.status_code == 200 and r.json().get("ok"):
            me = r.json()["result"]
            log.info("Бот запущен: @%s", me.get("username"))
        else:
            raise SystemExit(f"Не удалось авторизоваться в Telegram: {r.text[:200]}")
        # Подсказываем Telegram, что кнопка меню тоже открывает приложение
        await client.post(f"{API}/setChatMenuButton", json={
            "menu_button": {"type": "web_app", "text": "Дневник", "web_app": {"url": WEBAPP_URL}},
        })
        offset = 0
        while True:
            try:
                r = await client.get(f"{API}/getUpdates", params={"offset": offset, "timeout": 30, "allowed_updates": '["message"]'})
                data = r.json()
                for upd in data.get("result", []):
                    offset = upd["update_id"] + 1
                    try:
                        await handle_update(client, upd)
                    except Exception as e:  # noqa: BLE001
                        log.warning("update error: %s", e)
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                log.warning("polling error: %s", e)
                await asyncio.sleep(3)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
