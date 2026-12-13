"""Owner and player interfaces for the independent air-defense game system."""
from __future__ import annotations

from datetime import datetime
from html import escape
import math

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import ContextTypes

from config import OWNER_ID
from database.db import SessionLocal
from services.admin import is_owner
from services.game import get_context_country, get_or_create_user
from services import air_defense as airdef
from keyboards.admin import (
    air_defense_management_keyboard, air_defense_list_keyboard,
    air_defense_item_keyboard, air_defense_levels_keyboard, air_defense_global_settings_keyboard,
    air_defense_level_edit_keyboard, air_defense_upgrade_settings_keyboard,
    air_defense_delete_confirm_keyboard,
)
from keyboards.main import (
    air_defense_store_keyboard, air_defense_purchase_confirm_keyboard,
    air_defense_country_list_keyboard, air_defense_country_item_keyboard,
    air_defense_tech_keyboard,
)


def _private(query) -> bool:
    try:
        return bool(query.message and query.message.chat and query.message.chat.type == "private")
    except Exception:
        return False


def _is_active_store_panel(query, context) -> bool:
    """Accept purchase callbacks only from the currently opened private pdef store message."""
    if not _private(query) or context.user_data.get("store_nav") != "airdef_store":
        return False
    try:
        return (
            int(context.user_data.get("airdef_store_message_id", 0) or 0) == int(query.message.message_id)
            and int(context.user_data.get("airdef_store_chat_id", 0) or 0) == int(query.message.chat_id)
        )
    except (AttributeError, TypeError, ValueError):
        return False


def _owner_item_text(item: dict) -> str:
    status = "فعال" if item.get("active") else "غیرفعال"
    return "\n".join([
        f"🛡️ <b>{escape(str(item.get('name', 'پدافند')))}</b>",
        "",
        f"🔝 حداکثر سطح: <b>{int(item.get('max_level', 1) or 1)}</b>",
        f"📌 وضعیت: <b>{status}</b>",
        "",
        "برای مشاهده و ویرایش مشخصات، گزینهٔ سطح موردنظر را انتخاب کنید.",
    ])


def _owner_level_text(item: dict, level: int) -> str:
    data = (item.get("levels") or {}).get(str(level), {}) or {}
    capacity = airdef.effective_capacity(item, level)
    power_min, power_max = airdef.effective_power_range(item, level)
    lines = [f"🛡️ <b>{escape(str(item.get('name', 'پدافند')))} — سطح {level}</b>", ""]
    if int(level) == 1:
        lines.append(f"💰 قیمت خرید: <b>{float(data.get('purchase_price', 0) or 0):,.0f}</b>")
    lines.extend([
        f"🏛️ سطح مرکز فرماندهی لازم: <b>{int(data.get('hq_required', 1) or 1)}</b>",
        f"🏭 سطح زرادخانه لازم: <b>{int(data.get('arsenal_required', 1) or 1)}</b>",
        f"🔋 هزینه شارژ: <b>{float(data.get('recharge_price', 0) or 0):,.0f}</b> برای هر موشک رهگیر",
        f"🚀 ظرفیت موشک رهگیر: <b>{capacity}</b> موشک رهگیر",
        f"❌ درصد خطای این سطح: <b>{airdef.effective_error_percent(item, level)}٪</b>",
        f"🛡️ قدرت دفاعی: <b>{power_min} تا {power_max}</b>",
    ])
    return "\n".join(lines)


def _owner_upgrade_text(item: dict, level: int) -> str:
    data = (item.get("levels") or {}).get(str(level), {}) or {}
    return (
        f"🛡️ <b>{escape(str(item.get('name', 'پدافند')))} — ارتقا به سطح {level}</b>\n\n"
        f"⏳ زمان ارتقا: <b>{float(data.get('upgrade_time', 0) or 0):,.2f} ساعت</b>\n"
        f"💰 پول: <b>{float(data.get('upgrade_money', 0) or 0):,.0f}</b>\n"
        f"🔩 فلز: <b>{float(data.get('upgrade_metal', 0) or 0):,.0f}</b>\n"
        f"⛽ سوخت: <b>{float(data.get('upgrade_fuel', 0) or 0):,.0f}</b>\n"
        f"☢️ اورانیوم: <b>{float(data.get('upgrade_uranium', 0) or 0):,.2f}</b>"
    )


def _owner_global_settings_text(cfg: dict) -> str:
    cooldown = int(cfg.get("recharge_cooldown_minutes", 0) or 0)
    uranium = float(cfg.get("recharge_cooldown_uranium_per_minute", 0) or 0)
    return (
        "⚙️ <b>تنظیمات کلی پدافندها</b>\n\n"
        f"⏱️ زمان انتظار شارژ: <b>{cooldown}</b> دقیقه\n"
        f"☢️ هزینه عبور از انتظار: <b>{uranium:,.2f}</b> اورانیوم به‌ازای هر دقیقه باقی‌مانده\n\n"
        "تنظیم موردنظر را انتخاب کنید:"
    )

def _country_text(session, country) -> tuple[str, object]:
    rows, active_id = airdef.country_summary(session, country.id)
    lines = [f"🛡️ <b>پدافند کشور {escape(str(country.title))}</b>", ""]
    if not rows:
        lines.append("هنوز هیچ پدافندی خریداری نکرده‌اید.")
    for entry in rows:
        item = entry["item"]
        lines.append("━━━━━━━━━━━━━━━━━━")
        lines.append(
            f"🛡️ <b>{escape(str(item.get('name', 'پدافند')))}</b> — "
            f"{'فعال' if entry['active'] else ('متوقف توسط مالک' if entry.get('suspended') else 'غیرفعال')}\n"
            f"🔰 سطح پدافند: <b>{entry['level']}</b>\n"
            f"🚀 موشک رهگیر: <b>{entry['charge']}/{entry['capacity']}</b>"
        )
    return "\n\n".join(lines), air_defense_country_list_keyboard(rows)


def _country_item_text(session, country, item: dict) -> tuple[str, object]:
    state = airdef.get_country_state(session, country.id)
    owned = state.get("owned", {}).get(str(item.get("id")), {}) or {}
    level = airdef.get_tech_level(session, country.id, item.get("id"))
    level = max(1, min(level, int(item.get("max_level", 1) or 1)))
    capacity = airdef.effective_capacity(item, level)
    charge = min(capacity, int(owned.get("charge", capacity) or 0))
    low, high = airdef.effective_power_range(item, level)
    state_active = str(state.get("active_id")) == str(item.get("id"))
    usable = bool(item.get("active"))
    active = state_active and usable
    text = (
        f"🛡️ <b>{escape(str(item.get('name', 'پدافند')))}</b>\n\n"
        f"🔰 سطح پدافند: <b>{level}</b> از <b>{int(item.get('max_level', 1) or 1)}</b>\n"
        f"🛡️ قدرت دفاعی: <b>{low} تا {high}</b>\n"
        f"❌ درصد خطا: <b>{airdef.effective_error_percent(item, level)}٪</b>\n"
        f"🚀 موشک رهگیر آماده: <b>{charge}/{capacity}</b>\n"
        f"📌 وضعیت: <b>{'فعال' if active else ('متوقف توسط مالک' if state_active and not usable else 'غیرفعال')}</b>\n"
        f"🏷 وضعیت سامانه: <b>{'در دسترس' if usable else 'غیرفعال توسط مالک'}</b>\n"
        f"💵 هزینه شارژ: <b>{airdef.effective_recharge_price_per_unit(item, level):,.0f}</b> برای هر موشک رهگیر"
    )
    cooldown_seconds, cooldown_uranium = airdef.recharge_cooldown_status(session, state)
    if cooldown_seconds > 0:
        text += f"\n⏱️ زمان باقی‌مانده تا شارژ بعدی: <b>{math.ceil(cooldown_seconds / 60)} دقیقه</b>"
        if cooldown_uranium > 0:
            text += f"\n☢️ هزینه عبور از انتظار: <b>{cooldown_uranium:,.2f}</b> اورانیوم"
    return text, air_defense_country_item_keyboard(
        item.get("id"), active, charge < capacity and usable, usable=usable,
        bypass_uranium=(cooldown_uranium if cooldown_seconds > 0 and charge < capacity and usable else 0.0),
        cooldown_active=(cooldown_seconds > 0 and charge < capacity and usable),
    )


def _tech_text(session, country, item: dict, back_callback=None) -> tuple[str, object]:
    item_id = item.get("id")
    back_callback = back_callback or f"airdef:country_item:{item_id}"
    level = airdef.get_tech_level(session, country.id, item_id)
    level = max(1, min(level, int(item.get("max_level", 1) or 1)))
    low, high = airdef.effective_power_range(item, level)
    remaining, target = airdef.upgrade_remaining(session, country.id, item_id)
    cfg = airdef.get_config(session)
    instant_available = float(cfg.get("instant_finish_uranium_per_hour", 0) or 0) > 0
    if remaining > 0:
        construction = airdef.get_upgrade_construction(session, country.id, item_id) or {}
        payment_text = "اورانیوم" if construction.get("payment") == "uranium" else "پول، فلز و سوخت"
        text = (
            f"🛡️ <b>فناوری نظامی — {escape(str(item.get('name', 'پدافند')))}</b>\n\n"
            f"🔰 سطح فعلی: <b>{level}</b>\n"
            f"⏳ در حال ارتقا به سطح <b>{target}</b>\n"
            f"💳 روش پرداخت: <b>{payment_text}</b>\n"
            f"⌛ زمان باقی‌مانده: <b>{remaining / 60:,.0f} دقیقه</b>"
        )
        markup = air_defense_tech_keyboard(item_id, level, item.get("max_level", 1), True, instant_available, back_callback=back_callback)
    else:
        current_capacity = airdef.effective_capacity(item, level)
        text = (
            f"🛡️ <b>فناوری نظامی — {escape(str(item.get('name', 'پدافند')))}</b>\n\n"
            f"🔰 سطح فعلی: <b>{int(level)}</b>\n"
            f"🛡️ قدرت دفاعی فعلی: <b>{low} تا {high}</b>\n"
            f"❌ درصد خطا: <b>{airdef.effective_error_percent(item, level)}٪</b>\n"
            f"🚀 ظرفیت موشک رهگیر: <b>{int(current_capacity)}</b>\n"
            f"💵 هزینه شارژ هر موشک رهگیر: <b>{airdef.effective_recharge_price_per_unit(item, level):,.0f}</b>"
        )
        if level >= int(item.get("max_level", 1) or 1):
            text += "\n\n🏆 سطح این پدافند به حداکثر رسیده است."
        markup = air_defense_tech_keyboard(item_id, level, item.get("max_level", 1), back_callback=back_callback)
    return text, markup


def build_air_defense_store_catalog(session, country):
    """Build the air-defense store listing, while exposing only eligible products as buttons.

    Locked products remain visible in the message with their exact prerequisites,
    but their names are deliberately omitted from the selectable reply keyboard.
    """
    cfg = airdef.get_config(session)
    state = airdef.get_country_state(session, country.id)
    owned_ids = {str(x) for x in (state.get("owned") or {}).keys()}
    active_items = [x for x in cfg.get("items", []) if x.get("active")]
    unowned_items = [x for x in active_items if str(x.get("id")) not in owned_ids]
    name_counts = {}
    for entry in unowned_items:
        name = str(entry.get("name", "پدافند")).strip() or "پدافند"
        name_counts[name.casefold()] = name_counts.get(name.casefold(), 0) + 1

    options = {}
    detail_lines = []
    current_hq = int(getattr(country, "command_center_level", 0) or 0)
    current_arsenal = int(getattr(country, "arsenal_level", 0) or 0)
    for entry in unowned_items:
        item_id = str(entry.get("id"))
        level = 1
        level_data = (entry.get("levels") or {}).get("1", {}) or {}
        hq_required = max(1, int(level_data.get("hq_required", 1) or 1))
        arsenal_required = max(1, int(level_data.get("arsenal_required", 1) or 1))
        locked = current_hq < hq_required or current_arsenal < arsenal_required
        name = str(entry.get("name", "پدافند")).strip() or "پدافند"
        button_name = name if name_counts.get(name.casefold(), 0) == 1 else f"{name} · شناسه {item_id}"
        if not locked:
            options[button_name] = item_id
        low, high = airdef.effective_power_range(entry, level)
        status = "🔒 قفل" if locked else "✅ قابل خرید"
        detail_lines.append(
            f"🛡️ <b>{escape(name)}</b> — {status}\n"
            f"🛡️ قدرت دفاعی: <b>{low} تا {high}</b>\n"
            f"❌ درصد خطا: <b>{airdef.effective_error_percent(entry, level)}٪</b>\n"
            f"🚀 ظرفیت موشک رهگیر: <b>{airdef.effective_capacity(entry, level)}</b>\n"
            f"🏛️ سطح مرکز فرماندهی لازم: <b>{hq_required}</b>\n"
            f"🏭 سطح زرادخانه لازم: <b>{arsenal_required}</b>\n"
            f"💰 قیمت: <b>{airdef.effective_purchase_price(entry, level):,.0f}</b>"
        )

    text = "🛒 <b>فروشگاه پدافند</b>\n\n"
    if unowned_items:
        text += "پدافندهای واجد شرایط از دکمه‌های زیر قابل انتخاب‌اند. موارد قفل‌شده فقط نمایش داده می‌شوند.\n\n"
        text += "\n\n━━━━━━━━━━━━━━━━━━━━\n\n".join(detail_lines)
    return unowned_items, options, text


async def _show_owner_item(query, item):
    await query.edit_message_text(_owner_item_text(item), parse_mode="HTML", reply_markup=air_defense_item_keyboard(item))


async def _show_country(query, session, country):
    text, markup = _country_text(session, country)
    await query.edit_message_text(text, parse_mode="HTML", reply_markup=markup)


async def _show_country_item(query, session, country, item):
    text, markup = _country_item_text(session, country, item)
    await query.edit_message_text(text, parse_mode="HTML", reply_markup=markup)


async def _show_tech(query, session, country, item, context=None):
    back_callback = "airdef:tech_list" if context is not None and context.user_data.get("airdef_tech_back") == "list" else f"airdef:country_item:{item.get('id')}"
    text, markup = _tech_text(session, country, item, back_callback=back_callback)
    await query.edit_message_text(text, parse_mode="HTML", reply_markup=markup)


async def air_defense_callbacks(update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if query is None or query.from_user is None:
        return
    data = str(query.data or "")

    if data.startswith("owner:airdef_"):
        context.user_data.pop("air_defense_owner_pending", None)
        context.user_data.pop("__waiting_scope__air_defense_owner_pending", None)
        if not is_owner(query.from_user.id, OWNER_ID):
            await query.answer("⛔ این بخش فقط برای مالک است.", show_alert=True)
            return
        if not _private(query):
            await query.answer("⛔ مدیریت پدافند فقط در گفت‌وگوی خصوصی با ربات در دسترس است.", show_alert=True)
            return
        parts = data.split(":")
        action = parts[1] if len(parts) > 1 else ""
        with SessionLocal() as session:
            cfg = airdef.get_config(session)
            if action == "airdef_open":
                await query.answer()
                await query.edit_message_text(
                    "🛡️ <b>مدیریت پدافندها</b>\n\nبخش موردنظر را انتخاب کنید:",
                    parse_mode="HTML", reply_markup=air_defense_management_keyboard()
                )
                return
            if action == "airdef_noop":
                await query.answer()
                return
            if action == "airdef_global_settings":
                await query.answer()
                await query.edit_message_text(
                    _owner_global_settings_text(cfg),
                    parse_mode="HTML", reply_markup=air_defense_global_settings_keyboard()
                )
                return
            if action == "airdef_uranium":
                context.user_data["air_defense_owner_pending"] = {
                    "kind": "global_rate", "chat_id": int(query.message.chat_id),
                    "panel_message_id": int(query.message.message_id),
                }
                await query.answer()
                await query.edit_message_text(
                    f"☢️ <b>تنظیم اورانیوم تکمیل فوری پدافند</b>\n\n"
                    f"مقدار فعلی: <b>{float(cfg.get('instant_finish_uranium_per_hour', 0) or 0):,.2f}</b> اورانیوم به‌ازای هر ساعت باقی‌مانده\n\n"
                    "مقدار جدید را ارسال کنید.",
                    parse_mode="HTML", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔙 برگشت", callback_data="owner:airdef_open")]])
                )
                return
            if action in {"airdef_cooldown_minutes", "airdef_cooldown_uranium"}:
                kind = "cooldown_minutes" if action == "airdef_cooldown_minutes" else "cooldown_uranium"
                context.user_data["air_defense_owner_pending"] = {
                    "kind": kind, "chat_id": int(query.message.chat_id),
                    "panel_message_id": int(query.message.message_id),
                }
                current = cfg.get("recharge_cooldown_minutes", 0) if kind == "cooldown_minutes" else cfg.get("recharge_cooldown_uranium_per_minute", 0)
                label = "زمان انتظار شارژ (دقیقه)" if kind == "cooldown_minutes" else "هزینه اورانیوم عبور از انتظار به‌ازای هر دقیقه باقی‌مانده"
                await query.answer()
                await query.edit_message_text(
                    f"⚙️ <b>تنظیم {label}</b>\n\nمقدار فعلی: <b>{float(current or 0):g}</b>\n\nمقدار جدید را ارسال کنید. برای غیرفعال‌سازی عدد صفر بفرستید.",
                    parse_mode="HTML", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔙 برگشت", callback_data="owner:airdef_global_settings")]])
                )
                return
            if action == "airdef_add":
                context.user_data["air_defense_owner_pending"] = {
                    "kind": "new_name", "chat_id": int(query.message.chat_id),
                    "panel_message_id": int(query.message.message_id),
                }
                await query.answer()
                await query.edit_message_text(
                    "➕ <b>افزودن پدافند</b>\n\nنام پدافند جدید را ارسال کنید:",
                    parse_mode="HTML", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔙 برگشت", callback_data="owner:airdef_open")]])
                )
                return
            if action in {"airdef_list", "airdef_reorder", "airdef_reorder_finish"}:
                if not cfg.get("items"):
                    await query.answer("فعلاً هیچ پدافندی ثبت نشده است.", show_alert=True)
                    return
                if action == "airdef_reorder":
                    context.user_data["airdef_reorder_pending"] = {"first_id": None}
                    title = "🔀 <b>تغییر ترتیب پدافندها</b>\n\nابتدا پدافند اول و سپس پدافند دوم را انتخاب کنید تا جای آن‌ها عوض شود."
                    markup = air_defense_list_keyboard(cfg.get("items", []), reorder_mode=True)
                else:
                    context.user_data.pop("airdef_reorder_pending", None)
                    title = "📋 <b>لیست پدافندها</b>\n\nیک پدافند را برای مدیریت انتخاب کنید:"
                    markup = air_defense_list_keyboard(cfg.get("items", []))
                await query.answer()
                await query.edit_message_text(title, parse_mode="HTML", reply_markup=markup)
                return
            if action == "airdef_reorder_select" and len(parts) >= 3:
                pending_reorder = context.user_data.get("airdef_reorder_pending")
                if not isinstance(pending_reorder, dict):
                    await query.answer("ابتدا حالت تغییر ترتیب را باز کنید.", show_alert=True)
                    return
                selected_id = str(parts[2])
                items = list(cfg.get("items", []))
                selected_index = next((i for i, x in enumerate(items) if str(x.get("id")) == selected_id), None)
                if selected_index is None:
                    await query.answer("پدافند پیدا نشد.", show_alert=True)
                    return
                first_id = pending_reorder.get("first_id")
                if not first_id:
                    pending_reorder["first_id"] = selected_id
                    context.user_data["airdef_reorder_pending"] = pending_reorder
                    selected_item = items[selected_index]
                    await query.answer("✅ پدافند اول انتخاب شد؛ پدافند دوم را انتخاب کنید.")
                    await query.edit_message_text(
                        "🔀 <b>جابه‌جایی ترتیب پدافندها</b>\n\n"
                        f"پدافند اول: <b>{escape(str(selected_item.get('name', 'پدافند')))}</b>\n"
                        "اکنون پدافند دوم را انتخاب کنید.",
                        parse_mode="HTML",
                        reply_markup=air_defense_list_keyboard(items, reorder_mode=True, first_selected=selected_id),
                    )
                    return
                first_index = next((i for i, x in enumerate(items) if str(x.get("id")) == str(first_id)), None)
                if first_index is None:
                    context.user_data.pop("airdef_reorder_pending", None)
                    await query.answer("ترتیب قبلی معتبر نیست؛ دوباره شروع کنید.", show_alert=True)
                    return
                if first_index == selected_index:
                    pending_reorder["first_id"] = None
                    context.user_data["airdef_reorder_pending"] = pending_reorder
                    await query.answer("انتخاب اول پاک شد؛ پدافند دیگری را انتخاب کنید.")
                    await query.edit_message_text(
                        "🔀 <b>جابه‌جایی ترتیب پدافندها</b>\n\nپدافند اول پاک شد. پدافند اول را دوباره انتخاب کنید.",
                        parse_mode="HTML", reply_markup=air_defense_list_keyboard(items, reorder_mode=True),
                    )
                    return
                items[first_index], items[selected_index] = items[selected_index], items[first_index]
                cfg["items"] = items
                airdef.save_config(session, cfg)
                session.commit()
                context.user_data["airdef_reorder_pending"] = {"first_id": None}
                cfg = airdef.get_config(session)
                await query.answer("✅ ترتیب پدافندها تغییر کرد؛ ترتیب فروشگاه نیز به‌روزرسانی شد.", show_alert=True)
                await query.edit_message_text(
                    "🔀 <b>تغییر ترتیب پدافندها</b>\n\nترتیب ذخیره شد. برای جابه‌جایی بعدی، دو پدافند را انتخاب کنید.",
                    parse_mode="HTML", reply_markup=air_defense_list_keyboard(cfg.get("items", []), reorder_mode=True)
                )
                return
            if action == "airdef_item" and len(parts) >= 3:
                context.user_data.pop("airdef_reorder_pending", None)
                item = airdef.get_item(cfg, parts[2])
                if not item:
                    await query.answer("❌ پدافند پیدا نشد.", show_alert=True)
                    return
                await query.answer()
                await _show_owner_item(query, item)
                return
            if action == "airdef_levels" and len(parts) >= 3:
                item = airdef.get_item(cfg, parts[2])
                if not item:
                    await query.answer("❌ پدافند پیدا نشد.", show_alert=True)
                    return
                await query.answer()
                await query.edit_message_text(
                    f"📊 <b>ساختار پدافند {escape(str(item.get('name', 'پدافند')))}</b>\n\nسطح موردنظر را انتخاب کنید:",
                    parse_mode="HTML", reply_markup=air_defense_levels_keyboard(item["id"], item["max_level"])
                )
                return
            if action == "airdef_level" and len(parts) >= 4:
                item = airdef.get_item(cfg, parts[2])
                level = int(parts[3])
                if not item or level < 1 or level > int(item.get("max_level", 1)):
                    await query.answer("❌ سطح یا پدافند پیدا نشد.", show_alert=True)
                    return
                await query.answer()
                await query.edit_message_text(
                    _owner_level_text(item, level), parse_mode="HTML",
                    reply_markup=air_defense_level_edit_keyboard(item["id"], level)
                )
                return
            if action == "airdef_upgrade_settings" and len(parts) >= 4:
                item = airdef.get_item(cfg, parts[2])
                level = int(parts[3])
                if not item or level < 1 or level > int(item.get("max_level", 1)):
                    await query.answer("❌ اطلاعات سطح پیدا نشد.", show_alert=True)
                    return
                if level < 2:
                    await query.answer("سطح ۱ پایه است و تنظیمات ارتقا ندارد.", show_alert=True)
                    return
                await query.answer()
                await query.edit_message_text(
                    _owner_upgrade_text(item, level),
                    parse_mode="HTML", reply_markup=air_defense_upgrade_settings_keyboard(item["id"], level)
                )
                return
            if action == "airdef_edit" and len(parts) >= 4:
                iid, field = parts[2], parts[3]
                item = airdef.get_item(cfg, iid)
                fields = {"name", "max_level"}
                if not item or field not in fields:
                    await query.answer("❌ تنظیم موردنظر پیدا نشد.", show_alert=True)
                    return
                labels = {"name": "نام پدافند", "max_level": "حداکثر سطح"}
                context.user_data["air_defense_owner_pending"] = {
                    "kind": "edit_item", "item_id": int(iid), "field": field,
                    "chat_id": int(query.message.chat_id), "panel_message_id": int(query.message.message_id),
                }
                await query.answer()
                current = item.get(field, "")
                await query.edit_message_text(
                    f"✏️ <b>ویرایش {labels[field]}</b>\n\nمقدار فعلی: <b>{escape(str(current))}</b>\n\nمقدار جدید را ارسال کنید:",
                    parse_mode="HTML", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔙 برگشت", callback_data=f"owner:airdef_item:{iid}")]])
                )
                return
            if action == "airdef_level_edit" and len(parts) >= 5:
                iid, level, field = parts[2], int(parts[3]), parts[4]
                item = airdef.get_item(cfg, iid)
                level_fields = {"hq_required", "arsenal_required", "purchase_price", "recharge_price", "error_percent", "power_min", "power_max", "charge_capacity", "upgrade_time", "upgrade_money", "upgrade_metal", "upgrade_fuel", "upgrade_uranium"}
                upgrade_fields = {"upgrade_time", "upgrade_money", "upgrade_metal", "upgrade_fuel", "upgrade_uranium"}
                if (not item or level < 1 or level > int(item.get("max_level", 1)) or field not in level_fields
                        or (level != 1 and field == "purchase_price")
                        or (level == 1 and field in upgrade_fields)):
                    await query.answer("❌ تنظیم سطح پیدا نشد.", show_alert=True)
                    return
                context.user_data["air_defense_owner_pending"] = {
                    "kind": "edit_level", "item_id": int(iid), "level": level, "field": field,
                    "chat_id": int(query.message.chat_id), "panel_message_id": int(query.message.message_id),
                }
                data_level = (item.get("levels") or {}).get(str(level), {}) or {}
                labels = {
                    "hq_required": "سطح مرکز فرماندهی لازم", "arsenal_required": "سطح زرادخانه لازم", "purchase_price": "قیمت",
                    "recharge_price": "هزینه شارژ هر موشک رهگیر",
                    "error_percent": "درصد خطای این سطح از ۰ تا ۱۰۰",
                    "power_min": "حداقل قدرت دفاعی", "power_max": "حداکثر قدرت دفاعی",
                    "charge_capacity": "ظرفیت موشک رهگیر", "upgrade_time": "زمان ارتقا به این سطح بر حسب ساعت",
                    "upgrade_money": "هزینه ارتقا با پول", "upgrade_metal": "هزینه ارتقا با فلز",
                    "upgrade_fuel": "هزینه ارتقا با سوخت", "upgrade_uranium": "هزینه ارتقا با اورانیوم",
                }
                await query.answer()
                back_callback = (f"owner:airdef_upgrade_settings:{iid}:{level}"
                                 if field in upgrade_fields else f"owner:airdef_level:{iid}:{level}")
                await query.edit_message_text(
                    f"✏️ <b>{labels[field]}</b>\n\nمقدار فعلی: <b>{escape(str(data_level.get(field, 0)))}</b>\n\nمقدار جدید را ارسال کنید:",
                    parse_mode="HTML", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔙 برگشت", callback_data=back_callback)]])
                )
                return
            if action == "airdef_toggle" and len(parts) >= 3:
                item = airdef.get_item(cfg, parts[2])
                if not item:
                    await query.answer("❌ پدافند پیدا نشد.", show_alert=True)
                    return
                airdef.save_item(session, item["id"], {"active": not bool(item.get("active"))})
                session.commit()
                item = airdef.get_item(airdef.get_config(session), parts[2])
                await query.answer("✅ وضعیت پدافند تغییر کرد.", show_alert=True)
                await _show_owner_item(query, item)
                return
            if action == "airdef_delete" and len(parts) >= 3:
                item = airdef.get_item(cfg, parts[2])
                if not item:
                    await query.answer("❌ پدافند پیدا نشد.", show_alert=True)
                    return
                await query.answer()
                await query.edit_message_text(
                    f"⚠️ <b>حذف کامل پدافند</b>\n\nآیا از حذف «{escape(str(item.get('name', 'پدافند')))}» مطمئن هستید؟\n\nمالکیت و سطح ثبت‌شده این پدافند از کشورها حذف می‌شود؛ سوابق تاریخی رهگیری حفظ خواهد شد.",
                    parse_mode="HTML", reply_markup=air_defense_delete_confirm_keyboard(item["id"])
                )
                return
            if action == "airdef_delete_confirm" and len(parts) >= 3:
                deleted = airdef.delete_item(session, parts[2])
                session.commit()
                if not deleted:
                    await query.answer("❌ پدافند پیدا نشد.", show_alert=True)
                    return
                await query.answer("✅ پدافند حذف شد.", show_alert=True)
                await query.edit_message_text("🛡️ <b>مدیریت پدافندها</b>\n\nبخش موردنظر را انتخاب کنید:", parse_mode="HTML", reply_markup=air_defense_management_keyboard())
                return
        return

    if not data.startswith("airdef:"):
        return
    if not _private(query):
        await query.answer("⛔ خرید و مدیریت پدافند فقط در گفت‌وگوی خصوصی با ربات امکان‌پذیر است.", show_alert=True)
        return

    action_parts = data.split(":")
    action = action_parts[1] if len(action_parts) > 1 else ""
    with SessionLocal() as session:
        user = get_or_create_user(session, query.from_user)
        country = get_context_country(session, user, query.message.chat_id if query.message else None)

        if action == "noop":
            await query.answer()
            return

        if action == "store":
            if country is None:
                await query.answer("❌ ابتدا کشور پیش‌فرض خود را انتخاب کنید.", show_alert=True)
                return
            cfg = airdef.get_config(session)
            active_items = [x for x in cfg.get("items", []) if x.get("active")]
            if not active_items:
                await query.answer()
                try:
                    await query.message.delete()
                except Exception:
                    pass
                await context.bot.send_message(
                    chat_id=int(query.message.chat_id),
                    text="🛡️ فعلاً پدافند فعالی برای خرید وجود ندارد.",
                    reply_markup=__import__("keyboards.main", fromlist=["store_command_keyboard"]).store_command_keyboard(),
                )
                context.user_data["store_nav"] = "store"
                context.user_data.pop("airdef_store_options", None)
                context.user_data.pop("airdef_store_message_id", None)
                context.user_data.pop("airdef_store_chat_id", None)
                context.user_data["__waiting_scope__store_nav"] = int(query.message.chat_id)
                return
            unowned_items, options, store_text = build_air_defense_store_catalog(session, country)
            if not unowned_items:
                text = "🛡️ تمام پدافندهای فعال فروشگاه را قبلاً خریداری کرده‌اید."
                await query.answer()
                try:
                    await query.message.delete()
                except Exception:
                    pass
                await context.bot.send_message(
                    chat_id=int(query.message.chat_id), text=text,
                    reply_markup=__import__("keyboards.main", fromlist=["store_command_keyboard"]).store_command_keyboard(),
                )
                context.user_data["store_nav"] = "store"
                context.user_data.pop("airdef_store_options", None)
                context.user_data.pop("airdef_store_message_id", None)
                context.user_data.pop("airdef_store_chat_id", None)
                return
            from keyboards.main import air_defense_store_reply_keyboard
            await query.answer()
            try:
                await query.message.delete()
            except Exception:
                pass
            sent = await context.bot.send_message(
                chat_id=int(query.message.chat_id),
                text=store_text,
                parse_mode="HTML", reply_markup=air_defense_store_reply_keyboard(list(options.keys())),
            )
            context.user_data["store_nav"] = "airdef_store"
            context.user_data["airdef_store_options"] = options
            context.user_data["airdef_store_message_id"] = int(sent.message_id)
            context.user_data["airdef_store_chat_id"] = int(sent.chat_id)
            context.user_data["__waiting_scope__store_nav"] = int(query.message.chat_id)
            return

        if action == "store_back":
            context.user_data["store_nav"] = "store"
            context.user_data.pop("airdef_store_message_id", None)
            context.user_data.pop("airdef_store_chat_id", None)
            context.user_data["__waiting_scope__store_nav"] = int(query.message.chat_id)
            await query.answer()
            await query.edit_message_text("🏪 خرید پدافند بسته شد. برای انتخاب محصول دیگر از دکمه‌های فروشگاه استفاده کنید.", parse_mode="HTML", reply_markup=None)
            return

        if action == "buy" and len(action_parts) >= 3:
            if not _is_active_store_panel(query, context):
                await query.answer("خرید پدافند فقط از صفحه فعال فروشگاه پدافند امکان‌پذیر است.", show_alert=True)
                return
            if country is None:
                await query.answer("❌ کشور پیش‌فرضی ندارید.", show_alert=True)
                return
            item = airdef.get_item(session, action_parts[2])
            if not item or not item.get("active"):
                await query.answer("🔒 این پدافند دیگر در فروشگاه موجود نیست.", show_alert=True)
                return
            owned = airdef.get_owned_item(session, country.id, item["id"])
            if owned:
                await query.answer("این پدافند را قبلاً خریده‌اید. از پنل پدافند کشور آن را مدیریت کنید.", show_alert=True)
                return
            level = 1  # one-time purchase is always priced at the base level
            level_data = (item.get("levels") or {}).get(str(level), {}) or {}
            hq_required = int(level_data.get("hq_required", 1) or 1)
            arsenal_required = int(level_data.get("arsenal_required", 1) or 1)
            if int(getattr(country, "command_center_level", 0) or 0) < hq_required:
                await query.answer(f"🔒 سطح مرکز فرماندهی لازم: {hq_required}", show_alert=True)
                return
            if int(getattr(country, "arsenal_level", 0) or 0) < arsenal_required:
                await query.answer(f"🔒 سطح زرادخانه لازم: {arsenal_required}", show_alert=True)
                return
            price = airdef.effective_purchase_price(item, level)
            await query.answer()
            await query.edit_message_text(
                f"🛡️ <b>تأیید خرید پدافند</b>\n\n"
                f"نام: <b>{escape(str(item.get('name', 'پدافند')))}</b>\n"
                f"سطح پدافند: <b>{level}</b>\n"
                f"🛡️ قدرت دفاعی: <b>{airdef.effective_power_range(item, level)[0]} تا {airdef.effective_power_range(item, level)[1]}</b>\n"
                f"❌ درصد خطا: <b>{airdef.effective_error_percent(item, level)}٪</b>\n"
                f"🏛️ مرکز فرماندهی لازم: <b>{int((item.get('levels') or {}).get(str(level), {}).get('hq_required', 1) or 1)}</b>\n"
                f"🏭 زرادخانه لازم: <b>{int((item.get('levels') or {}).get(str(level), {}).get('arsenal_required', 1) or 1)}</b>\n"
                f"🔋 هزینه شارژ هر موشک رهگیر: <b>{airdef.effective_recharge_price_per_unit(item, level):,.0f}</b>\n"
                f"💰 قیمت خرید: <b>{price:,.0f}</b>\n\nآیا خرید را تأیید می‌کنید؟",
                parse_mode="HTML", reply_markup=air_defense_purchase_confirm_keyboard(item["id"])
            )
            return

        if action == "confirm_buy" and len(action_parts) >= 3:
            if not _is_active_store_panel(query, context):
                await query.answer("خرید پدافند فقط از صفحه فعال فروشگاه پدافند امکان‌پذیر است.", show_alert=True)
                return
            if country is None:
                await query.answer("❌ کشور پیش‌فرضی ندارید.", show_alert=True)
                return
            ok, result = airdef.purchase_item(session, country, action_parts[2])
            if not ok:
                if isinstance(result, dict) and result.get("reason") == "MONEY":
                    await query.answer(f"❌ پول کافی نیست. قیمت: {result['price']:,.0f} | موجودی: {result['balance']:,.0f}", show_alert=True)
                elif isinstance(result, dict) and result.get("reason") == "HQ":
                    await query.answer(f"🔒 سطح مرکز فرماندهی لازم: {result['required']}", show_alert=True)
                elif isinstance(result, dict) and result.get("reason") == "ARSENAL":
                    await query.answer(f"🔒 سطح زرادخانه لازم: {result['required']}", show_alert=True)
                elif result == "OWNED":
                    await query.answer("این پدافند را قبلاً خریده‌اید.", show_alert=True)
                else:
                    await query.answer("❌ خرید پدافند انجام نشد.", show_alert=True)
                return
            session.commit()
            item = result["item"]
            level = int(result.get("level", 1) or 1)
            capacity = airdef.effective_capacity(item, level)
            low, high = airdef.effective_power_range(item, level)
            level_data = (item.get("levels") or {}).get(str(level), {}) or {}
            await query.answer("✅ پدافند خریداری شد.", show_alert=True)
            await query.edit_message_text(
                f"✅ <b>پدافند خریداری شد</b>\n\n"
                f"🛡️ نام: <b>{escape(str(item.get('name', 'پدافند')))}</b>\n"
                f"🔰 سطح پدافند: <b>{level}</b>\n"
                f"🛡️ قدرت دفاعی: <b>{low} تا {high}</b>\n"
                f"❌ درصد خطا: <b>{airdef.effective_error_percent(item, level)}٪</b>\n"
                f"🚀 موشک رهگیر: <b>{result['charge']}/{capacity}</b>\n"
                f"🔋 هزینه شارژ هر موشک رهگیر: <b>{airdef.effective_recharge_price_per_unit(item, level):,.0f}</b>\n"
                f"🏛️ مرکز فرماندهی لازم: <b>{int(level_data.get('hq_required', 1) or 1)}</b>\n"
                f"🏭 زرادخانه لازم: <b>{int(level_data.get('arsenal_required', 1) or 1)}</b>\n"
                f"💰 قیمت خرید: <b>{airdef.effective_purchase_price(item, level):,.0f}</b>",
                parse_mode="HTML", reply_markup=InlineKeyboardMarkup([])
            )
            # Keep the air-defense store open, but remove every product already
            # owned by this country from the ReplyKeyboard.
            from keyboards.main import air_defense_store_reply_keyboard, store_command_keyboard
            remaining_items, options, store_text = build_air_defense_store_catalog(session, country)
            context.user_data.pop("airdef_store_message_id", None)
            context.user_data.pop("airdef_store_chat_id", None)
            context.user_data["__waiting_scope__store_nav"] = int(query.message.chat_id)
            if remaining_items:
                context.user_data["store_nav"] = "airdef_store"
                context.user_data["airdef_store_options"] = options
                keyboard = air_defense_store_reply_keyboard(list(options.keys()))
                next_text = "✅ خرید ثبت شد.\n\n" + store_text
            else:
                context.user_data["store_nav"] = "store"
                context.user_data.pop("airdef_store_options", None)
                keyboard = store_command_keyboard()
                next_text = "✅ خرید ثبت شد.\n🛒 همه پدافندهای فعال فروشگاه را تهیه کرده‌اید."
            sent = await context.bot.send_message(
                chat_id=int(query.message.chat_id), text=next_text,
                parse_mode="HTML" if remaining_items else None, reply_markup=keyboard,
            )
            if remaining_items:
                context.user_data["airdef_store_message_id"] = int(sent.message_id)
                context.user_data["airdef_store_chat_id"] = int(sent.chat_id)
            return

        if action == "country":
            if country is None:
                await query.answer("❌ کشور پیش‌فرضی ندارید.", show_alert=True)
                return
            country_rows, _ = airdef.country_summary(session, country.id)
            if not country_rows:
                await query.answer("🛡️ شما هیچ پدافندی ندارید.", show_alert=True)
                return
            await query.answer()
            await _show_country(query, session, country)
            return

        if action == "country_back":
            if country is None:
                await query.answer("❌ کشور پیش‌فرضی انتخاب نشده است.", show_alert=True)
                return
            # The country-defense control now lives inside Arsenal. Back from
            # its inline panel therefore restores the exact Arsenal screen.
            from services.economy import get_arsenal_config
            from services.game import (
                arsenal_info, can_upgrade_arsenal,
                arsenal_instant_finish_uranium_cost, construction_label,
            )
            from keyboards.main import arsenal_keyboard
            cfg = get_arsenal_config(session)
            level = int(getattr(country, "arsenal_level", 0) or 0)
            next_level = (cfg.get("levels") or {}).get(level + 1, {}) or {}
            status = construction_label(country, "arsenal")
            await query.answer()
            await query.edit_message_text(
                arsenal_info(country, cfg), parse_mode="HTML",
                reply_markup=arsenal_keyboard(
                    level == 0, can_upgrade_arsenal(country, cfg)[0],
                    float((cfg.get("build_cost") or {}).get("uranium", 0) or 0) > 0,
                    float(next_level.get("uranium", 0) or 0) > 0,
                    construction_text=status,
                    finish_uranium_cost=arsenal_instant_finish_uranium_cost(country, cfg),
                ),
            )
            return

        if action == "country_item" and len(action_parts) >= 3:
            if country is None:
                await query.answer("❌ کشور پیش‌فرضی ندارید.", show_alert=True)
                return
            item = airdef.get_item(session, action_parts[2])
            if not item or not airdef.get_owned_item(session, country.id, item["id"]):
                await query.answer("❌ این پدافند در مالکیت کشور شما نیست.", show_alert=True)
                return
            await query.answer()
            await _show_country_item(query, session, country, item)
            return

        if action == "activate" and len(action_parts) >= 3:
            if country is None:
                await query.answer("❌ کشور پیش‌فرضی ندارید.", show_alert=True)
                return
            item = airdef.get_item(session, action_parts[2])
            state = airdef.get_country_state(session, country.id)
            if not item or not item.get("active") or str(action_parts[2]) not in state.get("owned", {}):
                await query.answer("❌ این پدافند قابل فعال‌سازی نیست.", show_alert=True)
                return
            current = state.get("active_id")
            await query.answer()
            if current and str(current) != str(action_parts[2]):
                current_item = airdef.get_item(session, current)
                current_name = current_item.get("name", "پدافند قبلی") if current_item else "پدافند قبلی"
                await query.edit_message_text(
                    f"⚠️ <b>تغییر پدافند فعال</b>\n\nبا فعال‌سازی «{escape(str(item.get('name')))}»، پدافند «{escape(str(current_name))}» غیرفعال می‌شود. شارژ باقی‌مانده آن حفظ خواهد شد.\n\nادامه می‌دهید؟",
                    parse_mode="HTML", reply_markup=InlineKeyboardMarkup([
                        [InlineKeyboardButton("✅ بله، فعال شود", callback_data=f"airdef:activate_confirm:{item['id']}")],
                        [InlineKeyboardButton("🔙 برگشت", callback_data=f"airdef:country_item:{item['id']}")],
                    ])
                )
            else:
                ok, _ = airdef.activate_item(session, country.id, item["id"])
                session.commit()
                await query.answer("✅ پدافند فعال شد.", show_alert=True)
                await _show_country_item(query, session, country, item)
            return

        if action == "activate_confirm" and len(action_parts) >= 3:
            if country is None:
                await query.answer("❌ کشور پیش‌فرضی ندارید.", show_alert=True)
                return
            item = airdef.get_item(session, action_parts[2])
            ok, reason = airdef.activate_item(session, country.id, action_parts[2])
            if not ok or not item:
                await query.answer("❌ فعال‌سازی پدافند انجام نشد.", show_alert=True)
                return
            session.commit()
            await query.answer("✅ پدافند فعال شد؛ پدافند قبلی غیرفعال شد.", show_alert=True)
            await _show_country_item(query, session, country, item)
            return

        if action == "deactivate" and len(action_parts) >= 3:
            if country is None:
                await query.answer("❌ کشور پیش‌فرضی ندارید.", show_alert=True)
                return
            changed = airdef.deactivate_item(session, country.id, action_parts[2])
            session.commit()
            await query.answer("✅ پدافند غیرفعال شد." if changed else "این پدافند فعال نبود.", show_alert=True)
            item = airdef.get_item(session, action_parts[2])
            if item:
                await _show_country_item(query, session, country, item)
            else:
                await _show_country(query, session, country)
            return

        if action == "recharge" and len(action_parts) >= 3:
            if country is None:
                await query.answer("❌ کشور پیش‌فرضی ندارید.", show_alert=True)
                return
            item = airdef.get_item(session, action_parts[2])
            owned = airdef.get_owned_item(session, country.id, action_parts[2])
            if not item or not owned:
                await query.answer("❌ پدافند در مالکیت شما نیست.", show_alert=True)
                return
            level = airdef.get_tech_level(session, country.id, action_parts[2])
            cap = airdef.effective_capacity(item, level)
            charge = min(cap, int(owned.get("charge", cap) or 0))
            if charge >= cap:
                await query.answer("🔋 شارژ پدافند کامل است.", show_alert=True)
                return
            if not item.get("active"):
                await query.answer("🔒 این پدافند توسط مالک غیرفعال شده و قابل شارژ نیست.", show_alert=True)
                return
            units_to_restore = max(0, cap - charge)
            unit_price = airdef.effective_recharge_price_per_unit(item, level)
            price = unit_price * units_to_restore
            state = airdef.get_country_state(session, country.id)
            cooldown_seconds, bypass_uranium = airdef.recharge_cooldown_status(session, state)
            if cooldown_seconds > 0:
                await query.answer()
                remain_min = math.ceil(cooldown_seconds / 60)
                rows = []
                if bypass_uranium > 0:
                    rows.append([InlineKeyboardButton("☢️ عبور از انتظار", callback_data=f"airdef:recharge_skip_confirm:{action_parts[2]}", style="success")])
                rows.append([InlineKeyboardButton("🔙 برگشت", callback_data=f"airdef:country_item:{action_parts[2]}")])
                await query.edit_message_text(
                    f"⏳ <b>هنوز امکان شارژ مجدد وجود ندارد</b>\n\n"
                    f"زمان باقی‌مانده: <b>{remain_min} دقیقه</b>\n"
                    f"هزینه شارژ پولی پس از پایان انتظار: <b>{price:,.0f}</b>\n"
                    + (f"هزینه عبور با اورانیوم: <b>{bypass_uranium:,.2f}</b>" if bypass_uranium > 0 else "عبور فوری با اورانیوم در حال حاضر غیرفعال است."),
                    parse_mode="HTML", reply_markup=InlineKeyboardMarkup(rows)
                )
                return
            ok, result = airdef.recharge_item(session, country, action_parts[2], skip_cooldown=False)
            if not ok:
                if isinstance(result, dict) and result.get("reason") == "MONEY":
                    await query.answer(f"❌ پول کافی نیست. هزینه: {result['price']:,.0f} | موجودی: {result['balance']:,.0f}", show_alert=True)
                elif result == "FULL":
                    await query.answer("شارژ پدافند کامل است.", show_alert=True)
                else:
                    await query.answer("❌ شارژ پدافند انجام نشد.", show_alert=True)
                return
            session.commit()
            await query.answer("✅ پدافند شارژ شد.", show_alert=True)
            await _show_country_item(query, session, country, item)
            return

        if action in {"recharge_confirm", "recharge_skip_confirm"} and len(action_parts) >= 3:
            if country is None:
                await query.answer("❌ کشور پیش‌فرضی ندارید.", show_alert=True)
                return
            item_id = action_parts[2]
            if action == "recharge_skip_confirm":
                ok, result = airdef.bypass_recharge_cooldown(session, country, item_id)
                if not ok:
                    if isinstance(result, dict) and result.get("reason") == "URANIUM":
                        await query.answer(f"☢️ اورانیوم کافی نیست. نیاز: {result['uranium_cost']:,.2f} | موجودی: {result['balance']:,.2f}", show_alert=True)
                    elif result == "COOLDOWN_BYPASS_DISABLED":
                        await query.answer("عبور از زمان انتظار با اورانیوم توسط اونر فعال نشده است.", show_alert=True)
                    elif result == "NO_COOLDOWN":
                        await query.answer("زمان انتظار شارژ به پایان رسیده است؛ از دکمه شارژ مجدد استفاده کنید.", show_alert=True)
                    else:
                        await query.answer("❌ عبور از انتظار انجام نشد.", show_alert=True)
                    return
                session.commit()
                item = airdef.get_item(session, item_id)
                cost = float(result.get("bypass_uranium", 0) or 0)
                await query.answer(f"✅ زمان انتظار حذف شد؛ هزینه: {cost:,.2f} اورانیوم. اکنون می‌توانید شارژ مجدد را بزنید.", show_alert=True)
                if item:
                    await _show_country_item(query, session, country, item)
                return

            ok, result = airdef.recharge_item(session, country, item_id, skip_cooldown=False)
            if not ok:
                if isinstance(result, dict) and result.get("reason") == "MONEY":
                    await query.answer(f"❌ پول کافی نیست. هزینه: {result['price']:,.0f} | موجودی: {result['balance']:,.0f}", show_alert=True)
                elif isinstance(result, dict) and result.get("reason") == "COOLDOWN":
                    await query.answer(f"⏳ هنوز {math.ceil(result['remaining_seconds']/60)} دقیقه تا شارژ باقی مانده است.", show_alert=True)
                elif result == "FULL":
                    await query.answer("شارژ پدافند کامل است.", show_alert=True)
                elif result == "DISABLED":
                    await query.answer("🔒 این پدافند توسط مالک غیرفعال شده است.", show_alert=True)
                else:
                    await query.answer("❌ شارژ پدافند انجام نشد.", show_alert=True)
                return
            session.commit()
            item = airdef.get_item(session, item_id)
            await query.answer("✅ پدافند شارژ شد.", show_alert=True)
            await _show_country_item(query, session, country, item)
            return

        if action == "tech_list":
            context.user_data["airdef_tech_back"] = "list"
            cfg = airdef.get_config(session)
            items = [x for x in cfg.get("items", []) if x.get("active")]
            if not items:
                await query.answer("فعلاً سطح پدافند برای ارتقا در دسترس نیست.", show_alert=True)
                return
            rows = []
            current_row = []
            for item in items:
                current_row.append(InlineKeyboardButton(
                    str(item.get('name', 'پدافند')),
                    callback_data=f"airdef:tech:{item.get('id')}", style="primary"
                ))
                if len(current_row) == 3:
                    rows.append(current_row)
                    current_row = []
            if current_row:
                rows.append(current_row)
            rows.append([InlineKeyboardButton("🔙 برگشت", callback_data="hq_technology")])
            await query.answer()
            await query.edit_message_text("🛡️ <b>ارتقای سطح پدافندها</b>\n\nپدافند موردنظر را برای مشاهده و ارتقای سطح انتخاب کنید:", parse_mode="HTML", reply_markup=InlineKeyboardMarkup(rows))
            return

        if action == "tech_country" and len(action_parts) >= 3:
            context.user_data["airdef_tech_back"] = "country"
            action = "tech"
        if action == "tech" and len(action_parts) >= 3:
            if country is None:
                await query.answer("❌ کشور پیش‌فرضی ندارید.", show_alert=True)
                return
            item = airdef.get_item(session, action_parts[2])
            if not item or not item.get("active"):
                await query.answer("❌ این پدافند در حال حاضر فعال نیست.", show_alert=True)
                return
            done, _ = airdef.finalize_upgrade(session, country.id, item["id"])
            if done:
                session.commit()
            await query.answer()
            await _show_tech(query, session, country, item, context=context)
            return

        if action == "upgrade" and len(action_parts) >= 5:
            if country is None:
                await query.answer("❌ کشور پیش‌فرضی ندارید.", show_alert=True)
                return
            item_id, target_level, payment = action_parts[2], int(action_parts[3]), action_parts[4]
            item = airdef.get_item(session, item_id)
            if not item:
                await query.answer("❌ پدافند پیدا نشد.", show_alert=True)
                return
            current_level = airdef.get_tech_level(session, country.id, item_id)
            if target_level != current_level + 1 or target_level > int(item.get("max_level", 1) or 1):
                await query.answer("❌ این سطح ارتقا معتبر نیست.", show_alert=True)
                return
            remaining, _ = airdef.upgrade_remaining(session, country.id, item_id)
            if remaining > 0:
                await query.answer("⏳ ارتقای این پدافند در حال انجام است.", show_alert=True)
                await _show_tech(query, session, country, item, context=context)
                return
            next_data = (item.get("levels") or {}).get(str(target_level), {}) or {}
            low, high = airdef.effective_power_range(item, target_level)
            hq_required = int(next_data.get("hq_required", 1) or 1)
            arsenal_required = int(next_data.get("arsenal_required", 1) or 1)
            hq_ok = int(getattr(country, "command_center_level", 0) or 0) >= hq_required
            arsenal_ok = int(getattr(country, "arsenal_level", 0) or 0) >= arsenal_required
            if payment == "uranium":
                costs = f"☢️ اورانیوم: <b>{float(next_data.get('upgrade_uranium', 0) or 0):,.2f}</b>"
            else:
                costs = "\n".join([
                    f"💰 پول: <b>{float(next_data.get('upgrade_money', 0) or 0):,.0f}</b>",
                    f"🔩 فلز: <b>{float(next_data.get('upgrade_metal', 0) or 0):,.0f}</b>",
                    f"⛽ سوخت: <b>{float(next_data.get('upgrade_fuel', 0) or 0):,.0f}</b>",
                ])
            text = (
                f"⬆️ <b>پیش‌نمایش ارتقای {escape(str(item.get('name', 'پدافند')))} به سطح {target_level}</b>\n\n"
                f"🛡️ قدرت دفاعی سطح بعد: <b>{low} تا {high}</b>\n"
                f"❌ درصد خطا: <b>{airdef.effective_error_percent(item, target_level)}٪</b>\n"
                f"🚀 ظرفیت موشک رهگیر: <b>{airdef.effective_capacity(item, target_level)}</b>\n"
                f"⏳ زمان ارتقا: <b>{float(next_data.get('upgrade_time', 0) or 0):,.2f} ساعت</b>\n"
                f"💳 روش پرداخت: <b>{'اورانیوم' if payment == 'uranium' else 'پول، فلز و سوخت'}</b>\n"
                f"🏛️ سطح مرکز فرماندهی لازم: <b>{hq_required}</b> {'✅' if hq_ok else '❌'}\n"
                f"🏭 سطح زرادخانه لازم: <b>{arsenal_required}</b> {'✅' if arsenal_ok else '❌'}\n\n"
                f"💳 <b>هزینه ارتقا:</b>\n{costs}"
            )
            rows = []
            if hq_ok and arsenal_ok:
                rows.append([InlineKeyboardButton("✅ تأیید ارتقا", callback_data=f"airdef:upgrade_confirm:{item_id}:{target_level}:{payment}", style="success")])
            else:
                text += "\n\n🔒 برای ارتقا ابتدا سطح مرکز فرماندهی و زرادخانه را به مقدار لازم برسانید."
            rows.append([InlineKeyboardButton("❌ لغو", callback_data=f"airdef:tech:{item_id}", style="danger")])
            await query.answer()
            await query.edit_message_text(text, parse_mode="HTML", reply_markup=InlineKeyboardMarkup(rows))
            return

        if action == "upgrade_confirm" and len(action_parts) >= 5:
            if country is None:
                await query.answer("❌ کشور پیش‌فرضی ندارید.", show_alert=True)
                return
            item_id, target_level, payment = action_parts[2], int(action_parts[3]), action_parts[4]
            item = airdef.get_item(session, item_id)
            if not item:
                await query.answer("❌ پدافند پیدا نشد.", show_alert=True)
                return
            ok, result = airdef.start_upgrade(session, country, item_id, target_level, payment)
            if not ok:
                if result == "NO_TEAM":
                    await query.answer("⛔ تمام تیم‌های ساخت‌وساز شما مشغول هستند.", show_alert=True)
                elif result == "IN_PROGRESS":
                    await query.answer("⏳ ارتقای این پدافند در حال انجام است.", show_alert=True)
                elif isinstance(result, dict) and result.get("reason") == "HQ":
                    await query.answer(f"🔒 سطح مرکز فرماندهی لازم: {result['required']}", show_alert=True)
                elif isinstance(result, dict) and result.get("reason") == "ARSENAL":
                    await query.answer(f"🔒 سطح زرادخانه لازم: {result['required']}", show_alert=True)
                elif isinstance(result, dict):
                    labels = {"money": "پول", "metal": "فلز", "fuel": "سوخت", "uranium": "اورانیوم"}
                    detail = "\n".join(f"{labels.get(k, k)}: {float(v):,.2f}" for k, v in result.items())
                    await query.answer("❌ منابع کافی نیست.\n" + detail, show_alert=True)
                else:
                    await query.answer("❌ ارتقای سطح پدافند شروع نشد.", show_alert=True)
                return
            session.commit()
            await query.answer("✅ ارتقا کامل شد." if result == "DONE" else "⏳ ارتقا شروع شد.", show_alert=True)
            await _show_tech(query, session, country, item, context=context)
            return

        if action == "cancel_upgrade" and len(action_parts) >= 3:
            item_id = action_parts[2]
            await query.answer()
            await query.edit_message_text(
                "⚠️ <b>تأیید لغو ارتقای پدافند</b>\n\nدر صورت تأیید، ۵۰٪ منابع پرداخت‌شده بازگردانده می‌شود. آیا ادامه می‌دهید؟",
                parse_mode="HTML", reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("✅ تأیید لغو", callback_data=f"airdef:cancel_upgrade_confirm:{item_id}", style="danger")],
                    [InlineKeyboardButton("🔙 برگشت", callback_data=f"airdef:tech:{item_id}")],
                ])
            )
            return

        if action == "cancel_upgrade_confirm" and len(action_parts) >= 3:
            if country is None:
                await query.answer("❌ کشور پیش‌فرضی ندارید.", show_alert=True)
                return
            item_id = action_parts[2]
            item = airdef.get_item(session, item_id)
            ok, refund = airdef.cancel_upgrade(session, country, item_id)
            if not ok:
                await query.answer("⚠️ ارتقایی در حال انجام نیست.", show_alert=True)
                return
            session.commit()
            labels = {"money": "💰 پول", "metal": "🔩 فلز", "fuel": "⛽ سوخت", "uranium": "☢️ اورانیوم"}
            detail = "\n".join(f"{labels.get(k, k)}: <b>{float(v):,.2f}</b>" for k, v in refund.items()) or "موردی برای بازپرداخت وجود نداشت."
            await query.answer("✅ ارتقا لغو شد.", show_alert=True)
            if item:
                await query.edit_message_text("🧬 <b>ارتقای پدافند لغو شد.</b>\n\n" + detail, parse_mode="HTML", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔙 بازگشت", callback_data=f"airdef:tech:{item_id}")]]))
            return

        if action in {"finish_now", "finish_now_confirm"} and len(action_parts) >= 3:
            if country is None:
                await query.answer("❌ کشور پیش‌فرضی ندارید.", show_alert=True)
                return
            item_id = action_parts[2]
            item = airdef.get_item(session, item_id)
            if not item:
                await query.answer("❌ پدافند پیدا نشد.", show_alert=True)
                return
            cost = airdef.instant_finish_cost(session, country.id, item_id)
            if cost <= 0:
                await query.answer("❌ تکمیل فوری فعال نیست.", show_alert=True)
                return
            if not bool(getattr(country, "infinite_uranium", False)) and float(getattr(country, "uranium", 0) or 0) < cost:
                await query.answer(f"❌ اورانیوم کافی نیست؛ موردنیاز: {cost:,.2f}", show_alert=True)
                return
            if action == "finish_now":
                await query.answer()
                await query.edit_message_text(
                    f"☢️ <b>تأیید تکمیل فوری ارتقای پدافند</b>\n\n"
                    f"🛡️ {escape(str(item.get('name', 'پدافند')))}\n"
                    f"هزینه تکمیل فوری: <b>{cost:,.2f} اورانیوم</b>\n\nآیا مطمئن هستید؟",
                    parse_mode="HTML",
                    reply_markup=InlineKeyboardMarkup([
                        [InlineKeyboardButton("✅ تأیید و تکمیل فوری", callback_data=f"airdef:finish_now_confirm:{item_id}", style="success")],
                        [InlineKeyboardButton("❌ لغو", callback_data=f"airdef:tech:{item_id}", style="danger")],
                    ]),
                )
                return
            ok, result = airdef.finish_upgrade_now(session, country, item_id)
            if not ok:
                await query.answer("❌ تکمیل فوری انجام نشد.", show_alert=True)
                return
            session.commit()
            await query.answer(f"✅ ارتقا تکمیل شد؛ مصرف اورانیوم: {float(result):,.2f}", show_alert=True)
            await _show_tech(query, session, country, item, context=context)
            return

        if action == "refresh_tech" and len(action_parts) >= 3:
            if country is None:
                await query.answer("❌ کشور پیش‌فرضی ندارید.", show_alert=True)
                return
            item = airdef.get_item(session, action_parts[2])
            if not item:
                await query.answer("❌ پدافند پیدا نشد.", show_alert=True)
                return
            done, _ = airdef.finalize_upgrade(session, country.id, item["id"])
            session.commit()
            await query.answer("✅ ارتقا تکمیل شد." if done else "🔄 وضعیت به‌روزرسانی شد.", show_alert=True)
            await _show_tech(query, session, country, item, context=context)
            return

        if action == "history_stats" and len(action_parts) >= 3:
            if country is None:
                await query.answer("❌ کشور پیش‌فرضی ندارید.", show_alert=True)
                return
            item_id = str(action_parts[2])
            item = airdef.get_item(session, item_id)
            if not item:
                await query.answer("❌ پدافند پیدا نشد.", show_alert=True)
                return
            stats = airdef.statistics_for_item(session, country.id, item_id)
            attempts = int(stats.get("attempts", 0) or 0)
            errors = int(stats.get("errors", 0) or 0)
            success = int(stats.get("successful_attempts", 0) or 0)
            error_rate = (errors / attempts * 100.0) if attempts else 0.0
            text = (
                f"📊 <b>آمار رهگیری — {escape(str(item.get('name', 'پدافند')))}</b>\n\n"
                f"🎯 کل تلاش‌های رهگیری: <b>{attempts:,}</b>\n"
                f"✅ رهگیری‌های موفق: <b>{success:,}</b>\n"
                f"❌ خطاها: <b>{errors:,}</b>\n"
                f"📉 درصد خطای ثبت‌شده: <b>{error_rate:.2f}٪</b>\n"
                f"🛡️ رهگیری کامل: <b>{int(stats.get('full_intercepts', 0) or 0):,}</b>\n"
                f"🟡 تضعیف موشک: <b>{int(stats.get('weakened', 0) or 0):,}</b>\n"
                f"🔋 دفعات شارژ: <b>{int(stats.get('recharges', 0) or 0):,}</b>"
            )
            await query.answer()
            await query.edit_message_text(
                text, parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔙 برگشت", callback_data=f"airdef:country_item:{item_id}", style="danger")]])
            )
            return

        if action == "history" and len(action_parts) >= 3:
            if country is None:
                await query.answer("❌ کشور پیش‌فرضی ندارید.", show_alert=True)
                return
            item_id = str(action_parts[2])
            try:
                page = max(1, int(action_parts[3])) if len(action_parts) >= 4 else 1
            except (TypeError, ValueError):
                page = 1
            rows = [x for x in airdef.history_for_country(session, country.id, 50) if str(x.get("item_id")) == item_id]
            if not rows:
                await query.answer("هنوز سابقه‌ای برای این پدافند ثبت نشده است.", show_alert=True)
                return
            per_page = 5
            total_pages = max(1, math.ceil(len(rows) / per_page))
            page = min(page, total_pages)
            page_rows = rows[(page - 1) * per_page: page * per_page]
            entries = []
            for row in page_rows:
                try:
                    stamp = datetime.fromisoformat(row.get("at", "")).strftime("%Y-%m-%d %H:%M")
                except Exception:
                    stamp = "—"
                result = "خطا" if row.get("error") else ("رهگیری کامل" if float(row.get("power_after", 0) or 0) <= 0 else "تضعیف موشک")
                entries.append(
                    f"🕒 {stamp}\n🎯 مهاجم: {escape(str(row.get('attacker', 'نامشخص')))}\n"
                    f"🚀 موشک: {escape(str(row.get('missile', 'موشک')))}\n"
                    f"📊 قدرت: {float(row.get('power_before', 0) or 0):,.0f} ← {float(row.get('power_after', 0) or 0):,.0f}\n"
                    f"🛡️ نتیجه: <b>{result}</b> | شارژ: {int(row.get('charge_left', 0) or 0)}/{int(row.get('charge_capacity', 0) or 0)}"
                )
            text = f"📋 <b>سوابق رهگیری پدافند</b>\nصفحه <b>{page}</b> از <b>{total_pages}</b>\n\n" + "\n\n".join(entries)
            buttons = []
            nav = []
            if page > 1:
                nav.append(InlineKeyboardButton("◀️ قبلی", callback_data=f"airdef:history:{item_id}:{page - 1}"))
            if page < total_pages:
                nav.append(InlineKeyboardButton("بعدی ▶️", callback_data=f"airdef:history:{item_id}:{page + 1}"))
            if nav:
                buttons.append(nav)
            buttons.append([InlineKeyboardButton("🔙 برگشت", callback_data=f"airdef:country_item:{item_id}", style="danger")])
            await query.answer()
            await query.edit_message_text(text, parse_mode="HTML", reply_markup=InlineKeyboardMarkup(buttons))
            return



def _parse_number(raw: str) -> float:
    translated = str(raw or "").strip().replace(",", "").replace("٬", "").replace("٫", ".").replace("٪", "").replace("%", "")
    translated = translated.translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹", "0123456789")).translate(str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789"))
    value = float(translated)
    if not math.isfinite(value):
        raise ValueError("عدد باید محدود و معتبر باشد")
    return value


async def handle_air_defense_message(update, context, message, session) -> bool:
    """Consume private-store pdef selections and owner text inputs."""
    if message is None or message.chat.type != "private":
        return False

    # Product selection is a Reply Keyboard text, while the actual payment
    # confirmation remains an inline button on a private confirmation panel.
    raw_store_choice = (message.text or "").strip()
    store_options = context.user_data.get("airdef_store_options")
    if context.user_data.get("store_nav") == "airdef_store" and isinstance(store_options, dict) and raw_store_choice in store_options:
        user = update.effective_user
        if user is None:
            return True
        player = get_or_create_user(session, user)
        country = get_context_country(session, player, message.chat_id)
        if country is None:
            await message.reply_text("❌ ابتدا کشور پیش‌فرض خود را انتخاب کنید.")
            return True
        item_id = store_options.get(raw_store_choice)
        item = airdef.get_item(session, item_id)
        if not item or not item.get("active"):
            await message.reply_text("این پدافند دیگر برای خرید فعال نیست. دوباره فهرست فروشگاه را باز کنید.")
            context.user_data.pop("airdef_store_options", None)
            context.user_data["store_nav"] = "store"
            return True
        if airdef.get_owned_item(session, country.id, item_id):
            await message.reply_text("این پدافند را قبلاً خریداری کرده‌اید.")
            return True
        level = 1  # one-time purchase is always priced at the base level
        hq_required = int((item.get("levels") or {}).get(str(level), {}).get("hq_required", 1) or 1)
        if int(getattr(country, "command_center_level", 0) or 0) < hq_required:
            await message.reply_text(f"🔒 برای خرید این پدافند، مرکز فرماندهی باید حداقل سطح {hq_required} باشد.")
            return True
        arsenal_required = int((item.get("levels") or {}).get(str(level), {}).get("arsenal_required", 1) or 1)
        if int(getattr(country, "arsenal_level", 0) or 0) < arsenal_required:
            await message.reply_text(f"🔒 برای خرید این پدافند، زرادخانه باید حداقل سطح {arsenal_required} باشد.")
            return True
        price = airdef.effective_purchase_price(item, level)
        level_data = (item.get("levels") or {}).get(str(level), {}) or {}
        low, high = airdef.effective_power_range(item, level)
        confirm = await message.reply_text(
            f"🛡️ <b>تأیید خرید پدافند</b>\n\n"
            f"نام: <b>{escape(str(item.get('name', 'پدافند')))}</b>\n"
            f"سطح پدافند: <b>{level}</b>\n"
            f"🛡️ قدرت دفاعی: <b>{low} تا {high}</b>\n"
            f"❌ درصد خطا: <b>{airdef.effective_error_percent(item, level)}٪</b>\n"
            f"🚀 ظرفیت موشک رهگیر: <b>{airdef.effective_capacity(item, level)}</b> موشک رهگیر\n"
            f"🔋 هزینه شارژ هر موشک رهگیر: <b>{airdef.effective_recharge_price_per_unit(item, level):,.0f}</b>\n"
            f"🔓 <b>شرایط خرید:</b>\n"
            f"🏛️ سطح مرکز فرماندهی لازم: <b>{int(level_data.get('hq_required', 1) or 1)}</b>\n"
            f"🏭 سطح زرادخانه لازم: <b>{int(level_data.get('arsenal_required', 1) or 1)}</b>\n"
            f"💰 قیمت خرید: <b>{price:,.0f}</b>\n\nآیا خرید را تأیید می‌کنید؟",
            parse_mode="HTML", reply_markup=air_defense_purchase_confirm_keyboard(item_id),
        )
        context.user_data["airdef_store_message_id"] = int(confirm.message_id)
        context.user_data["airdef_store_chat_id"] = int(confirm.chat_id)
        return True

    pending = context.user_data.get("air_defense_owner_pending")
    if not isinstance(pending, dict) or int(pending.get("chat_id", 0) or 0) != int(message.chat_id):
        return False
    user = update.effective_user
    if user is None or not is_owner(user.id, OWNER_ID):
        context.user_data.pop("air_defense_owner_pending", None)
        return False
    raw = (message.text or "").strip()
    if not raw or raw.startswith("/"):
        return False
    kind = pending.get("kind")
    panel_chat_id = int(pending.get("chat_id", message.chat_id))
    panel_message_id = int(pending.get("panel_message_id", 0) or 0)
    text = ""
    markup = None
    try:
        if kind == "new_name":
            if len(raw) > 80:
                await message.reply_text("❌ نام پدافند حداکثر می‌تواند ۸۰ نویسه باشد.")
                return True
            existing_cfg = airdef.get_config(session)
            if any(str(x.get("name", "")).strip().casefold() == raw.casefold() for x in existing_cfg.get("items", [])):
                await message.reply_text("❌ این نام قبلاً برای پدافند دیگری ثبت شده است. نام متفاوتی ارسال کنید.")
                return True
            item = airdef.create_item(session, raw)
            session.commit()
            text = _owner_item_text(item)
            markup = air_defense_item_keyboard(item)
        elif kind == "global_rate":
            value = _parse_number(raw)
            if value < 0:
                raise ValueError
            cfg = airdef.get_config(session)
            cfg["instant_finish_uranium_per_hour"] = value
            airdef.save_config(session, cfg)
            session.commit()
            context.user_data.pop("air_defense_owner_pending", None)
            text = (
                "🛡️ <b>مدیریت پدافندها</b>\n\n"
                f"☢️ نرخ تکمیل فوری: <b>{value:,.2f}</b> اورانیوم به‌ازای هر ساعت باقی‌مانده\n\n"
                "بخش موردنظر را انتخاب کنید:"
            )
            markup = air_defense_management_keyboard()
        elif kind in {"cooldown_minutes", "cooldown_uranium"}:
            value = _parse_number(raw)
            if value < 0:
                raise ValueError
            if kind == "cooldown_minutes" and (not value.is_integer() or value > 525600):
                await message.reply_text("❌ زمان انتظار باید عدد صحیحی بین صفر تا ۵۲۵۶۰۰ دقیقه باشد.")
                return True
            cfg = airdef.get_config(session)
            if kind == "cooldown_minutes":
                cfg["recharge_cooldown_minutes"] = int(value)
                label = "زمان انتظار شارژ"
                unit = "دقیقه"
            else:
                cfg["recharge_cooldown_uranium_per_minute"] = value
                label = "هزینه عبور از انتظار"
                unit = "اورانیوم به‌ازای هر دقیقه باقی‌مانده"
            airdef.save_config(session, cfg)
            session.commit()
            text = _owner_global_settings_text(cfg)
            markup = air_defense_global_settings_keyboard()
        elif kind == "edit_item":
            item_id = pending.get("item_id")
            field = str(pending.get("field"))
            if field == "name":
                if not raw or len(raw) > 80:
                    await message.reply_text("❌ نام باید بین ۱ تا ۸۰ نویسه باشد.")
                    return True
                if any(int(x.get("id", 0) or 0) != int(item_id) and str(x.get("name", "")).strip().casefold() == raw.casefold()
                       for x in airdef.get_config(session).get("items", [])):
                    await message.reply_text("❌ این نام قبلاً برای پدافند دیگری ثبت شده است. نام متفاوتی ارسال کنید.")
                    return True
                value = raw
            else:
                number = _parse_number(raw)
                if number < 0:
                    raise ValueError
                if field in {"max_level", "charge_capacity", "error_percent"} and not number.is_integer():
                    raise ValueError
                value = int(number) if field in {"max_level", "charge_capacity", "error_percent"} else number
                if field == "max_level" and not 1 <= value <= 100:
                    await message.reply_text("❌ حداکثر سطح باید بین ۱ تا ۱۰۰ باشد.")
                    return True
                if field == "charge_capacity" and value < 1:
                    await message.reply_text("❌ ظرفیت موشک رهگیر باید حداقل ۱ باشد.")
                    return True
                if field == "error_percent" and not 0 <= value <= 100:
                    await message.reply_text("❌ درصد خطا باید بین ۰ تا ۱۰۰ باشد.")
                    return True
            cfg = airdef.get_config(session)
            item = airdef.get_item(cfg, item_id)
            if not item:
                raise LookupError
            item = dict(item)
            item[field] = value
            if field == "max_level":
                old_levels = item.get("levels", {}) or {}
                expanded = {}
                for level_number in range(1, value + 1):
                    existing = old_levels.get(str(level_number))
                    if isinstance(existing, dict):
                        expanded[str(level_number)] = dict(existing)
                    elif level_number > 1 and isinstance(old_levels.get(str(level_number - 1)), dict):
                        # When a new level is added, start from the previous
                        # level's values so no new setting silently becomes zero.
                        expanded[str(level_number)] = dict(old_levels[str(level_number - 1)])
                    else:
                        expanded[str(level_number)] = {}
                item["levels"] = expanded
            airdef.save_item(session, item_id, item)
            session.commit()
            item = airdef.get_item(airdef.get_config(session), item_id)
            text, markup = _owner_item_text(item), air_defense_item_keyboard(item)
        elif kind == "edit_level":
            item_id, level, field = pending.get("item_id"), int(pending.get("level", 1)), str(pending.get("field"))
            number = _parse_number(raw)
            if number < 0:
                raise ValueError
            int_fields = {"hq_required", "arsenal_required", "error_percent", "power_min", "power_max", "charge_capacity"}
            if field in int_fields and not number.is_integer():
                raise ValueError
            value = int(number) if field in int_fields else number
            if field == "hq_required" and not 1 <= value <= 100:
                await message.reply_text("❌ سطح مرکز فرماندهی باید بین ۱ تا ۱۰۰ باشد.")
                return True
            if field == "arsenal_required" and not 1 <= value <= 100:
                await message.reply_text("❌ سطح زرادخانه باید بین ۱ تا ۱۰۰ باشد.")
                return True
            if field == "error_percent" and not 0 <= value <= 100:
                await message.reply_text("❌ درصد خطا باید بین ۰ تا ۱۰۰ باشد.")
                return True
            if field == "charge_capacity" and value < 1:
                await message.reply_text("❌ تعداد موشک رهگیر باید حداقل ۱ باشد.")
                return True
            cfg = airdef.get_config(session)
            item = airdef.get_item(cfg, item_id)
            if not item or level < 1 or level > int(item.get("max_level", 1)):
                raise LookupError
            item = dict(item)
            item["levels"] = dict(item.get("levels", {}) or {})
            level_data = dict(item["levels"].get(str(level), {}) or {})
            level_data[field] = value
            if field == "power_min" and value > int(level_data.get("power_max", 0) or 0):
                level_data["power_max"] = value
            elif field == "power_max" and value < int(level_data.get("power_min", 0) or 0):
                level_data["power_min"] = value
            item["levels"][str(level)] = level_data
            airdef.save_item(session, item_id, item)
            session.commit()
            item = airdef.get_item(airdef.get_config(session), item_id)
            if field.startswith("upgrade_"):
                text = _owner_upgrade_text(item, level)
                markup = air_defense_upgrade_settings_keyboard(item_id, level)
            else:
                text = _owner_level_text(item, level)
                markup = air_defense_level_edit_keyboard(item_id, level)
        else:
            return False
    except LookupError:
        context.user_data.pop("air_defense_owner_pending", None)
        await message.reply_text("❌ پدافند یا سطح موردنظر دیگر وجود ندارد.")
        return True
    except (TypeError, ValueError):
        await message.reply_text("❌ مقدار واردشده معتبر نیست؛ لطفاً یک عدد معتبر ارسال کنید.")
        return True
    except Exception:
        context.user_data.pop("air_defense_owner_pending", None)
        await message.reply_text("❌ ذخیره تنظیمات پدافند با خطا روبه‌رو شد.")
        return True

    context.user_data.pop("air_defense_owner_pending", None)
    try:
        await message.delete()
    except Exception:
        pass
    if panel_message_id:
        try:
            await context.bot.edit_message_text(
                chat_id=panel_chat_id, message_id=panel_message_id,
                text=text, parse_mode="HTML", reply_markup=markup,
            )
        except Exception:
            await message.reply_text(text, parse_mode="HTML", reply_markup=markup)
    else:
        await message.reply_text(text, parse_mode="HTML", reply_markup=markup)
    return True
