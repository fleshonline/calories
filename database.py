# -*- coding: utf-8 -*-
"""SQLite-слой (aiosqlite). Таблицы: users, food_logs, water_logs, weight_logs, custom_products."""
from __future__ import annotations

import os
from typing import Any

import aiosqlite

DB_PATH = os.getenv("DB_PATH") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "nutrition.db")

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    user_id         INTEGER PRIMARY KEY,
    username        TEXT,
    first_name      TEXT,
    photo_url       TEXT,
    sex             TEXT,
    age             INTEGER,
    height_cm       REAL,
    weight_kg       REAL,
    activity_level  TEXT,
    goal            TEXT,
    target_calories REAL,
    target_protein  REAL,
    target_fat     REAL,
    target_carbs    REAL,
    water_goal_ml   INTEGER DEFAULT 2000,
    onboarded       INTEGER NOT NULL DEFAULT 0,
    created_at      TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at      TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS food_logs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     INTEGER NOT NULL,
    log_date    TEXT NOT NULL,
    meal        TEXT NOT NULL,
    name        TEXT NOT NULL,
    grams       REAL NOT NULL,
    kcal100     REAL NOT NULL,
    protein100  REAL NOT NULL,
    fat100      REAL NOT NULL,
    carbs100    REAL NOT NULL,
    source      TEXT NOT NULL DEFAULT 'search',
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_food_logs_user_date ON food_logs(user_id, log_date);

CREATE TABLE IF NOT EXISTS water_logs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     INTEGER NOT NULL,
    log_date    TEXT NOT NULL,
    amount_ml   INTEGER NOT NULL,
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_water_logs_user_date ON water_logs(user_id, log_date);

CREATE TABLE IF NOT EXISTS weight_logs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     INTEGER NOT NULL,
    log_date    TEXT NOT NULL,
    weight_kg   REAL NOT NULL,
    created_at  TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE(user_id, log_date)
);
CREATE INDEX IF NOT EXISTS idx_weight_logs_user_date ON weight_logs(user_id, log_date);

CREATE TABLE IF NOT EXISTS custom_products (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     INTEGER NOT NULL,
    name        TEXT NOT NULL,
    kcal100     REAL NOT NULL,
    protein100  REAL NOT NULL,
    fat100      REAL NOT NULL,
    carbs100    REAL NOT NULL,
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_custom_products_user ON custom_products(user_id);
"""

USER_FIELDS = {
    "username", "first_name", "photo_url", "sex", "age", "height_cm", "weight_kg",
    "activity_level", "goal", "target_calories", "target_protein", "target_fat",
    "target_carbs", "water_goal_ml", "onboarded",
}


async def _connect() -> aiosqlite.Connection:
    db = await aiosqlite.connect(DB_PATH)
    db.row_factory = aiosqlite.Row
    await db.execute("PRAGMA journal_mode=WAL")
    await db.execute("PRAGMA foreign_keys=ON")
    return db


async def init_db() -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.executescript(SCHEMA)
        await db.commit()


# ----------------------------- Пользователи -----------------------------

async def ensure_user(user_id: int, username: str | None = None,
                      first_name: str | None = None, photo_url: str | None = None) -> dict:
    db = await _connect()
    try:
        await db.execute(
            "INSERT OR IGNORE INTO users(user_id, username, first_name, photo_url) VALUES (?, ?, ?, ?)",
            (user_id, username, first_name, photo_url),
        )
        # Подтягиваем актуальные данные из Telegram, не затирая пустыми значениями
        await db.execute(
            """UPDATE users SET
                 username = COALESCE(?, username),
                 first_name = COALESCE(?, first_name),
                 photo_url = COALESCE(?, photo_url)
               WHERE user_id = ?""",
            (username, first_name, photo_url, user_id),
        )
        await db.commit()
        cur = await db.execute("SELECT * FROM users WHERE user_id = ?", (user_id,))
        row = await cur.fetchone()
        return dict(row) if row else {}
    finally:
        await db.close()


async def get_user(user_id: int) -> dict | None:
    db = await _connect()
    try:
        cur = await db.execute("SELECT * FROM users WHERE user_id = ?", (user_id,))
        row = await cur.fetchone()
        return dict(row) if row else None
    finally:
        await db.close()


async def update_user(user_id: int, fields: dict[str, Any]) -> dict | None:
    clean = {k: v for k, v in fields.items() if k in USER_FIELDS}
    if not clean:
        return await get_user(user_id)
    sets = ", ".join(f"{k} = ?" for k in clean)
    values = list(clean.values()) + [user_id]
    db = await _connect()
    try:
        await db.execute(f"UPDATE users SET {sets}, updated_at = datetime('now') WHERE user_id = ?", values)
        await db.commit()
    finally:
        await db.close()
    return await get_user(user_id)


# ----------------------------- Дневник еды -----------------------------

def _enrich_food(row: aiosqlite.Row | dict) -> dict:
    d = dict(row)
    g = float(d["grams"])
    d["calories"] = int(round(d["kcal100"] * g / 100.0))
    d["protein"] = round(d["protein100"] * g / 100.0, 1)
    d["fat"] = round(d["fat100"] * g / 100.0, 1)
    d["carbs"] = round(d["carbs100"] * g / 100.0, 1)
    d["date"] = d["log_date"]
    d.pop("log_date", None)
    d.pop("user_id", None)
    return d


async def add_food_log(user_id: int, log_date: str, meal: str, item: dict) -> dict:
    db = await _connect()
    try:
        cur = await db.execute(
            """INSERT INTO food_logs(user_id, log_date, meal, name, grams, kcal100, protein100,
                                    fat100, carbs100, source)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (user_id, log_date, meal, item["name"], float(item["grams"]),
             float(item["kcal100"]), float(item["protein100"]), float(item["fat100"]),
             float(item["carbs100"]), item.get("source", "search")),
        )
        await db.commit()
        new_cur = await db.execute("SELECT * FROM food_logs WHERE id = ?", (cur.lastrowid,))
        row = await new_cur.fetchone()
        return _enrich_food(row)
    finally:
        await db.close()


async def add_food_logs_batch(user_id: int, log_date: str, meal: str, items: list[dict]) -> list[dict]:
    db = await _connect()
    try:
        ids = []
        for item in items:
            cur = await db.execute(
                """INSERT INTO food_logs(user_id, log_date, meal, name, grams, kcal100, protein100,
                                        fat100, carbs100, source)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (user_id, log_date, meal, item["name"], float(item["grams"]),
                 float(item["kcal100"]), float(item["protein100"]), float(item["fat100"]),
                 float(item["carbs100"]), item.get("source", "search")),
            )
            ids.append(cur.lastrowid)
        await db.commit()
        if not ids:
            return []
        marks = ",".join("?" for _ in ids)
        cur = await db.execute(f"SELECT * FROM food_logs WHERE id IN ({marks}) ORDER BY id", ids)
        rows = await cur.fetchall()
        return [_enrich_food(r) for r in rows]
    finally:
        await db.close()


async def get_food_logs(user_id: int, log_date: str) -> list[dict]:
    db = await _connect()
    try:
        cur = await db.execute(
            "SELECT * FROM food_logs WHERE user_id = ? AND log_date = ? ORDER BY id",
            (user_id, log_date),
        )
        rows = await cur.fetchall()
        return [_enrich_food(r) for r in rows]
    finally:
        await db.close()


async def get_food_log(user_id: int, log_id: int) -> dict | None:
    db = await _connect()
    try:
        cur = await db.execute("SELECT * FROM food_logs WHERE id = ? AND user_id = ?", (log_id, user_id))
        row = await cur.fetchone()
        return _enrich_food(row) if row else None
    finally:
        await db.close()


async def update_food_log(user_id: int, log_id: int, *, grams: float | None = None,
                          meal: str | None = None, name: str | None = None) -> dict | None:
    sets, values = [], []
    if grams is not None:
        sets.append("grams = ?")
        values.append(float(grams))
    if meal is not None:
        sets.append("meal = ?")
        values.append(meal)
    if name is not None:
        sets.append("name = ?")
        values.append(name)
    if not sets:
        return None
    values.extend([log_id, user_id])
    db = await _connect()
    try:
        cur = await db.execute(
            f"UPDATE food_logs SET {', '.join(sets)} WHERE id = ? AND user_id = ?", values
        )
        await db.commit()
        if cur.rowcount == 0:
            return None
        cur2 = await db.execute("SELECT * FROM food_logs WHERE id = ? AND user_id = ?", (log_id, user_id))
        row = await cur2.fetchone()
        return _enrich_food(row) if row else None
    finally:
        await db.close()


async def delete_food_log(user_id: int, log_id: int) -> bool:
    db = await _connect()
    try:
        cur = await db.execute("DELETE FROM food_logs WHERE id = ? AND user_id = ?", (log_id, user_id))
        await db.commit()
        return cur.rowcount > 0
    finally:
        await db.close()


async def get_food_logs_between(user_id: int, start: str, end: str) -> list[dict]:
    db = await _connect()
    try:
        cur = await db.execute(
            """SELECT log_date, meal, name, grams, kcal100, protein100, fat100, carbs100
               FROM food_logs WHERE user_id = ? AND log_date BETWEEN ? AND ? ORDER BY log_date, id""",
            (user_id, start, end),
        )
        return [dict(r) for r in await cur.fetchall()]
    finally:
        await db.close()


async def get_logged_dates(user_id: int, up_to: str) -> list[str]:
    """Все даты (по убыванию), в которые были записи еды — для расчёта серии дней."""
    db = await _connect()
    try:
        cur = await db.execute(
            "SELECT DISTINCT log_date FROM food_logs WHERE user_id = ? AND log_date <= ? ORDER BY log_date DESC",
            (user_id, up_to),
        )
        return [r["log_date"] for r in await cur.fetchall()]
    finally:
        await db.close()


# ----------------------------- Вода -----------------------------

async def get_water_total(user_id: int, log_date: str) -> int:
    db = await _connect()
    try:
        cur = await db.execute(
            "SELECT COALESCE(SUM(amount_ml), 0) AS total FROM water_logs WHERE user_id = ? AND log_date = ?",
            (user_id, log_date),
        )
        row = await cur.fetchone()
        return int(row["total"] or 0)
    finally:
        await db.close()


async def add_water(user_id: int, log_date: str, amount_ml: int) -> int:
    db = await _connect()
    try:
        await db.execute(
            "INSERT INTO water_logs(user_id, log_date, amount_ml) VALUES (?, ?, ?)",
            (user_id, log_date, int(amount_ml)),
        )
        await db.commit()
    finally:
        await db.close()
    return await get_water_total(user_id, log_date)


async def undo_water(user_id: int, log_date: str) -> int:
    db = await _connect()
    try:
        await db.execute(
            """DELETE FROM water_logs WHERE id = (
                   SELECT id FROM water_logs WHERE user_id = ? AND log_date = ? ORDER BY id DESC LIMIT 1
               )""",
            (user_id, log_date),
        )
        await db.commit()
    finally:
        await db.close()
    return await get_water_total(user_id, log_date)


async def get_water_between(user_id: int, start: str, end: str) -> dict[str, int]:
    db = await _connect()
    try:
        cur = await db.execute(
            """SELECT log_date, COALESCE(SUM(amount_ml), 0) AS total FROM water_logs
               WHERE user_id = ? AND log_date BETWEEN ? AND ? GROUP BY log_date""",
            (user_id, start, end),
        )
        return {r["log_date"]: int(r["total"]) for r in await cur.fetchall()}
    finally:
        await db.close()


# ----------------------------- Вес -----------------------------

async def upsert_weight(user_id: int, log_date: str, weight_kg: float) -> dict:
    db = await _connect()
    try:
        await db.execute(
            """INSERT INTO weight_logs(user_id, log_date, weight_kg) VALUES (?, ?, ?)
               ON CONFLICT(user_id, log_date) DO UPDATE SET
                   weight_kg = excluded.weight_kg, created_at = datetime('now')""",
            (user_id, log_date, float(weight_kg)),
        )
        await db.commit()
        cur = await db.execute(
            "SELECT id, log_date, weight_kg, created_at FROM weight_logs WHERE user_id = ? AND log_date = ?",
            (user_id, log_date),
        )
        return dict(await cur.fetchone())
    finally:
        await db.close()


async def get_weight_logs(user_id: int, limit: int = 60) -> list[dict]:
    db = await _connect()
    try:
        cur = await db.execute(
            """SELECT * FROM (
                   SELECT id, log_date, weight_kg, created_at FROM weight_logs
                   WHERE user_id = ? ORDER BY log_date DESC LIMIT ?
               ) ORDER BY log_date ASC""",
            (user_id, limit),
        )
        return [dict(r) for r in await cur.fetchall()]
    finally:
        await db.close()


async def delete_weight(user_id: int, log_date: str) -> None:
    db = await _connect()
    try:
        await db.execute("DELETE FROM weight_logs WHERE user_id = ? AND log_date = ?", (user_id, log_date))
        await db.commit()
    finally:
        await db.close()


# ----------------------------- Свои продукты -----------------------------

async def add_custom_food(user_id: int, name: str, kcal100: float, protein100: float,
                          fat100: float, carbs100: float) -> dict:
    db = await _connect()
    try:
        cur = await db.execute(
            """INSERT INTO custom_products(user_id, name, kcal100, protein100, fat100, carbs100)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (user_id, name, float(kcal100), float(protein100), float(fat100), float(carbs100)),
        )
        await db.commit()
        cur2 = await db.execute("SELECT * FROM custom_products WHERE id = ?", (cur.lastrowid,))
        return dict(await cur2.fetchone())
    finally:
        await db.close()


async def get_custom_foods(user_id: int) -> list[dict]:
    db = await _connect()
    try:
        cur = await db.execute(
            "SELECT * FROM custom_products WHERE user_id = ? ORDER BY id DESC", (user_id,)
        )
        return [dict(r) for r in await cur.fetchall()]
    finally:
        await db.close()


async def delete_custom_food(user_id: int, food_id: int) -> bool:
    db = await _connect()
    try:
        cur = await db.execute("DELETE FROM custom_products WHERE id = ? AND user_id = ?", (food_id, user_id))
        await db.commit()
        return cur.rowcount > 0
    finally:
        await db.close()
