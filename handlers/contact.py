from telegram import Update, ReplyKeyboardRemove
from telegram.ext import ContextTypes
from database.db import SessionLocal
from services.game import get_or_create_user
from services.admin import is_admin, is_owner
from services.settings import phone_registration_required_for
from config import OWNER_ID


async def contact_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.effective_user or not update.effective_message or not update.effective_message.contact:
        return
    if update.effective_user.is_bot:
        return
    contact = update.effective_message.contact
    uid = update.effective_user.id
    with SessionLocal() as session:
        user = get_or_create_user(session, update.effective_user)
        required_before = phone_registration_required_for(
            session, telegram_id=uid, is_admin_user=is_admin(session, uid, OWNER_ID), is_owner_user=is_owner(uid, OWNER_ID)
        )
        # If phone verification is currently blocking this user, the contact
        # must be consumed as the registration step before other waiting flows.
        if required_before and not user.phone_number:
            if contact.user_id != uid:
                await update.effective_message.reply_text("❌ فقط مخاطب متعلق به خودتان قابل ثبت است.")
                return
            user.phone_number = contact.phone_number
            session.commit()
            await update.effective_message.reply_text("✅ شماره تلفن شما با موفقیت ثبت شد.", reply_markup=ReplyKeyboardRemove())
            await update.effective_message.reply_text("🎮 دسترسی شما فعال شد. اکنون می‌توانید از ربات استفاده کنید.")
            from handlers.verification import on_verification_contact_saved
            await on_verification_contact_saved(update, context)
            return
        # While a ticket composer/reply is waiting, any shared contact is ticket
        # content (including a contact that is not the sender's own contact).
        support_active = any(context.user_data.get(key) for key in (
            "support_draft_ticket_id", "support_user_reply_pending", "support_reply_pending",
            "support_owner_input", "support_note_pending",
        ))
        if support_active:
            from handlers.support import handle_support_message
            if await handle_support_message(update, context, session, user):
                session.commit()
                return
        if contact.user_id != uid:
            await update.effective_message.reply_text("❌ فقط مخاطب خودتان قابل ثبت است.")
            return
        user.phone_number = contact.phone_number
        session.commit()
        required = phone_registration_required_for(session, telegram_id=uid, is_admin_user=is_admin(session, uid, OWNER_ID), is_owner_user=is_owner(uid, OWNER_ID))
    await update.effective_message.reply_text("✅ شماره تلفن شما با موفقیت ثبت شد.", reply_markup=ReplyKeyboardRemove())
    if required:
        await update.effective_message.reply_text("🎮 دسترسی شما فعال شد. اکنون می‌توانید بازی را ادامه دهید.")
    from handlers.verification import on_verification_contact_saved
    await on_verification_contact_saved(update, context)
