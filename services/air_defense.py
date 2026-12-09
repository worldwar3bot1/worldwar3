"""Independent country air-defense system for the WorldWar3 game.

All combat values are abstract game statistics.  The service deliberately does
not touch missile inventory, arsenal storage, or the legacy Country.defense
column.  Product configuration and country ownership/charge/technology are
stored in BotSetting JSON records so existing database installations need no
schema migration.
"""
from __future__ import annotations

import json
import math
import random
import threading
from copy import deepcopy
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select

from database.models import BotSetting, Country

CONFIG_KEY = "game_air_defense_v1"
COUNTRY_PREFIX = "country_air_defense_v1:"
_LOCK = threading.RLock()


def _default_config() -> dict:
    return {"items": [], "instant_finish_uranium_per_hour": 0.0, "recharge_cooldown_minutes": 0, "recharge_cooldown_uranium_per_minute": 0.0, "next_id": 1}


def _default_level() -> dict:
    # Purchase/recharge economics, error chance and charge capacity are
    # independently configurable for every technology level.
    return {
        "hq_required": 1,
        "arsenal_required": 1,
        "purchase_price": 0.0,
        "recharge_price": 0.0,  # price per one missing charge unit
        "error_percent": 0,
        "power_min": 0,
        "power_max": 0,
        "charge_capacity": 5,
        "upgrade_time": 0.0,
        "upgrade_money": 0.0,
        "upgrade_metal": 0.0,
        "upgrade_fuel": 0.0,
        "upgrade_uranium": 0.0,
    }


def _as_nonnegative_float(value, default=0.0):
    try:
        value = float(value)
        return max(0.0, value)
    except (TypeError, ValueError):
        return float(default)


def _as_int(value, default=0, minimum=0, maximum=1000000000):
    try:
        return max(minimum, min(maximum, int(float(value))))
    except (TypeError, ValueError):
        return int(default)


def _normalize_level(raw: Any, defaults: dict | None = None) -> dict:
    base = _default_level()
    defaults = defaults if isinstance(defaults, dict) else {}
    for key in ("purchase_price", "recharge_price", "error_percent", "charge_capacity"):
        if key in defaults:
            base[key] = defaults[key]
    if not isinstance(raw, dict):
        raw = {}
    base["hq_required"] = _as_int(raw.get("hq_required", 1), 1, 1, 100)
    base["arsenal_required"] = _as_int(raw.get("arsenal_required", 1), 1, 1, 100)
    if raw.get("purchase_price") is not None:
        base["purchase_price"] = _as_nonnegative_float(raw.get("purchase_price"))
    if raw.get("recharge_price") is not None:
        base["recharge_price"] = _as_nonnegative_float(raw.get("recharge_price"))
    base["error_percent"] = _as_int(raw.get("error_percent", base["error_percent"]), base["error_percent"], 0, 100)
    base["power_min"] = _as_int(raw.get("power_min", 0), 0, 0, 1000000000)
    base["power_max"] = _as_int(raw.get("power_max", base["power_min"]), base["power_min"], 0, 1000000000)
    if base["power_max"] < base["power_min"]:
        base["power_max"] = base["power_min"]
    raw_capacity = raw.get("charge_capacity", base["charge_capacity"])
    # Older configs used zero to mean "inherit the model's capacity".
    if raw_capacity is None or _as_int(raw_capacity, 0, 0) <= 0:
        raw_capacity = base["charge_capacity"]
    base["charge_capacity"] = _as_int(raw_capacity, base["charge_capacity"], 1, 1000000000)
    for key in ("upgrade_time", "upgrade_money", "upgrade_metal", "upgrade_fuel", "upgrade_uranium"):
        base[key] = _as_nonnegative_float(raw.get(key, 0))
    return base


def _normalize_item(raw: Any) -> dict | None:
    if not isinstance(raw, dict):
        return None
    try:
        item_id = _as_int(raw.get("id"), 0, 1, 1000000000)
        if item_id <= 0:
            return None
        max_level = _as_int(raw.get("max_level", 5), 5, 1, 100)
        levels_raw = raw.get("levels") if isinstance(raw.get("levels"), dict) else {}
        base_capacity = _as_int(raw.get("charge_capacity", 5), 5, 1, 1000000000)
        # Backward-compatible migration: legacy recharge_price was a full-charge
        # price. It is converted independently for each level below.
        levels = {}
        for level in range(1, max_level + 1):
            raw_level = levels_raw.get(str(level), levels_raw.get(level, {}))
            raw_level = raw_level if isinstance(raw_level, dict) else {}
            level_capacity = _as_int(raw_level.get("charge_capacity", base_capacity), base_capacity, 0, 1000000000)
            if level_capacity <= 0:
                level_capacity = base_capacity
            # Previous versions stored one full-charge price regardless of level.
            # Convert it to a per-unit price using each level's old capacity so
            # the full refill cost remains unchanged after migration.
            level_defaults = {
                "purchase_price": _as_nonnegative_float(raw.get("purchase_price", 0)),
                "recharge_price": _as_nonnegative_float(raw.get("recharge_price", 0)) / max(1, level_capacity),
                "error_percent": _as_int(raw.get("error_percent", 0), 0, 0, 100),
                "charge_capacity": level_capacity,
            }
            levels[str(level)] = _normalize_level(raw_level, level_defaults)
        name = str(raw.get("name") or f"پدافند {item_id}").strip()[:80]
        if not name:
            name = f"پدافند {item_id}"
        return {
            "id": item_id,
            "name": name,
            "active": bool(raw.get("active", False)),
            "max_level": max_level,
            "purchase_price": _as_nonnegative_float(raw.get("purchase_price", 0)),
            "recharge_price": _as_nonnegative_float(raw.get("recharge_price", 0)),
            "charge_capacity": _as_int(raw.get("charge_capacity", 5), 5, 1, 1000000000),
            "error_percent": _as_int(raw.get("error_percent", 0), 0, 0, 100),
            "levels": levels,
        }
    except Exception:
        return None


def get_config(session) -> dict:
    row = session.scalar(select(BotSetting).where(BotSetting.key == CONFIG_KEY))
    if row is None:
        return _default_config()
    try:
        raw = json.loads(row.value or "{}")
    except Exception:
        raw = {}
    if not isinstance(raw, dict):
        raw = {}
    cfg = _default_config()
    cfg["instant_finish_uranium_per_hour"] = _as_nonnegative_float(raw.get("instant_finish_uranium_per_hour", 0))
    cfg["recharge_cooldown_minutes"] = _as_int(raw.get("recharge_cooldown_minutes", 0), 0, 0, 525600)
    cfg["recharge_cooldown_uranium_per_minute"] = _as_nonnegative_float(raw.get("recharge_cooldown_uranium_per_minute", 0))
    items = []
    seen = set()
    for raw_item in raw.get("items", []) if isinstance(raw.get("items"), list) else []:
        item = _normalize_item(raw_item)
        if item and item["id"] not in seen:
            items.append(item)
            seen.add(item["id"])
    cfg["items"] = items
    cfg["next_id"] = max(_as_int(raw.get("next_id", 1), 1, 1), max(seen, default=0) + 1)
    return cfg


def save_config(session, config: dict) -> dict:
    raw = config if isinstance(config, dict) else {}
    cfg = _default_config()
    cfg["instant_finish_uranium_per_hour"] = _as_nonnegative_float(raw.get("instant_finish_uranium_per_hour", 0))
    cfg["recharge_cooldown_minutes"] = _as_int(raw.get("recharge_cooldown_minutes", 0), 0, 0, 525600)
    cfg["recharge_cooldown_uranium_per_minute"] = _as_nonnegative_float(raw.get("recharge_cooldown_uranium_per_minute", 0))
    ids = set()
    for raw_item in raw.get("items", []) if isinstance(raw.get("items"), list) else []:
        item = _normalize_item(raw_item)
        if item and item["id"] not in ids:
            cfg["items"].append(item)
            ids.add(item["id"])
    cfg["next_id"] = max(_as_int(raw.get("next_id", 1), 1, 1), max(ids, default=0) + 1)
    with _LOCK:
        row = session.scalar(select(BotSetting).where(BotSetting.key == CONFIG_KEY))
        payload = json.dumps(cfg, ensure_ascii=False)
        if row is None:
            session.add(BotSetting(key=CONFIG_KEY, value=payload))
        else:
            row.value = payload
        # SessionLocal uses autoflush=False; flush so a later lookup in the same
        # transaction can immediately read a freshly-created setting row.
        session.flush()
    return cfg


def get_item(config_or_session, item_id):
    cfg = get_config(config_or_session) if hasattr(config_or_session, "scalar") else (config_or_session or {})
    return next((x for x in cfg.get("items", []) if str(x.get("id")) == str(item_id)), None)


def create_item(session, name: str) -> dict:
    cfg = get_config(session)
    item_id = int(cfg.get("next_id", 1) or 1)
    item = {
        "id": item_id,
        "name": str(name or "پدافند").strip()[:80],
        "active": False,
        "max_level": 5,
        "purchase_price": 0.0,
        "recharge_price": 0.0,
        "charge_capacity": 5,
        "error_percent": 0,
        "levels": {str(i): _default_level() for i in range(1, 6)},
    }
    cfg["items"].append(item)
    cfg["next_id"] = item_id + 1
    save_config(session, cfg)
    return item


def save_item(session, item_id, updated: dict):
    cfg = get_config(session)
    for index, item in enumerate(cfg["items"]):
        if str(item.get("id")) == str(item_id):
            merged = dict(item)
            merged.update(updated or {})
            cfg["items"][index] = merged
            save_config(session, cfg)
            return get_item(get_config(session), item_id)
    return None


def delete_item(session, item_id) -> bool:
    """Delete an item and its live country state; immutable history records remain."""
    cfg = get_config(session)
    new_items = [x for x in cfg.get("items", []) if str(x.get("id")) != str(item_id)]
    if len(new_items) == len(cfg.get("items", [])):
        return False
    cfg["items"] = new_items
    save_config(session, cfg)
    from services.construction_teams import release_team
    for row in session.scalars(select(BotSetting).where(BotSetting.key.like(COUNTRY_PREFIX + "%"))).all():
        try:
            cid = int(str(row.key)[len(COUNTRY_PREFIX):])
            state = _decode_country_state(row.value)
            construction = state.get("constructions", {}).pop(str(item_id), None)
            state.get("owned", {}).pop(str(item_id), None)
            state.get("technology", {}).pop(str(item_id), None)
            state.get("error_cycles", {}).pop(str(item_id), None)
            if str(state.get("active_id")) == str(item_id):
                state["active_id"] = None
            if construction:
                country = session.get(Country, cid)
                if country:
                    release_team(session, country, f"airdef:{item_id}")
            row.value = json.dumps(state, ensure_ascii=False)
        except Exception:
            continue
    return True


def _country_key(country_id: int) -> str:
    return f"{COUNTRY_PREFIX}{int(country_id)}"


def _default_country_state() -> dict:
    return {
        "owned": {}, "active_id": None, "technology": {}, "constructions": {},
        "error_cycles": {}, "history": [], "last_recharged_at": None,
        "item_stats": {},
        "stats": {"attempts": 0, "successful_attempts": 0, "errors": 0, "full_intercepts": 0, "weakened": 0, "recharges": 0},
    }


def _decode_country_state(raw) -> dict:
    try:
        value = json.loads(raw or "{}")
    except Exception:
        value = {}
    state = _default_country_state()
    if isinstance(value, dict):
        for key in state:
            if key in value:
                state[key] = value[key]
    for key in ("owned", "technology", "constructions", "error_cycles", "item_stats"):
        if not isinstance(state.get(key), dict):
            state[key] = {}
    if not isinstance(state.get("history"), list):
        state["history"] = []
    if not isinstance(state.get("stats"), dict):
        state["stats"] = {}
    defaults = _default_country_state()["stats"]
    state["stats"] = {key: _as_int(state["stats"].get(key, value), value, 0) for key, value in defaults.items()}
    for item_id, values in list(state["item_stats"].items()):
        if not isinstance(values, dict):
            state["item_stats"][str(item_id)] = {}
            values = state["item_stats"][str(item_id)]
        state["item_stats"][str(item_id)] = {key: _as_int(values.get(key, 0), 0, 0) for key in defaults}
    return state


def get_country_state(session, country_id: int) -> dict:
    row = session.scalar(select(BotSetting).where(BotSetting.key == _country_key(country_id)))
    return _decode_country_state(row.value if row else None)


def save_country_state(session, country_id: int, state: dict) -> dict:
    normalized = _decode_country_state(json.dumps(state or {}, ensure_ascii=False))
    key = _country_key(country_id)
    with _LOCK:
        row = session.scalar(select(BotSetting).where(BotSetting.key == key))
        payload = json.dumps(normalized, ensure_ascii=False)
        if row is None:
            session.add(BotSetting(key=key, value=payload))
        else:
            row.value = payload
        # Make first-time country state writes visible to subsequent service
        # calls in this transaction even though the application's sessions
        # intentionally disable autoflush.
        session.flush()
    return normalized


def get_tech_level(session, country_id: int, item_id) -> int:
    state = get_country_state(session, country_id)
    return max(1, _as_int(state.get("technology", {}).get(str(item_id), 1), 1, 1, 100))


def set_tech_level(session, country_id: int, item_id, level: int):
    state = get_country_state(session, country_id)
    state.setdefault("technology", {})[str(item_id)] = _as_int(level, 1, 1, 100)
    save_country_state(session, country_id, state)


def get_owned_item(session, country_id: int, item_id):
    state = get_country_state(session, country_id)
    owned = state.get("owned", {}).get(str(item_id))
    return dict(owned) if isinstance(owned, dict) else None


def effective_capacity(item: dict, level: int) -> int:
    level_data = (item.get("levels") or {}).get(str(int(level)), {}) or {}
    return max(1, _as_int(level_data.get("charge_capacity", item.get("charge_capacity", 1)), 1, 1))


def effective_error_percent(item: dict, level: int) -> int:
    level_data = (item.get("levels") or {}).get(str(int(level)), {}) or {}
    return _as_int(level_data.get("error_percent", item.get("error_percent", 0)), 0, 0, 100)


def effective_recharge_price_per_unit(item: dict, level: int) -> float:
    level_data = (item.get("levels") or {}).get(str(int(level)), {}) or {}
    if level_data.get("recharge_price") is not None:
        return _as_nonnegative_float(level_data.get("recharge_price"))
    capacity = max(1, _as_int(item.get("charge_capacity", 1), 1, 1))
    return _as_nonnegative_float(item.get("recharge_price", 0)) / capacity


def effective_power_range(item: dict, level: int):
    level_data = (item.get("levels") or {}).get(str(int(level)), {}) or {}
    low = _as_int(level_data.get("power_min", 0), 0, 0)
    high = _as_int(level_data.get("power_max", low), low, 0)
    return min(low, high), max(low, high)


def effective_purchase_price(item: dict, level: int) -> float:
    level_data = (item.get("levels") or {}).get(str(int(level)), {}) or {}
    value = level_data.get("purchase_price")
    if value is None:
        value = item.get("purchase_price", 0)
    return _as_nonnegative_float(value)


def purchase_item(session, country, item_id):
    cfg = get_config(session)
    item = get_item(cfg, item_id)
    if not item or not item.get("active"):
        return False, "UNAVAILABLE"
    state = get_country_state(session, country.id)
    if str(item_id) in state.get("owned", {}):
        return False, "OWNED"
    # A model is purchased once at its base (level 1) price; higher levels
    # are technology upgrades and never charge another purchase price.
    level = 1
    level_data = (item.get("levels") or {}).get("1", {}) or {}
    hq_required = _as_int(level_data.get("hq_required", 1), 1, 1, 100)
    if int(getattr(country, "command_center_level", 0) or 0) < hq_required:
        return False, {"reason": "HQ", "required": hq_required}
    arsenal_required = _as_int(level_data.get("arsenal_required", 1), 1, 1, 100)
    if int(getattr(country, "arsenal_level", 0) or 0) < arsenal_required:
        return False, {"reason": "ARSENAL", "required": arsenal_required}
    price = effective_purchase_price(item, level)
    balance = _as_nonnegative_float(getattr(country, "money", 0))
    if price > 0 and not bool(getattr(country, "infinite_money", False)) and balance < price:
        return False, {"reason": "MONEY", "price": price, "balance": balance, "missing": price - balance}
    if price > 0 and not bool(getattr(country, "infinite_money", False)):
        country.money = balance - price
    capacity = effective_capacity(item, level)
    state.setdefault("owned", {})[str(item_id)] = {"charge": capacity, "purchased_at": datetime.utcnow().isoformat()}
    save_country_state(session, country.id, state)
    return True, {"item": item, "level": level, "charge": capacity, "price": price}


def activate_item(session, country_id: int, item_id):
    # active_id is a single scalar per country; serialize the read/replace/write
    # so two simultaneous activation taps cannot leave stale competing state.
    with _LOCK:
        cfg = get_config(session)
        item = get_item(cfg, item_id)
        if not item or not item.get("active"):
            return False, "UNAVAILABLE"
        state = get_country_state(session, country_id)
        if str(item_id) not in state.get("owned", {}):
            return False, "NOT_OWNED"
        state["active_id"] = str(item_id)
        save_country_state(session, country_id, state)
        return True, state


def deactivate_item(session, country_id: int, item_id=None):
    state = get_country_state(session, country_id)
    if item_id is not None and str(state.get("active_id")) != str(item_id):
        return False
    if not state.get("active_id"):
        return False
    state["active_id"] = None
    save_country_state(session, country_id, state)
    return True


def recharge_cooldown_status(session, owned_or_state: dict | None, now=None) -> tuple[float, float]:
    """Return the country-wide recharge cooldown and uranium bypass cost.

    New state stores one timestamp per country, so swapping defense models
    cannot bypass the wait. Legacy per-defense timestamps are still read for
    existing saves that predate the shared country timestamp.
    """
    cfg = get_config(session)
    minutes = _as_int(cfg.get("recharge_cooldown_minutes", 0), 0, 0, 525600)
    if minutes <= 0 or not isinstance(owned_or_state, dict):
        return 0.0, 0.0

    raw_last = owned_or_state.get("last_recharged_at")
    # The country state contains an "owned" mapping; old callers may still
    # pass one owned-defense record directly.
    if "owned" in owned_or_state:
        if not raw_last:
            stamps = [
                str(entry.get("last_recharged_at"))
                for entry in (owned_or_state.get("owned") or {}).values()
                if isinstance(entry, dict) and entry.get("last_recharged_at")
            ]
            raw_last = max(stamps, default=None)
    if not raw_last:
        return 0.0, 0.0
    try:
        last = datetime.fromisoformat(str(raw_last))
        if last.tzinfo is not None:
            last = last.replace(tzinfo=None)
    except (TypeError, ValueError):
        return 0.0, 0.0
    now = now or datetime.utcnow()
    if now.tzinfo is not None:
        now = now.replace(tzinfo=None)
    remaining = max(0.0, (last + timedelta(minutes=minutes) - now).total_seconds())
    rate = _as_nonnegative_float(cfg.get("recharge_cooldown_uranium_per_minute", 0))
    uranium_cost = math.ceil((remaining / 60.0 * rate) * 100.0) / 100.0 if remaining > 0 and rate > 0 else 0.0
    return remaining, uranium_cost


def recharge_item(session, country, item_id, *, skip_cooldown=False):
    cfg = get_config(session)
    item = get_item(cfg, item_id)
    if not item:
        return False, "NOT_FOUND"
    if not item.get("active"):
        return False, "DISABLED"
    state = get_country_state(session, country.id)
    owned = state.get("owned", {}).get(str(item_id))
    if not isinstance(owned, dict):
        return False, "NOT_OWNED"
    level = get_tech_level(session, country.id, item_id)
    level = max(1, min(level, int(item.get("max_level", 1))))
    capacity = effective_capacity(item, level)
    current = min(capacity, _as_int(owned.get("charge", capacity), capacity, 0))
    if current >= capacity:
        return False, "FULL"

    remaining_seconds, bypass_uranium = recharge_cooldown_status(session, state)
    bypass_paid = 0.0
    if remaining_seconds > 0 and not skip_cooldown:
        return False, {"reason": "COOLDOWN", "remaining_seconds": remaining_seconds,
                       "uranium_cost": bypass_uranium,
                       "bypass_enabled": _as_nonnegative_float(cfg.get("recharge_cooldown_uranium_per_minute", 0)) > 0}
    if remaining_seconds > 0 and skip_cooldown and bypass_uranium <= 0:
        return False, {"reason": "COOLDOWN_BYPASS_DISABLED", "remaining_seconds": remaining_seconds}

    missing_units = max(0, capacity - current)
    unit_price = effective_recharge_price_per_unit(item, level)
    price = unit_price * missing_units
    balance = _as_nonnegative_float(getattr(country, "money", 0))
    if price > 0 and not bool(getattr(country, "infinite_money", False)) and balance < price:
        return False, {"reason": "MONEY", "price": price, "unit_price": unit_price, "units": missing_units, "balance": balance, "missing": price - balance}
    if remaining_seconds > 0 and skip_cooldown:
        uranium_balance = _as_nonnegative_float(getattr(country, "uranium", 0))
        if not bool(getattr(country, "infinite_uranium", False)) and uranium_balance < bypass_uranium:
            return False, {"reason": "URANIUM", "uranium_cost": bypass_uranium, "balance": uranium_balance}
        if not bool(getattr(country, "infinite_uranium", False)):
            country.uranium = uranium_balance - bypass_uranium
        bypass_paid = bypass_uranium
    if price > 0 and not bool(getattr(country, "infinite_money", False)):
        country.money = balance - price
    now_stamp = datetime.utcnow().isoformat()
    owned["charge"] = capacity
    owned["last_recharged_at"] = now_stamp
    state["last_recharged_at"] = now_stamp
    state.setdefault("stats", {}).setdefault("recharges", 0)
    state["stats"]["recharges"] = _as_int(state["stats"].get("recharges", 0), 0, 0) + 1
    item_stats = state.setdefault("item_stats", {}).setdefault(str(item_id), {})
    item_stats["recharges"] = _as_int(item_stats.get("recharges", 0), 0, 0) + 1
    save_country_state(session, country.id, state)
    return True, {"charge": capacity, "capacity": capacity, "units": missing_units,
                  "unit_price": unit_price, "price": price, "bypass_uranium": bypass_paid}


def bypass_recharge_cooldown(session, country, item_id):
    """Pay only the uranium bypass cost and clear the cooldown; do not recharge."""
    cfg = get_config(session)
    item = get_item(cfg, item_id)
    if not item:
        return False, "NOT_FOUND"
    if not item.get("active"):
        return False, "DISABLED"
    state = get_country_state(session, country.id)
    owned = state.get("owned", {}).get(str(item_id))
    if not isinstance(owned, dict):
        return False, "NOT_OWNED"
    remaining_seconds, uranium_cost = recharge_cooldown_status(session, state)
    if remaining_seconds <= 0:
        return False, "NO_COOLDOWN"
    if uranium_cost <= 0:
        return False, "COOLDOWN_BYPASS_DISABLED"
    balance = _as_nonnegative_float(getattr(country, "uranium", 0))
    if not bool(getattr(country, "infinite_uranium", False)) and balance < uranium_cost:
        return False, {"reason": "URANIUM", "uranium_cost": uranium_cost, "balance": balance}
    if not bool(getattr(country, "infinite_uranium", False)):
        country.uranium = balance - uranium_cost
    # Clear both the canonical and legacy per-item timestamp; otherwise an old
    # owned-row timestamp could immediately recreate the cooldown.
    state["last_recharged_at"] = None
    for owned_row in (state.get("owned") or {}).values():
        if isinstance(owned_row, dict):
            owned_row["last_recharged_at"] = None
    save_country_state(session, country.id, state)
    return True, {"bypass_uranium": uranium_cost, "remaining_seconds": remaining_seconds}


def grant_owned_item(session, country, item_id, level=1):
    """Grant a sold defense from the product bag without placing it in the arsenal."""
    item = get_item(session, item_id)
    if not item or not item.get("active"):
        return False, "UNAVAILABLE"
    state = get_country_state(session, country.id)
    if str(item_id) in state.get("owned", {}):
        return False, "OWNED"
    level = max(1, min(_as_int(level, 1, 1, 100), int(item.get("max_level", 1))))
    level_data = (item.get("levels") or {}).get(str(level), {}) or {}
    hq_required = _as_int(level_data.get("hq_required", 1), 1, 1, 100)
    arsenal_required = _as_int(level_data.get("arsenal_required", 1), 1, 1, 100)
    if int(getattr(country, "command_center_level", 0) or 0) < hq_required:
        return False, {"reason": "HQ", "required": hq_required}
    if int(getattr(country, "arsenal_level", 0) or 0) < arsenal_required:
        return False, {"reason": "ARSENAL", "required": arsenal_required}
    capacity = effective_capacity(item, level)
    state.setdefault("technology", {})[str(item_id)] = level
    state.setdefault("owned", {})[str(item_id)] = {
        "charge": capacity, "purchased_at": datetime.utcnow().isoformat(),
        "source": "robot_store",
    }
    save_country_state(session, country.id, state)
    return True, {"item": item, "level": level, "charge": capacity}


def _construction_key(country_id, item_id):
    return str(item_id)


def get_upgrade_construction(session, country_id: int, item_id):
    state = get_country_state(session, country_id)
    value = state.get("constructions", {}).get(_construction_key(country_id, item_id))
    return dict(value) if isinstance(value, dict) else None


def _save_upgrade_construction(session, country_id, item_id, value):
    state = get_country_state(session, country_id)
    key = _construction_key(country_id, item_id)
    if value is None:
        state.get("constructions", {}).pop(key, None)
    else:
        state.setdefault("constructions", {})[key] = dict(value)
    save_country_state(session, country_id, state)


def upgrade_remaining(session, country_id: int, item_id, now=None):
    data = get_upgrade_construction(session, country_id, item_id)
    if not data:
        return 0.0, None
    now = now or datetime.utcnow()
    try:
        until = datetime.fromisoformat(str(data.get("until")))
    except Exception:
        return 0.0, int(data.get("target_level", 0) or 0)
    return max(0.0, (until - now).total_seconds()), _as_int(data.get("target_level", 0), 0)


def finalize_upgrade(session, country_id: int, item_id, now=None):
    data = get_upgrade_construction(session, country_id, item_id)
    if not data:
        return False, None
    now = now or datetime.utcnow()
    try:
        until = datetime.fromisoformat(str(data.get("until")))
    except Exception:
        until = now
    if until > now:
        return False, data
    set_tech_level(session, country_id, item_id, int(data.get("target_level", 1)))
    _save_upgrade_construction(session, country_id, item_id, None)
    try:
        from services.construction_teams import release_team
        country = session.get(Country, int(country_id))
        if country is not None:
            release_team(session, country, f"airdef:{item_id}")
    except Exception:
        pass
    return True, data


def start_upgrade(session, country, item_id, target_level: int, payment="normal"):
    cfg = get_config(session)
    item = get_item(cfg, item_id)
    if not item or not item.get("active"):
        return False, "UNAVAILABLE"
    current = get_tech_level(session, country.id, item_id)
    if current >= int(item.get("max_level", 1)) or int(target_level) != current + 1:
        return False, "INVALID_LEVEL"
    remaining, _ = upgrade_remaining(session, country.id, item_id)
    if remaining > 0:
        return False, "IN_PROGRESS"
    level_data = (item.get("levels") or {}).get(str(target_level), {}) or {}
    hq_required = _as_int(level_data.get("hq_required", 1), 1, 1, 100)
    if int(getattr(country, "command_center_level", 0) or 0) < hq_required:
        return False, {"reason": "HQ", "required": hq_required}
    arsenal_required = _as_int(level_data.get("arsenal_required", 1), 1, 1, 100)
    if int(getattr(country, "arsenal_level", 0) or 0) < arsenal_required:
        return False, {"reason": "ARSENAL", "required": arsenal_required}
    if payment == "uranium":
        cost = {"uranium": _as_nonnegative_float(level_data.get("upgrade_uranium", 0))}
    else:
        cost = {
            "money": _as_nonnegative_float(level_data.get("upgrade_money", 0)),
            "metal": _as_nonnegative_float(level_data.get("upgrade_metal", 0)),
            "fuel": _as_nonnegative_float(level_data.get("upgrade_fuel", 0)),
        }
    missing = {}
    for resource, amount in cost.items():
        if amount > 0 and not bool(getattr(country, f"infinite_{resource}", False)) and _as_nonnegative_float(getattr(country, resource, 0)) < amount:
            missing[resource] = amount - _as_nonnegative_float(getattr(country, resource, 0))
    if missing:
        return False, missing
    hours = _as_nonnegative_float(level_data.get("upgrade_time", 0))
    until = datetime.utcnow() + timedelta(hours=hours)
    if hours > 0:
        from services.construction_teams import reserve_team
        if reserve_team(session, country, f"airdef:{item_id}", f"🛡️ ارتقای سطح پدافند {item.get('name')} به سطح {target_level}", until) is None:
            return False, "NO_TEAM"
    for resource, amount in cost.items():
        if amount > 0 and not bool(getattr(country, f"infinite_{resource}", False)):
            setattr(country, resource, _as_nonnegative_float(getattr(country, resource, 0)) - amount)
    _save_upgrade_construction(session, country.id, item_id, {
        "target_level": int(target_level), "until": until.isoformat(), "payment": payment, "paid": cost,
    })
    if hours <= 0:
        set_tech_level(session, country.id, item_id, int(target_level))
        _save_upgrade_construction(session, country.id, item_id, None)
        return True, "DONE"
    return True, "IN_PROGRESS"


def cancel_upgrade(session, country, item_id):
    data = get_upgrade_construction(session, country.id, item_id)
    if not data:
        return False, None
    refund = {}
    for resource, amount in (data.get("paid") or {}).items():
        value = _as_nonnegative_float(amount) * 0.5
        if value > 0 and not bool(getattr(country, f"infinite_{resource}", False)):
            setattr(country, resource, _as_nonnegative_float(getattr(country, resource, 0)) + value)
            refund[resource] = value
    _save_upgrade_construction(session, country.id, item_id, None)
    from services.construction_teams import release_team
    release_team(session, country, f"airdef:{item_id}")
    return True, refund


def instant_finish_cost(session, country_id: int, item_id):
    remaining, _ = upgrade_remaining(session, country_id, item_id)
    if remaining <= 0:
        return 0.0
    cfg = get_config(session)
    rate = _as_nonnegative_float(cfg.get("instant_finish_uranium_per_hour", 0))
    if rate <= 0:
        return 0.0
    import math
    return math.ceil((remaining / 3600.0) * rate * 100.0) / 100.0


def finish_upgrade_now(session, country, item_id):
    data = get_upgrade_construction(session, country.id, item_id)
    if not data:
        return False, "NOT_IN_PROGRESS"
    cost = instant_finish_cost(session, country.id, item_id)
    if cost <= 0:
        return False, "DISABLED"
    if not bool(getattr(country, "infinite_uranium", False)) and _as_nonnegative_float(getattr(country, "uranium", 0)) < cost:
        return False, cost
    if not bool(getattr(country, "infinite_uranium", False)):
        country.uranium = _as_nonnegative_float(getattr(country, "uranium", 0)) - cost
    set_tech_level(session, country.id, item_id, int(data.get("target_level", 1)))
    _save_upgrade_construction(session, country.id, item_id, None)
    from services.construction_teams import release_team
    release_team(session, country, f"airdef:{item_id}")
    return True, cost


def _attempt_intercept_locked(session, target_country, attacker_name: str, missile_name: str, missile_power: float) -> dict:
    """Apply one abstract game interception attempt and persist charge/history.

    Each attempt independently fails with the owner-configured error_percent
    probability. Every attempt consumes one charge, including a failed attempt.
    """
    power_before = max(0.0, float(missile_power or 0))
    state = get_country_state(session, target_country.id)
    active_id = state.get("active_id")
    if not active_id:
        return {"attempted": False, "power_before": power_before, "power_after": power_before}
    cfg = get_config(session)
    item = get_item(cfg, active_id)
    owned = state.get("owned", {}).get(str(active_id))
    if not item or not item.get("active") or not isinstance(owned, dict):
        return {"attempted": False, "power_before": power_before, "power_after": power_before}
    level = max(1, min(_as_int(state.get("technology", {}).get(str(active_id), 1), 1, 1), int(item.get("max_level", 1))))
    capacity = effective_capacity(item, level)
    charge = min(capacity, _as_int(owned.get("charge", capacity), capacity, 0))
    if charge <= 0:
        return {"attempted": False, "power_before": power_before, "power_after": power_before, "out_of_charge": True, "item_name": item.get("name", "پدافند")}

    error_percent = effective_error_percent(item, level)
    # Each interception is an independent Bernoulli trial with exactly the
    # owner-configured per-shot probability; no 100-shot batching is used.
    failed = random.SystemRandom().random() < (float(error_percent) / 100.0)

    low, high = effective_power_range(item, level)
    defense_power = 0 if failed else random.randint(low, high)
    power_after = power_before if failed else max(0.0, power_before - float(defense_power))
    owned["charge"] = max(0, charge - 1)
    owned["last_used_at"] = datetime.utcnow().isoformat()
    record = {
        "at": datetime.utcnow().isoformat(),
        "item_id": int(active_id),
        "item_name": str(item.get("name", "پدافند")),
        "level": level,
        "attacker": str(attacker_name or "نامشخص")[:100],
        "missile": str(missile_name or "موشک")[:100],
        "power_before": round(power_before, 2),
        "defense_power": round(float(defense_power), 2),
        "power_after": round(float(power_after), 2),
        "error": failed,
        "charge_left": int(owned["charge"]),
        "charge_capacity": capacity,
    }
    stats = state.setdefault("stats", {})
    item_stats = state.setdefault("item_stats", {}).setdefault(str(active_id), {})
    stats["attempts"] = _as_int(stats.get("attempts", 0), 0, 0) + 1
    item_stats["attempts"] = _as_int(item_stats.get("attempts", 0), 0, 0) + 1
    if failed:
        stats["errors"] = _as_int(stats.get("errors", 0), 0, 0) + 1
        item_stats["errors"] = _as_int(item_stats.get("errors", 0), 0, 0) + 1
    else:
        stats["successful_attempts"] = _as_int(stats.get("successful_attempts", 0), 0, 0) + 1
        item_stats["successful_attempts"] = _as_int(item_stats.get("successful_attempts", 0), 0, 0) + 1
        if power_after <= 0:
            stats["full_intercepts"] = _as_int(stats.get("full_intercepts", 0), 0, 0) + 1
            item_stats["full_intercepts"] = _as_int(item_stats.get("full_intercepts", 0), 0, 0) + 1
        else:
            stats["weakened"] = _as_int(stats.get("weakened", 0), 0, 0) + 1
            item_stats["weakened"] = _as_int(item_stats.get("weakened", 0), 0, 0) + 1
    history = state.setdefault("history", [])
    history.append(record)
    if len(history) > 50:
        del history[:-50]
    save_country_state(session, target_country.id, state)
    return {
        "attempted": True,
        "item_id": int(active_id),
        "item_name": record["item_name"],
        "level": level,
        "power_before": power_before,
        "defense_power": float(defense_power),
        "power_after": power_after,
        "error": failed,
        "charge_left": int(owned["charge"]),
        "charge_capacity": capacity,
    }


def attempt_intercept(session, target_country, attacker_name: str, missile_name: str, missile_power: float) -> dict:
    """Serialize interception accounting so simultaneous arrivals cannot overdraw charges."""
    with _LOCK:
        return _attempt_intercept_locked(session, target_country, attacker_name, missile_name, missile_power)


def history_for_country(session, country_id: int, limit=20):
    state = get_country_state(session, country_id)
    return list(reversed((state.get("history") or [])[-max(1, min(50, int(limit))):]))


def statistics_for_item(session, country_id: int, item_id) -> dict:
    """Return persistent lifetime interception counters for one defense model."""
    state = get_country_state(session, country_id)
    stats = state.get("item_stats", {}).get(str(item_id))
    defaults = _default_country_state()["stats"]
    if isinstance(stats, dict):
        normalized = {key: _as_int(stats.get(key, 0), 0, 0) for key in defaults}
        # Old installations may have acquired an empty per-item dictionary during
        # state normalization before per-defense counters were introduced. In that
        # case rebuild the visible baseline from retained history instead of
        # prematurely returning a misleading all-zero report.
        if any(normalized.values()):
            return normalized
    # Existing installations may predate per-defense counters. Reconstruct the
    # visible baseline from retained recent rows; future events accumulate forever.
    rows = [x for x in (state.get("history") or []) if str(x.get("item_id")) == str(item_id)]
    result = {key: 0 for key in defaults}
    for row in rows:
        result["attempts"] += 1
        if row.get("error"):
            result["errors"] += 1
        else:
            result["successful_attempts"] += 1
            if float(row.get("power_after", 0) or 0) <= 0:
                result["full_intercepts"] += 1
            else:
                result["weakened"] += 1
    return result


def owner_statistics(session) -> dict:
    """Aggregate persistent all-time game stats for the owner's pdef list page."""
    cfg = get_config(session)
    active_items = {str(item.get("id")): item for item in cfg.get("items", []) if item.get("active")}
    result = {
        "models": len(cfg.get("items", [])), "active_countries": 0,
        "attempts": 0, "successful_attempts": 0, "errors": 0,
        "full_intercepts": 0, "weakened": 0, "recharges": 0,
    }
    rows = session.scalars(select(BotSetting).where(BotSetting.key.like(COUNTRY_PREFIX + "%"))).all()
    for row in rows:
        state = _decode_country_state(row.value)
        active_id = str(state.get("active_id") or "")
        owned = state.get("owned", {}).get(active_id)
        if active_id in active_items and isinstance(owned, dict) and _as_int(owned.get("charge", 0), 0, 0) > 0:
            result["active_countries"] += 1
        stats = state.get("stats", {})
        for key in ("attempts", "successful_attempts", "errors", "full_intercepts", "weakened", "recharges"):
            result[key] += _as_int(stats.get(key, 0), 0, 0)
    return result


def country_summary(session, country_id: int):
    cfg = get_config(session)
    state = get_country_state(session, country_id)
    rows = []
    for item in cfg.get("items", []):
        owned = state.get("owned", {}).get(str(item.get("id")))
        if not isinstance(owned, dict):
            continue
        level = max(1, min(_as_int(state.get("technology", {}).get(str(item.get("id")), 1), 1, 1), int(item.get("max_level", 1))))
        cap = effective_capacity(item, level)
        charge = min(cap, _as_int(owned.get("charge", cap), cap, 0))
        state_active = str(state.get("active_id")) == str(item.get("id"))
        rows.append({
            "item": item, "level": level, "charge": charge, "capacity": cap,
            "active": state_active and bool(item.get("active")),
            "suspended": state_active and not bool(item.get("active")),
        })
    return rows, state.get("active_id")


def country_state_key(country_id: int) -> str:
    return _country_key(country_id)


def is_country_state_key(key: str) -> bool:
    return str(key).startswith(COUNTRY_PREFIX)
