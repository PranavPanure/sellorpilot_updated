"""Shiprocket shipment creation and courier handoff client."""

from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

from core.tenants import tenant_setting


class ShippingProviderError(RuntimeError):
    """Shiprocket rejected a shipment request or was unavailable."""


class ShiprocketClient:
    base_url = "https://apiv2.shiprocket.in/v1/external"

    def __init__(self) -> None:
        self._token: str | None = None
        self._token_expiry = datetime.min.replace(tzinfo=timezone.utc)

    @property
    def configured(self) -> bool:
        return bool(tenant_setting("SHIPROCKET_EMAIL") and tenant_setting("SHIPROCKET_PASSWORD") and tenant_setting("SHIPROCKET_PICKUP_LOCATION"))

    def _auth_headers(self) -> dict[str, str]:
        if not self.configured:
            raise ShippingProviderError("Shiprocket credentials and pickup location are not configured.")
        if not self._token or datetime.now(timezone.utc) >= self._token_expiry:
            try:
                response = httpx.post(
                    f"{self.base_url}/auth/login",
                    json={"email": tenant_setting("SHIPROCKET_EMAIL"), "password": tenant_setting("SHIPROCKET_PASSWORD")},
                    timeout=15,
                )
                response.raise_for_status()
                payload = response.json()
                self._token = payload["token"]
                self._token_expiry = datetime.now(timezone.utc) + timedelta(hours=20)
            except (httpx.HTTPError, ValueError, KeyError) as exc:
                self._token = None
                raise ShippingProviderError("Shiprocket authentication failed.") from exc
        return {"Authorization": f"Bearer {self._token}", "Content-Type": "application/json"}

    def create_order(self, *, order_id: str, customer_name: str, phone: str, email: str,
                     address: str, city: str, state: str, postal_code: str, product_name: str,
                     quantity: int, unit_price: float, length_cm: float, breadth_cm: float,
                     height_cm: float, weight_kg: float) -> dict[str, Any]:
        name_parts = customer_name.strip().split(maxsplit=1)
        payload = {
            "order_id": order_id,
            "order_date": datetime.now().strftime("%Y-%m-%d %H:%M"),
            "pickup_location": tenant_setting("SHIPROCKET_PICKUP_LOCATION"),
            "billing_customer_name": name_parts[0],
            "billing_last_name": name_parts[1] if len(name_parts) > 1 else "",
            "billing_address": address,
            "billing_city": city,
            "billing_pincode": postal_code,
            "billing_state": state,
            "billing_country": "India",
            "billing_email": email,
            "billing_phone": phone,
            "shipping_is_billing": True,
            "order_items": [{"name": product_name, "sku": order_id, "units": quantity,
                             "selling_price": f"{unit_price:.2f}"}],
            "payment_method": "Prepaid",
            "sub_total": round(unit_price * quantity, 2),
            "length": length_cm,
            "breadth": breadth_cm,
            "height": height_cm,
            "weight": weight_kg,
        }
        try:
            response = httpx.post(
                f"{self.base_url}/orders/create/adhoc", headers=self._auth_headers(),
                json=payload, timeout=20,
            )
            response.raise_for_status()
            result = response.json()
            if not result.get("shipment_id"):
                raise ShippingProviderError("Shiprocket response did not include a shipment ID.")
            return result
        except (httpx.HTTPError, ValueError) as exc:
            raise ShippingProviderError("Shiprocket could not create the shipment.") from exc

    def _post(self, endpoint: str, payload: dict[str, Any]) -> dict[str, Any]:
        try:
            response = httpx.post(
                f"{self.base_url}/{endpoint}", headers=self._auth_headers(),
                json=payload, timeout=20,
            )
            response.raise_for_status()
            return response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise ShippingProviderError("Shiprocket could not complete the fulfillment action.") from exc

    def assign_awb(self, shipment_id: str) -> dict[str, Any]:
        response = self._post("courier/assign/awb", {"shipment_id": shipment_id})
        data = response.get("response", {}).get("data", {})
        if not response.get("awb_assign_status") or not data.get("awb_code"):
            raise ShippingProviderError("Shiprocket did not assign a courier AWB.")
        return data

    def schedule_pickup(self, shipment_id: str) -> dict[str, Any]:
        return self._post("courier/generate/pickup", {"shipment_id": [shipment_id]})

    def generate_label(self, shipment_id: str) -> str:
        response = self._post("courier/generate/label", {"shipment_id": [shipment_id]})
        label_url = response.get("label_url")
        if not label_url:
            raise ShippingProviderError("Shiprocket did not return a shipping label.")
        return label_url

    def track_awb(self, awb_code: str) -> dict[str, Any]:
        if not self.configured:
            raise ShippingProviderError("Shiprocket is not configured.")
        try:
            response = httpx.get(
                f"{self.base_url}/courier/track/awb/{awb_code}",
                headers=self._auth_headers(), timeout=15,
            )
            response.raise_for_status()
            return response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise ShippingProviderError("Shiprocket tracking is temporarily unavailable.") from exc


shiprocket = ShiprocketClient()
