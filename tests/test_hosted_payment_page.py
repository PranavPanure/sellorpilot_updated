"""The fallback for a merchant with a Razorpay page but no API keys.

Without keys the bot used to end checkout on "our team will confirm your order
and assist with payment details directly" - a dead end for a customer holding
their phone. With RAZORPAY_PAYMENT_PAGE_URL set it sends a page carrying the
order summary and a button onto the merchant's own hosted Razorpay page.

What this fallback deliberately does NOT do is mark anything paid. Razorpay
cannot report which order a payment on a static page settles, so the order
stays awaiting_payment and the escalation still raises it with a person. These
tests pin that boundary: a link the customer can use, and no false "paid".
"""
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from api.main import app
from core.config import Settings

WEB = Path(__file__).resolve().parent.parent / "web"


def test_the_setting_exists_and_is_blank_by_default():
    """It must stay opt-in: a merchant who has not set it keeps the old copy."""
    assert Settings(_env_file=None).RAZORPAY_PAYMENT_PAGE_URL == ""


def test_the_setting_is_storable_per_merchant():
    """Merchants on a deployed instance cannot edit .env, and in production
    tenant_setting() ignores env entirely, so the key must be in the allowlist
    the settings API accepts."""
    from api.routes_tenants import TENANT_SETTING_KEYS

    assert "razorpay_payment_page_url" in TENANT_SETTING_KEYS


def test_the_summary_endpoint_is_public_and_leaks_no_personal_data():
    """The customer paying has no seller account, so this endpoint is
    unauthenticated by design. That makes the response's field list a security
    boundary: an enumerated order id must not expose who ordered."""
    import inspect

    from api import routes_orders

    source = inspect.getsource(routes_orders.order_pay_summary)
    for leaked in ("customer_name", "customer_phone", "shipping_address",
                   "customer_email", "postal_code", "customer_id"):
        assert leaked not in source, f"pay-summary must not return {leaked}"


def test_the_summary_endpoint_is_rate_limited():
    """Order ids are token_hex(3) within a day, so without a limit the id space
    is walkable. The limit is what makes enumeration impractical."""
    import inspect

    from api import routes_orders

    source = inspect.getsource(routes_orders)
    marker = "@router.get(\"/{order_id}/pay-summary\")"
    assert marker in source
    decorated = source.split(marker)[1].split("def order_pay_summary")[0]
    assert "limiter.limit" in decorated, "pay-summary has no rate limit"


def test_an_unknown_order_is_not_found():
    with TestClient(app) as client:
        response = client.get("/orders/SP-999999-ZZZZZZ/pay-summary")
    assert response.status_code == 404


def test_the_page_runs_under_the_strict_policy():
    """pay-order.html loads no Razorpay script - its button is a plain link -
    so it must NOT be added to PAYMENT_PAGE_PATHS, which grants 'unsafe-eval'."""
    from api.middleware import PAYMENT_PAGE_PATHS, csp_for_path

    assert "/pay-order.html" not in PAYMENT_PAGE_PATHS
    assert b"'unsafe-eval'" not in csp_for_path("/pay-order.html")


def test_the_page_carries_no_inline_script():
    """Strict CSP blocks inline script, so an inline handler would leave the
    page silently blank in the browser while every test here still passed."""
    html = (WEB / "pay-order.html").read_text(encoding="utf-8")
    assert "<script src=\"/pay-order.js\"></script>" in html
    assert "onclick" not in html.lower()


def script_without_comments() -> str:
    """pay-order.js with comments stripped, so prose naming a sink does not
    read as a use of it."""
    source = (WEB / "pay-order.js").read_text(encoding="utf-8")
    source = re.sub(r"/\*.*?\*/", "", source, flags=re.DOTALL)
    return re.sub(r"(?m)^\s*//.*$", "", source)


@pytest.mark.parametrize("sink", ["innerHTML", "outerHTML", "document.write", "insertAdjacentHTML"])
def test_the_page_script_never_writes_markup(sink):
    """The product name arrives over the network and is written into the page.
    textContent keeps it text; innerHTML would make a catalog entry a scripting
    vector on a page customers open from a chat link."""
    assert sink not in script_without_comments()


def test_the_script_does_write_the_values_as_text():
    """Guards the inverse of the test above: that the page actually renders the
    order, rather than passing by writing nothing at all."""
    script = script_without_comments()
    assert "textContent" in script


def test_the_button_target_comes_from_the_server_not_the_query_string():
    """The href is the merchant's stored setting. Taking it from the query
    string would turn a link the bot sends customers into an open redirect."""
    script = (WEB / "pay-order.js").read_text(encoding="utf-8")
    assert "button.href = order.payment_page_url;" in script
    assert "params.get('url')" not in script
    assert "params.get('redirect')" not in script


def test_checkout_offers_the_page_and_still_withholds_payment():
    """The whole point, in one check: the reply carries a usable link, and the
    order is not treated as paid."""
    import inspect

    from api import routes_chat

    source = inspect.getsource(routes_chat.process_incoming_message)

    # The link is built from the stored setting, under the no-keys branch.
    assert 'tenant_setting("RAZORPAY_PAYMENT_PAGE_URL")' in source
    assert "/pay-order.html" in source
    # And that branch sets awaiting_payment, never paid.
    assert 'order_obj.status = "awaiting_payment"' in source
    assert 'order_obj.status = "paid"' not in source


def test_the_endpoint_serves_a_real_order_with_the_merchants_url(monkeypatch):
    """End to end against a real row: the amount the page shows is unit_price x
    quantity computed server-side, and the button target is the stored URL."""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool

    from api.routes_orders import order_pay_summary
    from core import tenants
    from db.base import Base
    from db.conversation_models import OrderORM
    import db.conversation_models  # noqa: F401
    import db.inventory_models  # noqa: F401

    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False},
                           poolclass=StaticPool)
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine, expire_on_commit=False)()
    db.add(OrderORM(order_id="SP-261224-ABCDEF", customer_id="tg-1",
                    product_id=1, product_name="Pashmina Shawl",
                    quantity=3, unit_price=1500.0, status="awaiting_payment"))
    db.commit()

    monkeypatch.setattr(
        "api.routes_orders.tenant_setting",
        lambda name: {"RAZORPAY_PAYMENT_PAGE_URL": "https://razorpay.me/@merchant"}.get(name, ""),
    )

    summary = order_pay_summary("SP-261224-ABCDEF", request=None, db=db)

    assert summary["total"] == 4500.0, "the page would show the wrong amount"
    assert summary["quantity"] == 3
    assert summary["product_name"] == "Pashmina Shawl"
    assert summary["status"] == "awaiting_payment"
    assert summary["payment_page_url"] == "https://razorpay.me/@merchant"
    assert "customer_id" not in summary

    db.close()
    Base.metadata.drop_all(engine)


def test_the_hidden_attribute_actually_hides():
    """The page hides the Pay button with the hidden attribute. The UA rule
    behind it is display:none, which any author display declaration outranks -
    and .button sets display:inline-flex. Without an explicit rule the button
    stayed visible under "This order is already paid", inviting a second
    payment for an order already settled."""
    css = (WEB / "styles.css").read_text(encoding="utf-8")
    assert "[hidden]{display:none!important}" in css.replace(" ", ""), (
        "styles.css has no [hidden] rule, so hidden elements with a display "
        "declaration - every .button - render anyway."
    )
