"""Server-side Razorpay Orders API client and signature verification."""

import hashlib
import hmac
import time
from typing import Any

import httpx

from core.config import settings
from core.tenants import tenant_setting


class PaymentProviderError(RuntimeError):
    """Payment provider could not create or verify a transaction."""


class RazorpayGateway:
    base_url = "https://api.razorpay.com/v1"

    @property
    def configured(self) -> bool:
        key_id = tenant_setting("RAZORPAY_KEY_ID") or settings.RAZORPAY_KEY_ID
        key_secret = tenant_setting("RAZORPAY_KEY_SECRET") or settings.RAZORPAY_KEY_SECRET
        return bool(key_id and key_secret)

    def _get_auth(self) -> tuple[str, str]:
        key_id = tenant_setting("RAZORPAY_KEY_ID") or settings.RAZORPAY_KEY_ID
        key_secret = tenant_setting("RAZORPAY_KEY_SECRET") or settings.RAZORPAY_KEY_SECRET
        if not key_id or not key_secret:
            raise PaymentProviderError("Razorpay keys are not configured.")
        return (key_id, key_secret)

    def create_order(self, *, internal_order_id: str, amount_paise: int) -> dict[str, Any]:
        auth = self._get_auth()
        try:
            response = httpx.post(
                f"{self.base_url}/orders",
                auth=auth,
                json={"amount": amount_paise, "currency": "INR", "receipt": internal_order_id},
                timeout=15,
            )
            response.raise_for_status()
            payload = response.json()
            if not payload.get("id") or payload.get("amount") != amount_paise:
                raise PaymentProviderError("Razorpay returned an invalid order response.")
            return payload
        except (httpx.HTTPError, ValueError) as exc:
            raise PaymentProviderError("Razorpay could not create the payment order.") from exc

    def fetch_payment(self, payment_id: str) -> dict[str, Any]:
        auth = self._get_auth()
        try:
            response = httpx.get(
                f"{self.base_url}/payments/{payment_id}",
                auth=auth,
                timeout=15,
            )
            response.raise_for_status()
            return response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise PaymentProviderError("Razorpay payment status could not be verified.") from exc

    def create_payment_link(self, *, internal_order_id: str, amount_paise: int,
                            description: str, customer_name: str | None = None,
                            customer_phone: str | None = None) -> dict[str, Any]:
        auth = self._get_auth()
        payload: dict[str, Any] = {
            "amount": amount_paise, "currency": "INR", "reference_id": internal_order_id,
            "description": description[:255], "expire_by": int(time.time()) + settings.ORDER_EXPIRY_MINUTES * 60,
            "notify": {"sms": False, "email": False},
        }
        if customer_name or customer_phone:
            payload["customer"] = {key: value for key, value in {
                "name": customer_name, "contact": customer_phone,
            }.items() if value}
        try:
            response = httpx.post(f"{self.base_url}/payment_links",
                auth=auth,
                json=payload, timeout=15)
            response.raise_for_status()
            result = response.json()
            if not result.get("id") or not result.get("short_url") or result.get("amount") != amount_paise:
                raise PaymentProviderError("Razorpay returned an invalid payment link.")
            return result
        except (httpx.HTTPError, ValueError) as exc:
            raise PaymentProviderError("Razorpay could not create a payment link.") from exc

    def create_subscription(
        self,
        *,
        plan_id: str,
        total_count: int = 12,
        customer_notify: int = 1,
        notes: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Create a recurring subscription on Razorpay."""
        if settings.USE_MOCKS:
            from secrets import token_hex
            return {
                "id": f"sub_mock_{token_hex(8)}",
                "status": "created",
                "plan_id": plan_id,
                "total_count": total_count,
                "customer_notify": customer_notify,
                "current_start": int(time.time()),
                "current_end": int(time.time()) + 30 * 86400,
                "notes": notes or {},
            }
        auth = self._get_auth()
        payload: dict[str, Any] = {
            "plan_id": plan_id,
            "total_count": total_count,
            "quantity": 1,
            "customer_notify": customer_notify,
        }
        if notes:
            payload["notes"] = notes
        try:
            response = httpx.post(
                f"{self.base_url}/subscriptions",
                auth=auth,
                json=payload,
                timeout=15,
            )
            response.raise_for_status()
            result = response.json()
            if not result.get("id"):
                raise PaymentProviderError("Razorpay returned an invalid subscription response.")
            return result
        except (httpx.HTTPError, ValueError) as exc:
            raise PaymentProviderError("Razorpay could not create the subscription.") from exc

    def fetch_subscription(self, subscription_id: str) -> dict[str, Any]:
        """Fetch subscription details from Razorpay."""
        auth = self._get_auth()
        try:
            response = httpx.get(
                f"{self.base_url}/subscriptions/{subscription_id}",
                auth=auth,
                timeout=15,
            )
            response.raise_for_status()
            return response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise PaymentProviderError("Razorpay subscription details could not be retrieved.") from exc

    def cancel_subscription(self, subscription_id: str, cancel_at_cycle_end: bool = False) -> dict[str, Any]:
        """Cancel a recurring subscription on Razorpay."""
        auth = self._get_auth()
        try:
            response = httpx.post(
                f"{self.base_url}/subscriptions/{subscription_id}/cancel",
                auth=auth,
                json={"cancel_at_cycle_end": 1 if cancel_at_cycle_end else 0},
                timeout=15,
            )
            response.raise_for_status()
            return response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise PaymentProviderError("Razorpay subscription cancellation failed.") from exc

    def pause_subscription(self, subscription_id: str) -> dict[str, Any]:
        """Pause a recurring subscription on Razorpay."""
        auth = self._get_auth()
        try:
            response = httpx.post(
                f"{self.base_url}/subscriptions/{subscription_id}/pause",
                auth=auth,
                json={"pause_at": "now"},
                timeout=15,
            )
            response.raise_for_status()
            return response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise PaymentProviderError("Razorpay subscription pause failed.") from exc

    def resume_subscription(self, subscription_id: str) -> dict[str, Any]:
        """Resume a paused subscription on Razorpay."""
        auth = self._get_auth()
        try:
            response = httpx.post(
                f"{self.base_url}/subscriptions/{subscription_id}/resume",
                auth=auth,
                json={"resume_at": "now"},
                timeout=15,
            )
            response.raise_for_status()
            return response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise PaymentProviderError("Razorpay subscription resume failed.") from exc

    @staticmethod
    def verify_checkout_signature(order_id: str, payment_id: str, signature: str) -> bool:
        secret = tenant_setting("RAZORPAY_KEY_SECRET") or settings.RAZORPAY_KEY_SECRET
        if not secret:
            return False
        body = f"{order_id}|{payment_id}".encode()
        expected = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
        return hmac.compare_digest(expected, signature)

    @staticmethod
    def verify_subscription_signature(subscription_id: str, payment_id: str, signature: str) -> bool:
        """Verify frontend Razorpay Subscriptions checkout callback signature."""
        secret = tenant_setting("RAZORPAY_KEY_SECRET") or settings.RAZORPAY_KEY_SECRET
        if not secret:
            return False
        body = f"{payment_id}|{subscription_id}".encode()
        expected = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
        return hmac.compare_digest(expected, signature)

    @staticmethod
    def verify_webhook_signature(raw_body: bytes, signature: str | None) -> bool:
        secret = tenant_setting("RAZORPAY_WEBHOOK_SECRET") or settings.RAZORPAY_WEBHOOK_SECRET
        if not secret or not signature:
            return False
        expected = hmac.new(secret.encode(), raw_body, hashlib.sha256).hexdigest()
        return hmac.compare_digest(expected, signature)


razorpay_gateway = RazorpayGateway()
