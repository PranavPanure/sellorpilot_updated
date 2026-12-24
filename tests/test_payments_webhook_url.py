"""The webhook URL the settings page tells a merchant to paste must be real.

A merchant copies this string into the Razorpay dashboard by hand. Nothing in
the app ever calls it, so a wrong path is invisible until a customer pays and
the order stays "Awaiting payment" in Orders & shipping for good.

The page used to advertise /orders/webhook/razorpay. The route is mounted by
routes_orders.webhook_router under the "/webhooks" prefix, so that URL was never
served: it fell through to the static mount, which answers POST with 405. The
delivery fails in Razorpay's dashboard rather than in this app's logs, which is
why it went unnoticed. These tests tie web/app.js to the app's real routing.
"""
import re
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from fastapi.testclient import TestClient

from api.main import app

APP_JS = Path(__file__).resolve().parent.parent / "web" / "app.js"


def advertised_template() -> str:
    """The URL literal paymentsWebhookUrl() builds, minus the origin."""
    source = APP_JS.read_text(encoding="utf-8")
    match = re.search(
        r"function paymentsWebhookUrl\([^)]*\)\s*\{.*?return\s*`\$\{window\.location\.origin\}([^`]+)`",
        source,
        re.DOTALL,
    )
    assert match, "paymentsWebhookUrl() no longer returns a template literal"
    return match.group(1)


def test_the_advertised_path_reaches_the_webhook_handler():
    """An unsigned POST must be rejected by razorpay_webhook() itself (401),
    proving the path routes there. Anything else - 404, or the 405 the static
    mount returns - means Razorpay's calls never reach the handler."""
    path = urlsplit(advertised_template()).path
    with TestClient(app) as client:
        response = client.post(path, content=b'{"event":"payment_link.paid"}')

    assert response.status_code == 401, (
        f"POST {path} returned {response.status_code}, not the 401 that "
        f"razorpay_webhook() raises for a bad signature. Razorpay's calls are "
        f"not reaching the handler."
    )


def test_the_advertised_url_carries_the_tenant_id():
    """api/middleware.py reads tenant_id from the query string to pick the
    merchant whose stored secret verifies the signature. Without it every
    merchant's payments are checked against the default tenant's secret."""
    query = parse_qs(urlsplit(advertised_template()).query)
    assert "tenant_id" in query, (
        "The webhook URL must carry ?tenant_id=, or a second merchant's "
        "payments fail signature verification with a 401."
    )


def test_the_path_is_the_one_middleware_special_cases():
    """middleware.py matches this path exactly, not by prefix, so a renamed
    prefix or a trailing slash silently drops the tenant lookup."""
    import inspect

    from api import middleware

    path = urlsplit(advertised_template()).path
    assert f'path == "{path}"' in inspect.getsource(middleware), (
        f"middleware.py does not special-case {path}, so ?tenant_id= is ignored."
    )


def test_the_old_path_never_reached_the_handler():
    """Proof the previous URL was broken, and a guard against reverting to it.
    The static mount owns this path and rejects POST with 405, so the failure
    showed up only in Razorpay's dashboard."""
    with TestClient(app) as client:
        response = client.post(
            "/orders/webhook/razorpay", content=b'{"event":"payment_link.paid"}'
        )

    assert response.status_code == 405, (
        f"Expected the static mount's 405, got {response.status_code}. If this "
        f"path now reaches the webhook handler, this test is obsolete."
    )
