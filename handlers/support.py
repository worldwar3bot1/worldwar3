from __future__ import annotations

import json
import logging
from pathlib import Path
from datetime import datetime, timedelta
from html import escape

from sqlalchemy import select, update as sql_update, func, or_, and_
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import ContextTypes

from config import OWNER_ID
from database.db import SessionLocal
from database.models import (
    Admin, User, Country, BotSetting, SupportTicket, SupportMessage, SupportNotice,
    SupportPrivateNote, SupportActionLog, SupportBlock,
)
from services.admin import is_admin, is_owner
from services.panel_security import register_panel
from keyboards.style import resolve_callback_data
from keyboards.wallet import wallet_back_reply_keyboard

CATEGORIES = [
    "مشکلات مالی",
    "مشکلات بازی",
    "گزارش باگ و خطا",
    "پیشنهاد و انتقاد",
    "همکاری و تبلیغات",
    "سایر موارد",
]

STATUS_LABELS = {
    "pending_admin": "در انتظار پاسخ ادمین",
    "pending_user": "در انتظار پاسخ کاربر",
    "closed": "بسته‌شده",
}

DEFAULT_SETTINGS = {
    "max_open_tickets": 3,
    "daily_ticket_limit": 5,
    "cooldown_minutes": 5,
    "lock_minutes": 1440,
    "working_hours": "[]",
}

SUPPORT_WAIT_KEYS = (
    "support_draft_ticket_id", "support_reply_pending", "support_user_reply_pending",
    "support_owner_input", "support_note_pending",
)


def _clear_support_waiting(context, *, keep_draft: bool = False):
    """Cancel every active support input mode so stale messages cannot be consumed."""
    for key in SUPPORT_WAIT_KEYS:
        if keep_draft and key == "support_draft_ticket_id":
            continue
        context.user_data.pop(key, None)
    if not keep_draft:
        context.user_data.pop("support_draft_pending_items", None)
    context.user_data.pop("support_panel_ref", None)


def _store_panel_ref(context, message):
    if message is not None:
        context.user_data["support_panel_ref"] = {
            "chat_id": int(message.chat_id),
            "message_id": int(message.message_id),
        }


async def _edit_support_panel(context, panel_ref, text: str, markup=None, parse_mode="HTML", user_id=None):
    if not isinstance(panel_ref, dict):
        return False
    chat_id = panel_ref.get("chat_id")
    message_id = panel_ref.get("message_id")
    if not chat_id or not message_id:
        return False
    try:
        await context.bot.edit_message_text(
            chat_id=int(chat_id), message_id=int(message_id), text=text,
            parse_mode=parse_mode, reply_markup=markup,
        )
        register_panel(int(chat_id), int(message_id), int(user_id or chat_id))
        return True
    except Exception as exc:
        logging.getLogger("worldwar3_bot").debug("Could not edit support panel: %s", exc)
        return False


def _capture_panel_ref(context):
    ref = context.user_data.get("support_panel_ref")
    return dict(ref) if isinstance(ref, dict) else None


def release_active_support_ticket(session, context, viewer_id: int):
    """Release an active view lock when its owner leaves the support workflow."""
    ticket_id = context.user_data.get("support_viewed_ticket_id")
    if ticket_id:
        ticket = session.get(SupportTicket, int(ticket_id))
        if ticket is not None and ticket.lock_owner_id is not None and int(ticket.lock_owner_id) == int(viewer_id):
            ticket.lock_owner_id = None
            ticket.lock_expires_at = None
            ticket.updated_at = datetime.utcnow()
            _log(session, int(viewer_id), "release_lock", ticket.id, "خروج از بخش پشتیبانی؛ قفل فعال آزاد شد")
            session.commit()
    context.user_data.pop("support_viewed_ticket_id", None)


def _button(text: str, callback: str, style: str | None = None):
    kwargs = {"text": text, "callback_data": callback}
    if style:
        kwargs["style"] = style
    return InlineKeyboardButton(**kwargs)


def _markup(rows):
    return InlineKeyboardMarkup(rows)


def _ticket_no(ticket_id: int) -> str:
    # Stable public ticket code: WW3- followed by exactly nine digits.
    return f"WW3-{int(ticket_id):09d}"


def _log(session, actor_id: int, action: str, ticket_id: int | None = None, details: str | None = None):
    session.add(SupportActionLog(
        ticket_id=int(ticket_id) if ticket_id else None,
        actor_telegram_id=int(actor_id), action=str(action), details=str(details or "")[:4000],
    ))


def _setting(session, key: str):
    row = session.scalar(select(BotSetting).where(BotSetting.key == f"support_{key}"))
    # Compatibility with the previous seconds-based cooldown setting.
    if row is None and key == "cooldown_minutes":
        legacy = session.scalar(select(BotSetting).where(BotSetting.key == "support_cooldown_seconds"))
        if legacy is not None:
            try:
                seconds = max(0, int(legacy.value))
                return max(1, (seconds + 59) // 60) if seconds else 1
            except Exception:
                pass
    if row is None:
        return DEFAULT_SETTINGS.get(key)
    value = row.value
    default = DEFAULT_SETTINGS.get(key)
    if isinstance(default, int):
        try:
            return max(1, int(value))
        except Exception:
            return default
    return value or default


def _set_setting(session, key: str, value):
    row = session.scalar(select(BotSetting).where(BotSetting.key == f"support_{key}"))
    if row is None:
        session.add(BotSetting(key=f"support_{key}", value=str(value)))
    else:
        row.value = str(value)[:255]


def _user_label(session, user_id: int) -> str:
    user = session.scalar(select(User).where(User.telegram_id == int(user_id)))
    if user is None:
        return str(user_id)
    name = " ".join(x for x in (user.first_name, user.last_name) if x) or "کاربر"
    if user.username:
        return f"{name} (@{user.username})"
    return f"{name} ({user_id})"


def _admin_ids(session):
    ids = {int(x) for x in session.scalars(select(Admin.telegram_id)).all()}
    if OWNER_ID:
        ids.add(int(OWNER_ID))
    return sorted(ids)


def _is_support_blocked(session, user_id: int) -> bool:
    return session.scalar(select(SupportBlock.id).where(SupportBlock.user_telegram_id == int(user_id))) is not None


def _capture_message(message):
    """Extract Telegram content in a replayable form before deleting the source message."""
    payload = {}
    content_type = "other"
    file_id = None
    file_unique_id = None
    text = getattr(message, "text", None)
    caption = getattr(message, "caption", None)

    if text is not None:
        content_type = "text"
    elif getattr(message, "photo", None):
        content_type = "photo"
        file = message.photo[-1]
        file_id, file_unique_id = file.file_id, file.file_unique_id
    else:
        for attr, typ in (
            ("video", "video"), ("document", "document"), ("audio", "audio"),
            ("voice", "voice"), ("video_note", "video_note"),
            ("animation", "animation"), ("sticker", "sticker"),
        ):
            obj = getattr(message, attr, None)
            if obj is not None:
                content_type = typ
                file_id = getattr(obj, "file_id", None)
                file_unique_id = getattr(obj, "file_unique_id", None)
                if typ == "sticker":
                    payload = {"emoji": getattr(obj, "emoji", None), "set_name": getattr(obj, "set_name", None)}
                break

    if getattr(message, "contact", None):
        obj = message.contact
        content_type = "contact"
        payload = {
            "phone_number": obj.phone_number,
            "first_name": obj.first_name,
            "last_name": obj.last_name,
            "user_id": obj.user_id,
            "vcard": obj.vcard,
        }
    elif getattr(message, "location", None):
        obj = message.location
        content_type = "location"
        payload = {"latitude": obj.latitude, "longitude": obj.longitude}
    elif getattr(message, "venue", None):
        obj = message.venue
        content_type = "venue"
        payload = {
            "latitude": obj.location.latitude,
            "longitude": obj.location.longitude,
            "title": obj.title,
            "address": obj.address,
            "foursquare_id": obj.foursquare_id,
            "foursquare_type": obj.foursquare_type,
        }
    elif getattr(message, "poll", None):
        obj = message.poll
        content_type = "poll"
        payload = {
            "question": obj.question,
            "options": [o.text for o in obj.options],
            "is_anonymous": obj.is_anonymous,
            "allows_multiple_answers": obj.allows_multiple_answers,
        }
    elif getattr(message, "dice", None):
        obj = message.dice
        content_type = "dice"
        payload = {"emoji": obj.emoji, "value": obj.value}
    elif content_type == "other":
        # Preserve the Bot API representation for less-common Telegram message
        # types as well. It does not contain downloadable file bytes, but keeps
        # the content metadata available for later inspection.
        try:
            payload = {"telegram_message": message.to_dict()}
        except Exception:
            payload = {"message_id": getattr(message, "message_id", None)}

    return {
        "content_type": content_type,
        "text": text,
        "caption": caption,
        "file_id": file_id,
        "file_unique_id": file_unique_id,
        "payload": payload,
    }


def _save_message(session, ticket_id: int, sender_id: int, sender_role: str, captured: dict):
    row = SupportMessage(
        ticket_id=int(ticket_id),
        sender_telegram_id=int(sender_id),
        sender_role=sender_role,
        content_type=str(captured.get("content_type") or "other"),
        text=captured.get("text"),
        caption=captured.get("caption"),
        file_id=captured.get("file_id"),
        file_unique_id=captured.get("file_unique_id"),
        payload_json=json.dumps(captured.get("payload") or {}, ensure_ascii=False, default=str),
    )
    session.add(row)
    ticket = session.get(SupportTicket, int(ticket_id))
    if ticket:
        ticket.updated_at = datetime.utcnow()
        ticket.last_message_at = datetime.utcnow()
    return row


def _payload(record):
    try:
        return json.loads(record.payload_json or "{}")
    except Exception:
        return {}


async def _replay_message(bot, chat_id: int, record: SupportMessage):
    """Replay a stored item to an authorized support operator or the ticket owner."""
    typ = record.content_type
    caption = record.caption
    file_id = record.file_id
    payload = _payload(record)
    try:
        if typ == "text":
            await bot.send_message(chat_id=chat_id, text=record.text or "(پیام متنی خالی)")
        elif typ == "photo" and file_id:
            await bot.send_photo(chat_id=chat_id, photo=file_id, caption=caption)
        elif typ == "video" and file_id:
            await bot.send_video(chat_id=chat_id, video=file_id, caption=caption)
        elif typ == "document" and file_id:
            await bot.send_document(chat_id=chat_id, document=file_id, caption=caption)
        elif typ == "audio" and file_id:
            await bot.send_audio(chat_id=chat_id, audio=file_id, caption=caption)
        elif typ == "voice" and file_id:
            await bot.send_voice(chat_id=chat_id, voice=file_id, caption=caption)
        elif typ == "video_note" and file_id:
            await bot.send_video_note(chat_id=chat_id, video_note=file_id)
            if caption:
                await bot.send_message(chat_id=chat_id, text=caption)
        elif typ == "animation" and file_id:
            await bot.send_animation(chat_id=chat_id, animation=file_id, caption=caption)
        elif typ == "sticker" and file_id:
            await bot.send_sticker(chat_id=chat_id, sticker=file_id)
            if caption:
                await bot.send_message(chat_id=chat_id, text=caption)
        elif typ == "contact":
            await bot.send_contact(
                chat_id=chat_id,
                phone_number=str(payload.get("phone_number") or "نامشخص"),
                first_name=str(payload.get("first_name") or "کاربر"),
                last_name=payload.get("last_name"),
                vcard=payload.get("vcard"),
            )
        elif typ == "location":
            await bot.send_location(chat_id=chat_id, latitude=float(payload["latitude"]), longitude=float(payload["longitude"]))
        elif typ == "venue":
            await bot.send_venue(
                chat_id=chat_id, latitude=float(payload["latitude"]), longitude=float(payload["longitude"]),
                title=str(payload.get("title") or "مکان"), address=str(payload.get("address") or ""),
                foursquare_id=payload.get("foursquare_id"), foursquare_type=payload.get("foursquare_type"),
            )
        elif typ == "poll":
            opts = [str(x) for x in (payload.get("options") or []) if str(x).strip()]
            question = str(payload.get("question") or "نظرسنجی")[:300]
            if 2 <= len(opts) <= 10:
                await bot.send_poll(
                    chat_id=chat_id,
                    question=question,
                    options=opts,
                    is_anonymous=bool(payload.get("is_anonymous", True)),
                    allows_multiple_answers=bool(payload.get("allows_multiple_answers", False)),
                )
            else:
                preview = "📊 نظرسنجی\n" + question + "\n" + "\n".join(f"• {x}" for x in opts)
                await bot.send_message(chat_id=chat_id, text=preview)
        elif typ == "dice":
            await bot.send_message(chat_id=chat_id, text=f"🎲 {payload.get('emoji') or '🎲'} — مقدار: {payload.get('value', '?')}")
        else:
            fallback = (record.text or record.caption or "محتوای این نوع پیام به‌صورت فراداده در تیکت نگهداری شده است.")
            metadata = payload.get("telegram_message")
            if metadata:
                try:
                    details = json.dumps(metadata, ensure_ascii=False, default=str)[:1800]
                except Exception:
                    details = ""
                if details:
                    fallback = f"{fallback}\n\nجزئیات ذخیره‌شده:\n{details}"
            await bot.send_message(chat_id=chat_id, text=f"📎 نوع محتوا: {typ}\n{fallback}")
    except Exception as exc:
        logging.getLogger("worldwar3_bot").warning("Could not replay support item %s: %s", record.id, exc)
        try:
            await bot.send_message(chat_id=chat_id, text=f"⚠️ نمایش یکی از پیوست‌های تیکت {_ticket_no(record.ticket_id)} ممکن نشد.")
        except Exception:
            pass


def _home_keyboard():
    return _markup([
        [_button("📝 ثبت درخواست جدید", "support:new", "success")],
        [_button("📂 درخواست‌های من", "support:mine", "primary")],
    ])


def _category_keyboard():
    styles = ("success", "primary", "danger", "success", "primary", "danger")
    rows = [[_button(category, f"support:cat:{i}", styles[i])] for i, category in enumerate(CATEGORIES)]
    rows.append([_button("🔙 برگشت", "support:home", "danger")])
    return _markup(rows)


def _ticket_item_keyboard(ticket: SupportTicket, back_callback: str, user_view: bool = False):
    rows = [[_button(f"🎫 {_ticket_no(ticket.id)} · {STATUS_LABELS.get(ticket.status, ticket.status)}", f"support:{'user_ticket' if user_view else 'view'}:{ticket.id}")]]
    rows.append([_button("🔙 برگشت", back_callback, "danger")])
    return rows


def _admin_home_keyboard(owner: bool = False):
    if owner:
        role = "owner:personal_list"
        back = "support:owner:home"
        back_label = "🔙 برگشت"
    else:
        role = "admin:list"
        back = "support:admin:panel_back"
        back_label = "🔙 برگشت به پنل ادمین"
    return _markup([
        [_button("🆕 درخواست‌های جدید", f"support:{role}:new:1", "success")],
        [_button("⏳ در انتظار پاسخ کاربر", f"support:{role}:waiting_user:1", "primary")],
        [_button("📁 درخواست‌های بسته‌شده", f"support:{role}:closed:1", "primary")],
        [_button(back_label, back, "danger")],
    ])


def _owner_dashboard_keyboard():
    return _markup([
        [_button("📂 لیست درخواست‌ها", "support:owner:requests", "success")],
        [_button("📄 جزئیات درخواست‌ها", "support:owner:details", "primary")],
        [_button("📊 آمار کلی", "support:owner:stats", "success")],
        [_button("👨‍💼 عملکرد ادمین‌ها", "support:owner:performance:1", "primary")],
        [_button("🛡️ امنیت و محدودیت‌ها", "support:owner:security", "primary")],
        [_button("🔙 برگشت", "support:owner:home", "danger")],
    ])


def _owner_details_keyboard():
    return _markup([
        [_button("🔎 جست‌وجوی درخواست", "support:owner:search", "primary")],
        [_button("🗄️ آرشیو درخواست‌ها", "support:owner:global:archive:1", "primary")],
        [_button("🔙 برگشت", "support:owner:global_home", "danger")],
    ])


def _owner_requests_keyboard():
    return _markup([
        [_button("🆕 درخواست‌های جدید", "support:owner:global:new:1", "success")],
        [_button("📨 در انتظار پاسخ ادمین", "support:owner:admins:pending_admin", "primary")],
        [_button("⏳ در انتظار پاسخ کاربر", "support:owner:admins:pending_user", "primary")],
        [_button("📁 درخواست‌های بسته‌شده", "support:owner:global:closed:1", "primary")],
        [_button("🔙 برگشت", "support:owner:global_home", "danger")],
    ])


def _ticket_detail_keyboard(ticket: SupportTicket, viewer_id: int, owner: bool, user_view: bool, back_callback: str):
    rows = []
    if user_view:
        rows.append([_button("📜 لیست پیام‌ها", f"support:user_messages:{ticket.id}:1", "primary")])
        if ticket.status == "closed":
            rows.append([_button("🔄 بازگشایی و ارسال پاسخ", f"support:user_reply:{ticket.id}", "success")])
        else:
            rows.append([_button("✍️ ارسال پیام جدید", f"support:user_reply:{ticket.id}", "success")])
    else:
        assigned = ticket.assigned_admin_id
        mine = assigned is not None and int(assigned) == int(viewer_id)
        can_reply = owner or mine
        if can_reply:
            rows.append([_button("✍️ پاسخ به کاربر", f"support:reply:{ticket.id}", "success")])
            if ticket.status == "closed":
                rows.append([_button("🔄 بازگشایی درخواست", f"support:reopen:{ticket.id}", "success")])
            else:
                rows.append([_button("✅ بستن درخواست", f"support:close:{ticket.id}", "danger")])
            rows.append([_button("📝 یادداشت خصوصی", f"support:note:{ticket.id}", "primary")])
        if owner:
            rows.append([_button("👤 تغییر مسئول درخواست", f"support:owner:assign:{ticket.id}", "primary")])
            rows.append([
                _button("🔓 آزادکردن قفل", f"support:owner:unlock:{ticket.id}", "primary"),
                _button("📌 سنجاق/برداشتن سنجاق", f"support:owner:pin:{ticket.id}", "primary"),
            ])
            rows.append([_button("🗄️ انتقال به آرشیو", f"support:owner:archive:{ticket.id}", "primary")])
            rows.append([_button("🗑️ حذف درخواست", f"support:owner:delete:{ticket.id}", "danger")])
    rows.append([_button("🔙 برگشت", back_callback, "danger")])
    return _markup(rows)


def _ticket_summary(session, ticket: SupportTicket):
    first = session.scalar(select(SupportMessage).where(SupportMessage.ticket_id == ticket.id).order_by(SupportMessage.id.asc()).limit(1))
    preview = (first.text if first and first.text else first.caption if first else "") or f"{first.content_type if first else 'درخواست'}"
    preview = " ".join(str(preview).split())[:65]
    return f"🎫 {_ticket_no(ticket.id)} | {ticket.category}\n{STATUS_LABELS.get(ticket.status, ticket.status)} · {_user_label(session, ticket.user_telegram_id)}\n{escape(preview)}"


def _user_mine_status_keyboard(session, user_id: int):
    rows = []
    for status, label, style in (
        ("pending_admin", "⏳ در انتظار پاسخ ادمین", "primary"),
        ("pending_user", "💬 در انتظار پاسخ کاربر", "success"),
        ("closed", "📁 بسته‌شده", "primary"),
    ):
        count = int(session.scalar(select(func.count(SupportTicket.id)).where(
            SupportTicket.user_telegram_id == int(user_id),
            SupportTicket.status == status,
            SupportTicket.is_draft.is_(False),
            SupportTicket.deleted_at.is_(None),
        )) or 0)
        rows.append([_button(f"{label} · {count}", f"support:mine_status:{status}:1", style)])
    rows.append([_button("🔙 برگشت", "support:home", "danger")])
    return _markup(rows)


def _message_role_label(item: SupportMessage) -> str:
    if item.sender_role == "user":
        return "کاربر"
    if item.sender_role == "owner":
        return "مالک"
    return "ادمین"


def _message_button_label(item: SupportMessage, index: int) -> str:
    snippet = item.text or item.caption or item.content_type or "پیام"
    snippet = " ".join(str(snippet).split())[:28]
    timestamp = item.created_at.strftime("%m/%d %H:%M") if item.created_at else ""
    return f"{index}. {_message_role_label(item)} · {item.content_type} · {snippet}"


def _user_message_list_markup(ticket_id: int, items, page: int, total: int):
    page_size = 5
    pages = max(1, (total + page_size - 1) // page_size)
    rows = []
    start_index = (page - 1) * page_size + 1
    for index, item in enumerate(items, start=start_index):
        rows.append([_button(_message_button_label(item, index)[:64], f"support:user_msg:{ticket_id}:{item.id}:{page}", "primary")])
    rows.append([_button("📨 ارسال همه پیام‌ها", f"support:user_msgs_all:{ticket_id}:{page}", "success")])
    if pages > 1:
        nav = []
        if page > 1:
            nav.append(_button("⬅️ قبلی", f"support:user_messages:{ticket_id}:{page-1}"))
        nav.append(_button(f"{page}/{pages}", "support:noop"))
        if page < pages:
            nav.append(_button("بعدی ➡️", f"support:user_messages:{ticket_id}:{page+1}"))
        rows.append(nav)
    rows.append([_button("🔙 برگشت به درخواست", f"support:user_ticket:{ticket_id}", "danger")])
    return _markup(rows)


async def _send_panel_message(bot, chat_id: int, user_id: int, text: str, markup):
    sent = await bot.send_message(chat_id=int(chat_id), text=text, parse_mode="HTML", reply_markup=markup)
    register_panel(sent.chat_id, sent.message_id, user_id)
    return sent


async def open_support_home(message, context):
    _clear_support_waiting(context)
    context.user_data["support_home_active"] = True
    # Show the main support panel first, then the support sticker carrying the
    # one-button Back Reply Keyboard. No separate exit instruction is sent.
    sent = await message.reply_text(
        "🎧 <b>مرکز پشتیبانی</b>\n\nاز این بخش می‌توانید درخواست جدید ثبت کنید یا درخواست‌های قبلی خود را پیگیری کنید.",
        parse_mode="HTML", reply_markup=_home_keyboard(),
    )
    _store_panel_ref(context, sent)
    register_panel(sent.chat_id, sent.message_id, message.from_user.id)
    sticker_path = Path(__file__).resolve().parents[1] / "assets" / "support_sticker.webp"
    keyboard_installed = False
    try:
        if sticker_path.exists():
            with sticker_path.open("rb") as sticker_file:
                # Telegram accepts a ReplyKeyboardMarkup on sendSticker, so the
                # Back key appears with the sticker without another visible message.
                sticker_message = await context.bot.send_sticker(
                    chat_id=message.chat_id, sticker=sticker_file,
                    reply_markup=wallet_back_reply_keyboard(),
                )
            context.user_data["support_sticker_ref"] = {
                "chat_id": int(sticker_message.chat_id), "message_id": int(sticker_message.message_id),
            }
            keyboard_installed = True
    except Exception as exc:
        logging.getLogger("worldwar3_bot").warning("Could not send support sticker with keyboard: %s", exc)
    if not keyboard_installed:
        # Fallback for Telegram clients/API wrappers that reject reply markup on
        # stickers. The invisible character installs the keyboard without a prompt.
        try:
            keyboard_message = await context.bot.send_message(
                chat_id=message.chat_id, text="\u2063", reply_markup=wallet_back_reply_keyboard(),
                disable_notification=True,
            )
            context.user_data["support_reply_keyboard_prompt_ref"] = {
                "chat_id": int(keyboard_message.chat_id), "message_id": int(keyboard_message.message_id),
            }
        except Exception as exc:
            logging.getLogger("worldwar3_bot").warning("Could not install support reply keyboard: %s", exc)


async def _notify_ticket(bot, session, ticket: SupportTicket, notice_type: str = "new", target_ids=None):
    recipients = sorted(set(int(x) for x in (target_ids if target_ids is not None else _admin_ids(session))))
    for recipient in recipients:
        try:
            msg = await bot.send_message(
                chat_id=recipient,
                text=(f"🎫 <b>درخواست پشتیبانی {_ticket_no(ticket.id)}</b>\n\n"
                      f"📂 دسته‌بندی: <b>{escape(ticket.category)}</b>\n"
                      f"👤 کاربر: <b>{escape(_user_label(session, ticket.user_telegram_id))}</b>\n"
                      f"📅 ثبت: <b>{ticket.created_at:%Y-%m-%d %H:%M}</b>\n"
                      f"📌 وضعیت: <b>{STATUS_LABELS.get(ticket.status, ticket.status)}</b>"),
                parse_mode="HTML",
                reply_markup=_markup([[_button("🔎 بازکردن درخواست", f"support:view:{ticket.id}", "success")]]),
            )
            session.add(SupportNotice(ticket_id=ticket.id, chat_id=recipient, message_id=msg.message_id, notice_type=notice_type))
            register_panel(msg.chat_id, msg.message_id, recipient)
        except Exception as exc:
            logging.getLogger("worldwar3_bot").info("Support notification could not be sent to %s: %s", recipient, exc)
    session.commit()


async def _delete_other_notices(bot, session, ticket_id: int, keep_chat_id: int):
    notices = session.scalars(select(SupportNotice).where(
        SupportNotice.ticket_id == int(ticket_id),
        SupportNotice.chat_id != int(keep_chat_id),
        SupportNotice.chat_id != int(OWNER_ID),
        SupportNotice.notice_type == "new",
    )).all()
    for notice in notices:
        try:
            await bot.delete_message(chat_id=int(notice.chat_id), message_id=int(notice.message_id))
        except Exception:
            pass
    # Keep a record of the notice rows for audit, but mark deleted via a distinct type.
    for notice in notices:
        notice.notice_type = "deleted"
    session.commit()


async def _list_tickets(query, context, session, user_id: int, role: str, bucket: str, page: int = 1,
                        owner_global: bool = False, admin_bucket_id: int | None = None):
    page = max(1, int(page or 1))
    q = select(SupportTicket).where(SupportTicket.is_draft.is_(False), SupportTicket.deleted_at.is_(None))
    back = context.user_data.get("support_back_callback") or ("support:owner:personal" if role == "owner_personal" else ("support:owner:global_home" if role.startswith("owner") else "support:admin:home"))
    if owner_global:
        if bucket == "new":
            q = q.where(SupportTicket.status == "pending_admin", SupportTicket.assigned_admin_id.is_(None), SupportTicket.is_archived.is_(False))
        elif bucket == "pending_admin":
            q = q.where(SupportTicket.status == "pending_admin", SupportTicket.is_archived.is_(False))
        elif bucket == "pending_user":
            q = q.where(SupportTicket.status == "pending_user", SupportTicket.is_archived.is_(False))
        elif bucket == "closed":
            q = q.where(SupportTicket.status == "closed", SupportTicket.is_archived.is_(False))
        elif bucket == "archive":
            q = q.where(SupportTicket.is_archived.is_(True))
        if admin_bucket_id is not None:
            q = q.where(SupportTicket.assigned_admin_id == int(admin_bucket_id))
    else:
        if role == "admin":
            if bucket == "new":
                q = q.where(SupportTicket.status == "pending_admin", or_(SupportTicket.assigned_admin_id.is_(None), SupportTicket.assigned_admin_id == int(user_id)), SupportTicket.is_archived.is_(False))
            elif bucket == "waiting_user":
                q = q.where(SupportTicket.status == "pending_user", SupportTicket.assigned_admin_id == int(user_id), SupportTicket.is_archived.is_(False))
            elif bucket == "closed":
                q = q.where(SupportTicket.status == "closed", SupportTicket.assigned_admin_id == int(user_id), SupportTicket.is_archived.is_(False))
        elif role == "owner_personal":
            if bucket == "new":
                q = q.where(SupportTicket.status == "pending_admin", SupportTicket.assigned_admin_id == int(user_id), SupportTicket.is_archived.is_(False))
            elif bucket == "waiting_user":
                q = q.where(SupportTicket.status == "pending_user", SupportTicket.assigned_admin_id == int(user_id), SupportTicket.is_archived.is_(False))
            elif bucket == "closed":
                q = q.where(SupportTicket.status == "closed", SupportTicket.assigned_admin_id == int(user_id), SupportTicket.is_archived.is_(False))
    q = q.order_by(SupportTicket.is_pinned.desc(), SupportTicket.last_message_at.desc(), SupportTicket.id.desc())
    # Keep the exact list route so Back from a ticket returns one step to the
    # same filtered list (including the selected admin and page).
    if role == "admin":
        context.user_data["support_back_callback"] = f"support:admin:list:{bucket}:{page}"
    elif role == "owner_personal":
        context.user_data["support_back_callback"] = f"support:owner:personal_list:{bucket}:{page}"
    elif owner_global and admin_bucket_id is not None:
        context.user_data["support_back_callback"] = f"support:owner:adminbucket:{bucket}:{int(admin_bucket_id)}:{page}"
    elif owner_global:
        context.user_data["support_back_callback"] = f"support:owner:global:{bucket}:{page}"
    total = int(session.scalar(select(func.count()).select_from(q.subquery())) or 0)
    tickets = session.scalars(q.offset((page - 1) * 8).limit(8)).all()
    title_map = {
        "new": "🆕 درخواست‌های جدید / در انتظار پاسخ ادمین",
        "waiting_user": "⏳ درخواست‌های در انتظار پاسخ کاربر",
        "pending_admin": "📨 درخواست‌های در انتظار پاسخ ادمین",
        "pending_user": "⏳ درخواست‌های در انتظار پاسخ کاربر",
        "closed": "📁 درخواست‌های بسته‌شده",
        "archive": "🗄️ آرشیو درخواست‌ها",
    }
    text = f"<b>{title_map.get(bucket, '📂 درخواست‌ها')}</b>\n\nتعداد: <b>{total}</b>"
    rows = []
    for ticket in tickets:
        label = f"{'📌 ' if ticket.is_pinned else ''}{_ticket_no(ticket.id)} · {ticket.category}"
        rows.append([_button(label, f"support:view:{ticket.id}")])
    if not tickets:
        empty_text = "لیست خالیه" if role == "owner_personal" else "چیزی وجود ندارد."
        await query.answer(empty_text, show_alert=True)
        return
    pages = max(1, (total + 7) // 8)
    if pages > 1:
        nav = []
        role_token = {
            "admin": "a", "owner_personal": "op",
            "owner_global_bucket": "ogb", "owner": "o",
        }.get(role, role)
        if page > 1:
            suffix = f":{int(admin_bucket_id)}" if admin_bucket_id is not None else ""
            nav.append(_button("⬅️ قبلی", f"support:listpage:{role_token}:{bucket}:{page - 1}:{'g' if owner_global else 'p'}{suffix}"))
        nav.append(_button(f"{page}/{pages}", "support:noop"))
        if page < pages:
            suffix = f":{int(admin_bucket_id)}" if admin_bucket_id is not None else ""
            nav.append(_button("بعدی ➡️", f"support:listpage:{role_token}:{bucket}:{page + 1}:{'g' if owner_global else 'p'}{suffix}"))
        rows.append(nav)
    rows.append([_button("🔙 برگشت", back, "danger")])
    await query.answer()
    await query.edit_message_text(text, parse_mode="HTML", reply_markup=_markup(rows))
    register_panel(query.message.chat_id, query.message.message_id, user_id)


async def _show_ticket(query, context, session, ticket: SupportTicket, viewer_id: int, owner: bool, user_view: bool = False):
    messages = session.scalars(select(SupportMessage).where(SupportMessage.ticket_id == ticket.id).order_by(SupportMessage.id.asc())).all()
    user = session.scalar(select(User).where(User.telegram_id == ticket.user_telegram_id))
    user_name = _user_label(session, ticket.user_telegram_id)
    assigned = "بدون مسئول" if ticket.assigned_admin_id is None else _user_label(session, ticket.assigned_admin_id)
    created = ticket.created_at.strftime("%Y-%m-%d %H:%M") if ticket.created_at else "نامشخص"
    text = (
        f"🎫 <b>درخواست {_ticket_no(ticket.id)}</b>\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"📂 دسته‌بندی: <b>{escape(ticket.category)}</b>\n"
        f"👤 کاربر: <b>{escape(user_name)}</b>\n"
        f"🆔 شناسه: <code>{ticket.user_telegram_id}</code>\n"
        f"📅 تاریخ ثبت: <b>{created}</b>\n"
        f"📌 وضعیت: <b>{STATUS_LABELS.get(ticket.status, ticket.status)}</b>\n"
    )
    if not user_view:
        text += f"👨‍💼 مسئول: <b>{escape(assigned)}</b>\n"
    text += f"💬 تعداد پیام‌ها: <b>{len(messages)}</b>\n"
    # Text summaries keep the conversation understandable even before media is replayed.
    for index, item in enumerate(messages[-12:], start=max(1, len(messages) - 11)):
        role = "کاربر" if item.sender_role == "user" else ("مالک" if item.sender_role == "owner" else "ادمین")
        snippet = item.text or item.caption or f"[{item.content_type}]"
        snippet = " ".join(str(snippet).split())[:180]
        text += f"\n{index}. <b>{role}:</b> {escape(snippet)}"
    notes = []
    if not user_view:
        notes = session.scalars(select(SupportPrivateNote).where(SupportPrivateNote.ticket_id == ticket.id).order_by(SupportPrivateNote.created_at.desc()).limit(5)).all()
        if notes:
            text += "\n\n📝 <b>یادداشت‌های خصوصی اخیر</b>"
            for note in notes:
                text += f"\n• {escape(note.note[:160])}"
    if user_view:
        back = context.user_data.get("support_user_ticket_back_callback") or context.user_data.get("support_back_callback") or "support:mine"
    else:
        back = f"support:release_back:{ticket.id}"
    await query.edit_message_text(text[:3900], parse_mode="HTML", reply_markup=_ticket_detail_keyboard(ticket, viewer_id, owner, user_view, back))
    register_panel(query.message.chat_id, query.message.message_id, viewer_id)
    # Staff can inspect attachments immediately; users replay selected messages
    # from the paginated "لیست پیام‌ها" screen.
    if not user_view:
        for item in messages:
            if item.content_type != "text":
                await _replay_message(context.bot, viewer_id, item)


async def _owner_admin_buckets(query, session, bucket: str, viewer_id: int):
    status = "pending_admin" if bucket == "pending_admin" else "pending_user"
    rows = []
    assigned_rows = session.execute(
        select(SupportTicket.assigned_admin_id, func.count(SupportTicket.id))
        .where(SupportTicket.is_draft.is_(False), SupportTicket.deleted_at.is_(None),
               SupportTicket.is_archived.is_(False), SupportTicket.status == status,
               SupportTicket.assigned_admin_id.is_not(None))
        .group_by(SupportTicket.assigned_admin_id)
        .order_by(func.count(SupportTicket.id).desc())
    ).all()
    for admin_id, count in assigned_rows:
        display_name = "👑 مالک" if int(admin_id) == int(OWNER_ID or 0) else _user_label(session, int(admin_id))
        rows.append([_button(f"👨‍💼 {display_name} · {count} درخواست", f"support:owner:adminbucket:{bucket}:{int(admin_id)}:1")])
    label = "در انتظار پاسخ ادمین" if status == "pending_admin" else "در انتظار پاسخ کاربر"
    text = f"👥 <b>ادمین‌های دارای درخواست {label}</b>"
    if not rows:
        await query.answer("لیست خالیه", show_alert=True)
        return
    rows.append([_button("🔙 برگشت", "support:owner:requests", "danger")])
    await query.answer()
    await query.edit_message_text(text, parse_mode="HTML", reply_markup=_markup(rows))
    register_panel(query.message.chat_id, query.message.message_id, viewer_id)


async def _owner_stats(query, session, viewer_id: int):
    now = datetime.utcnow()
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    week = today - timedelta(days=today.weekday())
    month = today.replace(day=1)
    base = select(SupportTicket).where(SupportTicket.is_draft.is_(False), SupportTicket.deleted_at.is_(None))
    total = int(session.scalar(select(func.count()).select_from(base.subquery())) or 0)
    today_count = int(session.scalar(select(func.count(SupportTicket.id)).where(SupportTicket.created_at >= today, SupportTicket.is_draft.is_(False), SupportTicket.deleted_at.is_(None))) or 0)
    week_count = int(session.scalar(select(func.count(SupportTicket.id)).where(SupportTicket.created_at >= week, SupportTicket.is_draft.is_(False), SupportTicket.deleted_at.is_(None))) or 0)
    month_count = int(session.scalar(select(func.count(SupportTicket.id)).where(SupportTicket.created_at >= month, SupportTicket.is_draft.is_(False), SupportTicket.deleted_at.is_(None))) or 0)
    counts = {}
    for status, label in STATUS_LABELS.items():
        counts[label] = int(session.scalar(select(func.count(SupportTicket.id)).where(SupportTicket.status == status, SupportTicket.is_draft.is_(False), SupportTicket.deleted_at.is_(None))) or 0)
    closed = session.scalars(select(SupportTicket).where(SupportTicket.closed_at.is_not(None), SupportTicket.is_draft.is_(False), SupportTicket.deleted_at.is_(None))).all()
    all_tickets = session.scalars(select(SupportTicket).where(SupportTicket.is_draft.is_(False), SupportTicket.deleted_at.is_(None))).all()
    response_durations = [(t.first_response_at - t.created_at).total_seconds() for t in all_tickets if t.first_response_at and t.created_at]
    solve_durations = [(t.closed_at - t.created_at).total_seconds() for t in closed if t.closed_at and t.created_at]
    avg_response = (sum(response_durations) / len(response_durations) / 3600) if response_durations else 0
    avg_solve = (sum(solve_durations) / len(solve_durations) / 3600) if solve_durations else 0
    by_category = {}
    for cat, count in session.execute(select(SupportTicket.category, func.count(SupportTicket.id)).where(SupportTicket.is_draft.is_(False), SupportTicket.deleted_at.is_(None)).group_by(SupportTicket.category)).all():
        by_category[cat] = count
    text = (
        "📊 <b>آمار کلی پشتیبانی</b>\n━━━━━━━━━━━━━━━━━━\n"
        f"🎫 کل درخواست‌ها: <b>{total}</b>\n"
        f"📅 امروز: <b>{today_count}</b>\n"
        f"📆 این هفته: <b>{week_count}</b>\n"
        f"🗓 این ماه: <b>{month_count}</b>\n\n"
        + "\n".join(f"{label}: <b>{count}</b>" for label, count in counts.items())
        + f"\n\n⏱ میانگین پاسخ اولیه: <b>{avg_response:.2f} ساعت</b>"
        + f"\n✅ میانگین زمان حل: <b>{avg_solve:.2f} ساعت</b>"
        + "\n\n📂 <b>تفکیک دسته‌بندی</b>"
        + ("\n" + "\n".join(f"• {escape(k)}: <b>{v}</b>" for k, v in by_category.items()) if by_category else "\nموردی ثبت نشده است.")
    )
    markup = _markup([[_button("🔙 برگشت", "support:owner:global_home", "danger")]])
    await query.edit_message_text(text[:3900], parse_mode="HTML", reply_markup=markup)
    register_panel(query.message.chat_id, query.message.message_id, viewer_id)


async def _owner_performance(query, session, viewer_id: int, page: int = 1, back_callback: str = "support:owner:global_home"):
    """Owner is pinned first; remaining admins are ranked by handled ticket count."""
    page = max(1, int(page or 1))
    admin_ids = _admin_ids(session)
    if OWNER_ID and int(OWNER_ID) not in admin_ids:
        admin_ids.append(int(OWNER_ID))
    stats = []
    for aid in sorted(set(int(x) for x in admin_ids)):
        total = int(session.scalar(select(func.count(SupportTicket.id)).where(
            SupportTicket.assigned_admin_id == aid, SupportTicket.is_draft.is_(False), SupportTicket.deleted_at.is_(None)
        )) or 0)
        active = int(session.scalar(select(func.count(SupportTicket.id)).where(
            SupportTicket.assigned_admin_id == aid, SupportTicket.status != "closed",
            SupportTicket.is_draft.is_(False), SupportTicket.deleted_at.is_(None)
        )) or 0)
        closed = int(session.scalar(select(func.count(SupportTicket.id)).where(
            SupportTicket.assigned_admin_id == aid, SupportTicket.status == "closed",
            SupportTicket.is_draft.is_(False), SupportTicket.deleted_at.is_(None)
        )) or 0)
        waiting_user = int(session.scalar(select(func.count(SupportTicket.id)).where(
            SupportTicket.assigned_admin_id == aid, SupportTicket.status == "pending_user",
            SupportTicket.is_draft.is_(False), SupportTicket.deleted_at.is_(None)
        )) or 0)
        waiting_admin = int(session.scalar(select(func.count(SupportTicket.id)).where(
            SupportTicket.assigned_admin_id == aid, SupportTicket.status == "pending_admin",
            SupportTicket.is_draft.is_(False), SupportTicket.deleted_at.is_(None)
        )) or 0)
        last_activity = session.scalar(select(func.max(SupportActionLog.created_at)).where(SupportActionLog.actor_telegram_id == aid))
        name = "👑 مالک" if OWNER_ID and aid == int(OWNER_ID) else _user_label(session, aid)
        stats.append({
            "id": aid, "name": name, "total": total, "active": active,
            "closed": closed, "waiting_user": waiting_user,
            "waiting_admin": waiting_admin, "last": last_activity,
        })
    owner_rows = [x for x in stats if OWNER_ID and x["id"] == int(OWNER_ID)]
    other_rows = sorted(
        (x for x in stats if not (OWNER_ID and x["id"] == int(OWNER_ID))),
        key=lambda x: (-x["total"], -x["closed"], -x["active"], x["id"]),
    )
    ordered = owner_rows[:1] + other_rows
    page_size = 5
    pages = max(1, (len(ordered) + page_size - 1) // page_size)
    page = min(page, pages)
    current = ordered[(page - 1) * page_size: page * page_size]
    lines = [f"👨‍💼 <b>عملکرد ادمین‌های پشتیبانی</b> · صفحه {page}/{pages}"]
    for index, item in enumerate(current, start=(page - 1) * page_size + 1):
        last_text = item["last"].strftime("%Y-%m-%d %H:%M") if item["last"] else "ثبت نشده"
        lines.append(
            f"\n\n<b>{index}. {escape(item['name'])}</b>\n"
            f"کل رسیدگی‌شده: <b>{item['total']}</b> · فعال: <b>{item['active']}</b> · بسته: <b>{item['closed']}</b>\n"
            f"منتظر پاسخ ادمین: <b>{item['waiting_admin']}</b> · منتظر پاسخ کاربر: <b>{item['waiting_user']}</b>\n"
            f"آخرین فعالیت: {last_text}"
        )
    rows = []
    if pages > 1:
        nav = []
        if page > 1:
            nav.append(_button("⬅️ قبلی", f"support:owner:performance:{page - 1}"))
        nav.append(_button(f"{page}/{pages}", "support:noop"))
        if page < pages:
            nav.append(_button("بعدی ➡️", f"support:owner:performance:{page + 1}"))
        rows.append(nav)
    rows.append([_button("🔙 برگشت", back_callback, "danger")])
    await query.edit_message_text("".join(lines)[:3900], parse_mode="HTML", reply_markup=_markup(rows))
    register_panel(query.message.chat_id, query.message.message_id, viewer_id)


async def _owner_action_history(query, session, viewer_id: int):
    entries = session.scalars(select(SupportActionLog).order_by(SupportActionLog.created_at.desc()).limit(40)).all()
    action_labels = {
        "ticket_created": "درخواست جدید ثبت شد", "claim": "درخواست توسط ادمین دریافت شد",
        "reply": "پاسخ ادمین برای کاربر ارسال شد", "user_reply": "کاربر به درخواست پاسخ داد",
        "close": "درخواست بسته شد", "reopen": "درخواست بازگشایی شد",
        "assign": "مسئول درخواست تعیین یا تغییر کرد", "unlock": "قفل و مسئول درخواست آزاد شد",
        "release_lock": "ادمین از صفحه درخواست خارج شد و قفل آزاد شد",
        "assignment_expired": "مهلت اختصاص درخواست پایان یافت",
        "pin": "وضعیت سنجاق درخواست تغییر کرد", "archive": "وضعیت آرشیو درخواست تغییر کرد",
        "soft_delete": "درخواست از فهرست اصلی حذف شد", "private_note": "یادداشت خصوصی ثبت شد",
        "block_user": "کاربر از پشتیبانی مسدود شد", "unblock_user": "مسدودیت کاربر از پشتیبانی برداشته شد",
        "setting_change": "تنظیمات محدودیت پشتیبانی تغییر کرد", "working_hours_change": "ساعات فعالیت پشتیبانی تغییر کرد",
        "blocked_support_attempt": "کاربر مسدودشده تلاش کرد از پشتیبانی استفاده کند",
    }
    lines = ["📜 <b>تاریخچه اقدامات مدیریتی پشتیبانی</b>"]
    for item in entries:
        when = item.created_at.strftime("%Y-%m-%d %H:%M") if item.created_at else ""
        ticket = _ticket_no(item.ticket_id) if item.ticket_id else "—"
        action_text = action_labels.get(item.action, item.action.replace("_", " "))
        details = (item.details or "").strip()
        details = details.replace("assigned_to_owner", "اختصاص به مالک").replace("previous=", "مسئول قبلی: ").replace("assigned_to=", "مسئول جدید: ").replace("user=", "شناسه کاربر: ").replace("reason=", "دلیل: ")
        setting_names = {
            "max_open_tickets": "حداکثر تیکت باز هر کاربر",
            "daily_ticket_limit": "حداکثر درخواست در ۲۴ ساعت",
            "cooldown_minutes": "فاصله ثبت درخواست به دقیقه",
            "lock_minutes": "مهلت قفل ادمین به دقیقه",
            "working_hours": "ساعات فعالیت پشتیبانی",
        }
        if item.action == "setting_change" and "=" in details:
            key, value = details.split("=", 1)
            details = f"{setting_names.get(key.strip(), key.strip())}: {value.strip()}"
        elif item.action == "pin":
            details = "درخواست سنجاق شد." if details.lower() == "true" else "سنجاق درخواست برداشته شد."
        elif item.action == "archive":
            details = "درخواست به آرشیو منتقل شد." if details.lower() == "true" else "درخواست از آرشیو خارج شد."
        elif item.action == "unlock" and details:
            details = f"تخصیص قبلی: {details}"
        lines.append(f"\n• {when} · شناسه: <code>{item.actor_telegram_id}</code> · {escape(action_text)} · {ticket}")
        if details:
            lines.append(f"\n  توضیحات: {escape(details[:180])}")
    if not entries:
        lines.append("\n\nاقدامی ثبت نشده است.")
    await query.edit_message_text("".join(lines)[:3900], parse_mode="HTML", reply_markup=_markup([[_button("🔙 برگشت", "support:owner:global_home", "danger")]]))
    register_panel(query.message.chat_id, query.message.message_id, viewer_id)


def _working_hour_rows(session):
    raw = _setting(session, "working_hours")
    try:
        value = json.loads(raw) if raw else []
        if isinstance(value, list):
            return [x for x in value if isinstance(x, dict) and x.get("name") and x.get("start") and x.get("end")]
    except Exception:
        pass
    # Convert the former single-range text into a named shift for display.
    legacy = str(raw or "").strip()
    match = re.search(r"(\d{1,2}:\d{2})\s*(?:تا|-|–)\s*(\d{1,2}:\d{2})", legacy)
    if match:
        return [{"name": "ساعات قبلی", "start": match.group(1), "end": match.group(2)}]
    return []


def _save_working_hour_rows(session, rows):
    _set_setting(session, "working_hours", json.dumps(rows, ensure_ascii=False))


def _format_working_hours(rows):
    if not rows:
        return "ثبت نشده"
    return "\n".join(f"• {escape(str(x['name']))}: <b>{escape(str(x['start']))}</b> تا <b>{escape(str(x['end']))}</b>" for x in rows)


def _owner_security_content(session):
    hours = _working_hour_rows(session)
    text = (
        "🛡️ <b>امنیت و محدودیت‌های پشتیبانی</b>\n\n"
        f"حداکثر تیکت باز هر کاربر: <b>{_setting(session, 'max_open_tickets')}</b>\n"
        f"حداکثر درخواست روزانه: <b>{_setting(session, 'daily_ticket_limit')}</b>\n"
        f"فاصله ثبت درخواست جدید: <b>{_setting(session, 'cooldown_minutes')}</b> دقیقه\n"
        f"مهلت قفل ادمین: <b>{_setting(session, 'lock_minutes')}</b> دقیقه\n"
        f"\n🕒 <b>ساعات فعالیت ثبت‌شده</b>\n{_format_working_hours(hours)}\n\n"
        "مهلت قفل یعنی اگر ادمین یک درخواست را دریافت کند اما تا پایان این مدت پاسخی ثبت نکند، قفل آن خودکار آزاد می‌شود تا درخواست معطل نماند."
    )
    rows = [
        [_button("👥 مدیریت مسدودسازی کاربران", "support:owner:block_menu", "danger")],
        [_button("⚙️ تنظیم محدودیت‌ها", "support:owner:settings", "primary")],
        [_button("🕒 تنظیم ساعات فعالیت", "support:owner:working_hours", "primary")],
        [_button("🔙 برگشت", "support:owner:global_home", "danger")],
    ]
    return text, _markup(rows)


async def _owner_security(query, session, viewer_id: int):
    text, markup = _owner_security_content(session)
    await query.edit_message_text(text, parse_mode="HTML", reply_markup=markup)
    register_panel(query.message.chat_id, query.message.message_id, viewer_id)


async def _owner_block_menu(query, viewer_id: int):
    markup = _markup([
        [_button("🚫 مسدودکردن کاربر", "support:owner:block_input", "danger")],
        [_button("✅ رفع مسدودیت کاربر", "support:owner:unblock_input", "success")],
        [_button("📋 کاربران مسدودشده", "support:owner:blocked_list:1", "primary")],
        [_button("🔙 برگشت", "support:owner:security", "danger")],
    ])
    await query.edit_message_text("👥 <b>مدیریت مسدودسازی کاربران</b>\n\nعملیات موردنظر را انتخاب کنید:", parse_mode="HTML", reply_markup=markup)
    register_panel(query.message.chat_id, query.message.message_id, viewer_id)


def _owner_settings_keyboard(session):
    keys = [
        ("max_open_tickets", "حداکثر تیکت باز هر کاربر"),
        ("daily_ticket_limit", "حداکثر درخواست روزانه"),
        ("cooldown_minutes", "فاصله ثبت درخواست (دقیقه)"),
        ("lock_minutes", "مهلت قفل ادمین (دقیقه)"),
    ]
    rows = [[_button(f"{label}: {_setting(session, key)}", f"support:owner:set:{key}")] for key, label in keys]
    rows.append([_button("🔙 برگشت", "support:owner:security", "danger")])
    return _markup(rows)


async def _owner_settings(query, session, viewer_id: int):
    await query.edit_message_text(
        "⚙️ <b>تنظیم محدودیت‌های پشتیبانی</b>\n\nمقدار هر محدودیت را برحسب واحد نوشته‌شده انتخاب کنید.",
        parse_mode="HTML", reply_markup=_owner_settings_keyboard(session),
    )
    register_panel(query.message.chat_id, query.message.message_id, viewer_id)


async def _owner_working_hours(query, session, viewer_id: int):
    rows = _working_hour_rows(session)
    text = "🕒 <b>مدیریت ساعات فعالیت پشتیبانی</b>\n\n" + _format_working_hours(rows)
    markup = _markup([
        [_button("➕ افزودن ساعت فعالیت", "support:owner:hours_add", "success")],
        [_button("➖ حذف ساعت فعالیت", "support:owner:hours_remove", "danger")],
        [_button("📋 لیست ساعات فعالیت", "support:owner:hours_list", "primary")],
        [_button("🔙 برگشت", "support:owner:security", "danger")],
    ])
    await query.edit_message_text(text, parse_mode="HTML", reply_markup=markup)
    register_panel(query.message.chat_id, query.message.message_id, viewer_id)


async def _owner_hours_list(query, session, viewer_id: int):
    rows = _working_hour_rows(session)
    text = "📋 <b>لیست ساعات فعالیت</b>\n\n" + _format_working_hours(rows)
    await query.edit_message_text(text, parse_mode="HTML", reply_markup=_markup([[_button("🔙 برگشت", "support:owner:working_hours", "danger")]]))
    register_panel(query.message.chat_id, query.message.message_id, viewer_id)


async def _owner_hours_remove_menu(query, session, viewer_id: int):
    hours = _working_hour_rows(session)
    if not hours:
        await query.answer("لیست خالیه", show_alert=True)
        return
    rows = [[_button(f"🗑️ {x['name']} · {x['start']} تا {x['end']}", f"support:owner:hours_remove_item:{i}", "danger")] for i, x in enumerate(hours)]
    rows.append([_button("🔙 برگشت", "support:owner:working_hours", "primary")])
    await query.answer()
    await query.edit_message_text("➖ <b>انتخاب نوبت برای حذف</b>", parse_mode="HTML", reply_markup=_markup(rows))
    register_panel(query.message.chat_id, query.message.message_id, viewer_id)


def _support_user_identity(session, user: User) -> str:
    countries = session.scalars(select(Country.title).where(Country.leader_user_id == int(user.telegram_id)).order_by(Country.title.asc())).all()
    country_text = "، ".join(countries[:5]) if countries else "ثبت نشده"
    username = f"@{user.username}" if user.username else "ثبت نشده"
    return (
        f"👤 نام: <b>{escape(' '.join(x for x in (user.first_name, user.last_name) if x) or 'بدون نام')}</b>\n"
        f"🆔 آیدی عددی: <code>{user.telegram_id}</code>\n"
        f"🔤 یوزرنیم: <b>{escape(username)}</b>\n"
        f"📱 تلفن: <b>{escape(user.phone_number or 'ثبت نشده')}</b>\n"
        f"🌍 کشور: <b>{escape(country_text)}</b>"
    )


def _normalize_phone(value: str) -> str:
    return "".join(ch for ch in str(value or "") if ch.isdigit())


def _resolve_support_user(session, raw: str):
    """Resolve a user by numeric Telegram ID, username, phone or country title."""
    value = " ".join(str(raw or "").strip().split())
    if not value:
        return None, "مقداری وارد نشده است."
    if value.isdigit():
        user = session.scalar(select(User).where(User.telegram_id == int(value)))
        return (user, None) if user else (None, "کاربری با این آیدی عددی پیدا نشد.")

    username = value[1:] if value.startswith("@") else value
    user = session.scalar(select(User).where(func.lower(User.username) == username.lower()))
    if user:
        return user, None

    phone_digits = _normalize_phone(value)
    if len(phone_digits) >= 7:
        candidates = session.scalars(select(User).where(User.phone_number.is_not(None))).all()
        matches = [u for u in candidates if _normalize_phone(u.phone_number) == phone_digits]
        if len(matches) == 1:
            return matches[0], None
        if len(matches) > 1:
            return None, "این شماره برای چند حساب ثبت شده است؛ لطفاً آیدی یا یوزرنیم را وارد کنید."

    country_ids = set(session.scalars(select(Country.leader_user_id).where(func.lower(Country.title) == value.lower())).all())
    country_users = session.scalars(select(User).where(User.telegram_id.in_(country_ids))).all() if country_ids else []
    if len(country_users) == 1:
        return country_users[0], None
    if len(country_users) > 1:
        return None, "چند کاربر با این نام کشور پیدا شد؛ لطفاً آیدی، یوزرنیم یا شماره تلفن را وارد کنید."
    return None, "کاربری با این آیدی، یوزرنیم، شماره تلفن یا نام کشور پیدا نشد."


async def _show_blocked(query, session, viewer_id: int, page: int = 1):
    page_size = 5
    total = int(session.scalar(select(func.count(SupportBlock.id))) or 0)
    if not total:
        await query.answer("فهرست خالی است.", show_alert=True)
        return
    pages = max(1, (total + page_size - 1) // page_size)
    page = max(1, min(int(page or 1), pages))
    items = session.scalars(select(SupportBlock).order_by(SupportBlock.created_at.desc(), SupportBlock.id.desc())
                            .offset((page - 1) * page_size).limit(page_size)).all()
    lines = [f"📋 <b>کاربران مسدودشده</b> · صفحه {page}/{pages}"]
    rows = []
    for item in items:
        user = session.scalar(select(User).where(User.telegram_id == item.user_telegram_id))
        if user:
            display_name = " ".join(x for x in (user.first_name, user.last_name) if x) or "بدون نام"
            username = f"@{user.username}" if user.username else "بدون یوزرنیم"
            phone = user.phone_number or "بدون تلفن"
            countries = session.scalars(select(Country.title).where(Country.leader_user_id == int(user.telegram_id)).order_by(Country.title.asc())).all()
            country_text = "، ".join(countries[:3]) if countries else "بدون کشور"
            lines.append(f"\n• <b>{escape(display_name)}</b> · <code>{user.telegram_id}</code>\n  {escape(username)} · {escape(phone)}\n  کشور: {escape(country_text)}")
            label = f"👤 {display_name[:22]} · {user.telegram_id}"
        else:
            lines.append(f"\n• کاربر <code>{item.user_telegram_id}</code> در جدول کاربران پیدا نشد.")
            label = f"👤 {item.user_telegram_id}"
        rows.append([_button(label[:64], f"support:owner:blocked_user:{item.user_telegram_id}:{page}", "primary")])
    if pages > 1:
        nav = []
        if page > 1:
            nav.append(_button("⬅️ قبلی", f"support:owner:blocked_list:{page-1}"))
        nav.append(_button(f"{page}/{pages}", "support:noop"))
        if page < pages:
            nav.append(_button("بعدی ➡️", f"support:owner:blocked_list:{page+1}"))
        rows.append(nav)
    rows.append([_button("🔙 برگشت", "support:owner:block_menu", "danger")])
    await query.answer()
    await query.edit_message_text("".join(lines)[:3900], parse_mode="HTML", reply_markup=_markup(rows))
    register_panel(query.message.chat_id, query.message.message_id, viewer_id)


async def _show_blocked_user(query, session, user_id: int, page: int, viewer_id: int):
    block = session.scalar(select(SupportBlock).where(SupportBlock.user_telegram_id == int(user_id)))
    if block is None:
        await query.answer("این کاربر در فهرست مسدودشده‌ها نیست.", show_alert=True)
        return
    user = session.scalar(select(User).where(User.telegram_id == int(user_id)))
    if user:
        text = "👤 <b>مشخصات کاربر مسدودشده</b>\n\n" + _support_user_identity(session, user)
    else:
        text = f"👤 <b>کاربر مسدودشده</b>\n\nآیدی: <code>{user_id}</code>"
    text += f"\n\n📝 دلیل: <b>{escape(block.reason or 'بدون دلیل')}</b>"
    markup = _markup([
        [_button("✅ رفع مسدودیت", f"support:owner:unblock_target:{user_id}:{page}", "success")],
        [_button("🔙 برگشت به فهرست", f"support:owner:blocked_list:{page}", "danger")],
    ])
    await query.answer()
    await query.edit_message_text(text, parse_mode="HTML", reply_markup=markup)
    register_panel(query.message.chat_id, query.message.message_id, viewer_id)


async def _owner_assign_menu(query, session, ticket_id: int, viewer_id: int):
    rows = [[_button("👑 اختصاص به مالک", f"support:owner:assign_to:{ticket_id}:{int(OWNER_ID)}", "success")]]
    for aid in session.scalars(select(Admin.telegram_id).order_by(Admin.created_at.asc())).all():
        if OWNER_ID and int(aid) == int(OWNER_ID):
            continue
        rows.append([_button(f"👨‍💼 {_user_label(session, int(aid))}", f"support:owner:assign_to:{ticket_id}:{int(aid)}")])
    rows.append([_button("🔙 برگشت", f"support:view:{ticket_id}", "danger")])
    await query.edit_message_text(f"👤 <b>انتخاب مسئول درخواست {_ticket_no(ticket_id)}</b>", parse_mode="HTML", reply_markup=_markup(rows))
    register_panel(query.message.chat_id, query.message.message_id, viewer_id)


async def _owner_search_prompt(query, context, viewer_id: int):
    context.user_data["support_owner_input"] = {"mode": "search"}
    await query.edit_message_text("🔎 شماره تیکت (مثلاً WW3-000123) یا شناسه عددی کاربر را ارسال کنید.", reply_markup=_markup([[_button("🔙 برگشت", "support:owner:global_home", "danger")]]))
    register_panel(query.message.chat_id, query.message.message_id, viewer_id)


async def _owner_list_search_results(message, context, session, raw: str, viewer_id: int):
    text = (raw or "").strip()
    q = select(SupportTicket).where(SupportTicket.is_draft.is_(False), SupportTicket.deleted_at.is_(None))
    ticket_id = None
    cleaned = text.upper().replace("WW3-", "").strip()
    if cleaned.isdigit():
        number = int(cleaned)
        # Prefer an exact ticket ID; if not found, search by user's Telegram ID.
        exact = session.get(SupportTicket, number)
        if exact and not exact.is_draft and exact.deleted_at is None:
            ticket_id = exact.id
        else:
            q = q.where(SupportTicket.user_telegram_id == number)
    elif text.upper().startswith("WW3-"):
        pass
    else:
        status_match = next((key for key, label in STATUS_LABELS.items() if text.lower() in label.lower() or label.lower() in text.lower()), None)
        if status_match:
            q = q.where(SupportTicket.status == status_match)
        else:
            date_match = None
            try:
                date_match = datetime.strptime(text, "%Y-%m-%d")
            except Exception:
                pass
            if date_match:
                q = q.where(SupportTicket.created_at >= date_match, SupportTicket.created_at < date_match + timedelta(days=1))
            else:
                user_ids = list(session.scalars(select(User.telegram_id).where(or_(
                    User.first_name.ilike(f"%{text}%"), User.last_name.ilike(f"%{text}%"), User.username.ilike(f"%{text.lstrip('@')}%")
                ))).all())
                q = q.where(or_(SupportTicket.category.ilike(f"%{text}%"), SupportTicket.user_telegram_id.in_(user_ids)))
    if ticket_id:
        q = q.where(SupportTicket.id == ticket_id)
    tickets = session.scalars(q.order_by(SupportTicket.id.desc()).limit(20)).all()
    lines = ["🔎 <b>نتایج جست‌وجو</b>"]
    rows = []
    for ticket in tickets:
        rows.append([_button(f"{_ticket_no(ticket.id)} · {ticket.category}", f"support:view:{ticket.id}")])
    if not tickets:
        lines.append("\nموردی پیدا نشد.")
    rows.append([_button("🔙 برگشت", "support:owner:global_home", "danger")])
    sent = await message.reply_text("".join(lines), parse_mode="HTML", reply_markup=_markup(rows))
    register_panel(sent.chat_id, sent.message_id, viewer_id)


async def _create_notice_for_ticket(bot, session, ticket, notice_type, recipients):
    await _notify_ticket(bot, session, ticket, notice_type=notice_type, target_ids=recipients)


async def _expire_stale_support_assignments(bot, session):
    now = datetime.utcnow()
    expired = session.scalars(select(SupportTicket).where(
        SupportTicket.is_draft.is_(False), SupportTicket.deleted_at.is_(None),
        SupportTicket.status == "pending_admin", SupportTicket.assigned_admin_id.is_not(None),
        SupportTicket.lock_expires_at.is_not(None), SupportTicket.lock_expires_at < now,
    )).all()
    if not expired:
        return
    ids = []
    for ticket in expired:
        previous = ticket.assigned_admin_id
        ticket.assigned_admin_id = None
        ticket.lock_owner_id = None
        ticket.lock_expires_at = None
        ticket.updated_at = now
        ids.append(ticket.id)
        _log(session, int(OWNER_ID or 0), "assignment_expired", ticket.id, f"previous={previous}")
    session.commit()
    for ticket_id in ids:
        ticket = session.get(SupportTicket, ticket_id)
        if ticket:
            await _notify_ticket(bot, session, ticket, "new", _admin_ids(session))


async def _refresh_ticket_panel(context, session, ticket: SupportTicket, viewer_id: int, owner: bool, user_view: bool = False):
    """Refresh the existing ticket panel after an input; never send a replacement message."""
    if ticket is None:
        return
    messages = session.scalars(
        select(SupportMessage).where(SupportMessage.ticket_id == ticket.id).order_by(SupportMessage.id.asc())
    ).all()
    user_name = _user_label(session, ticket.user_telegram_id)
    assigned = "بدون مسئول" if ticket.assigned_admin_id is None else _user_label(session, ticket.assigned_admin_id)
    created = ticket.created_at.strftime("%Y-%m-%d %H:%M") if ticket.created_at else "نامشخص"
    text = (
        f"🎫 <b>درخواست {_ticket_no(ticket.id)}</b>\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"📂 دسته‌بندی: <b>{escape(ticket.category)}</b>\n"
        f"👤 کاربر: <b>{escape(user_name)}</b>\n"
        f"🆔 شناسه: <code>{ticket.user_telegram_id}</code>\n"
        f"📅 تاریخ ثبت: <b>{created}</b>\n"
        f"📌 وضعیت: <b>{STATUS_LABELS.get(ticket.status, ticket.status)}</b>\n"
    )
    if not user_view:
        text += f"👨‍💼 مسئول: <b>{escape(assigned)}</b>\n"
    text += f"💬 تعداد پیام‌ها: <b>{len(messages)}</b>\n"
    for index, item in enumerate(messages[-12:], start=max(1, len(messages) - 11)):
        role = "کاربر" if item.sender_role == "user" else ("مالک" if item.sender_role == "owner" else "ادمین")
        snippet = item.text or item.caption or f"[{item.content_type}]"
        snippet = " ".join(str(snippet).split())[:180]
        text += f"\n{index}. <b>{role}:</b> {escape(snippet)}"
    if not user_view:
        notes = session.scalars(
            select(SupportPrivateNote).where(SupportPrivateNote.ticket_id == ticket.id)
            .order_by(SupportPrivateNote.created_at.desc()).limit(5)
        ).all()
        if notes:
            text += "\n\n📝 <b>یادداشت‌های خصوصی اخیر</b>"
            for note in notes:
                text += f"\n• {escape(note.note[:160])}"
    if user_view:
        back = f"support:user_ticket:{ticket.id}"
    else:
        back = f"support:release_back:{ticket.id}"
    markup = _ticket_detail_keyboard(ticket, viewer_id, owner, user_view, back)
    panel_ref = _capture_panel_ref(context)
    await _edit_support_panel(context, panel_ref, text[:3900], markup, user_id=viewer_id)


async def _owner_search_results_to_panel(context, session, raw: str, viewer_id: int, panel_ref):
    text = (raw or "").strip()
    q = select(SupportTicket).where(SupportTicket.is_draft.is_(False), SupportTicket.deleted_at.is_(None))
    ticket_id = None
    cleaned = text.upper().replace("WW3-", "").strip()
    if cleaned.isdigit():
        number = int(cleaned)
        exact = session.get(SupportTicket, number)
        if exact and not exact.is_draft and exact.deleted_at is None:
            ticket_id = exact.id
        else:
            q = q.where(SupportTicket.user_telegram_id == number)
    else:
        status_match = next((key for key, label in STATUS_LABELS.items() if text.lower() in label.lower() or label.lower() in text.lower()), None)
        if status_match:
            q = q.where(SupportTicket.status == status_match)
        else:
            date_match = None
            try:
                date_match = datetime.strptime(text, "%Y-%m-%d")
            except Exception:
                pass
            if date_match:
                q = q.where(SupportTicket.created_at >= date_match, SupportTicket.created_at < date_match + timedelta(days=1))
            else:
                user_ids = list(session.scalars(select(User.telegram_id).where(or_(
                    User.first_name.ilike(f"%{text}%"), User.last_name.ilike(f"%{text}%"), User.username.ilike(f"%{text.lstrip('@')}%")
                ))).all())
                q = q.where(or_(SupportTicket.category.ilike(f"%{text}%"), SupportTicket.user_telegram_id.in_(user_ids)))
    if ticket_id:
        q = q.where(SupportTicket.id == ticket_id)
    tickets = session.scalars(q.order_by(SupportTicket.id.desc()).limit(20)).all()
    rows = [[_button(f"{_ticket_no(ticket.id)} · {ticket.category}", f"support:view:{ticket.id}")] for ticket in tickets]
    if not tickets:
        result_text = "🔎 <b>نتایج جست‌وجو</b>\n\nموردی پیدا نشد."
    else:
        result_text = f"🔎 <b>نتایج جست‌وجو</b>\n\nتعداد نتایج: {len(tickets)}"
    rows.append([_button("🔙 برگشت", "support:owner:global_home", "danger")])
    await _edit_support_panel(context, panel_ref, result_text, _markup(rows), user_id=viewer_id)


async def handle_support_message(update: Update, context: ContextTypes.DEFAULT_TYPE, session, user) -> bool:
    """Consume support inputs, delete the sender message, and edit the same panel."""
    message = update.effective_message
    if message is None or update.effective_user is None or message.chat.type != "private":
        return False
    uid = int(update.effective_user.id)
    is_owner_user = is_owner(uid, OWNER_ID)
    is_admin_user = is_admin(session, uid, OWNER_ID)
    panel_ref = _capture_panel_ref(context)

    async def delete_source():
        try:
            await message.delete()
        except Exception:
            pass

    # Draft content is staged in memory. It is persisted only after the user
    # presses the add-more confirmation or the final submit button.
    draft_id = context.user_data.get("support_draft_ticket_id")
    if draft_id:
        ticket = session.get(SupportTicket, int(draft_id))
        if ticket is None or int(ticket.user_telegram_id) != uid or not ticket.is_draft:
            context.user_data.pop("support_draft_ticket_id", None)
            context.user_data.pop("support_draft_pending_items", None)
            return False
        if _is_support_blocked(session, uid):
            _log(session, uid, "blocked_support_attempt", ticket.id, "کاربر مسدودشده تلاش کرد پیام ارسال کند")
            session.commit()
            await delete_source()
            await _edit_support_panel(context, panel_ref, "⛔ دسترسی شما به پشتیبانی مسدود شده است.", _markup([[_button("🔙 بازگشت", "support:home", "danger")]]), user_id=uid)
            return True
        if (message.text or "").strip().startswith("/"):
            _clear_support_waiting(context)
            return False
        pending = list(context.user_data.get("support_draft_pending_items") or [])
        if pending:
            # Do not silently stage another message: the previous one must be
            # explicitly accepted with the Yes/Add Another Message button first.
            await delete_source()
            await _edit_support_panel(
                context, panel_ref,
                "⚠️ پیام قبلی هنوز در انتظار تأیید است. ابتدا «بله، پیام دیگری اضافه می‌کنم» را بزنید یا با «خیر، تأیید و ارسال درخواست» درخواست را نهایی کنید. پیام جدیدی که پیش از انتخاب دکمه فرستادید به درخواست اضافه نشده است.",
                _markup([
                    [_button("➕ بله، پیام دیگری اضافه می‌کنم", f"support:more:yes:{ticket.id}", "success")],
                    [_button("✅ خیر، تأیید و ارسال درخواست", f"support:submit:{ticket.id}", "primary")],
                    [_button("❌ لغو ثبت درخواست", f"support:cancel_draft:{ticket.id}", "danger")],
                ]), user_id=uid,
            )
            return True
        captured = _capture_message(message)
        pending.append(captured)
        context.user_data["support_draft_pending_items"] = pending
        await delete_source()
        count = len(pending)
        prompt = (
            f"✅ {count} محتوای موقت دریافت شد. هنوز به تیکت اضافه نشده است.\n\n"
            "برای ثبت این محتوا و ارسال پیام بعدی، «بله، پیام دیگری اضافه می‌کنم» را بزنید. "
            "برای پایان و ثبت درخواست، «خیر، تأیید و ارسال درخواست» را انتخاب کنید."
        )
        await _edit_support_panel(context, panel_ref, prompt, _markup([
            [_button("➕ بله، پیام دیگری اضافه می‌کنم", f"support:more:yes:{ticket.id}", "success")],
            [_button("✅ خیر، تأیید و ارسال درخواست", f"support:submit:{ticket.id}", "primary")],
            [_button("❌ لغو ثبت درخواست", f"support:cancel_draft:{ticket.id}", "danger")],
        ]), user_id=uid)
        return True

    # Admin/Owner reply to a ticket.
    reply_state = context.user_data.get("support_reply_pending")
    if isinstance(reply_state, dict):
        ticket_id = int(reply_state.get("ticket_id") or 0)
        ticket = session.get(SupportTicket, ticket_id)
        if ticket is None or ticket.deleted_at is not None or ticket.is_draft:
            _clear_support_waiting(context)
            await delete_source()
            await _edit_support_panel(context, panel_ref, "❌ درخواست پیدا نشد یا دیگر قابل پاسخ‌گویی نیست.", _markup([[_button("🔙 برگشت", "support:admin:home", "danger")]]), user_id=uid)
            return True
        if not is_admin_user or (not is_owner_user and ticket.assigned_admin_id != uid):
            _clear_support_waiting(context)
            await delete_source()
            await _edit_support_panel(context, panel_ref, "⛔ این درخواست به شما اختصاص داده نشده است.", _markup([[_button("🔙 برگشت", f"support:view:{ticket.id}", "danger")]]), user_id=uid)
            return True
        if ticket.status == "closed":
            _clear_support_waiting(context)
            await delete_source()
            await _edit_support_panel(context, panel_ref, "درخواست بسته شده است. ابتدا آن را بازگشایی کنید.", _markup([[_button("🔙 برگشت", f"support:view:{ticket.id}", "danger")]]), user_id=uid)
            return True
        captured = _capture_message(message)
        role = "owner" if is_owner_user else "admin"
        _save_message(session, ticket.id, uid, role, captured)
        now = datetime.utcnow()
        if is_owner_user and ticket.assigned_admin_id != uid:
            _log(session, uid, "assign", ticket.id, f"assigned_to_owner; previous={ticket.assigned_admin_id}")
            ticket.assigned_admin_id = uid
        ticket.status = "pending_user"
        ticket.updated_at = now
        ticket.last_message_at = now
        if ticket.first_response_at is None:
            ticket.first_response_at = now
        ticket.lock_owner_id = uid
        ticket.lock_expires_at = now + timedelta(minutes=int(_setting(session, "lock_minutes")))
        _log(session, uid, "reply", ticket.id, "پاسخ ادمین به کاربر")
        session.commit()
        try:
            await context.bot.copy_message(chat_id=int(ticket.user_telegram_id), from_chat_id=int(message.chat_id), message_id=int(message.message_id))
        except Exception as exc:
            logging.getLogger("worldwar3_bot").warning("Could not deliver support reply: %s", exc)
        await delete_source()
        context.user_data.pop("support_reply_pending", None)
        await _refresh_ticket_panel(context, session, ticket, uid, is_owner_user, False)
        if not is_owner_user and OWNER_ID and int(OWNER_ID) != uid:
            await _notify_ticket(context.bot, session, ticket, notice_type="admin_reply", target_ids=[int(OWNER_ID)])
        return True

    # User reply to an existing ticket.
    user_reply_state = context.user_data.get("support_user_reply_pending")
    if isinstance(user_reply_state, dict):
        ticket_id = int(user_reply_state.get("ticket_id") or 0)
        ticket = session.get(SupportTicket, ticket_id)
        if ticket is None or int(ticket.user_telegram_id) != uid or ticket.deleted_at is not None or ticket.is_draft:
            _clear_support_waiting(context)
            await delete_source()
            await _edit_support_panel(context, panel_ref, "❌ درخواست پیدا نشد.", _markup([[_button("🔙 برگشت", "support:mine:1", "danger")]]), user_id=uid)
            return True
        if _is_support_blocked(session, uid):
            _log(session, uid, "blocked_support_attempt", ticket.id, "کاربر مسدودشده تلاش کرد به تیکت پاسخ دهد")
            session.commit()
            _clear_support_waiting(context)
            await delete_source()
            await _edit_support_panel(context, panel_ref, "⛔ دسترسی شما به پشتیبانی مسدود شده است.", _markup([[_button("🔙 بازگشت", "support:home", "danger")]]), user_id=uid)
            return True
        captured = _capture_message(message)
        _save_message(session, ticket.id, uid, "user", captured)
        ticket.status = "pending_admin"
        ticket.closed_at = None
        now = datetime.utcnow()
        ticket.updated_at = now
        ticket.last_message_at = now
        ticket.lock_expires_at = now + timedelta(minutes=int(_setting(session, "lock_minutes"))) if ticket.assigned_admin_id else None
        _log(session, uid, "user_reply", ticket.id, "پیام جدید کاربر")
        assigned = ticket.assigned_admin_id
        session.commit()
        await delete_source()
        context.user_data.pop("support_user_reply_pending", None)
        await _refresh_ticket_panel(context, session, ticket, uid, False, True)
        recipients = [int(OWNER_ID)] if OWNER_ID else []
        if assigned is not None:
            recipients.append(int(assigned))
        else:
            recipients.extend(_admin_ids(session))
        await _notify_ticket(context.bot, session, ticket, notice_type="user_reply", target_ids=recipients)
        return True

    # Owner-only values: search, block/unblock, numeric settings and working hours.
    owner_input = context.user_data.get("support_owner_input")
    if isinstance(owner_input, dict):
        if not is_owner_user:
            _clear_support_waiting(context)
            await delete_source()
            return True
        mode = owner_input.get("mode")
        raw = (message.text or message.caption or "").strip()
        if (message.text or "").strip().startswith("/"):
            _clear_support_waiting(context)
            return False
        if mode == "search":
            context.user_data.pop("support_owner_input", None)
            await delete_source()
            await _owner_search_results_to_panel(context, session, raw, uid, panel_ref)
            return True
        if mode in {"block_lookup", "unblock_lookup"}:
            target, error = _resolve_support_user(session, raw)
            if error or target is None:
                await delete_source()
                await _edit_support_panel(
                    context, panel_ref,
                    f"❌ {escape(error or 'کاربر پیدا نشد.')}\n\nدوباره شناسه عددی، یوزرنیم، شماره تلفن یا نام کشور را ارسال کنید.",
                    _markup([[_button("🔙 برگشت", "support:owner:block_menu", "danger")]]), user_id=uid,
                )
                return True
            block_target = {
                "mode": "block" if mode == "block_lookup" else "unblock",
                "user_id": int(target.telegram_id),
                "lookup": raw[:255],
                "reason": "",
            }
            context.user_data["support_owner_block_target"] = block_target
            context.user_data.pop("support_owner_input", None)
            await delete_source()
            already_blocked = _is_support_blocked(session, target.telegram_id)
            identity = _support_user_identity(session, target)
            if block_target["mode"] == "block":
                if already_blocked:
                    identity += "\n\n⚠️ این کاربر از قبل مسدود است. با تأیید، دلیل مسدودسازی به‌روزرسانی می‌شود."
                markup = _markup([
                    [_button("✅ تأیید مسدودسازی", "support:owner:block_confirm", "danger")],
                    [_button("📝 ثبت دلیل", "support:owner:block_reason", "primary")],
                    [_button("✏️ ویرایش مشخصات", "support:owner:block_edit", "primary")],
                    [_button("🔙 انصراف", "support:owner:block_menu", "danger")],
                ])
                title = "🚫 <b>تأیید مسدودسازی کاربر</b>"
            else:
                if not already_blocked:
                    identity += "\n\n⚠️ این کاربر در حال حاضر مسدود نیست."
                markup = _markup([
                    [_button("✅ تأیید رفع مسدودیت", "support:owner:unblock_confirm", "success")],
                    [_button("✏️ ویرایش مشخصات", "support:owner:unblock_edit", "primary")],
                    [_button("🔙 انصراف", "support:owner:block_menu", "danger")],
                ])
                title = "✅ <b>تأیید رفع مسدودیت کاربر</b>"
            await _edit_support_panel(context, panel_ref, f"{title}\n\n{identity}\n\nشناسه واردشده: <b>{escape(raw)}</b>", markup, user_id=uid)
            return True
        if mode == "block_reason":
            target = context.user_data.get("support_owner_block_target") or {}
            reason = raw.strip()[:1000]
            await delete_source()
            if not target or target.get("mode") != "block":
                context.user_data.pop("support_owner_input", None)
                await _edit_support_panel(context, panel_ref, "❌ عملیات مسدودسازی منقضی شده است.", _markup([[_button("🔙 برگشت", "support:owner:block_menu", "danger")]]), user_id=uid)
                return True
            target["reason"] = reason or "بدون دلیل"
            context.user_data["support_owner_block_target"] = target
            context.user_data.pop("support_owner_input", None)
            target_user = session.scalar(select(User).where(User.telegram_id == int(target["user_id"])))
            identity = _support_user_identity(session, target_user) if target_user else f"آیدی: <code>{target['user_id']}</code>"
            await _edit_support_panel(
                context, panel_ref,
                f"🚫 <b>تأیید مسدودسازی کاربر</b>\n\n{identity}\n\n📝 دلیل: <b>{escape(target['reason'])}</b>",
                _markup([
                    [_button("✅ تأیید مسدودسازی", "support:owner:block_confirm", "danger")],
                    [_button("📝 ویرایش دلیل", "support:owner:block_reason", "primary")],
                    [_button("✏️ ویرایش مشخصات", "support:owner:block_edit", "primary")],
                    [_button("🔙 انصراف", "support:owner:block_menu", "danger")],
                ]), user_id=uid,
            )
            return True
        if mode == "working_hours_name":
            name = raw.strip()[:80]
            if not name:
                await delete_source()
                await _edit_support_panel(context, panel_ref, "❌ نام نوبت نمی‌تواند خالی باشد. نام نوبت را دوباره بفرستید.", _markup([[_button("🔙 برگشت", "support:owner:working_hours", "danger")]]), user_id=uid)
                return True
            owner_input["mode"] = "working_hours_start"
            owner_input["name"] = name
            context.user_data["support_owner_input"] = owner_input
            await delete_source()
            await _edit_support_panel(context, panel_ref, f"🕒 زمان شروع «{escape(name)}» را با قالب HH:MM ارسال کنید. مثال: 12:00", _markup([[_button("🔙 برگشت", "support:owner:working_hours", "danger")]]), user_id=uid)
            return True
        if mode in {"working_hours_start", "working_hours_end"}:
            try:
                parsed = datetime.strptime(raw, "%H:%M")
                time_value = parsed.strftime("%H:%M")
            except Exception:
                await delete_source()
                prompt = "زمان شروع" if mode == "working_hours_start" else "زمان پایان"
                await _edit_support_panel(context, panel_ref, f"❌ قالب زمان معتبر نیست. {prompt} را به شکل HH:MM بفرستید؛ مثال 17:00.", _markup([[_button("🔙 برگشت", "support:owner:working_hours", "danger")]]), user_id=uid)
                return True
            await delete_source()
            if mode == "working_hours_start":
                owner_input["start"] = time_value
                owner_input["mode"] = "working_hours_end"
                context.user_data["support_owner_input"] = owner_input
                await _edit_support_panel(context, panel_ref, f"🕒 زمان پایان «{escape(owner_input.get('name') or '')}» را با قالب HH:MM ارسال کنید. مثال: 17:00", _markup([[_button("🔙 برگشت", "support:owner:working_hours", "danger")]]), user_id=uid)
                return True
            start_time = str(owner_input.get("start") or "")
            if time_value <= start_time:
                context.user_data["support_owner_input"] = owner_input
                await _edit_support_panel(context, panel_ref, "❌ زمان پایان باید بعد از زمان شروع باشد. زمان پایان را دوباره ارسال کنید.", _markup([[_button("🔙 برگشت", "support:owner:working_hours", "danger")]]), user_id=uid)
                return True
            hours = _working_hour_rows(session)
            hours.append({"name": str(owner_input.get("name") or "نوبت"), "start": start_time, "end": time_value})
            _save_working_hour_rows(session, hours)
            _log(session, uid, "working_hours_change", details=f"افزودن {owner_input.get('name')}: {start_time}-{time_value}")
            session.commit()
            context.user_data.pop("support_owner_input", None)
            await _edit_support_panel(context, panel_ref, "✅ نوبت کاری اضافه شد.\n\n" + _format_working_hours(hours), _markup([
                [_button("➕ افزودن ساعت فعالیت", "support:owner:hours_add", "success")],
                [_button("➖ حذف ساعت فعالیت", "support:owner:hours_remove", "danger")],
                [_button("📋 لیست ساعات فعالیت", "support:owner:hours_list", "primary")],
                [_button("🔙 برگشت", "support:owner:security", "danger")],
            ]), user_id=uid)
            return True
        if mode == "setting":
            key = str(owner_input.get("key") or "")
            try:
                value = int(raw)
                if value < 1 or value > 100000:
                    raise ValueError
            except Exception:
                await delete_source()
                await _edit_support_panel(context, panel_ref, "❌ یک عدد صحیح بین ۱ تا ۱۰۰۰۰۰ ارسال کنید.", _markup([[_button("🔙 برگشت", "support:owner:settings", "danger")]]), user_id=uid)
                return True
            if key not in DEFAULT_SETTINGS or key == "working_hours":
                _clear_support_waiting(context)
                await delete_source()
                return True
            _set_setting(session, key, value)
            _log(session, uid, "setting_change", details=f"{key}={value}")
            session.commit()
            context.user_data.pop("support_owner_input", None)
            await delete_source()
            await _edit_support_panel(context, panel_ref, "⚙️ <b>تنظیمات محدودیت‌های پشتیبانی</b>", _owner_settings_keyboard(session), user_id=uid)
            return True

    # Private note: delete the admin's original message and return to the same ticket panel.
    note_state = context.user_data.get("support_note_pending")
    if isinstance(note_state, dict) and is_admin_user:
        ticket_id = int(note_state.get("ticket_id") or 0)
        ticket = session.get(SupportTicket, ticket_id)
        context.user_data.pop("support_note_pending", None)
        note_text = (message.text or message.caption or "").strip()
        await delete_source()
        if ticket and (is_owner_user or ticket.assigned_admin_id == uid) and note_text:
            session.add(SupportPrivateNote(ticket_id=ticket_id, admin_telegram_id=uid, note=note_text[:4000]))
            _log(session, uid, "private_note", ticket_id, note_text[:1000])
            session.commit()
            await _refresh_ticket_panel(context, session, ticket, uid, is_owner_user, False)
        else:
            await _edit_support_panel(context, panel_ref, "❌ متن یادداشت خالی است یا درخواست در دسترس نیست.", _markup([[_button("🔙 برگشت به درخواست", f"support:view:{ticket_id}", "danger")]]), user_id=uid)
        return True

    return False


async def support_callbacks(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if query is None or query.from_user is None:
        return
    data = resolve_callback_data(query.data or "")
    if not str(data).startswith("support:"):
        return
    uid = int(query.from_user.id)
    is_owner_user = is_owner(uid, OWNER_ID)

    with SessionLocal() as session:
        user = session.scalar(select(User).where(User.telegram_id == uid))
        admin_user = is_admin(session, uid, OWNER_ID)
        if admin_user:
            await _expire_stale_support_assignments(context.bot, session)
        if query.from_user.is_bot:
            await query.answer("حساب رباتی مجاز نیست.", show_alert=True)
            return
        if not user and not is_owner_user:
            await query.answer("ابتدا ربات را با /start فعال کنید.", show_alert=True)
            return
        if user and user.is_banned and not is_owner_user:
            await query.answer("حساب شما مسدود است.", show_alert=True)
            return
        if str(data).startswith("support:owner:") and not is_owner_user:
            await query.answer("⛔ فقط مالک دسترسی دارد.", show_alert=True)
            return
        parts = str(data).split(":")
        namespace = parts[1] if len(parts) > 1 else ""
        action = namespace
        # Admin/Owner namespaces are presentation groups; normalize their actions
        # while preserving whether a list is personal or global.
        if namespace == "admin" and len(parts) > 2:
            nested = parts[2]
            if nested == "list":
                parts = ["support", "list", "admin"] + parts[3:]
                action = "list"
            elif nested == "home":
                action = "admin_home"
            elif nested == "panel_back":
                action = "admin_panel_back"
            else:
                parts = ["support", nested] + parts[3:]
                action = nested
        elif namespace == "owner" and len(parts) > 2:
            nested = parts[2]
            if nested == "list":
                parts = ["support", "list", "owner_personal"] + parts[3:]
                action = "list"
            elif nested == "personal_list":
                parts = ["support", "list", "owner_personal"] + parts[3:]
                action = "list"
            elif nested == "home":
                action = "owner_home"
            elif nested == "panel_back":
                action = "owner_panel_back"
            else:
                parts = ["support", nested] + parts[3:]
                action = nested

        # Leaving an active ticket for another support screen releases the
        # temporary view lock. Ticket sub-actions keep the lock; Back from the
        # detail page releases it in the dedicated release_back branch.
        active_ticket_id = context.user_data.get("support_viewed_ticket_id")
        keep_ticket_view = action in {"view", "reply", "note", "close", "reopen", "release_back", "assign", "assign_to", "unlock", "pin", "archive", "delete"}
        if action == "view" and len(parts) >= 3 and parts[2].isdigit():
            keep_ticket_view = int(parts[2]) == int(active_ticket_id or 0)
        if active_ticket_id and not keep_ticket_view:
            release_active_support_ticket(session, context, uid)

        # Any new support callback cancels a previous text-input mode, except
        # the draft confirmation buttons which must retain their staged content.
        if action not in {"more", "submit"}:
            _pending_draft_id = context.user_data.get("support_draft_ticket_id")
            if _pending_draft_id and action != "cancel_draft":
                _pending_draft = session.get(SupportTicket, int(_pending_draft_id))
                if _pending_draft is not None and _pending_draft.is_draft and int(_pending_draft.user_telegram_id) == uid:
                    session.delete(_pending_draft)
                    session.commit()
            # A new support screen replaces the previous text-input waiter.
            _clear_support_waiting(context)
        _store_panel_ref(context, query.message)
        if action in {"more", "submit", "cancel_draft"}:
            _store_panel_ref(context, query.message)


        owner_only_actions = {
            "owner_home", "owner_panel_back", "personal", "global_home", "global", "requests", "details", "admins", "adminbucket",
            "assign", "assign_to", "unlock", "pin", "archive", "delete", "search",
            "security", "block_menu", "settings", "set", "working_hours", "hours_add", "hours_remove",
            "hours_list", "hours_remove_item", "block_input", "unblock_input", "block_reason",
            "block_edit", "unblock_edit", "block_confirm", "unblock_confirm", "unblock_target",
            "unblock_confirm_target", "blocked_user", "blocked_list", "stats", "actions", "performance",
        }
        if action in owner_only_actions and not is_owner_user:
            await query.answer("⛔ فقط مالک دسترسی دارد.", show_alert=True)
            return
        admin_only_actions = {"admin_home", "admin_panel_back", "view", "reply", "close", "reopen", "note", "release_back", "back_ticket"}
        if action in admin_only_actions and not admin_user:
            await query.answer("⛔ دسترسی ادمین لازم است.", show_alert=True)
            return

        if action == "noop":
            await query.answer()
            return
        if action == "home":
            context.user_data["support_home_active"] = True
            await query.answer()
            await query.edit_message_text("🎧 <b>مرکز پشتیبانی</b>\n\nاز این بخش می‌توانید درخواست جدید ثبت کنید یا درخواست‌های قبلی خود را پیگیری کنید.", parse_mode="HTML", reply_markup=_home_keyboard())
            register_panel(query.message.chat_id, query.message.message_id, uid)
            return
        if action == "new":
            context.user_data["support_home_active"] = True
            if _is_support_blocked(session, uid):
                await query.answer("⛔ دسترسی شما به پشتیبانی مسدود شده است.", show_alert=True)
                return
            await query.answer()
            await query.edit_message_text("📂 <b>دسته‌بندی درخواست را انتخاب کنید:</b>", parse_mode="HTML", reply_markup=_category_keyboard())
            register_panel(query.message.chat_id, query.message.message_id, uid)
            return
        if action == "cat" and len(parts) >= 3:
            if not parts[2].isdigit() or int(parts[2]) < 0 or int(parts[2]) >= len(CATEGORIES):
                await query.answer("دسته‌بندی نامعتبر است.", show_alert=True)
                return
            if _is_support_blocked(session, uid):
                await query.answer("⛔ دسترسی شما به پشتیبانی مسدود شده است.", show_alert=True)
                return
            max_open = int(_setting(session, "max_open_tickets"))
            open_count = int(session.scalar(select(func.count(SupportTicket.id)).where(
                SupportTicket.user_telegram_id == uid, SupportTicket.is_draft.is_(False),
                SupportTicket.deleted_at.is_(None), SupportTicket.status != "closed",
            )) or 0)
            if open_count >= max_open:
                await query.answer(f"شما حداکثر {max_open} درخواست باز می‌توانید داشته باشید.", show_alert=True)
                return
            daily_limit = int(_setting(session, "daily_ticket_limit"))
            since = datetime.utcnow() - timedelta(days=1)
            daily_count = int(session.scalar(select(func.count(SupportTicket.id)).where(
                SupportTicket.user_telegram_id == uid, SupportTicket.created_at >= since,
                SupportTicket.is_draft.is_(False),
            )) or 0)
            if daily_count >= daily_limit:
                await query.answer(f"سقف ثبت درخواست در ۲۴ ساعت اخیر ({daily_limit}) تکمیل شده است.", show_alert=True)
                return
            cooldown = int(_setting(session, "cooldown_minutes"))
            last = session.scalar(select(SupportTicket.created_at).where(
                SupportTicket.user_telegram_id == uid, SupportTicket.is_draft.is_(False),
            ).order_by(SupportTicket.created_at.desc()).limit(1))
            if last and (datetime.utcnow() - last).total_seconds() < cooldown * 60:
                await query.answer(f"برای ثبت درخواست بعدی باید {cooldown} دقیقه فاصله رعایت کنید.", show_alert=True)
                return
            category = CATEGORIES[int(parts[2])]
            ticket = SupportTicket(user_telegram_id=uid, category=category, status="pending_admin", is_draft=True)
            session.add(ticket)
            session.commit()
            context.user_data["support_draft_ticket_id"] = int(ticket.id)
            await query.answer()
            await query.edit_message_text(
                f"📝 <b>توضیحات درخواست {_ticket_no(ticket.id)}</b>\n\nمتن توضیحات را بنویسید و هر تعداد عکس، ویدئو، فایل، پیام صوتی یا محتوای دیگری که لازم است در همین مرحله ارسال کنید. پس از هر پیام، امکان افزودن پیام بعدی را خواهید داشت.",
                parse_mode="HTML", reply_markup=_markup([[_button("❌ لغو ثبت درخواست", f"support:cancel_draft:{ticket.id}", "danger")]]),
            )
            register_panel(query.message.chat_id, query.message.message_id, uid)
            return
        if action == "cancel_draft" and len(parts) >= 3 and parts[2].isdigit():
            ticket = session.get(SupportTicket, int(parts[2]))
            if ticket and ticket.is_draft and int(ticket.user_telegram_id) == uid:
                session.delete(ticket)
                session.commit()
            _clear_support_waiting(context)
            context.user_data["support_home_active"] = True
            await query.answer("ثبت درخواست لغو شد.")
            await query.edit_message_text("🎧 <b>مرکز پشتیبانی</b>\n\nاز این بخش می‌توانید درخواست جدید ثبت کنید یا درخواست‌های قبلی خود را پیگیری کنید.", parse_mode="HTML", reply_markup=_home_keyboard())
            _store_panel_ref(context, query.message)
            register_panel(query.message.chat_id, query.message.message_id, uid)
            return
        if action == "more" and len(parts) >= 4 and parts[2] == "yes":
            ticket_id = int(parts[3])
            ticket = session.get(SupportTicket, ticket_id)
            if not ticket or not ticket.is_draft or int(ticket.user_telegram_id) != uid:
                await query.answer("این پیش‌نویس در دسترس نیست.", show_alert=True)
                return
            pending_items = list(context.user_data.get("support_draft_pending_items") or [])
            if not pending_items:
                await query.answer("ابتدا یک پیام یا فایل ارسال کنید.", show_alert=True)
                return
            for captured in pending_items:
                _save_message(session, ticket.id, uid, "user", captured)
            session.commit()
            context.user_data.pop("support_draft_pending_items", None)
            context.user_data["support_draft_ticket_id"] = ticket_id
            await query.answer("محتوای قبلی به پیش‌نویس اضافه شد.")
            await query.edit_message_text("📎 محتوای قبلی ثبت موقت شد. حالا پیام یا محتوای بعدی را ارسال کنید؛ بعد از دریافت می‌توانید آن را تأیید کنید یا درخواست را نهایی کنید.", reply_markup=_markup([[_button("❌ لغو ثبت درخواست", f"support:cancel_draft:{ticket_id}", "danger")]]))
            _store_panel_ref(context, query.message)
            register_panel(query.message.chat_id, query.message.message_id, uid)
            return
        if action == "submit" and len(parts) >= 3 and parts[2].isdigit():
            ticket_id = int(parts[2])
            ticket = session.get(SupportTicket, ticket_id)
            if not ticket or not ticket.is_draft or int(ticket.user_telegram_id) != uid:
                await query.answer("پیش‌نویس پیدا نشد.", show_alert=True)
                return
            pending_items = list(context.user_data.get("support_draft_pending_items") or [])
            for captured in pending_items:
                _save_message(session, ticket.id, uid, "user", captured)
            if pending_items:
                session.flush()
            messages_count = int(session.scalar(select(func.count(SupportMessage.id)).where(SupportMessage.ticket_id == ticket_id)) or 0)
            if messages_count <= 0:
                await query.answer("ابتدا توضیحات درخواست را ارسال کنید.", show_alert=True)
                return
            ticket.is_draft = False
            ticket.status = "pending_admin"
            ticket.updated_at = datetime.utcnow()
            ticket.last_message_at = datetime.utcnow()
            _log(session, uid, "ticket_created", ticket.id, ticket.category)
            session.commit()
            context.user_data.pop("support_draft_ticket_id", None)
            context.user_data.pop("support_draft_pending_items", None)
            await query.answer("درخواست با موفقیت ثبت شد.", show_alert=True)
            await query.edit_message_text(
                f"✅ <b>درخواست شما ثبت شد.</b>\n\n🎫 شماره پیگیری: <code>{_ticket_no(ticket.id)}</code>\n📂 دسته‌بندی: <b>{escape(ticket.category)}</b>\n📌 وضعیت: <b>{STATUS_LABELS['pending_admin']}</b>\n📅 تاریخ: <b>{ticket.created_at:%Y-%m-%d %H:%M}</b>",
                parse_mode="HTML", reply_markup=_markup([[_button("📂 درخواست‌های من", "support:mine:1", "primary")], [_button("🔙 پشتیبانی", "support:home", "danger")]]),
            )
            register_panel(query.message.chat_id, query.message.message_id, uid)
            recipients = _admin_ids(session)
            await _notify_ticket(context.bot, session, ticket, "new", recipients)
            return
        if action == "mine":
            mine_count = int(session.scalar(select(func.count(SupportTicket.id)).where(
                SupportTicket.user_telegram_id == uid,
                SupportTicket.is_draft.is_(False),
                SupportTicket.deleted_at.is_(None),
            )) or 0)
            if mine_count == 0:
                await query.answer("درخواستی وجود ندارد.", show_alert=True)
                return
            await query.answer()
            await query.edit_message_text(
                "📂 <b>درخواست‌های من</b>\n\nوضعیت درخواست‌هایی را که می‌خواهید ببینید انتخاب کنید:",
                parse_mode="HTML", reply_markup=_user_mine_status_keyboard(session, uid),
            )
            _store_panel_ref(context, query.message)
            register_panel(query.message.chat_id, query.message.message_id, uid)
            return
        if action == "mine_status" and len(parts) >= 4:
            bucket = parts[2]
            page = int(parts[3]) if parts[3].isdigit() else 1
            if bucket not in STATUS_LABELS:
                await query.answer("وضعیت درخواست نامعتبر است.", show_alert=True)
                return
            page_size = 8
            base = select(SupportTicket).where(
                SupportTicket.user_telegram_id == uid,
                SupportTicket.status == bucket,
                SupportTicket.is_draft.is_(False),
                SupportTicket.deleted_at.is_(None),
            )
            count = int(session.scalar(select(func.count()).select_from(base.subquery())) or 0)
            if count == 0:
                await query.answer("درخواستی با این وضعیت وجود ندارد.", show_alert=True)
                return
            tickets = session.scalars(base.order_by(SupportTicket.created_at.desc(), SupportTicket.id.desc())
                                      .offset((page - 1) * page_size).limit(page_size)).all()
            if not tickets:
                await query.answer("این صفحه خالی است.", show_alert=True)
                return
            rows = [[_button(f"🎫 {_ticket_no(ticket.id)} · {ticket.category}", f"support:user_ticket:{ticket.id}", "primary")]
                    for ticket in tickets]
            pages = max(1, (count + page_size - 1) // page_size)
            if pages > 1:
                nav = []
                if page > 1:
                    nav.append(_button("⬅️ قبلی", f"support:mine_status:{bucket}:{page-1}"))
                nav.append(_button(f"{page}/{pages}", "support:noop"))
                if page < pages:
                    nav.append(_button("بعدی ➡️", f"support:mine_status:{bucket}:{page+1}"))
                rows.append(nav)
            rows.append([_button("🔙 برگشت به وضعیت‌ها", "support:mine", "danger")])
            context.user_data["support_user_ticket_back_callback"] = f"support:mine_status:{bucket}:{page}"
            context.user_data["support_back_callback"] = f"support:mine_status:{bucket}:{page}"
            await query.answer()
            await query.edit_message_text(
                f"📂 <b>{STATUS_LABELS[bucket]}</b>\n\nتعداد درخواست‌ها: <b>{count}</b>",
                parse_mode="HTML", reply_markup=_markup(rows),
            )
            _store_panel_ref(context, query.message)
            register_panel(query.message.chat_id, query.message.message_id, uid)
            return
        if action == "user_ticket" and len(parts) >= 3 and parts[2].isdigit():
            ticket = session.get(SupportTicket, int(parts[2]))
            if ticket is None or int(ticket.user_telegram_id) != uid or ticket.is_draft or ticket.deleted_at is not None:
                await query.answer("درخواست پیدا نشد.", show_alert=True)
                return
            context.user_data.setdefault("support_back_callback", "support:mine:1")
            await query.answer()
            await _show_ticket(query, context, session, ticket, uid, False, user_view=True)
            return
        if action == "user_messages" and len(parts) >= 4 and parts[2].isdigit():
            ticket_id = int(parts[2])
            page = max(1, int(parts[3]) if parts[3].isdigit() else 1)
            ticket = session.get(SupportTicket, ticket_id)
            if ticket is None or int(ticket.user_telegram_id) != uid or ticket.is_draft or ticket.deleted_at is not None:
                await query.answer("درخواست پیدا نشد.", show_alert=True)
                return
            page_size = 5
            total = int(session.scalar(select(func.count(SupportMessage.id)).where(SupportMessage.ticket_id == ticket_id)) or 0)
            if total <= 0:
                await query.answer("پیامی برای این درخواست ثبت نشده است.", show_alert=True)
                return
            pages = max(1, (total + page_size - 1) // page_size)
            page = min(page, pages)
            items = session.scalars(select(SupportMessage).where(SupportMessage.ticket_id == ticket_id)
                                    .order_by(SupportMessage.id.asc())
                                    .offset((page - 1) * page_size).limit(page_size)).all()
            lines = [f"📜 <b>لیست پیام‌های {_ticket_no(ticket_id)}</b>", f"صفحه {page}/{pages} · تعداد کل پیام‌ها: {total}"]
            for index, item in enumerate(items, start=(page - 1) * page_size + 1):
                when = item.created_at.strftime("%Y-%m-%d %H:%M") if item.created_at else ""
                preview = item.text or item.caption or item.content_type
                preview = " ".join(str(preview).split())[:85]
                lines.append(f"\n{index}. <b>{_message_role_label(item)}</b> · {escape(item.content_type)} · {escape(when)}\n{escape(preview)}")
            await query.answer()
            await query.edit_message_text(
                "\n".join(lines)[:3900], parse_mode="HTML",
                reply_markup=_user_message_list_markup(ticket_id, items, page, total),
            )
            _store_panel_ref(context, query.message)
            register_panel(query.message.chat_id, query.message.message_id, uid)
            return
        if action == "user_msg" and len(parts) >= 5 and all(x.isdigit() for x in parts[2:5]):
            ticket_id, message_id, page = map(int, parts[2:5])
            ticket = session.get(SupportTicket, ticket_id)
            record = session.get(SupportMessage, message_id)
            if ticket is None or ticket.is_draft or ticket.deleted_at is not None or int(ticket.user_telegram_id) != uid or record is None or record.ticket_id != ticket_id:
                await query.answer("این پیام در دسترس نیست.", show_alert=True)
                return
            await query.answer("پیام ارسال شد.")
            await _replay_message(context.bot, uid, record)
            return
        if action == "user_msgs_all" and len(parts) >= 4 and parts[2].isdigit():
            ticket_id = int(parts[2])
            ticket = session.get(SupportTicket, ticket_id)
            if ticket is None or int(ticket.user_telegram_id) != uid or ticket.deleted_at is not None:
                await query.answer("درخواست پیدا نشد.", show_alert=True)
                return
            records = session.scalars(select(SupportMessage).where(SupportMessage.ticket_id == ticket_id)
                                      .order_by(SupportMessage.id.asc())).all()
            await query.answer("ارسال پیام‌ها شروع شد.")
            for record in records:
                await _replay_message(context.bot, uid, record)
            return

        if action == "user_reply" and len(parts) >= 3 and parts[2].isdigit():
            ticket = session.get(SupportTicket, int(parts[2]))
            if ticket is None or int(ticket.user_telegram_id) != uid or ticket.deleted_at is not None:
                await query.answer("درخواست پیدا نشد.", show_alert=True)
                return
            if _is_support_blocked(session, uid):
                await query.answer("⛔ دسترسی شما به پشتیبانی مسدود شده است.", show_alert=True)
                return
            context.user_data["support_user_reply_pending"] = {"ticket_id": ticket.id}
            await query.answer()
            await query.edit_message_text(f"✍️ پیام خود را برای درخواست {_ticket_no(ticket.id)} ارسال کنید.\n\nبا ارسال پیام، درخواست در وضعیت «در انتظار پاسخ ادمین» قرار می‌گیرد.", reply_markup=_markup([[_button("🔙 برگشت به درخواست", f"support:user_ticket:{ticket.id}", "danger")]]))
            register_panel(query.message.chat_id, query.message.message_id, uid)
            return

        # Admin and Owner dashboards.
        if action == "admin_home":
            if not admin_user:
                await query.answer("⛔ دسترسی ادمین لازم است.", show_alert=True)
                return
            context.user_data["support_back_callback"] = "support:admin:home"
            await query.answer()
            await query.edit_message_text("🎧 <b>مدیریت پشتیبانی</b>", parse_mode="HTML", reply_markup=_admin_home_keyboard(False))
            register_panel(query.message.chat_id, query.message.message_id, uid)
            return
        if action == "owner_home":
            if not is_owner_user:
                await query.answer("⛔ فقط مالک دسترسی دارد.", show_alert=True)
                return
            await query.answer()
            await query.edit_message_text("👑 <b>مدیریت پشتیبانی مالک</b>\n\nبخش شخصی و داشبورد کلی از یکدیگر جدا هستند.", parse_mode="HTML", reply_markup=_markup([
                [_button("📥 درخواست‌های شخصی من", "support:owner:personal", "success")],
                [_button("📊 داشبورد کلی پشتیبانی", "support:owner:global_home", "primary")],
                [_button("🔙 برگشت به پنل مالک", "support:owner:panel_back", "danger")],
            ]))
            register_panel(query.message.chat_id, query.message.message_id, uid)
            return
        if action == "personal" and len(parts) > 1:
            if not admin_user:
                await query.answer("⛔ دسترسی ادمین لازم است.", show_alert=True)
                return
            context.user_data["support_back_callback"] = "support:owner:personal"
            await query.answer()
            await query.edit_message_text("🎧 <b>مدیریت پشتیبانی شخصی</b>", parse_mode="HTML", reply_markup=_admin_home_keyboard(is_owner_user))
            register_panel(query.message.chat_id, query.message.message_id, uid)
            return
        if action == "requests":
            if not is_owner_user:
                await query.answer("⛔ فقط مالک دسترسی دارد.", show_alert=True)
                return
            context.user_data["support_back_callback"] = "support:owner:global_home"
            await query.answer()
            await query.edit_message_text("📂 <b>لیست درخواست‌های پشتیبانی</b>\n\nوضعیت موردنظر را انتخاب کنید:", parse_mode="HTML", reply_markup=_owner_requests_keyboard())
            register_panel(query.message.chat_id, query.message.message_id, uid)
            return
        if action == "details":
            await query.answer()
            await query.edit_message_text("📄 <b>جزئیات درخواست‌ها</b>\n\nبرای جست‌وجو یا مشاهده آرشیو، گزینه موردنظر را انتخاب کنید:", parse_mode="HTML", reply_markup=_owner_details_keyboard())
            register_panel(query.message.chat_id, query.message.message_id, uid)
            return
        if action == "global_home":
            if not is_owner_user:
                await query.answer("⛔ فقط مالک دسترسی دارد.", show_alert=True)
                return
            context.user_data["support_back_callback"] = "support:owner:home"
            context.user_data["support_performance_back_callback"] = "support:owner:global_home"
            await query.answer()
            await query.edit_message_text("👑 <b>داشبورد کلی پشتیبانی</b>", parse_mode="HTML", reply_markup=_owner_dashboard_keyboard())
            register_panel(query.message.chat_id, query.message.message_id, uid)
            return
        if action == "list" and len(parts) >= 5:
            role = parts[2]
            bucket = parts[3]
            page = int(parts[4]) if parts[4].isdigit() else 1
            if role not in {"owner_personal", "admin"}:
                await query.answer("فهرست درخواست نامعتبر است.", show_alert=True); return
            if role == "owner_personal" and not is_owner_user:
                await query.answer("⛔ فقط مالک دسترسی دارد.", show_alert=True); return
            if role == "admin" and not admin_user:
                await query.answer("⛔ دسترسی ادمین لازم است.", show_alert=True); return
            context.user_data["support_back_callback"] = "support:owner:personal" if role == "owner_personal" else "support:admin:home"
            await _list_tickets(query, context, session, uid, role, bucket, page)
            return
        if action == "global" and len(parts) >= 4:
            if not is_owner_user:
                await query.answer("⛔ فقط مالک دسترسی دارد.", show_alert=True); return
            bucket = parts[2]
            page = int(parts[3]) if parts[3].isdigit() else 1
            context.user_data["support_back_callback"] = "support:owner:global_home" if bucket == "archive" else "support:owner:requests"
            await _list_tickets(query, context, session, uid, "owner", bucket, page, owner_global=True)
            return
        if action == "admins" and len(parts) >= 3:
            if not is_owner_user:
                await query.answer("⛔ فقط مالک دسترسی دارد.", show_alert=True); return
            await _owner_admin_buckets(query, session, parts[2], uid)
            return
        if action == "adminbucket" and len(parts) >= 5:
            if not is_owner_user:
                await query.answer("⛔ فقط مالک دسترسی دارد.", show_alert=True); return
            bucket, target_id = parts[2], int(parts[3])
            page = int(parts[4]) if parts[4].isdigit() else 1
            context.user_data["support_back_callback"] = f"support:owner:admins:{bucket}"
            await _list_tickets(query, context, session, uid, "owner_global_bucket", bucket, page, owner_global=True, admin_bucket_id=target_id)
            return
        if action == "listpage" and len(parts) >= 6:
            role_token, bucket = parts[2], parts[3]
            role = {"a": "admin", "op": "owner_personal", "ogb": "owner_global_bucket", "o": "owner"}.get(role_token, role_token)
            page = int(parts[4]) if parts[4].isdigit() else 1
            global_mode = parts[5] == "g"
            admin_bucket_id = int(parts[6]) if len(parts) >= 7 and parts[6].isdigit() else None
            if role not in {"admin", "owner", "owner_personal", "owner_global_bucket"}:
                await query.answer("فهرست درخواست نامعتبر است.", show_alert=True); return
            if role.startswith("owner") and not is_owner_user:
                await query.answer("⛔ فقط مالک دسترسی دارد.", show_alert=True); return
            if role == "admin" and not admin_user:
                await query.answer("⛔ دسترسی ادمین لازم است.", show_alert=True); return
            await _list_tickets(query, context, session, uid, role, bucket, page, owner_global=global_mode, admin_bucket_id=admin_bucket_id)
            return

        if action == "view" and len(parts) >= 3 and parts[2].isdigit():
            if not admin_user:
                await query.answer("⛔ این بخش مخصوص ادمین‌هاست.", show_alert=True); return
            ticket_id = int(parts[2])
            # Atomic first-claim: only one admin can win the NULL -> admin transition.
            ticket = session.get(SupportTicket, ticket_id)
            if ticket is None or ticket.is_draft or ticket.deleted_at is not None:
                await query.answer("درخواست پیدا نشد.", show_alert=True); return
            now = datetime.utcnow()
            if is_owner_user and ticket.assigned_admin_id is None and ticket.status == "pending_admin":
                # When the owner opens an unassigned new request, make it part
                # of the owner's personal queue just as the first admin claim does.
                result = session.execute(sql_update(SupportTicket).where(
                    SupportTicket.id == ticket_id,
                    SupportTicket.assigned_admin_id.is_(None),
                    SupportTicket.is_draft.is_(False),
                    SupportTicket.deleted_at.is_(None),
                    SupportTicket.status == "pending_admin",
                ).values(assigned_admin_id=uid, lock_owner_id=uid,
                         lock_expires_at=now + timedelta(minutes=int(_setting(session, "lock_minutes"))), updated_at=now))
                session.commit()
                ticket = session.get(SupportTicket, ticket_id)
                if ticket is None or ticket.assigned_admin_id != uid:
                    await query.answer("این درخواست هم‌اکنون توسط ادمین دیگری دریافت شده است.", show_alert=True)
                    return
                _log(session, uid, "claim", ticket_id, "مالک درخواست جدید را دریافت کرد")
                session.commit()
            if not is_owner_user:
                if ticket.assigned_admin_id is None:
                    # Only the unassigned admin-response queue can be claimed.
                    if ticket.status != "pending_admin":
                        await query.answer("این درخواست در صف درخواست‌های جدید نیست.", show_alert=True)
                        return
                    # Atomic first-claim: a single conditional UPDATE wins. Always
                    # reload afterwards so a concurrent losing click cannot view it.
                    result = session.execute(sql_update(SupportTicket).where(
                        SupportTicket.id == ticket_id,
                        SupportTicket.assigned_admin_id.is_(None),
                        SupportTicket.is_draft.is_(False),
                        SupportTicket.deleted_at.is_(None),
                        SupportTicket.status == "pending_admin",
                    ).values(assigned_admin_id=uid, lock_owner_id=uid,
                             lock_expires_at=now + timedelta(minutes=int(_setting(session, "lock_minutes"))), updated_at=now))
                    session.commit()
                    ticket = session.get(SupportTicket, ticket_id)
                    if ticket is None:
                        await query.answer("درخواست پیدا نشد.", show_alert=True)
                        return
                    if ticket.assigned_admin_id is None or int(ticket.assigned_admin_id) != uid:
                        assigned_to = ticket.assigned_admin_id
                        if assigned_to is None:
                            await query.answer("این درخواست دیگر قابل دریافت نیست.", show_alert=True)
                        else:
                            await query.answer(f"این درخواست در حال حاضر توسط ادمین دیگری در حال بررسی است: {_user_label(session, assigned_to)}", show_alert=True)
                        return
                    _log(session, uid, "claim", ticket_id, "اولین ادمین درخواست را باز کرد")
                    session.commit()
                elif int(ticket.assigned_admin_id) != uid:
                    # An expired pending-admin assignment can be released and
                    # claimed again, with both transitions protected by WHERE.
                    if ticket.status == "pending_admin" and ticket.lock_expires_at and ticket.lock_expires_at < now:
                        previous_owner = int(ticket.assigned_admin_id)
                        session.execute(sql_update(SupportTicket).where(
                            SupportTicket.id == ticket_id,
                            SupportTicket.assigned_admin_id == previous_owner,
                            SupportTicket.status == "pending_admin",
                            SupportTicket.lock_expires_at < now,
                        ).values(assigned_admin_id=None, lock_owner_id=None, lock_expires_at=None, updated_at=now))
                        session.commit()
                        ticket = session.get(SupportTicket, ticket_id)
                        if ticket and ticket.assigned_admin_id is None:
                            session.execute(sql_update(SupportTicket).where(
                                SupportTicket.id == ticket_id,
                                SupportTicket.assigned_admin_id.is_(None),
                                SupportTicket.status == "pending_admin",
                            ).values(assigned_admin_id=uid, lock_owner_id=uid,
                                     lock_expires_at=now + timedelta(minutes=int(_setting(session, "lock_minutes"))), updated_at=now))
                            session.commit()
                            ticket = session.get(SupportTicket, ticket_id)
                    if ticket is None or ticket.assigned_admin_id is None or int(ticket.assigned_admin_id) != uid:
                        assigned_to = ticket.assigned_admin_id if ticket else None
                        name = _user_label(session, assigned_to) if assigned_to is not None else "بدون مسئول"
                        await query.answer(f"این درخواست در حال حاضر توسط ادمین دیگری در حال بررسی است: {name}", show_alert=True)
                        return
                if ticket.assigned_admin_id is not None and int(ticket.assigned_admin_id) == uid:
                    ticket.lock_owner_id = uid
                    ticket.lock_expires_at = now + timedelta(minutes=int(_setting(session, "lock_minutes")))
                    ticket.updated_at = now
                    session.commit()
            await _delete_other_notices(context.bot, session, ticket_id, uid)
            current_panel_text = (query.message.text or "") if query.message else ""
            previous_ticket_view = context.user_data.get("support_viewed_ticket_id")
            saved_return = context.user_data.get("support_ticket_return_panel")
            if query.message is not None and (
                int(previous_ticket_view or 0) != ticket_id
                or not isinstance(saved_return, dict)
                or int(saved_return.get("ticket_id") or 0) != ticket_id
            ):
                context.user_data["support_ticket_return_panel"] = {
                    "ticket_id": ticket_id,
                    "chat_id": int(query.message.chat_id),
                    "message_id": int(query.message.message_id),
                    "text": current_panel_text,
                    "reply_markup": query.message.reply_markup,
                }
            context.user_data["support_viewed_ticket_id"] = ticket_id
            if "درخواست پشتیبانی" in current_panel_text:
                context.user_data["support_back_callback"] = "support:admin:home" if not is_owner_user else "support:owner:global_home"
            else:
                context.user_data["support_back_callback"] = context.user_data.get("support_back_callback") or ("support:admin:home" if not is_owner_user else "support:owner:global_home")
            await query.answer()
            await _show_ticket(query, context, session, ticket, uid, is_owner_user, user_view=False)
            return
        if action == "reply" and len(parts) >= 3 and parts[2].isdigit():
            if not admin_user:
                await query.answer("⛔ دسترسی ادمین لازم است.", show_alert=True); return
            ticket = session.get(SupportTicket, int(parts[2]))
            if ticket is None or ticket.deleted_at is not None or ticket.is_draft or (not is_owner_user and ticket.assigned_admin_id != uid):
                await query.answer("این درخواست به شما اختصاص داده نشده است.", show_alert=True); return
            if ticket.status == "closed":
                await query.answer("ابتدا درخواست را بازگشایی کنید.", show_alert=True); return
            context.user_data["support_reply_pending"] = {"ticket_id": ticket.id}
            await query.answer()
            await query.edit_message_text(f"✍️ پاسخ خود را برای درخواست {_ticket_no(ticket.id)} ارسال کنید. می‌توانید متن، عکس، ویدئو، فایل یا پیام صوتی بفرستید.", reply_markup=_markup([[_button("🔙 برگشت به درخواست", f"support:view:{ticket.id}", "danger")]]))
            register_panel(query.message.chat_id, query.message.message_id, uid)
            return
        if action in {"close", "reopen"} and len(parts) >= 3 and parts[2].isdigit():
            if not admin_user:
                await query.answer("⛔ دسترسی ادمین لازم است.", show_alert=True); return
            ticket = session.get(SupportTicket, int(parts[2]))
            if ticket is None or (not is_owner_user and ticket.assigned_admin_id != uid):
                await query.answer("این درخواست به شما اختصاص داده نشده است.", show_alert=True); return
            now = datetime.utcnow()
            if action == "close":
                ticket.status = "closed"
                ticket.closed_at = now
                ticket.lock_owner_id = None
                ticket.lock_expires_at = None
                _log(session, uid, "close", ticket.id)
            else:
                ticket.status = "pending_admin"
                ticket.closed_at = None
                ticket.assigned_admin_id = uid if is_owner_user else ticket.assigned_admin_id
                ticket.lock_owner_id = uid
                ticket.lock_expires_at = now + timedelta(minutes=int(_setting(session, "lock_minutes")))
                _log(session, uid, "reopen", ticket.id)
            ticket.updated_at = now
            session.commit()
            try:
                await context.bot.send_message(chat_id=ticket.user_telegram_id, text=f"📌 وضعیت درخواست {_ticket_no(ticket.id)} تغییر کرد: {STATUS_LABELS[ticket.status]}.")
            except Exception:
                pass
            if not is_owner_user and OWNER_ID:
                await _notify_ticket(context.bot, session, ticket, "reopened" if action == "reopen" else "closed", [int(OWNER_ID)])
            await query.answer("وضعیت درخواست به‌روزرسانی شد.", show_alert=True)
            await _show_ticket(query, context, session, ticket, uid, is_owner_user, False)
            return
        if action == "note" and len(parts) >= 3 and parts[2].isdigit():
            if not admin_user:
                await query.answer("⛔ دسترسی ادمین لازم است.", show_alert=True); return
            ticket = session.get(SupportTicket, int(parts[2]))
            if ticket is None or (not is_owner_user and ticket.assigned_admin_id != uid):
                await query.answer("این درخواست به شما اختصاص داده نشده است.", show_alert=True); return
            context.user_data["support_note_pending"] = {"ticket_id": ticket.id}
            await query.answer()
            await query.edit_message_text(f"📝 یادداشت خصوصی برای درخواست {_ticket_no(ticket.id)} را ارسال کنید. این یادداشت برای کاربر نمایش داده نمی‌شود.", reply_markup=_markup([[_button("🔙 برگشت", f"support:view:{ticket.id}", "danger")]]))
            register_panel(query.message.chat_id, query.message.message_id, uid)
            return
        if action == "release_back" and len(parts) >= 3 and parts[2].isdigit():
            ticket = session.get(SupportTicket, int(parts[2]))
            if ticket and ticket.lock_owner_id == uid:
                ticket.lock_owner_id = None
                ticket.lock_expires_at = None
                ticket.updated_at = datetime.utcnow()
                _log(session, uid, "release_lock", ticket.id, "خروج از صفحه درخواست؛ قفل فعال آزاد شد")
                session.commit()
            await query.answer()
            previous = context.user_data.get("support_ticket_return_panel")
            if isinstance(previous, dict) and previous.get("text"):
                try:
                    await context.bot.edit_message_text(
                        chat_id=int(previous["chat_id"]), message_id=int(previous["message_id"]),
                        text=previous["text"], reply_markup=previous.get("reply_markup"),
                    )
                    register_panel(int(previous["chat_id"]), int(previous["message_id"]), uid)
                    _store_panel_ref(context, query.message)
                    context.user_data.pop("support_viewed_ticket_id", None)
                    context.user_data.pop("support_ticket_return_panel", None)
                    return
                except Exception:
                    pass
            if is_owner_user:
                await query.edit_message_text("👑 <b>داشبورد کلی پشتیبانی</b>", parse_mode="HTML", reply_markup=_owner_dashboard_keyboard())
            else:
                await query.edit_message_text("🎧 <b>مدیریت پشتیبانی</b>", parse_mode="HTML", reply_markup=_admin_home_keyboard(False))
            register_panel(query.message.chat_id, query.message.message_id, uid)
            context.user_data.pop("support_viewed_ticket_id", None)
            context.user_data.pop("support_ticket_return_panel", None)
            return
        if action == "back_ticket":
            await query.answer()
            await query.edit_message_text("🎧 <b>مدیریت پشتیبانی</b>", parse_mode="HTML", reply_markup=_admin_home_keyboard(is_owner_user))
            register_panel(query.message.chat_id, query.message.message_id, uid)
            return
        if action in {"admin_panel_back", "owner_panel_back"}:
            await query.answer()
            if action == "admin_panel_back":
                from keyboards.admin import admin_panel_keyboard
                await query.edit_message_text("⚙️ <b>پنل ادمین</b>", parse_mode="HTML", reply_markup=admin_panel_keyboard())
            else:
                from keyboards.admin import owner_panel_keyboard
                await query.edit_message_text("👑 <b>پنل مالک</b>", parse_mode="HTML", reply_markup=owner_panel_keyboard())
            register_panel(query.message.chat_id, query.message.message_id, uid)
            return

        # Owner-only global actions.
        if str(data).startswith("support:owner:") and not is_owner_user:
            await query.answer("⛔ فقط مالک دسترسی دارد.", show_alert=True)
            return
        if action == "assign" and len(parts) >= 3:
            await query.answer()
            await _owner_assign_menu(query, session, int(parts[2]), uid)
            return
        if action == "assign_to" and len(parts) >= 4:
            ticket_id, target_id = int(parts[2]), int(parts[3]) if parts[3].isdigit() else int(OWNER_ID)
            ticket = session.get(SupportTicket, ticket_id)
            if ticket is None:
                await query.answer("درخواست پیدا نشد.", show_alert=True); return
            if target_id != int(OWNER_ID) and session.scalar(select(Admin).where(Admin.telegram_id == target_id)) is None:
                await query.answer("ادمین انتخاب‌شده معتبر نیست.", show_alert=True); return
            ticket.assigned_admin_id = target_id
            ticket.lock_owner_id = target_id
            ticket.lock_expires_at = datetime.utcnow() + timedelta(minutes=int(_setting(session, "lock_minutes")))
            ticket.updated_at = datetime.utcnow()
            _log(session, uid, "assign", ticket.id, f"assigned_to={target_id}")
            session.commit()
            await query.answer("مسئول درخواست تغییر کرد.", show_alert=True)
            try:
                await context.bot.send_message(chat_id=target_id, text=f"📨 درخواست {_ticket_no(ticket.id)} توسط مالک به شما اختصاص داده شد.", reply_markup=_markup([[_button("🔎 بازکردن درخواست", f"support:view:{ticket.id}", "success")]]))
            except Exception:
                pass
            await _show_ticket(query, context, session, ticket, uid, True, False)
            return
        if action == "unlock" and len(parts) >= 3:
            ticket = session.get(SupportTicket, int(parts[2]))
            if ticket:
                old_owner = ticket.assigned_admin_id
                ticket.assigned_admin_id = None
                ticket.lock_owner_id = None
                ticket.lock_expires_at = None
                ticket.updated_at = datetime.utcnow()
                _log(session, uid, "unlock", ticket.id, f"previous={old_owner}")
                session.commit()
            await query.answer("قفل و اختصاص درخواست آزاد شد.", show_alert=True)
            if ticket:
                await _notify_ticket(context.bot, session, ticket, "new", _admin_ids(session))
                await _show_ticket(query, context, session, ticket, uid, True, False)
            return
        if action == "pin" and len(parts) >= 3:
            ticket = session.get(SupportTicket, int(parts[2]))
            if ticket:
                ticket.is_pinned = not bool(ticket.is_pinned)
                _log(session, uid, "pin", ticket.id, str(ticket.is_pinned))
                session.commit()
                await query.answer("وضعیت سنجاق تغییر کرد.")
                await _show_ticket(query, context, session, ticket, uid, True, False)
            return
        if action == "archive" and len(parts) >= 3:
            ticket = session.get(SupportTicket, int(parts[2]))
            if ticket:
                ticket.is_archived = not bool(ticket.is_archived)
                _log(session, uid, "archive", ticket.id, str(ticket.is_archived))
                session.commit()
                await query.answer("وضعیت آرشیو تغییر کرد.")
                await _show_ticket(query, context, session, ticket, uid, True, False)
            return
        if action == "delete" and len(parts) >= 3:
            ticket = session.get(SupportTicket, int(parts[2]))
            if ticket:
                ticket.deleted_at = datetime.utcnow()
                ticket.lock_owner_id = None
                ticket.lock_expires_at = None
                _log(session, uid, "soft_delete", ticket.id)
                session.commit()
            await query.answer("درخواست از فهرست اصلی حذف شد.", show_alert=True)
            back_callback = context.user_data.get("support_back_callback") or "support:owner:global_home"
            await query.edit_message_text("درخواست حذف شد.", reply_markup=_markup([[_button("🔙 برگشت به فهرست", back_callback, "danger")]]))
            register_panel(query.message.chat_id, query.message.message_id, uid)
            context.user_data.pop("support_viewed_ticket_id", None)
            return
        if action == "search":
            await query.answer()
            await _owner_search_prompt(query, context, uid)
            return
        if action == "security":
            await query.answer()
            await _owner_security(query, session, uid)
            return
        if action == "settings":
            await query.answer()
            await _owner_settings(query, session, uid)
            return
        if action == "set" and len(parts) >= 3:
            key = parts[2]
            if key not in DEFAULT_SETTINGS or key == "working_hours":
                await query.answer("تنظیم نامعتبر است.", show_alert=True); return
            context.user_data["support_owner_input"] = {"mode": "setting", "key": key}
            setting_labels = {
                "max_open_tickets": "حداکثر تیکت باز هر کاربر",
                "daily_ticket_limit": "حداکثر درخواست روزانه",
                "cooldown_minutes": "فاصله ثبت درخواست جدید (دقیقه)",
                "lock_minutes": "مهلت قفل ادمین (دقیقه)",
            }
            label = setting_labels.get(key, key)
            await query.answer()
            await query.edit_message_text(f"مقدار جدید برای <b>{escape(label)}</b> را به‌صورت عدد صحیح ارسال کنید.", parse_mode="HTML", reply_markup=_markup([[_button("🔙 برگشت", "support:owner:settings", "danger")]]))
            register_panel(query.message.chat_id, query.message.message_id, uid)
            return
        if action == "working_hours":
            await query.answer()
            await _owner_working_hours(query, session, uid)
            return
        if action == "hours_add":
            context.user_data["support_owner_input"] = {"mode": "working_hours_name"}
            await query.answer()
            await query.edit_message_text("🕒 <b>افزودن نوبت کاری</b>\n\nابتدا نام این نوبت را ارسال کنید؛ مثلاً «نوبت ظهر».", parse_mode="HTML", reply_markup=_markup([[_button("🔙 برگشت", "support:owner:working_hours", "danger")]]))
            register_panel(query.message.chat_id, query.message.message_id, uid)
            return
        if action == "hours_remove":
            await _owner_hours_remove_menu(query, session, uid)
            return
        if action == "hours_list":
            await query.answer()
            await _owner_hours_list(query, session, uid)
            return
        if action == "hours_remove_item" and len(parts) >= 3 and parts[2].isdigit():
            hours = _working_hour_rows(session)
            index = int(parts[2])
            if index < 0 or index >= len(hours):
                await query.answer("این نوبت پیدا نشد.", show_alert=True)
                return
            removed = hours.pop(index)
            _save_working_hour_rows(session, hours)
            _log(session, uid, "working_hours_change", details=f"حذف {removed.get('name')}: {removed.get('start')}-{removed.get('end')}")
            session.commit()
            await query.answer("نوبت کاری حذف شد.", show_alert=True)
            await _owner_working_hours(query, session, uid)
            return
        if action == "block_menu":
            context.user_data.pop("support_owner_block_target", None)
            await query.answer()
            await _owner_block_menu(query, uid)
            return
        if action == "block_input":
            context.user_data["support_owner_input"] = {"mode": "block_lookup"}
            await query.answer()
            await query.edit_message_text("🚫 <b>مسدودکردن کاربر</b>\n\nآیدی عددی، یوزرنیم، شماره تلفن یا نام دقیق کشور کاربر را ارسال کنید.", parse_mode="HTML", reply_markup=_markup([[_button("🔙 برگشت", "support:owner:block_menu", "danger")]]))
            register_panel(query.message.chat_id, query.message.message_id, uid)
            return
        if action == "unblock_input":
            context.user_data["support_owner_input"] = {"mode": "unblock_lookup"}
            await query.answer()
            await query.edit_message_text("✅ <b>رفع مسدودیت کاربر</b>\n\nآیدی عددی، یوزرنیم، شماره تلفن یا نام دقیق کشور کاربر را ارسال کنید.", parse_mode="HTML", reply_markup=_markup([[_button("🔙 برگشت", "support:owner:block_menu", "danger")]]))
            register_panel(query.message.chat_id, query.message.message_id, uid)
            return
        if action == "block_reason":
            target = context.user_data.get("support_owner_block_target") or {}
            if target.get("mode") != "block":
                await query.answer("ابتدا کاربر را برای مسدودسازی انتخاب کنید.", show_alert=True)
                return
            context.user_data["support_owner_input"] = {"mode": "block_reason"}
            await query.answer()
            await query.edit_message_text("📝 دلیل مسدودسازی را ارسال کنید.", reply_markup=_markup([[_button("🔙 برگشت", "support:owner:block_menu", "danger")]]))
            register_panel(query.message.chat_id, query.message.message_id, uid)
            return
        if action in {"block_edit", "unblock_edit"}:
            mode = "block_lookup" if action == "block_edit" else "unblock_lookup"
            context.user_data["support_owner_input"] = {"mode": mode}
            await query.answer()
            label = "مسدودسازی" if mode == "block_lookup" else "رفع مسدودیت"
            await query.edit_message_text(f"✏️ مشخصات کاربر برای {label} را دوباره ارسال کنید؛ آیدی عددی، یوزرنیم، شماره تلفن یا نام دقیق کشور.", reply_markup=_markup([[_button("🔙 برگشت", "support:owner:block_menu", "danger")]]))
            register_panel(query.message.chat_id, query.message.message_id, uid)
            return
        if action == "block_confirm":
            target = context.user_data.get("support_owner_block_target") or {}
            if target.get("mode") != "block":
                await query.answer("اطلاعات عملیات مسدودسازی منقضی شده است.", show_alert=True)
                return
            target_user = session.scalar(select(User).where(User.telegram_id == int(target.get("user_id") or 0)))
            if target_user is None:
                await query.answer("کاربر پیدا نشد.", show_alert=True)
                return
            block = session.scalar(select(SupportBlock).where(SupportBlock.user_telegram_id == target_user.telegram_id))
            if block is None:
                block = SupportBlock(user_telegram_id=int(target_user.telegram_id), reason=str(target.get("reason") or "بدون دلیل"), blocked_by=uid)
                session.add(block)
            else:
                block.reason = str(target.get("reason") or block.reason or "بدون دلیل")
                block.blocked_by = uid
            _log(session, uid, "block_user", details=f"user={target_user.telegram_id}; reason={block.reason}")
            session.commit()
            context.user_data.pop("support_owner_block_target", None)
            await query.answer("کاربر از پشتیبانی مسدود شد.", show_alert=True)
            await _owner_block_menu(query, uid)
            return
        if action == "unblock_confirm":
            target = context.user_data.get("support_owner_block_target") or {}
            if target.get("mode") != "unblock":
                await query.answer("اطلاعات عملیات رفع مسدودیت منقضی شده است.", show_alert=True)
                return
            target_id = int(target.get("user_id") or 0)
            block = session.scalar(select(SupportBlock).where(SupportBlock.user_telegram_id == target_id))
            if block is None:
                await query.answer("این کاربر در فهرست مسدودشده‌ها نیست.", show_alert=True)
                return
            session.delete(block)
            _log(session, uid, "unblock_user", details=f"user={target_id}")
            session.commit()
            context.user_data.pop("support_owner_block_target", None)
            await query.answer("مسدودیت کاربر برداشته شد.", show_alert=True)
            await _owner_block_menu(query, uid)
            return
        if action == "unblock_target" and len(parts) >= 4 and parts[2].isdigit():
            target_id = int(parts[2])
            page = int(parts[3]) if parts[3].isdigit() else 1
            block = session.scalar(select(SupportBlock).where(SupportBlock.user_telegram_id == target_id))
            if block is None:
                await query.answer("این کاربر در فهرست مسدودشده‌ها نیست.", show_alert=True)
                return
            context.user_data["support_owner_block_target"] = {"mode": "unblock", "user_id": target_id, "lookup": str(target_id), "reason": ""}
            user_target = session.scalar(select(User).where(User.telegram_id == target_id))
            identity = _support_user_identity(session, user_target) if user_target else f"آیدی: <code>{target_id}</code>"
            await query.answer()
            await query.edit_message_text(
                f"✅ <b>تأیید رفع مسدودیت کاربر</b>\n\n{identity}\n\nدلیل ثبت‌شده: <b>{escape(block.reason or 'بدون دلیل')}</b>",
                parse_mode="HTML", reply_markup=_markup([
                    [_button("✅ تأیید رفع مسدودیت", f"support:owner:unblock_confirm_target:{target_id}:{page}", "success")],
                    [_button("🔙 برگشت به فهرست", f"support:owner:blocked_list:{page}", "danger")],
                ]),
            )
            register_panel(query.message.chat_id, query.message.message_id, uid)
            return
        if action == "unblock_confirm_target" and len(parts) >= 4 and parts[2].isdigit():
            target_id = int(parts[2])
            page = int(parts[3]) if parts[3].isdigit() else 1
            block = session.scalar(select(SupportBlock).where(SupportBlock.user_telegram_id == target_id))
            if block is not None:
                session.delete(block)
                _log(session, uid, "unblock_user", details=f"user={target_id}")
                session.commit()
            await query.answer("مسدودیت کاربر برداشته شد.", show_alert=True)
            context.user_data.pop("support_owner_block_target", None)
            await _show_blocked(query, session, uid, page)
            return
        if action == "blocked_user" and len(parts) >= 4 and parts[2].isdigit():
            user_id = int(parts[2])
            page = int(parts[3]) if parts[3].isdigit() else 1
            await _show_blocked_user(query, session, user_id, page, uid)
            return
        if action == "blocked_list":
            page = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 1
            await _show_blocked(query, session, uid, page)
            return
        if action == "stats":
            if not is_owner_user:
                await query.answer("فقط مالک دسترسی دارد.", show_alert=True); return
            context.user_data["support_back_callback"] = "support:owner:global_home"
            context.user_data["support_performance_back_callback"] = "support:owner:stats"
            await query.answer()
            await _owner_stats(query, session, uid)
            return
        if action == "actions":
            if not is_owner_user:
                await query.answer("فقط مالک دسترسی دارد.", show_alert=True); return
            await query.answer()
            await _owner_action_history(query, session, uid)
            return
        if action == "performance":
            if not is_owner_user:
                await query.answer("فقط مالک دسترسی دارد.", show_alert=True); return
            await query.answer()
            page = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 1
            back_callback = context.user_data.get("support_performance_back_callback") or "support:owner:global_home"
            await _owner_performance(query, session, uid, page, back_callback)
            return
        await query.answer("این گزینه پشتیبانی شناخته نشد یا منقضی شده است.", show_alert=True)
