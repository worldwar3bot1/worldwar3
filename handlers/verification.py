from __future__ import annotations

import base64
import hashlib
import logging
import re
from datetime import datetime
from html import escape
from io import BytesIO

from cryptography.fernet import Fernet, InvalidToken
from PIL import Image
from sqlalchemy import select
from sqlalchemy.orm import object_session
from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
)
from telegram.ext import ContextTypes

from config import BANK_DATA_ENCRYPTION_KEY, BOT_TOKEN, OWNER_ID
from database.db import SessionLocal
from database.models import User, UserVerification
from services.game import get_or_create_user

logger = logging.getLogger("worldwar3_bot.verification")

BACK = "🔙 برگشت"
HOME_BUTTON = "🛡️ احراز هویت"
PHONE_BUTTON = "📱 شماره تلفن"
IDENTITY_BUTTON = "👤 اطلاعات هویتی"
BANK_BUTTON = "🏦 اطلاعات بانکی"
EDIT_BUTTON = "✏️ ثبت مجدد اطلاعات"

NAVIGATION_BUTTONS = {
    HOME_BUTTON, PHONE_BUTTON, IDENTITY_BUTTON, BANK_BUTTON, BACK,
    "💰 کیف پول", "🛍️ فروشگاه محصولات", "🎒 کیف محصولات", "🎧 پشتیبانی",
    "تنظیمات بازی", "🎮 تنظیمات بازی", "تنظیمات اکانت", "🪪 تنظیمات اکانت",
    "شروع بازی", "🏁 شروع بازی", "کشور", "بانک مرکزی", "🏦 بانک مرکزی",
    "مرکز فرماندهی", "🏛️ مرکز فرماندهی", "فروشگاه", "🏪 فروشگاه",
    "چت و کانال", "💬 چت و کانال", "زرادخانه", "🏭 زرادخانه",
}


def _main_keyboard():
    return ReplyKeyboardMarkup(
        [
            [KeyboardButton(PHONE_BUTTON)],
            [KeyboardButton(IDENTITY_BUTTON)],
            [KeyboardButton(BANK_BUTTON)],
            [KeyboardButton(BACK)],
        ],
        resize_keyboard=True,
        is_persistent=False,
        one_time_keyboard=False,
        input_field_placeholder="بخش موردنظر را انتخاب کنید",
    )


def _back_keyboard(*extra_rows):
    rows = [list(row) for row in extra_rows]
    rows.append([KeyboardButton(BACK)])
    return ReplyKeyboardMarkup(
        rows,
        resize_keyboard=True,
        is_persistent=False,
        one_time_keyboard=False,
        input_field_placeholder="برای برگشت از دکمه زیر استفاده کنید",
    )


def _phone_keyboard():
    return ReplyKeyboardMarkup(
        [
            [KeyboardButton("📱 اشتراک‌گذاری شماره خودم", request_contact=True)],
            [KeyboardButton(BACK)],
        ],
        resize_keyboard=True,
        is_persistent=False,
        one_time_keyboard=False,
        input_field_placeholder="شماره متعلق به حساب خودتان را ارسال کنید",
    )


def _status_label(status: str | None) -> str:
    return {
        "not_submitted": "🔴 تکمیل نشده",
        "pending": "🟡 در انتظار بررسی مالک",
        "approved": "🟢 تأیید شده",
        "rejected": "🔴 رد شده؛ ثبت مجدد لازم است",
        "needs_update": "🟠 نیازمند ثبت مجدد",
    }.get(str(status or "not_submitted"), "🔴 تکمیل نشده")


def _get_verification(session, telegram_id: int) -> UserVerification:
    row = session.scalar(
        select(UserVerification).where(UserVerification.user_id == int(telegram_id))
    )
    if row is None:
        row = UserVerification(user_id=int(telegram_id))
        session.add(row)
        session.flush()
    return row


def _main_text(user: User, verification: UserVerification) -> str:
    phone_status = "🟢 ثبت شده" if user.phone_number else "🔴 ثبت نشده"
    return (
        "🛡️ <b>مرکز احراز هویت</b>\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"📱 شماره تلفن: <b>{phone_status}</b>\n"
        f"👤 اطلاعات هویتی: <b>{_status_label(verification.identity_status)}</b>\n"
        f"🏦 اطلاعات بانکی: <b>{_status_label(verification.bank_status)}</b>\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "بخش موردنظر را انتخاب کنید. اطلاعات هر بخش پس از تکمیل، یکجا برای بررسی مالک ارسال می‌شود."
    )


async def _show_home(message, user: User, verification: UserVerification, context) -> None:
    context.user_data["verification_page"] = "home"
    context.user_data.pop("verification_phone_prompt", None)
    await message.reply_text(
        _main_text(user, verification),
        parse_mode="HTML",
        reply_markup=_main_keyboard(),
    )


def _fernet() -> Fernet:
    configured = str(BANK_DATA_ENCRYPTION_KEY or "").strip()
    if configured:
        return Fernet(configured.encode("ascii"))
    # Fallback keeps the database encrypted even before an independent key is configured.
    # For production, set BANK_DATA_ENCRYPTION_KEY in .env to a separately generated key.
    digest = hashlib.sha256((str(BOT_TOKEN) + "::worldwar3-bank-data-v1").encode("utf-8")).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def _encrypt_iban(iban: str) -> str:
    return _fernet().encrypt(iban.encode("ascii")).decode("ascii")


def _decrypt_iban(value: str | None) -> str:
    if not value:
        return "ثبت نشده"
    try:
        return _fernet().decrypt(value.encode("ascii")).decode("ascii")
    except (InvalidToken, ValueError, UnicodeError):
        return "قابل بازیابی نیست؛ کلید رمزنگاری بررسی شود"


def _normalize_digits(value: str) -> str:
    table = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
    return str(value or "").translate(table)


def _valid_person_name(value: str) -> str | None:
    value = " ".join(str(value or "").strip().split())
    if not 2 <= len(value) <= 60:
        return None
    if not any(char.isalpha() for char in value):
        return None
    if any(not (char.isalpha() or char in " -'’") for char in value):
        return None
    return value


def _valid_bank_name(value: str) -> str | None:
    value = " ".join(str(value or "").strip().split())
    if not 2 <= len(value) <= 80 or not any(char.isalpha() for char in value):
        return None
    if any(ord(char) < 32 for char in value):
        return None
    return value


def _normalize_iran_iban(value: str) -> str | None:
    raw = _normalize_digits(value).upper().replace(" ", "").replace("-", "")
    if not re.fullmatch(r"IR[0-9]{24}", raw):
        return None
    rearranged = raw[4:] + raw[:4]
    numeric = "".join(str(ord(ch) - 55) if ch.isalpha() else ch for ch in rearranged)
    remainder = 0
    for digit in numeric:
        remainder = (remainder * 10 + int(digit)) % 97
    return raw if remainder == 1 else None


async def _is_black_photo(bot, file_id: str) -> bool:
    try:
        telegram_file = await bot.get_file(file_id)
        stream = BytesIO()
        await telegram_file.download_to_memory(out=stream)
        stream.seek(0)
        image = Image.open(stream).convert("L")
        image.thumbnail((64, 64))
        pixels = list(image.getdata())
        if not pixels:
            return False
        mean = sum(pixels) / len(pixels)
        bright_ratio = sum(1 for value in pixels if value > 35) / len(pixels)
        return mean <= 14 and bright_ratio <= 0.02
    except Exception:
        logger.exception("Could not validate a verification placeholder image")
        return False


async def _start_identity_flow(message, context, verification: UserVerification) -> None:
    verification.flow_type = "identity"
    verification.flow_step = "identity_photo"
    verification.identity_draft_image_file_id = None
    verification.identity_draft_first_name = None
    verification.identity_draft_last_name = None
    verification.updated_at = datetime.utcnow()
    attached_session = object_session(verification)
    if attached_session is not None:
        attached_session.commit()
    context.user_data["verification_page"] = "identity_flow"
    await message.reply_text(
        "👤 <b>ثبت اطلاعات هویتی</b>\n\n"
        "مرحله ۱ از ۳: لطفاً یک تصویر کاملاً مشکی ارسال کنید.\n"
        "پس از آن، نام واقعی و سپس نام خانوادگی واقعی شما پشت سر هم دریافت می‌شوند و در پایان کل درخواست برای مالک ارسال خواهد شد.",
        parse_mode="HTML",
        reply_markup=_back_keyboard(),
    )


async def _start_bank_flow(message, context, verification: UserVerification) -> None:
    verification.flow_type = "bank"
    verification.flow_step = "bank_photo"
    verification.bank_draft_image_file_id = None
    verification.bank_draft_name = None
    verification.bank_draft_card_last4 = None
    verification.bank_draft_iban_encrypted = None
    verification.updated_at = datetime.utcnow()
    attached_session = object_session(verification)
    if attached_session is not None:
        attached_session.commit()
    context.user_data["verification_page"] = "bank_flow"
    cardholder_name = " ".join(x for x in (verification.real_first_name, verification.real_last_name) if x)
    await message.reply_text(
        "🏦 <b>ثبت اطلاعات بانکی</b>\n\n"
        f"👤 نام صاحب کارت (خودکار از اطلاعات هویتی): <b>{escape(cardholder_name or 'ثبت نشده')}</b>\n\n"
        "مرحله ۱ از ۴: لطفاً یک تصویر کاملاً مشکی ارسال کنید.\n"
        "سپس نام بانک، چهار رقم آخر کارت و شماره شبای ایران را پشت سر هم وارد می‌کنید. پس از تکمیل هر چهار مورد، کل درخواست یکجا برای مالک ارسال می‌شود.\n\n"
        "شماره کامل کارت دریافت نمی‌شود؛ فقط چهار رقم آخر آن ثبت خواهد شد.",
        parse_mode="HTML",
        reply_markup=_back_keyboard(),
    )


async def _notify_owner(context, user: User, verification: UserVerification, section: str) -> bool:
    if int(OWNER_ID or 0) <= 0:
        logger.error("OWNER_ID is not configured; verification request remains pending without owner notification")
        return False
    if section == "identity":
        photo_id = verification.identity_image_file_id
        title = "🪪 <b>درخواست بررسی اطلاعات هویتی</b>"
        details = (
            f"👤 نام واقعی: <b>{escape(verification.real_first_name or '')}</b>\n"
            f"👤 نام خانوادگی واقعی: <b>{escape(verification.real_last_name or '')}</b>\n"
        )
        callback_prefix = f"verify:identity"
    else:
        photo_id = verification.bank_image_file_id
        full_name = " ".join(x for x in (verification.real_first_name, verification.real_last_name) if x)
        iban = _decrypt_iban(verification.iban_encrypted)
        title = "🏦 <b>درخواست بررسی اطلاعات بانکی</b>"
        details = (
            f"👤 نام صاحب کارت (از اطلاعات هویتی): <b>{escape(full_name or 'ثبت نشده')}</b>\n"
            f"🏦 نام بانک: <b>{escape(verification.bank_name or '')}</b>\n"
            f"💳 چهار رقم آخر کارت: <code>{escape(verification.card_last4 or '')}</code>\n"
            f"🔢 شماره شبا: <code>{escape(iban)}</code>\n"
        )
        callback_prefix = "verify:bank"
    username = f"@{user.username}" if user.username else "ثبت نشده"
    caption = (
        f"{title}\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"🆔 آیدی تلگرام: <code>{int(user.telegram_id)}</code>\n"
        f"🔤 نام کاربری: <b>{escape(username)}</b>\n"
        f"📱 شماره تلفن: <b>{escape(user.phone_number or 'ثبت نشده')}</b>\n"
        f"{details}"
        "━━━━━━━━━━━━━━━━━━\n"
        "این درخواست فقط برای بررسی مالک ارسال شده است."
    )
    keyboard = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("✅ تأیید", callback_data=f"{callback_prefix}:approve:{int(user.telegram_id)}", style="success"),
            InlineKeyboardButton("❌ رد", callback_data=f"{callback_prefix}:reject:{int(user.telegram_id)}", style="danger"),
        ]
    ])
    try:
        await context.bot.send_photo(
            chat_id=int(OWNER_ID),
            photo=photo_id,
            caption=caption[:1024],
            parse_mode="HTML",
            reply_markup=keyboard,
        )
        return True
    except Exception:
        logger.exception("Could not send %s verification request to Owner", section)
        return False


async def _show_identity_section(message, context, user: User, verification: UserVerification) -> None:
    context.user_data["verification_page"] = "identity"
    if not user.phone_number:
        await message.reply_text(
            "📱 ابتدا شماره تلفن خود را از بخش شماره تلفن ثبت کنید.",
            reply_markup=_back_keyboard(),
        )
        return
    if verification.identity_status == "pending":
        await message.reply_text(
            "🟡 اطلاعات هویتی شما تکمیل و برای بررسی مالک ارسال شده است. پس از بررسی نتیجه به شما اطلاع داده می‌شود.",
            reply_markup=_back_keyboard(),
        )
        return
    if verification.identity_status == "approved":
        await message.reply_text(
            "🟢 اطلاعات هویتی شما تأیید شده است.\n"
            "در صورت نیاز به اصلاح اطلاعات، می‌توانید درخواست ثبت مجدد بفرستید. تغییر نام باعث نیاز به بررسی دوباره اطلاعات بانکی نیز می‌شود.",
            reply_markup=_back_keyboard([KeyboardButton(EDIT_BUTTON)]),
        )
        return
    if verification.identity_status == "rejected":
        reason = escape(verification.identity_rejection_reason or "لطفاً اطلاعات را بازبینی و دوباره ارسال کنید.")
        await message.reply_text(f"🔴 درخواست قبلی رد شده است.\n{reason}", parse_mode="HTML")
    await _start_identity_flow(message, context, verification)


async def _show_bank_section(message, context, user: User, verification: UserVerification) -> None:
    context.user_data["verification_page"] = "bank"
    if verification.identity_status != "approved":
        await message.reply_text(
            "🔒 برای ثبت اطلاعات بانکی، ابتدا باید اطلاعات هویتی خود را تکمیل کنید و تأیید مالک را بگیرید.",
            reply_markup=_back_keyboard(),
        )
        return
    if verification.bank_status == "pending":
        await message.reply_text(
            "🟡 اطلاعات بانکی شما تکمیل و برای بررسی مالک ارسال شده است. تا اعلام نتیجه امکان ارسال درخواست جدید وجود ندارد.",
            reply_markup=_back_keyboard(),
        )
        return
    if verification.bank_status == "approved":
        await message.reply_text(
            "🟢 اطلاعات بانکی شما تأیید شده است.\nدر صورت نیاز به اصلاح اطلاعات، درخواست ثبت مجدد ارسال کنید.",
            reply_markup=_back_keyboard([KeyboardButton(EDIT_BUTTON)]),
        )
        return
    if verification.bank_status == "rejected":
        reason = escape(verification.bank_rejection_reason or "لطفاً اطلاعات را بازبینی و دوباره ارسال کنید.")
        await message.reply_text(f"🔴 درخواست قبلی رد شده است.\n{reason}", parse_mode="HTML")
    if verification.bank_status == "needs_update":
        await message.reply_text("🟠 به‌دلیل تغییر اطلاعات هویتی، لازم است اطلاعات بانکی را دوباره ثبت کنید.")
    await _start_bank_flow(message, context, verification)


def _clear_flow_draft(verification: UserVerification, flow_type: str | None) -> None:
    if flow_type == "identity":
        verification.identity_draft_image_file_id = None
        verification.identity_draft_first_name = None
        verification.identity_draft_last_name = None
    elif flow_type == "bank":
        verification.bank_draft_image_file_id = None
        verification.bank_draft_name = None
        verification.bank_draft_card_last4 = None
        verification.bank_draft_iban_encrypted = None


async def handle_verification_message(update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """Handle the private verification UI and its sequential form inputs."""
    message = update.effective_message
    telegram_user = update.effective_user
    if not message or not telegram_user or telegram_user.is_bot or message.chat.type != "private":
        return False

    text = (message.text or "").strip()
    with SessionLocal() as session:
        verification = session.scalar(
            select(UserVerification).where(UserVerification.user_id == int(telegram_user.id))
        )
        page = context.user_data.get("verification_page")
        flow_type = verification.flow_type if verification is not None else None
        flow_step = verification.flow_step if verification is not None else None
        recognized = text in {HOME_BUTTON, PHONE_BUTTON, IDENTITY_BUTTON, BANK_BUTTON} or (text == BACK and bool(flow_type or page)) or (text == EDIT_BUTTON and page in {"identity", "bank"})
        if not flow_type and not page and not recognized:
            return False
        user = get_or_create_user(session, telegram_user)
        if verification is None:
            verification = _get_verification(session, user.telegram_id)
            session.commit()

        # Back always cancels an unfinished sequence; no partial submission is sent to Owner.
        if text == BACK and flow_type:
            verification.flow_type = None
            verification.flow_step = None
            _clear_flow_draft(verification, flow_type)
            verification.updated_at = datetime.utcnow()
            session.commit()
            context.user_data["verification_page"] = "home"
            await _show_home(message, user, verification, context)
            return True

        # Other menu buttons/commands cancel a pending sequence and are handled by their own routers.
        if flow_type and (text.startswith("/") or text in NAVIGATION_BUTTONS):
            verification.flow_type = None
            verification.flow_step = None
            _clear_flow_draft(verification, flow_type)
            verification.updated_at = datetime.utcnow()
            session.commit()
            context.user_data.pop("verification_page", None)
            if text == HOME_BUTTON:
                await _show_home(message, user, verification, context)
                return True
            if text == PHONE_BUTTON:
                context.user_data["verification_page"] = "phone"
                context.user_data["verification_phone_prompt"] = True
                current = escape(user.phone_number or "ثبت نشده")
                await message.reply_text(
                    f"📱 <b>شماره تلفن</b>\n\nشماره ثبت‌شده: <code>{current}</code>\nبرای ثبت یا تغییر شماره، شماره متعلق به حساب خودتان را با دکمه زیر به اشتراک بگذارید.",
                    parse_mode="HTML",
                    reply_markup=_phone_keyboard(),
                )
                return True
            if text == IDENTITY_BUTTON:
                await _show_identity_section(message, context, user, verification)
                return True
            if text == BANK_BUTTON:
                await _show_bank_section(message, context, user, verification)
                return True
            # Let the regular router process unrelated menu commands.
            return False

        # An active form consumes each item in order, and submits only after its final item.
        if flow_type == "identity":
            if flow_step == "identity_photo":
                if not message.photo:
                    await message.reply_text("❌ لطفاً در این مرحله یک عکس کاملاً مشکی ارسال کنید.")
                    return True
                file_id = message.photo[-1].file_id
                if not await _is_black_photo(context.bot, file_id):
                    await message.reply_text("❌ تصویر ارسالی کاملاً مشکی تشخیص داده نشد. لطفاً یک عکس کاملاً مشکی ارسال کنید.")
                    return True
                verification.identity_draft_image_file_id = file_id
                verification.flow_step = "identity_first_name"
                verification.updated_at = datetime.utcnow()
                session.commit()
                await message.reply_text("✅ تصویر دریافت شد.\n\nمرحله ۲ از ۳: لطفاً نام واقعی خود را وارد کنید.")
                return True

            if flow_step == "identity_first_name":
                value = _valid_person_name(text)
                if not value:
                    await message.reply_text("❌ نام معتبر نیست. لطفاً نام واقعی را فقط با حروف وارد کنید.")
                    return True
                verification.identity_draft_first_name = value
                verification.flow_step = "identity_last_name"
                verification.updated_at = datetime.utcnow()
                session.commit()
                await message.reply_text("✅ نام دریافت شد.\n\nمرحله ۳ از ۳: لطفاً نام خانوادگی واقعی خود را وارد کنید.")
                return True

            if flow_step == "identity_last_name":
                value = _valid_person_name(text)
                if not value:
                    await message.reply_text("❌ نام خانوادگی معتبر نیست. لطفاً نام خانوادگی واقعی را فقط با حروف وارد کنید.")
                    return True
                verification.identity_draft_last_name = value
                verification.identity_image_file_id = verification.identity_draft_image_file_id
                verification.real_first_name = verification.identity_draft_first_name
                verification.real_last_name = verification.identity_draft_last_name
                verification.identity_draft_image_file_id = None
                verification.identity_draft_first_name = None
                verification.identity_draft_last_name = None
                verification.identity_status = "pending"
                verification.identity_submitted_at = datetime.utcnow()
                verification.identity_reviewed_at = None
                verification.identity_reviewed_by = None
                verification.identity_rejection_reason = None
                # The bank-holder name is derived from these identity fields, so a previous bank approval must be reviewed again.
                if verification.bank_status in {"approved", "pending"}:
                    verification.bank_status = "needs_update"
                    verification.bank_reviewed_at = None
                    verification.bank_reviewed_by = None
                verification.flow_type = None
                verification.flow_step = None
                verification.updated_at = datetime.utcnow()
                session.commit()
                sent = await _notify_owner(context, user, verification, "identity")
                context.user_data["verification_page"] = "home"
                await _show_home(message, user, verification, context)
                await message.reply_text(
                    "✅ هر سه مورد اطلاعات هویتی دریافت شد و درخواست شما برای بررسی مالک ثبت شد."
                    if sent else
                    "✅ اطلاعات هویتی ثبت شد و در انتظار بررسی است؛ اما ارسال اعلان به مالک موفق نشد. مالک باید ربات را باز کرده باشد.",
                )
                return True

        if flow_type == "bank":
            if flow_step == "bank_photo":
                if not message.photo:
                    await message.reply_text("❌ لطفاً در این مرحله یک عکس کاملاً مشکی ارسال کنید.")
                    return True
                file_id = message.photo[-1].file_id
                if not await _is_black_photo(context.bot, file_id):
                    await message.reply_text("❌ تصویر ارسالی کاملاً مشکی تشخیص داده نشد. لطفاً یک عکس کاملاً مشکی ارسال کنید.")
                    return True
                verification.bank_draft_image_file_id = file_id
                verification.flow_step = "bank_name"
                verification.updated_at = datetime.utcnow()
                session.commit()
                cardholder_name = " ".join(x for x in (verification.real_first_name, verification.real_last_name) if x)
                await message.reply_text(
                    "✅ تصویر دریافت شد.\n"
                    f"👤 نام صاحب کارت (خودکار): <b>{escape(cardholder_name or 'ثبت نشده')}</b>\n\n"
                    "مرحله ۲ از ۴: لطفاً نام بانک را وارد کنید.",
                    parse_mode="HTML",
                )
                return True

            if flow_step == "bank_name":
                value = _valid_bank_name(text)
                if not value:
                    await message.reply_text("❌ نام بانک معتبر نیست. لطفاً نام بانک را وارد کنید.")
                    return True
                verification.bank_draft_name = value
                verification.flow_step = "bank_last4"
                verification.updated_at = datetime.utcnow()
                session.commit()
                await message.reply_text("✅ نام بانک دریافت شد.\n\nمرحله ۳ از ۴: لطفاً فقط چهار رقم آخر کارت بانکی را وارد کنید.")
                return True

            if flow_step == "bank_last4":
                value = _normalize_digits(text).replace(" ", "")
                if not re.fullmatch(r"\d{4}", value):
                    await message.reply_text("❌ ورودی نامعتبر است. فقط چهار رقم آخر کارت را بدون فاصله وارد کنید.")
                    return True
                verification.bank_draft_card_last4 = value
                verification.flow_step = "bank_iban"
                verification.updated_at = datetime.utcnow()
                session.commit()
                await message.reply_text(
                    "✅ چهار رقم آخر کارت دریافت شد.\n\nمرحله ۴ از ۴: لطفاً شماره شبای ایران را با IR و ۲۴ رقم وارد کنید. شماره کامل کارت را ارسال نکنید.",
                )
                return True

            if flow_step == "bank_iban":
                iban = _normalize_iran_iban(text)
                if not iban:
                    await message.reply_text("❌ شماره شبا معتبر نیست. قالب صحیح شامل IR و ۲۴ رقم است؛ فاصله‌ها را می‌توانید حذف کنید.")
                    return True
                try:
                    verification.bank_draft_iban_encrypted = _encrypt_iban(iban)
                except Exception:
                    logger.exception("Could not encrypt submitted bank IBAN")
                    await message.reply_text("❌ ثبت امن اطلاعات بانکی ممکن نشد. تنظیم کلید رمزنگاری باید توسط مالک بررسی شود.")
                    return True
                verification.bank_image_file_id = verification.bank_draft_image_file_id
                verification.bank_name = verification.bank_draft_name
                verification.card_last4 = verification.bank_draft_card_last4
                verification.iban_encrypted = verification.bank_draft_iban_encrypted
                verification.bank_draft_image_file_id = None
                verification.bank_draft_name = None
                verification.bank_draft_card_last4 = None
                verification.bank_draft_iban_encrypted = None
                verification.bank_status = "pending"
                verification.bank_submitted_at = datetime.utcnow()
                verification.bank_reviewed_at = None
                verification.bank_reviewed_by = None
                verification.bank_rejection_reason = None
                verification.flow_type = None
                verification.flow_step = None
                verification.updated_at = datetime.utcnow()
                session.commit()
                sent = await _notify_owner(context, user, verification, "bank")
                context.user_data["verification_page"] = "home"
                await _show_home(message, user, verification, context)
                await message.reply_text(
                    "✅ هر چهار مورد اطلاعات بانکی دریافت شد و درخواست شما برای بررسی مالک ثبت شد."
                    if sent else
                    "✅ اطلاعات بانکی ثبت شد و در انتظار بررسی است؛ اما ارسال اعلان به مالک موفق نشد. مالک باید ربات را باز کرده باشد.",
                )
                return True

        # Route section buttons when no form is active.
        if text == HOME_BUTTON:
            context.user_data["verification_page"] = "home"
            await _show_home(message, user, verification, context)
            return True

        if text == PHONE_BUTTON:
            context.user_data["verification_page"] = "phone"
            context.user_data["verification_phone_prompt"] = True
            current = escape(user.phone_number or "ثبت نشده")
            await message.reply_text(
                f"📱 <b>شماره تلفن</b>\n\nشماره ثبت‌شده: <code>{current}</code>\nبرای ثبت یا تغییر شماره، شماره متعلق به حساب خودتان را با دکمه زیر به اشتراک بگذارید.",
                parse_mode="HTML",
                reply_markup=_phone_keyboard(),
            )
            return True

        if text == IDENTITY_BUTTON:
            await _show_identity_section(message, context, user, verification)
            return True

        if text == BANK_BUTTON:
            await _show_bank_section(message, context, user, verification)
            return True

        if text == EDIT_BUTTON:
            page = context.user_data.get("verification_page")
            if page == "identity":
                if not user.phone_number:
                    await message.reply_text("📱 ابتدا شماره تلفن خود را ثبت کنید.", reply_markup=_back_keyboard())
                else:
                    await _start_identity_flow(message, context, verification)
                return True
            if page == "bank":
                if verification.identity_status != "approved":
                    await message.reply_text("🔒 ابتدا باید اطلاعات هویتی تأیید شود.", reply_markup=_back_keyboard())
                else:
                    await _start_bank_flow(message, context, verification)
                return True

        if text == BACK:
            page = context.user_data.get("verification_page")
            if page and page != "home":
                await _show_home(message, user, verification, context)
                return True
            if page == "home":
                context.user_data.pop("verification_page", None)
                context.user_data.pop("verification_phone_prompt", None)
                from handlers.wallet import send_account_settings_view
                await send_account_settings_view(context, session, user, message.chat_id)
                return True

        # If a user navigates to another existing Reply Keyboard item, let its normal handler run.
        if text in NAVIGATION_BUTTONS:
            context.user_data.pop("verification_page", None)
            context.user_data.pop("verification_phone_prompt", None)
            return False

    return False


async def verification_command_cleanup(update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Cancel a pending verification draft before a private slash-command is routed elsewhere."""
    telegram_user = update.effective_user
    if not telegram_user or not update.effective_message or update.effective_message.chat.type != "private":
        return
    with SessionLocal() as session:
        verification = session.scalar(
            select(UserVerification).where(UserVerification.user_id == int(telegram_user.id))
        )
        if verification is not None and verification.flow_type:
            _clear_flow_draft(verification, verification.flow_type)
            verification.flow_type = None
            verification.flow_step = None
            verification.updated_at = datetime.utcnow()
            session.commit()
    context.user_data.pop("verification_page", None)
    context.user_data.pop("verification_phone_prompt", None)


async def on_verification_contact_saved(update, context) -> None:
    """Return to the verification overview after a self-contact was accepted from its phone page."""
    if not context.user_data.pop("verification_phone_prompt", False):
        return
    message = update.effective_message
    telegram_user = update.effective_user
    if not message or not telegram_user:
        return
    with SessionLocal() as session:
        user = session.scalar(select(User).where(User.telegram_id == int(telegram_user.id)))
        if user is None:
            return
        verification = _get_verification(session, user.telegram_id)
        session.commit()
        await _show_home(message, user, verification, context)


async def verification_callbacks(update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if query is None:
        return
    if int(query.from_user.id) != int(OWNER_ID or 0):
        await query.answer("فقط مالک ربات اجازه بررسی این درخواست را دارد.", show_alert=True)
        return

    parts = str(query.data or "").split(":")
    if len(parts) != 4 or parts[0] != "verify" or parts[1] not in {"identity", "bank"} or parts[2] not in {"approve", "reject"}:
        await query.answer("درخواست نامعتبر است.", show_alert=True)
        return

    section, decision, raw_user_id = parts[1], parts[2], parts[3]
    try:
        target_id = int(raw_user_id)
    except (TypeError, ValueError):
        await query.answer("شناسه کاربر معتبر نیست.", show_alert=True)
        return

    now = datetime.utcnow()
    with SessionLocal() as session:
        user = session.scalar(select(User).where(User.telegram_id == target_id))
        if user is None:
            await query.answer("کاربر موردنظر پیدا نشد.", show_alert=True)
            return
        verification = session.scalar(select(UserVerification).where(UserVerification.user_id == target_id))
        if verification is None:
            await query.answer("درخواست احراز هویت پیدا نشد.", show_alert=True)
            return
        status_attr = "identity_status" if section == "identity" else "bank_status"
        current_status = getattr(verification, status_attr)
        if current_status != "pending":
            await query.answer("این درخواست قبلاً بررسی شده یا دیگر در انتظار بررسی نیست.", show_alert=True)
            return
        if section == "bank" and verification.identity_status != "approved":
            await query.answer("ابتدا باید اطلاعات هویتی کاربر تأیید شده باشد.", show_alert=True)
            return

        new_status = "approved" if decision == "approve" else "rejected"
        setattr(verification, status_attr, new_status)
        if section == "identity":
            verification.identity_reviewed_at = now
            verification.identity_reviewed_by = int(OWNER_ID)
            verification.identity_rejection_reason = None if decision == "approve" else "درخواست توسط مالک رد شد؛ لطفاً اطلاعات را بازبینی و دوباره ارسال کنید."
        else:
            verification.bank_reviewed_at = now
            verification.bank_reviewed_by = int(OWNER_ID)
            verification.bank_rejection_reason = None if decision == "approve" else "درخواست توسط مالک رد شد؛ لطفاً اطلاعات را بازبینی و دوباره ارسال کنید."
        session.commit()

    label = "تأیید شد" if decision == "approve" else "رد شد"
    section_label = "اطلاعات هویتی" if section == "identity" else "اطلاعات بانکی"
    try:
        old_caption = str(query.message.caption or "")
        await query.edit_message_caption(
            caption=(old_caption + f"\n\n<b>نتیجه بررسی مالک: {label}</b>")[:1024],
            parse_mode="HTML",
            reply_markup=None,
        )
    except Exception:
        try:
            await query.edit_message_reply_markup(reply_markup=None)
        except Exception:
            pass

    if user is not None:
        try:
            user_text = (
                f"🟢 {section_label} شما توسط مالک تأیید شد."
                if decision == "approve"
                else f"🔴 {section_label} شما توسط مالک رد شد. لطفاً وارد همان بخش شوید و اطلاعات را دوباره ثبت کنید."
            )
            await context.bot.send_message(chat_id=target_id, text=user_text)
        except Exception:
            logger.exception("Could not notify user %s about verification review", target_id)

    await query.answer(f"{section_label} کاربر {label}.", show_alert=True)
