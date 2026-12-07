"""Seller notification transport. Delivery is invoked from a persisted retry queue."""

import logging
import smtplib
from email.message import EmailMessage
from core.config import settings
from core.meta import MetaProviderError, meta_cloud
from core.tenants import tenant_setting

logger = logging.getLogger(__name__)


def send_seller_notification(
    *, subject: str, message: str, conversation_id: int | None = None
) -> bool:
    recipient = tenant_setting("SELLER_ALERT_EMAIL")
    link = (
        f"{settings.API_BASE_URL.rstrip('/')}?conversation={conversation_id}#workspace"
        if conversation_id
        else settings.API_BASE_URL
    )
    smtp_host = tenant_setting("SMTP_HOST")
    smtp_from = tenant_setting("SMTP_FROM_EMAIL")
    smtp_username = tenant_setting("SMTP_USERNAME")
    smtp_password = tenant_setting("SMTP_PASSWORD")
    whatsapp_number = tenant_setting("SELLER_WHATSAPP_NUMBER")
    telegram_chat_id = tenant_setting("SELLER_TELEGRAM_CHAT_ID")
    telegram_token = tenant_setting("TELEGRAM_BOT_TOKEN")
    sent = False
    failures: list[Exception] = []
    if recipient and smtp_host and smtp_from:
        mail = EmailMessage()
        mail["Subject"] = subject[:160]
        mail["From"] = smtp_from
        mail["To"] = recipient
        mail.set_content(f"{message}\n\nOpen SellerPilot: {link}")
        try:
            with smtplib.SMTP(
                smtp_host, int(tenant_setting("SMTP_PORT") or 587), timeout=15
            ) as smtp:
                smtp.starttls()
                if smtp_username:
                    smtp.login(smtp_username, smtp_password)
                smtp.send_message(mail)
            sent = True
        except (OSError, smtplib.SMTPException, ValueError) as exc:
            logger.warning("Seller email notification delivery failed (%s).", type(exc).__name__)
            failures.append(exc)
    if whatsapp_number:
        try:
            meta_cloud.send_whatsapp_template(whatsapp_number, f"{subject}: {message}")
            sent = True
        except MetaProviderError as exc:
            logger.warning("Seller WhatsApp notification delivery failed (%s).", type(exc).__name__)
            failures.append(exc)
    if telegram_chat_id and telegram_token:
        try:
            from core.channels import TelegramProviderError, get_channel

            get_channel("telegram").send_text(
                str(telegram_chat_id), f"{subject}\n\n{message}\n\n{link}"
            )
            sent = True
        except TelegramProviderError as exc:
            logger.warning("Seller Telegram notification delivery failed (%s).", type(exc).__name__)
            failures.append(exc)
    if not sent:
        if failures:
            raise failures[0]
        logger.info("Seller notification skipped because no delivery channel is configured.")
    return sent


def notify_new_escalation(
    *, conversation_id: int | None, customer_id: str, channel: str, reason: str
) -> bool:
    """Notify the seller through configured email, WhatsApp, and Telegram channels."""
    from core.metrics import metrics_collector

    metrics_collector.record_escalation(reason=reason)
    subject = f"SellerPilot Alert: Conversation #{conversation_id or 'New'} Escalated"
    message = (
        f"A customer conversation on {channel} has been escalated and requires your attention.\n"
        f"Customer: {customer_id}\n"
        f"Channel: {channel}\n"
        f"Reason: {reason}"
    )
    return send_seller_notification(
        subject=subject, message=message, conversation_id=conversation_id
    )


def notify_subscription_limit(
    *, tenant_id: str, limit_type: str, current: int, limit: int, conversation_id: int | None = None
) -> bool:
    """Notify the seller when their monthly conversation or LLM spend limit is reached."""
    subject = f"SellerPilot Alert: Monthly {limit_type.title()} Limit Reached ({current}/{limit})"
    message = (
        f"Your store ({tenant_id}) has reached its monthly {limit_type} limit ({current}/{limit}).\n"
        "Automated bot replies have been paused to protect your quota.\n"
        f"Upgrade your plan at {settings.API_BASE_URL.rstrip('/')}#workspace to resume automated customer replies."
    )
    return send_seller_notification(
        subject=subject, message=message, conversation_id=conversation_id
    )


def notify_payment_failure(*, tenant_id: str, reason: str, invoice_id: str | None = None) -> bool:
    """Notify the seller when a subscription recurring payment fails."""
    subject = "SellerPilot Alert: Subscription Payment Failed"
    message = (
        f"A recurring payment for your SellerPilot subscription (store: {tenant_id}) could not be processed.\n"
        f"Reason: {reason}\n"
        f"Invoice: {invoice_id or 'N/A'}\n"
        f"Please update your payment method at {settings.API_BASE_URL.rstrip('/')}#workspace to prevent service interruption."
    )
    return send_seller_notification(subject=subject, message=message)


def notify_subscription_cancelled(*, tenant_id: str, effective_date: str | None = None) -> bool:
    """Notify the seller when their subscription has been cancelled."""
    subject = "SellerPilot Alert: Subscription Cancelled"
    message = (
        f"Your SellerPilot subscription for store '{tenant_id}' has been cancelled "
        f"(effective: {effective_date or 'immediately'}).\n"
        f"You can reactivate your plan anytime at {settings.API_BASE_URL.rstrip('/')}#workspace."
    )
    return send_seller_notification(subject=subject, message=message)
