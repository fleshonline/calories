# -*- coding: utf-8 -*-
"""OnlyFits-style Nutrition TMA — FastAPI backend.

Запуск:  python -m uvicorn main:app --reload --port 8000
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import time
from contextlib import asynccontextmanager
from datetime import date, timedelta
from pathlib import Path
from typing import Literal
from urllib.parse import parse_qsl

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

import ai_service  # noqa: E402
import database as db  # noqa: E402
from foods import (  # noqa: E402
    APPROX_PRESETS, FOODS, _norm as norm_text, approx_public, parse_food_text, food_public,
)
from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, Query, Request, UploadFile  # noqa: E402
from fastapi.middleware.cors import CORSMiddleware  # noqa: E402
from fastapi.responses import FileResponse, JSONResponse, Response  # noqa: E402
from pydantic import BaseModel, Field  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(name)s | %(message)s")
log = logging.getLogger("nutrition")

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ALLOW_DEMO = os.getenv("ALLOW_DEMO", "1").lower() in ("1", "true", "yes", "on")
DEMO_USER_ID = int(os.getenv("DEMO_USER_ID", "1") or 1)
INIT_DATA_MAX_AGE = int(os.getenv("INIT_DATA_MAX_AGE", str(7 * 24 * 3600)) or 0)
# Origin'ы, которым разрешены запросы к API (через запятую). "*" — любой (удобно для GitHub Pages).
CORS_ORIGINS = [o.strip() for o in os.getenv("CORS_ORIGINS", "*").split(",") if o.strip()] or ["*"]

WEEKDAYS_SHORT = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]

MEALS = [
    {"key": "breakfast", "title": "Завтрак", "emoji": "🌅", "hint": "Запусти метаболизм"},
    {"key": "lunch", "title": "Обед", "emoji": "☀️", "hint": "Самый плотный приём"},
    {"key": "dinner", "title": "Ужин", "emoji": "🌙", "hint": "Легко и с белком"},
    {"key": "snack", "title": "Перекус", "emoji": "🍏", "hint": "Держи голод под контролем"},
]
MEAL_KEYS = {m["key"] for m in MEALS}
MealLiteral = Literal["breakfast", "lunch", "dinner", "snack"]

ACTIVITY = {
    "sedentary": {"label": "Минимальная", "desc": "Сидячая работа, без тренировок", "factor": 1.2},
    "light": {"label": "Невысокая", "desc": "1–2 лёгкие тренировки в неделю", "factor": 1.375},
    "moderate": {"label": "Средняя", "desc": "3–4 тренировки в неделю", "factor": 1.55},
    "high": {"label": "Высокая", "desc": "5–6 тренировок в неделю", "factor": 1.725},
    "athlete": {"label": "Очень высокая", "desc": "Ежедневные нагрузки или физический труд", "factor": 1.9},
}
GOALS = {
    "lose": {"label": "Похудение", "desc": "Дефицит 15% от нормы", "adjust": -0.15, "emoji": "📉"},
    "maintain": {"label": "Поддержание", "desc": "Сохранить текущий вес", "adjust": 0.0, "emoji": "⚖️"},
    "gain": {"label": "Набор массы", "desc": "Профицит 12% от нормы", "adjust": 0.12, "emoji": "📈"},
}
ActivityLiteral = Literal["sedentary", "light", "moderate", "high", "athlete"]
GoalLiteral = Literal["lose", "maintain", "gain"]

POPULAR_IDS = [
    "oatmeal_milk", "boiled_egg", "fried_eggs", "cottage_5", "greek_yogurt", "chicken_breast",
    "buckwheat", "rice_white", "pasta", "banana", "apple", "cucumber", "tomato", "bread_white",
    "cheese", "milk", "coffee_black", "cappuccino", "tea", "salmon", "beef", "boiled_potato",
    "veggie_salad", "caesar", "protein_shake", "nuts", "chocolate", "pizza", "shaurma", "pancakes",
]
FOOD_BY_ID = {f["id"]: f for f in FOODS}


# ============================== LIFESPAN ==============================

@asynccontextmanager
async def lifespan(app: FastAPI):
    await db.init_db()
    st = ai_service.ai_status()
    log.info("DB: %s | AI: configured=%s provider=%s model=%s", db.DB_PATH, st["configured"], st["provider"], st["model"])
    if st["configured"]:
        log.info("AI: %s", "доступен" if st["available"] else (st["reason"] or "недоступен"))
    yield


app = FastAPI(title="Nutrition TMA", version="1.0.0", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ORIGINS,
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ============================== AUTH ==============================

def validate_init_data(init_data: str, bot_token: str, max_age: int = INIT_DATA_MAX_AGE) -> dict | None:
    """Проверка подписи Telegram.WebApp.initData (HMAC-SHA256)."""
    if not init_data or not bot_token:
        return None
    try:
        pairs = parse_qsl(init_data, keep_blank_values=True, strict_parsing=False)
        data = dict(pairs)
        received_hash = data.pop("hash", None)
        if not received_hash:
            return None
        check_string = "\n".join(f"{k}={data[k]}" for k in sorted(data))
        secret_key = hmac.new(b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256).digest()
        calculated = hmac.new(secret_key, check_string.encode("utf-8"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(calculated, received_hash):
            return None
        auth_date = int(data.get("auth_date", "0") or 0)
        if max_age and auth_date and (time.time() - auth_date > max_age):
            return None
        user = json.loads(data.get("user") or "{}")
        if not isinstance(user, dict) or not user.get("id"):
            return None
        return user
    except Exception:  # noqa: BLE001
        return None


async def get_current_user(
    request: Request,
    x_telegram_init_data: str | None = Header(default=None, alias="X-Telegram-Init-Data"),
) -> dict:
    init_data = (x_telegram_init_data or request.query_params.get("initData") or "").strip()
    if init_data:
        tg_user = validate_init_data(init_data, BOT_TOKEN)
        if not tg_user:
            raise HTTPException(status_code=401, detail="Недействительные данные Telegram (initData)")
        return await db.ensure_user(
            int(tg_user["id"]), tg_user.get("username"), tg_user.get("first_name"), tg_user.get("photo_url"),
        )
    if not ALLOW_DEMO:
        raise HTTPException(status_code=401, detail="Откройте приложение через Telegram")
    return await db.ensure_user(DEMO_USER_ID, "demo_user", "Demo", None)


# ============================== CALCULATIONS ==============================

def calculate_norm(sex: str, age: int, height_cm: float, weight_kg: float,
                   activity_level: str, goal: str) -> dict:
    """Миффлина-Сан Жеора + активность + цель + распределение БЖУ."""
    base = 10.0 * weight_kg + 6.25 * height_cm - 5.0 * age
    bmr = base + (5.0 if sex == "male" else -161.0)
    factor = ACTIVITY[activity_level]["factor"]
    tdee = bmr * factor
    adjust = GOALS[goal]["adjust"]
    kcal = tdee * (1.0 + adjust)
    kcal = max(kcal, 1500.0 if sex == "male" else 1200.0)
    protein_per_kg = 1.8 if goal in ("lose", "gain") else 1.6
    protein = weight_kg * protein_per_kg
    fat = kcal * 0.28 / 9.0
    carbs = max(0.0, (kcal - protein * 4.0 - fat * 9.0) / 4.0)
    water = int(round(weight_kg * 30.0 / 50.0) * 50)
    water = max(1500, min(4000, water))
    return {
        "bmr": int(round(bmr)),
        "tdee": int(round(tdee)),
        "target_calories": int(round(kcal)),
        "target_protein": int(round(protein)),
        "target_fat": int(round(fat)),
        "target_carbs": int(round(carbs)),
        "water_goal_ml": water,
        "activity_factor": factor,
        "goal_adjust": adjust,
        "protein_per_kg": protein_per_kg,
        "formula": "Миффлина-Сан Жеора",
    }


def targets_from_user(user: dict) -> dict:
    return {
        "calories": float(user.get("target_calories") or 2000),
        "protein": float(user.get("target_protein") or 120),
        "fat": float(user.get("target_fat") or 65),
        "carbs": float(user.get("target_carbs") or 230),
        "water_goal_ml": int(user.get("water_goal_ml") or 2000),
    }


def profile_public(user: dict) -> dict:
    t = targets_from_user(user)
    extra: dict = {}
    if user.get("sex") and user.get("age") and user.get("height_cm") and user.get("weight_kg"):
        try:
            c = calculate_norm(
                user["sex"], int(user["age"]), float(user["height_cm"]), float(user["weight_kg"]),
                user.get("activity_level") or "moderate", user.get("goal") or "maintain",
            )
            extra = {"bmr": c["bmr"], "tdee": c["tdee"], "goal_adjust": c["goal_adjust"], "protein_per_kg": c["protein_per_kg"]}
        except Exception:  # noqa: BLE001
            extra = {}
    return {
        **extra,
        "user_id": user["user_id"],
        "username": user.get("username"),
        "first_name": user.get("first_name") or "Друг",
        "photo_url": user.get("photo_url"),
        "onboarded": bool(user.get("onboarded")),
        "sex": user.get("sex"),
        "age": user.get("age"),
        "height_cm": user.get("height_cm"),
        "weight_kg": user.get("weight_kg"),
        "activity_level": user.get("activity_level"),
        "goal": user.get("goal"),
        "targets": {
            "calories": int(round(t["calories"])), "protein": int(round(t["protein"])),
            "fat": int(round(t["fat"])), "carbs": int(round(t["carbs"])),
            "water_goal_ml": t["water_goal_ml"],
        },
        "water_goal_ml": t["water_goal_ml"],
    }


def parse_date(value: str | None) -> date:
    if not value:
        return date.today()
    try:
        return date.fromisoformat(value)
    except ValueError as e:
        raise HTTPException(status_code=422, detail="Неверный формат даты (нужен YYYY-MM-DD)") from e


def week_start(d: date) -> date:
    return d - timedelta(days=d.weekday())


def sum_items(items: list[dict]) -> dict:
    return {
        "calories": int(sum(i["calories"] for i in items)),
        "protein": round(sum(i["protein"] for i in items), 1),
        "fat": round(sum(i["fat"] for i in items), 1),
        "carbs": round(sum(i["carbs"] for i in items), 1),
    }


def aggregate_days(rows: list[dict]) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for r in rows:
        d = out.setdefault(r["log_date"], {"calories": 0.0, "protein": 0.0, "fat": 0.0, "carbs": 0.0, "items": 0})
        g = float(r["grams"]) / 100.0
        d["calories"] += float(r["kcal100"]) * g
        d["protein"] += float(r["protein100"]) * g
        d["fat"] += float(r["fat100"]) * g
        d["carbs"] += float(r["carbs100"]) * g
        d["items"] += 1
    return out


def day_status(calories: float, protein: float, targets: dict) -> str:
    if calories <= 0:
        return "none"
    tc = targets["calories"] or 1
    if calories > tc * 1.05:
        return "over"
    if calories >= tc * 0.75 and protein >= targets["protein"] * 0.7:
        return "goal"
    return "partial"


def calc_nutrition_score(totals: dict, targets: dict) -> dict:
    """Индекс качества питания 1–100: баланс БЖУ (60) + калории (25) + белок (15)."""
    kcal = float(totals["calories"])
    tc = float(targets["calories"] or 1)
    if kcal <= 0:
        return {
            "score": 0, "label": "Нет данных",
            "breakdown": {"balance": 0, "calories": 0, "protein": 0},
            "hint": "Добавьте блюда, чтобы оценить качество рациона",
        }
    macro_kcal = totals["protein"] * 4 + totals["fat"] * 9 + totals["carbs"] * 4
    if macro_kcal > 0:
        actual = [totals["protein"] * 4 / macro_kcal, totals["fat"] * 9 / macro_kcal, totals["carbs"] * 4 / macro_kcal]
    else:
        actual = [0.0, 0.0, 0.0]
    t_sum = targets["protein"] * 4 + targets["fat"] * 9 + targets["carbs"] * 4 or 1
    ideal = [targets["protein"] * 4 / t_sum, targets["fat"] * 9 / t_sum, targets["carbs"] * 4 / t_sum]
    tv = 0.5 * sum(abs(a - b) for a, b in zip(actual, ideal))  # 0..1
    balance = 60.0 * max(0.0, 1.0 - tv)
    ratio = kcal / tc
    if ratio <= 1.0:
        cal_score = 25.0 * (0.4 + 0.6 * ratio)
    else:
        cal_score = max(0.0, 25.0 * (1.0 - 2.5 * (ratio - 1.0)))
    prot_ratio = totals["protein"] / (targets["protein"] or 1)
    protein_score = 15.0 * min(1.0, prot_ratio)
    score = int(round(max(1, min(100, balance + cal_score + protein_score))))
    if score >= 85:
        label, hint = "Отлично", "Сбалансированный рацион — так держать!"
    elif score >= 70:
        label, hint = "Хорошо", "Хороший баланс, но есть куда стремиться"
    elif score >= 50:
        label, hint = "Средне", "Добавьте белка и выровняйте калории"
    else:
        label, hint = "Нужно поработать", "Пока рацион далёк от вашей нормы"
    return {
        "score": score, "label": label, "hint": hint,
        "breakdown": {
            "balance": int(round(balance)), "calories": int(round(cal_score)),
            "protein": int(round(protein_score)),
        },
    }


def calc_streak(dates_desc: list[str], today: date) -> dict:
    known = set(dates_desc)
    logged_today = today.isoformat() in known
    if not known:
        return {"current": 0, "best": 0, "logged_today": False}
    parsed = sorted(date.fromisoformat(d) for d in known)
    best = cur = 1
    for prev, d in zip(parsed, parsed[1:]):
        if (d - prev).days == 1:
            cur += 1
            best = max(best, cur)
        else:
            cur = 1
    yesterday = today - timedelta(days=1)
    if logged_today:
        cursor = today
    elif yesterday.isoformat() in known:
        cursor = yesterday
    else:
        return {"current": 0, "best": best, "logged_today": False}
    current = 0
    while cursor.isoformat() in known:
        current += 1
        cursor -= timedelta(days=1)
    return {"current": current, "best": best, "logged_today": logged_today}


def custom_public(row: dict) -> dict:
    return {
        "id": f"custom_{row['id']}", "db_id": row["id"], "name": row["name"], "category": "Мои продукты",
        "emoji": "⭐️", "kcal": float(row["kcal100"]), "protein": float(row["protein100"]),
        "fat": float(row["fat100"]), "carbs": float(row["carbs100"]),
        "default_grams": 100.0, "piece_grams": None, "slice_grams": None, "is_custom": True,
    }


# ============================== DIARY / STATS BUILDERS ==============================

async def build_diary(user: dict, target_date: date) -> dict:
    user_id = user["user_id"]
    dstr = target_date.isoformat()
    today = date.today()
    targets = targets_from_user(user)

    logs = await db.get_food_logs(user_id, dstr)
    meals = []
    for m in MEALS:
        items = [l for l in logs if l["meal"] == m["key"]]
        meals.append({**m, "items": items, "totals": sum_items(items)})
    totals = sum_items(logs)

    water_total = await db.get_water_total(user_id, dstr)

    # --- вес: последние 30 записей + 7-дневный график ---
    weights = await db.get_weight_logs(user_id, 30)
    by_date = {w["log_date"]: float(w["weight_kg"]) for w in weights}
    current_weight = weights[-1]["weight_kg"] if weights else user.get("weight_kg")
    hist_start = today - timedelta(days=6)
    seed = None
    for w in weights:
        if w["log_date"] < hist_start.isoformat():
            seed = float(w["weight_kg"])
    if seed is None and not weights and user.get("weight_kg"):
        seed = float(user["weight_kg"])
    last_known = seed
    weight_history = []
    for i in range(6, -1, -1):
        dd = today - timedelta(days=i)
        ds = dd.isoformat()
        if ds in by_date:
            last_known = by_date[ds]
        weight_history.append({
            "date": ds, "label": WEEKDAYS_SHORT[dd.weekday()],
            "weight_kg": round(last_known, 1) if last_known is not None else None,
            "logged": ds in by_date, "is_today": dd == today,
        })

    # --- серия дней ---
    logged_dates = await db.get_logged_dates(user_id, today.isoformat())
    streak = calc_streak(logged_dates, today)

    # --- неделя выбранной даты (Пн–Вс) для календаря ---
    ws = week_start(target_date)
    we = ws + timedelta(days=6)
    week_rows = await db.get_food_logs_between(user_id, ws.isoformat(), we.isoformat())
    week_agg = aggregate_days(week_rows)
    week_days = []
    for i in range(7):
        dd = ws + timedelta(days=i)
        ds = dd.isoformat()
        agg = week_agg.get(ds)
        cal = agg["calories"] if agg else 0.0
        prot = agg["protein"] if agg else 0.0
        week_days.append({
            "date": ds, "weekday": WEEKDAYS_SHORT[i], "day": dd.day, "month": dd.month,
            "is_today": dd == today, "is_future": dd > today,
            "calories": int(round(cal)), "protein": round(prot, 1),
            "target": int(round(targets["calories"])),
            "status": day_status(cal, prot, targets),
            "has_logs": bool(agg and agg["items"] > 0),
        })
    current_ws = week_start(today)

    return {
        "date": dstr,
        "today": today.isoformat(),
        "profile": profile_public(user),
        "targets": {
            "calories": int(round(targets["calories"])), "protein": int(round(targets["protein"])),
            "fat": int(round(targets["fat"])), "carbs": int(round(targets["carbs"])),
        },
        "meals": meals,
        "totals": totals,
        "remaining_calories": int(round(targets["calories"])) - totals["calories"],
        "nutrition_score": calc_nutrition_score(totals, targets),
        "water": {"total_ml": water_total, "goal_ml": int(targets["water_goal_ml"])},
        "weight": {
            "current": round(float(current_weight), 1) if current_weight is not None else None,
            "today_logged": today.isoformat() in by_date,
            "today_weight": by_date.get(today.isoformat()),
            "history": weight_history,
        },
        "streak": streak,
        "week": {
            "start": ws.isoformat(),
            "days": week_days,
            "prev_week": (ws - timedelta(days=7)).isoformat(),
            "next_week": (ws + timedelta(days=7)).isoformat(),
            "current_week_start": current_ws.isoformat(),
            "can_next": ws < current_ws,
        },
        "ai": ai_service.ai_status(),
    }


async def build_stats(user: dict, period: str, end_date: date) -> dict:
    user_id = user["user_id"]
    days_count = 7 if period == "week" else 30
    start = end_date - timedelta(days=days_count - 1)
    targets = targets_from_user(user)
    today = date.today()

    rows = await db.get_food_logs_between(user_id, start.isoformat(), end_date.isoformat())
    agg = aggregate_days(rows)
    water = await db.get_water_between(user_id, start.isoformat(), end_date.isoformat())
    weights = await db.get_weight_logs(user_id, 400)
    weights_in = [w for w in weights if start.isoformat() <= w["log_date"] <= end_date.isoformat()]

    days = []
    for i in range(days_count):
        dd = start + timedelta(days=i)
        ds = dd.isoformat()
        a = agg.get(ds)
        cal = a["calories"] if a else 0.0
        prot = a["protein"] if a else 0.0
        days.append({
            "date": ds,
            "label": WEEKDAYS_SHORT[dd.weekday()] if period == "week" else f"{dd.day:02d}.{dd.month:02d}",
            "weekday": WEEKDAYS_SHORT[dd.weekday()],
            "day": dd.day,
            "calories": int(round(cal)),
            "protein": round(prot, 1) if a else 0.0,
            "fat": round(a["fat"], 1) if a else 0.0,
            "carbs": round(a["carbs"], 1) if a else 0.0,
            "water_ml": int(water.get(ds, 0)),
            "has_logs": bool(a and a["items"] > 0),
            "status": day_status(cal, prot, targets),
            "is_today": dd == today,
            "target_calories": int(round(targets["calories"])),
        })

    logged = [d for d in days if d["has_logs"]]
    n = len(logged) or 1
    weight_change = None
    if len(weights_in) >= 2:
        weight_change = round(float(weights_in[-1]["weight_kg"]) - float(weights_in[0]["weight_kg"]), 1)
    elif len(weights_in) == 1 and user.get("weight_kg"):
        weight_change = None

    summary = {
        "days_logged": len(logged),
        "days_on_target": sum(1 for d in days if d["status"] == "goal"),
        "days_over": sum(1 for d in days if d["status"] == "over"),
        "avg_calories": int(round(sum(d["calories"] for d in logged) / n)) if logged else 0,
        "avg_protein": round(sum(d["protein"] for d in logged) / n, 1) if logged else 0.0,
        "avg_fat": round(sum(d["fat"] for d in logged) / n, 1) if logged else 0.0,
        "avg_carbs": round(sum(d["carbs"] for d in logged) / n, 1) if logged else 0.0,
        "avg_water_ml": int(round(sum(d["water_ml"] for d in days) / days_count)),
        "total_calories": int(sum(d["calories"] for d in logged)),
        "weight_change": weight_change,
        "weight_latest": round(float(weights[-1]["weight_kg"]), 1) if weights else (round(float(user["weight_kg"]), 1) if user.get("weight_kg") else None),
    }
    return {
        "period": period,
        "start": start.isoformat(),
        "end": end_date.isoformat(),
        "days_count": days_count,
        "targets": {
            "calories": int(round(targets["calories"])), "protein": int(round(targets["protein"])),
            "fat": int(round(targets["fat"])), "carbs": int(round(targets["carbs"])),
            "water_goal_ml": int(targets["water_goal_ml"]),
        },
        "days": days,
        "summary": summary,
        "weight_logs": [{"date": w["log_date"], "weight_kg": round(float(w["weight_kg"]), 1)} for w in weights_in],
    }


# ============================== PYDANTIC MODELS ==============================

class CalculateIn(BaseModel):
    sex: Literal["male", "female"]
    age: int = Field(ge=10, le=100)
    height_cm: float = Field(ge=100, le=250)
    weight_kg: float = Field(ge=25, le=350)
    activity_level: ActivityLiteral = "moderate"
    goal: GoalLiteral = "maintain"


class TargetsIn(BaseModel):
    target_calories: float = Field(ge=800, le=8000)
    target_protein: float = Field(ge=0, le=500)
    target_fat: float = Field(ge=0, le=400)
    target_carbs: float = Field(ge=0, le=1000)
    water_goal_ml: int | None = Field(default=None, ge=500, le=8000)


class FoodItemIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    grams: float = Field(gt=0, le=5000)
    kcal100: float = Field(ge=0, le=1000)
    protein100: float = Field(ge=0, le=100)
    fat100: float = Field(ge=0, le=100)
    carbs100: float = Field(ge=0, le=100)
    source: str = Field(default="search", max_length=24)


class FoodLogCreate(FoodItemIn):
    date: str | None = None
    meal: MealLiteral


class BatchCreate(BaseModel):
    date: str | None = None
    meal: MealLiteral
    items: list[FoodItemIn] = Field(min_length=1, max_length=30)


class FoodLogUpdate(BaseModel):
    grams: float | None = Field(default=None, gt=0, le=5000)
    meal: MealLiteral | None = None
    name: str | None = Field(default=None, min_length=1, max_length=120)


class AIParseIn(BaseModel):
    text: str = Field(min_length=1, max_length=1500)
    date: str | None = None
    meal: MealLiteral | None = None
    save: bool = False


class WaterIn(BaseModel):
    date: str | None = None
    amount_ml: int = Field(default=250, ge=50, le=2000)


class WeightIn(BaseModel):
    date: str | None = None
    weight_kg: float = Field(ge=20, le=400)


class CustomFoodIn(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    kcal100: float = Field(ge=0, le=1000)
    protein100: float = Field(ge=0, le=100)
    fat100: float = Field(ge=0, le=100)
    carbs100: float = Field(ge=0, le=100)


# ============================== STATIC ==============================

@app.get("/", include_in_schema=False)
async def index():
    path = BASE_DIR / "index.html"
    if not path.exists():
        return JSONResponse({"detail": "index.html не найден"}, status_code=500)
    return FileResponse(path, media_type="text/html; charset=utf-8", headers={"Cache-Control": "no-store"})


@app.get("/config.js", include_in_schema=False)
async def frontend_config():
    path = BASE_DIR / "config.js"
    if not path.exists():
        return Response("window.APP_CONFIG = { API_BASE: '' };", media_type="application/javascript", headers={"Cache-Control": "no-store"})
    return FileResponse(path, media_type="application/javascript; charset=utf-8", headers={"Cache-Control": "no-store"})


@app.get("/favicon.svg", include_in_schema=False)
async def favicon_svg():
    path = BASE_DIR / "favicon.svg"
    if path.exists():
        return FileResponse(path, media_type="image/svg+xml", headers={"Cache-Control": "public, max-age=86400"})
    return Response(status_code=404)


@app.get("/favicon.ico", include_in_schema=False)
async def favicon():
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">'
        '<rect width="64" height="64" rx="16" fill="#0D0D0F"/>'
        '<circle cx="32" cy="32" r="20" fill="none" stroke="#FF6B3D" stroke-width="7" '
        'stroke-dasharray="95 126" stroke-linecap="round" transform="rotate(-90 32 32)"/>'
        '<circle cx="32" cy="32" r="7" fill="#C8F53F"/></svg>'
    )
    return Response(content=svg, media_type="image/svg+xml", headers={"Cache-Control": "public, max-age=86400"})


@app.get("/health")
async def health():
    return {"status": "ok", "ai": ai_service.ai_status()}


# ============================== PROFILE ==============================

@app.get("/api/profile")
async def api_profile(user: dict = Depends(get_current_user)):
    return {"profile": profile_public(user), "activity_levels": ACTIVITY, "goals": GOALS}


@app.post("/api/calculate")
async def api_calculate(body: CalculateIn, user: dict = Depends(get_current_user)):
    return {"calc": calculate_norm(body.sex, body.age, body.height_cm, body.weight_kg, body.activity_level, body.goal)}


@app.put("/api/profile")
async def api_profile_save(body: CalculateIn, user: dict = Depends(get_current_user)):
    calc = calculate_norm(body.sex, body.age, body.height_cm, body.weight_kg, body.activity_level, body.goal)
    updated = await db.update_user(user["user_id"], {
        "sex": body.sex, "age": body.age, "height_cm": body.height_cm, "weight_kg": body.weight_kg,
        "activity_level": body.activity_level, "goal": body.goal,
        "target_calories": calc["target_calories"], "target_protein": calc["target_protein"],
        "target_fat": calc["target_fat"], "target_carbs": calc["target_carbs"],
        "water_goal_ml": calc["water_goal_ml"], "onboarded": 1,
    })
    # Фиксируем стартовый вес в дневнике веса
    today = date.today().isoformat()
    existing = await db.get_weight_logs(user["user_id"], 400)
    if not any(w["log_date"] == today for w in existing):
        await db.upsert_weight(user["user_id"], today, body.weight_kg)
    return {"profile": profile_public(updated), "calc": calc}


@app.put("/api/targets")
async def api_targets_save(body: TargetsIn, user: dict = Depends(get_current_user)):
    fields = {
        "target_calories": body.target_calories, "target_protein": body.target_protein,
        "target_fat": body.target_fat, "target_carbs": body.target_carbs,
    }
    if body.water_goal_ml is not None:
        fields["water_goal_ml"] = body.water_goal_ml
    updated = await db.update_user(user["user_id"], fields)
    return {"profile": profile_public(updated)}


# ============================== DIARY ==============================

@app.get("/api/diary")
async def api_diary(date_str: str | None = Query(default=None, alias="date"), user: dict = Depends(get_current_user)):
    return await build_diary(user, parse_date(date_str))


@app.get("/api/bootstrap")
async def api_bootstrap(date_str: str | None = Query(default=None, alias="date"), user: dict = Depends(get_current_user)):
    return await build_diary(user, parse_date(date_str))


@app.post("/api/food-logs")
async def api_add_food_log(body: FoodLogCreate, user: dict = Depends(get_current_user)):
    target = parse_date(body.date)
    item = await db.add_food_log(user["user_id"], target.isoformat(), body.meal, body.model_dump())
    diary = await build_diary(user, target)
    return {"item": item, "diary": diary}


@app.post("/api/food-logs/batch")
async def api_add_food_logs_batch(body: BatchCreate, user: dict = Depends(get_current_user)):
    target = parse_date(body.date)
    items = await db.add_food_logs_batch(
        user["user_id"], target.isoformat(), body.meal, [i.model_dump() for i in body.items],
    )
    diary = await build_diary(user, target)
    return {"items": items, "diary": diary}


@app.patch("/api/food-logs/{log_id}")
async def api_update_food_log(log_id: int, body: FoodLogUpdate, user: dict = Depends(get_current_user)):
    existing = await db.get_food_log(user["user_id"], log_id)
    if not existing:
        raise HTTPException(status_code=404, detail="Запись не найдена")
    updated = await db.update_food_log(user["user_id"], log_id, grams=body.grams, meal=body.meal, name=body.name)
    if not updated:
        raise HTTPException(status_code=404, detail="Запись не найдена")
    target = parse_date(updated["date"])
    return {"item": updated, "diary": await build_diary(user, target)}


@app.delete("/api/food-logs/{log_id}")
async def api_delete_food_log(log_id: int, user: dict = Depends(get_current_user)):
    existing = await db.get_food_log(user["user_id"], log_id)
    if not existing:
        raise HTTPException(status_code=404, detail="Запись не найдена")
    await db.delete_food_log(user["user_id"], log_id)
    target = parse_date(existing["date"])
    return {"ok": True, "diary": await build_diary(user, target)}


# ============================== WATER / WEIGHT ==============================

@app.post("/api/water")
async def api_add_water(body: WaterIn, user: dict = Depends(get_current_user)):
    target = parse_date(body.date)
    await db.add_water(user["user_id"], target.isoformat(), body.amount_ml)
    diary = await build_diary(user, target)
    return {"water": diary["water"], "diary": diary}


@app.post("/api/water/undo")
async def api_undo_water(body: WaterIn, user: dict = Depends(get_current_user)):
    target = parse_date(body.date)
    await db.undo_water(user["user_id"], target.isoformat())
    diary = await build_diary(user, target)
    return {"water": diary["water"], "diary": diary}


@app.post("/api/weight")
async def api_add_weight(body: WeightIn, user: dict = Depends(get_current_user)):
    target = parse_date(body.date)
    today = date.today()
    if target > today:
        target = today
    log_row = await db.upsert_weight(user["user_id"], target.isoformat(), body.weight_kg)
    # Актуальный вес храним в профиле (если запись не «задним числом»)
    if target == today:
        await db.update_user(user["user_id"], {"weight_kg": body.weight_kg})
        user = await db.get_user(user["user_id"]) or user
    diary = await build_diary(user, target)
    return {"weight_log": {"date": log_row["log_date"], "weight_kg": round(float(log_row["weight_kg"]), 1)}, "diary": diary}


# ============================== FOODS / APPROXIMATE ==============================

def _food_search_blob(f: dict) -> str:
    parts = [f.get("name", ""), f.get("category", "")] + list(f.get("aliases", []))
    return " | ".join(norm_text(p) for p in parts)


@app.get("/api/foods")
async def api_foods(
    q: str = Query(default="", max_length=80),
    category: str | None = Query(default=None, max_length=40),
    user: dict = Depends(get_current_user),
):
    custom_rows = await db.get_custom_foods(user["user_id"])
    customs = [custom_public(r) for r in custom_rows]
    custom_aliases = {f"custom_{r['id']}": r["name"] for r in custom_rows}
    categories = ["Все"] + list(dict.fromkeys(f["category"] for f in FOODS)) + ["Мои продукты"]
    query = norm_text(q).strip()

    def decorate(f: dict) -> dict:
        item = food_public(f)
        item["popular"] = f["id"] in POPULAR_IDS
        return item

    if query:
        tokens = query.split()
        results = []
        for f in FOODS:
            item = decorate(f)
            if category and category not in ("Все",) and item["category"] != category:
                continue
            blob = _food_search_blob(f)
            if all(t in blob for t in tokens):
                name = norm_text(item["name"])
                if name.startswith(query):
                    score = 0
                elif query in name:
                    score = 1
                elif any(norm_text(a).startswith(query) for a in f.get("aliases", [])):
                    score = 2
                else:
                    score = 3
                results.append((score, len(item["name"]), item))
        for item in customs:
            if category and category not in ("Все", "Мои продукты"):
                continue
            blob = norm_text(item["name"]) + " мои продукты"
            if all(t in blob for t in tokens):
                name = norm_text(item["name"])
                results.append((0 if name.startswith(query) else 1, len(item["name"]), item))
        results.sort(key=lambda x: (x[0], x[1]))
        return {"items": [r[2] for r in results[:80]], "categories": categories, "total": len(FOODS) + len(customs)}

    if category and category not in ("Все",):
        if category == "Мои продукты":
            return {"items": customs, "categories": categories, "total": len(FOODS) + len(customs)}
        items = [decorate(f) for f in FOODS if f["category"] == category]
        return {"items": items, "categories": categories, "total": len(FOODS) + len(customs)}

    popular = [decorate(FOOD_BY_ID[i]) for i in POPULAR_IDS if i in FOOD_BY_ID]
    return {"items": customs + popular, "categories": categories, "total": len(FOODS) + len(customs)}


@app.post("/api/foods/custom")
async def api_add_custom_food(body: CustomFoodIn, user: dict = Depends(get_current_user)):
    name = body.name.strip()
    if not name:
        raise HTTPException(status_code=422, detail="Введите название продукта")
    row = await db.add_custom_food(
        user["user_id"], name, body.kcal100, body.protein100, body.fat100, body.carbs100,
    )
    return {"item": custom_public(row)}


@app.delete("/api/foods/custom/{food_id}")
async def api_delete_custom_food(food_id: int, user: dict = Depends(get_current_user)):
    ok = await db.delete_custom_food(user["user_id"], food_id)
    if not ok:
        raise HTTPException(status_code=404, detail="Продукт не найден")
    return {"ok": True}


@app.get("/api/approximate")
async def api_approximate(user: dict = Depends(get_current_user)):
    return {"presets": [approx_public(p) for p in APPROX_PRESETS]}


# ============================== AI ==============================

@app.get("/api/ai/status")
async def api_ai_status(user: dict = Depends(get_current_user)):
    return ai_service.ai_status()


@app.post("/api/ai/parse")
async def api_ai_parse(body: AIParseIn, user: dict = Depends(get_current_user)):
    text = body.text.strip()
    if not text:
        raise HTTPException(status_code=422, detail="Опишите, что вы съели")

    ai_items, provider = await ai_service.parse_text_ai(text)
    source = "ai"
    note = None
    if ai_items is not None:
        items = ai_items
    else:
        source = "local"
        custom_rows = await db.get_custom_foods(user["user_id"])
        items = parse_food_text(text, custom_foods=custom_rows)
        st = ai_service.ai_status()
        if st["configured"] and not st["available"] and st.get("reason"):
            note = st["reason"]
        elif not st["configured"]:
            note = "AI-ключ не настроен — разобрано умным локальным парсером"

    saved = None
    diary = None
    if body.save and body.meal and items:
        target = parse_date(body.date)
        saved = await db.add_food_logs_batch(
            user["user_id"], target.isoformat(), body.meal,
            [{**i, "source": i.get("source") or source} for i in items],
        )
        diary = await build_diary(user, target)

    return {
        "items": items, "source": source, "note": note,
        "ai": ai_service.ai_status(),
        "saved": saved, "diary": diary,
        "message": None if items else "Не удалось распознать продукты. Опишите блюдо иначе или найдите его в базе.",
    }


@app.post("/api/ai/photo")
async def api_ai_photo(
    file: UploadFile = File(...),
    meal: MealLiteral | None = Form(default=None),
    date_str: str | None = Form(default=None, alias="date"),
    save: bool = Form(default=False),
    user: dict = Depends(get_current_user),
):
    content_type = (file.content_type or "").lower()
    if not content_type.startswith("image/"):
        raise HTTPException(status_code=422, detail="Загрузите изображение (JPG/PNG/WebP)")
    data = await file.read(8 * 1024 * 1024 + 1)
    if len(data) > 8 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="Фото слишком большое (максимум 8 МБ)")
    if not data:
        raise HTTPException(status_code=422, detail="Пустой файл")

    ai_items, provider = await ai_service.parse_photo_ai(data, content_type)
    source = "ai"
    note = None
    if ai_items is not None:
        items = ai_items
    else:
        source = "local"
        items = [ai_service.photo_fallback_item()]
        st = ai_service.ai_status()
        note = st.get("reason") or "AI-зрение недоступно — добавлена примерная оценка, её можно поправить"

    saved = None
    diary = None
    target = parse_date(date_str)
    if save and meal and items:
        saved = await db.add_food_logs_batch(
            user["user_id"], target.isoformat(), meal,
            [{**i, "source": i.get("source") or source} for i in items],
        )
        diary = await build_diary(user, target)

    return {
        "items": items, "source": source, "note": note, "ai": ai_service.ai_status(),
        "saved": saved, "diary": diary,
        "message": None if items else "На фото не удалось найти еду. Попробуйте другое фото.",
    }


# ============================== STATS ==============================

@app.get("/api/stats")
async def api_stats(
    period: Literal["week", "month"] = Query(default="week"),
    end: str | None = Query(default=None),
    user: dict = Depends(get_current_user),
):
    end_date = parse_date(end) if end else date.today()
    return await build_stats(user, period, end_date)


# Позволяет запускать как `python main.py`
if __name__ == "__main__":
    import uvicorn

    uvicorn.run("main:app", host="127.0.0.1", port=int(os.getenv("PORT", "8000")), reload=False)
