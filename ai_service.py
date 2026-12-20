# -*- coding: utf-8 -*-
"""Интеграция с LLM (MuleRouter/Qwen → Gemini → DeepSeek → OpenAI через OpenAI-совместимый API).

Основной провайдер — MuleRouter (Qwen, по умолчанию qwen3-vl-plus: текст и фото).
Все провайдеры, для которых задан ключ, выстраиваются в цепочку по приоритету.
Если один недоступен (гео-ограничение, неверный ключ, лимит, сеть) — пробуем
следующий. У каждого провайдера свой «период остывания» после ошибки, чтобы не
тормозить UI повторными запросами. Если не сработал никто (или ключей нет) —
main.py автоматически использует локальный парсер из foods.py.
"""
from __future__ import annotations

import base64
import json
import logging
import os
import re
import time
from dataclasses import dataclass

import httpx

log = logging.getLogger("nutrition.ai")

# После ошибки конкретного провайдера не дёргаем его API какое-то время
COOLDOWN_SECONDS = 180
# name -> (until_ts, короткая причина ошибки)
_failures: dict[str, tuple[float, str]] = {}

_PROVIDER_TITLES = {
    "mulerouter": "MuleRouter",
    "gemini": "Gemini",
    "deepseek": "DeepSeek",
    "openai": "OpenAI",
}


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() not in ("0", "false", "no", "off")


@dataclass
class Provider:
    name: str
    base_url: str
    api_key: str
    model: str
    supports_vision: bool = True


def get_providers() -> list[Provider]:
    """Все провайдеры с заданным ключом в порядке приоритета: MuleRouter → Gemini → DeepSeek → OpenAI."""
    out: list[Provider] = []
    mulerouter = (os.getenv("MULEROUTER_API_KEY") or os.getenv("MULEROUTER_KEY") or "").strip()
    if mulerouter:
        out.append(Provider(
            name="mulerouter",
            base_url=os.getenv("MULEROUTER_BASE_URL", "https://api.mulerouter.ai/v1").rstrip("/"),
            api_key=mulerouter,
            model=os.getenv("MULEROUTER_MODEL", "qwen3-vl-plus").strip() or "qwen3-vl-plus",
            supports_vision=_env_bool("MULEROUTER_VISION", True),
        ))
    gemini = os.getenv("GEMINI_API_KEY", "").strip()
    if gemini:
        out.append(Provider(
            name="gemini",
            base_url=os.getenv("GEMINI_BASE_URL", "https://generativelanguage.googleapis.com/v1beta/openai").rstrip("/"),
            api_key=gemini,
            model=os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite").strip() or "gemini-3.5-flash-lite",
            supports_vision=True,
        ))
    deepseek = os.getenv("DEEPSEEK_API_KEY", "").strip()
    if deepseek:
        out.append(Provider(
            name="deepseek",
            base_url=os.getenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com/v1").rstrip("/"),
            api_key=deepseek,
            model=os.getenv("DEEPSEEK_MODEL", "deepseek-chat").strip() or "deepseek-chat",
            supports_vision=False,
        ))
    openai_key = os.getenv("OPENAI_API_KEY", "").strip()
    if openai_key:
        out.append(Provider(
            name="openai",
            base_url=os.getenv("OPENAI_BASE_URL", "https://api.openai.com/v1").rstrip("/"),
            api_key=openai_key,
            model=os.getenv("OPENAI_MODEL", "gpt-4o-mini").strip() or "gpt-4o-mini",
            supports_vision=True,
        ))
    return out


def get_provider() -> Provider | None:
    """Первый провайдер цепочки (для обратной совместимости)."""
    providers = get_providers()
    return providers[0] if providers else None


def _failure_reason(name: str) -> str | None:
    """Причина, по которой провайдер сейчас в периоде остывания (или None)."""
    f = _failures.get(name)
    if f and time.time() < f[0]:
        return f[1]
    return None


def ai_status() -> dict:
    providers = get_providers()
    if not providers:
        return {
            "configured": False, "available": False, "vision": False,
            "provider": None, "model": None,
            "reason": "AI-ключ не настроен — используется локальный парсер",
            "providers": [],
        }
    # Провайдеры, которые сейчас не в периоде остывания
    alive = [p for p in providers if _failure_reason(p.name) is None]
    vision = any(p.supports_vision for p in alive)
    if alive:
        first = alive[0]
        return {
            "configured": True, "available": True, "vision": vision,
            "provider": first.name, "model": first.model, "reason": None,
            # Если первый в цепочке «остывает», но есть резерв — это не ошибка
            "providers": [
                {"name": p.name, "model": p.model, "available": _failure_reason(p.name) is None,
                 "reason": _failure_reason(p.name)}
                for p in providers
            ],
        }
    first = providers[0]
    reason = _failure_reason(first.name) or "AI временно недоступен — используется локальный парсер"
    return {
        "configured": True, "available": False, "vision": False,
        "provider": first.name, "model": first.model, "reason": reason,
        "providers": [
            {"name": p.name, "model": p.model, "available": False, "reason": _failure_reason(p.name)}
            for p in providers
        ],
    }


def _mark_failure(provider: Provider, err: str) -> None:
    title = _PROVIDER_TITLES.get(provider.name, provider.name)
    full = f"{title}: {err}"[:240]
    _failures[provider.name] = (time.time() + COOLDOWN_SECONDS, full)
    log.warning("AI-провайдер %s недоступен: %s", provider.name, full)


def _mark_success(provider: Provider) -> None:
    _failures.pop(provider.name, None)


def _make_client(timeout: float) -> httpx.AsyncClient:
    kwargs: dict = {"timeout": httpx.Timeout(timeout, connect=8.0)}
    proxy = os.getenv("AI_PROXY_URL", "").strip()
    if proxy:
        kwargs["proxy"] = proxy
    return httpx.AsyncClient(**kwargs)


async def _chat(provider: Provider, messages: list[dict], timeout: float = 60.0) -> str | None:
    """Запрос к /chat/completions. Возвращает текст ответа или None (ошибка уже учтена)."""
    url = f"{provider.base_url}/chat/completions"
    headers = {"Authorization": f"Bearer {provider.api_key}", "Content-Type": "application/json"}
    base_payload = {"model": provider.model, "messages": messages, "temperature": 0.2}
    try:
        async with _make_client(timeout) as client:
            r = await client.post(url, headers=headers, json=base_payload)
            if r.status_code == 400:
                # Некоторые новые модели не принимают temperature / строгий JSON-режим
                r = await client.post(url, headers=headers, json={"model": provider.model, "messages": messages})
            if r.status_code >= 400:
                _mark_failure(provider, _safe_error(r))
                return None
            data = r.json()
            content = data["choices"][0]["message"]["content"]
            if not isinstance(content, str) or not content.strip():
                _mark_failure(provider, "пустой ответ модели")
                return None
            _mark_success(provider)
            return content
    except Exception as e:  # noqa: BLE001
        _mark_failure(provider, type(e).__name__)
        return None


def _candidates(vision_only: bool = False) -> list[Provider]:
    return [
        p for p in get_providers()
        if (p.supports_vision or not vision_only) and _failure_reason(p.name) is None
    ]


def _safe_error(r: httpx.Response) -> str:
    """Короткое человекочитаемое описание ошибки провайдера."""
    try:
        j = r.json()
        if isinstance(j, list) and j:
            j = j[0]
        err = j.get("error") if isinstance(j, dict) else None
        if isinstance(err, list) and err:
            err = err[0]
        msg = err.get("message") if isinstance(err, dict) else None
        msg = (msg or "").strip().splitlines()[0][:160] if msg else ""
        low = msg.lower()
        if "location is not supported" in low:
            return "сервис недоступен в вашем регионе (нужен прокси: AI_PROXY_URL)"
        if "not supported" in low and "model" in low:
            return f"модель недоступна: {msg[:120]}" if msg else "модель недоступна"
        if "api key" in low or "api_key" in low or "unauthenticated" in low or r.status_code in (401, 403):
            return "проверьте API-ключ"
        if r.status_code == 429:
            return "превышен лимит запросов, попробуйте позже"
        return f"HTTP {r.status_code}" + (f": {msg[:120]}" if msg else "")
    except Exception:  # noqa: BLE001
        return f"HTTP {r.status_code}"


def _extract_json(text: str) -> dict | list | None:
    if not text:
        return None
    t = text.strip()
    t = re.sub(r"^```(?:json)?\s*", "", t)
    t = re.sub(r"\s*```$", "", t)
    for candidate in (t,):
        try:
            return json.loads(candidate)
        except Exception:  # noqa: BLE001
            pass
    start, end = t.find("{"), t.rfind("}")
    if start != -1 and end > start:
        try:
            return json.loads(t[start:end + 1])
        except Exception:  # noqa: BLE001
            pass
    return None


def _num(it: dict, *keys: str) -> float | None:
    for k in keys:
        if k in it and it[k] is not None:
            try:
                return max(0.0, float(str(it[k]).replace(",", ".")))
            except Exception:  # noqa: BLE001
                continue
    return None


def _normalize_ai_items(data: object, provider: Provider) -> list[dict]:
    raw = data.get("items") if isinstance(data, dict) else data if isinstance(data, list) else []
    if not isinstance(raw, list):
        return []
    out: list[dict] = []
    for it in raw[:15]:
        if not isinstance(it, dict):
            continue
        name = str(it.get("name") or it.get("dish") or "").strip()[:80]
        if not name:
            continue
        grams = _num(it, "grams", "weight", "weight_g", "portion_g") or 100.0
        if grams <= 0:
            grams = 100.0
        grams = max(1.0, round(grams))
        kcal = _num(it, "calories", "kcal", "calories_total")
        protein = _num(it, "protein", "proteins", "protein_g")
        fat = _num(it, "fat", "fats", "fat_g")
        carbs = _num(it, "carbs", "carbohydrates", "carbohydrate", "carbs_g")
        if kcal is None and protein is None and fat is None and carbs is None:
            # Модель вернула значения на 100 г вместо порции
            k100 = _num(it, "kcal100", "calories_per_100g") or 0.0
            p100 = _num(it, "protein100") or 0.0
            f100 = _num(it, "fat100") or 0.0
            c100 = _num(it, "carbs100") or 0.0
            kcal, protein, fat, carbs = k100 * grams / 100, p100 * grams / 100, f100 * grams / 100, c100 * grams / 100
        kcal, protein, fat, carbs = kcal or 0.0, protein or 0.0, fat or 0.0, carbs or 0.0
        out.append({
            "food_id": None,
            "name": name,
            "grams": grams,
            "kcal100": round(kcal / grams * 100.0, 1),
            "protein100": round(protein / grams * 100.0, 1),
            "fat100": round(fat / grams * 100.0, 1),
            "carbs100": round(carbs / grams * 100.0, 1),
            "calories": int(round(kcal)),
            "protein": round(protein, 1),
            "fat": round(fat, 1),
            "carbs": round(carbs, 1),
            "estimated": False,
            "source": "ai",
            "provider": provider.name,
            "model": provider.model,
        })
    return out


TEXT_SYSTEM = "Ты — нутрициолог и эксперт по разбору еды. Отвечай ТОЛЬКО валидным JSON без пояснений и без markdown."
TEXT_PROMPT = """Разбери описание приёма пищи на отдельные продукты и оцени КБЖУ.
Текст: «{text}»

Правила:
- Каждый отдельный продукт или блюдо — отдельный элемент массива.
- grams — вес готовой порции в граммах (для напитков мл ≈ г). Учитывай количество: «два яйца» ≈ 110 г, «200 г» = 200.
- calories, protein, fat, carbs — на всю указанную порцию, НЕ на 100 г.
- Учитывай способ приготовления (варёное, жареное, на молоке, без сахара, с маслом).
- Если продукт указан без веса — оцени типичную порцию.
- Если это не еда или текст непонятен — верни {{"items": []}}.
- Названия продуктов — на русском, кратко.

Формат ответа:
{{"items": [{{"name": "Овсянка на молоке", "grams": 200, "calories": 204, "protein": 7.2, "fat": 6.4, "carbs": 28.4}}]}}"""


async def parse_text_ai(text: str) -> tuple[list[dict] | None, Provider | None]:
    """Разбирает текст через цепочку провайдеров.

    Возвращает (items, provider) при успехе (items может быть [] — модель не
    нашла еду) либо (None, None), если все провайдеры недоступны/ошиблись.
    """
    messages = [
        {"role": "system", "content": TEXT_SYSTEM},
        {"role": "user", "content": TEXT_PROMPT.format(text=text[:1200])},
    ]
    for provider in _candidates():
        content = await _chat(provider, messages)
        if content is None:
            continue
        data = _extract_json(content)
        if data is None:
            _mark_failure(provider, "некорректный ответ модели")
            continue
        return _normalize_ai_items(data, provider), provider
    return None, None


PHOTO_PROMPT = """Определи, что изображено на фото (блюдо или продукты), и оцени КБЖУ порции.
Правила:
- Если на фото несколько блюд/продуктов — раздели их на отдельные элементы.
- grams — вес порции в граммах, calories/protein/fat/carbs — на всю порцию.
- Если на фото не еда — верни {"items": []}.
- Названия — на русском, кратко.
Формат ответа: {"items": [{"name": "Куриная грудка с гречкой", "grams": 350, "calories": 480, "protein": 38, "fat": 12, "carbs": 52}]}"""


async def parse_photo_ai(image_bytes: bytes, mime: str) -> tuple[list[dict] | None, Provider | None]:
    """Распознаёт фото через цепочку провайдеров с поддержкой зрения (MuleRouter/Qwen → Gemini → OpenAI)."""
    b64 = base64.b64encode(image_bytes).decode("ascii")
    data_url = f"data:{mime};base64,{b64}"
    messages = [
        {"role": "system", "content": "Ты — нутрициолог-визуал. Отвечай ТОЛЬКО валидным JSON."},
        {"role": "user", "content": [
            {"type": "text", "text": PHOTO_PROMPT},
            {"type": "image_url", "image_url": {"url": data_url}},
        ]},
    ]
    for provider in _candidates(vision_only=True):
        content = await _chat(provider, messages, timeout=90.0)
        if content is None:
            continue
        data = _extract_json(content)
        if data is None:
            _mark_failure(provider, "некорректный ответ модели")
            continue
        return _normalize_ai_items(data, provider), provider
    return None, None


def photo_fallback_item() -> dict:
    """Заглушка, если AI-зрение недоступно: правдоподобная средняя тарелка."""
    grams = 350.0
    kcal, protein, fat, carbs = 500.0, 28.0, 18.0, 50.0
    return {
        "food_id": None,
        "name": "Блюдо по фото (оценка)",
        "grams": grams,
        "kcal100": round(kcal / grams * 100.0, 1),
        "protein100": round(protein / grams * 100.0, 1),
        "fat100": round(fat / grams * 100.0, 1),
        "carbs100": round(carbs / grams * 100.0, 1),
        "calories": int(kcal), "protein": protein, "fat": fat, "carbs": carbs,
        "estimated": True, "source": "local",
    }
