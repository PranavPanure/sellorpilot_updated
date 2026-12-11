"""Razorpay's relaxed policy must stay on the payment page and nowhere else.

The hosted payment button is fetched from Razorpay's CDN and its script calls
eval(). CSP cannot scope 'unsafe-eval' to one origin: granting it re-enables
eval() and new Function() for every script on the page. The workspace renders
customer-supplied chat, so it keeps the strict policy and the button lives on
its own page.
"""
import pytest

from api.middleware import (
    CSP_PAYMENT_PAGE,
    CSP_STRICT,
    PAYMENT_PAGE_PATHS,
    csp_for_path,
)

UNSAFE_EVAL = "'unsafe-eval'"


def directive(policy: bytes, name: str) -> str:
    for part in policy.decode().split(";"):
        part = part.strip()
        if part.startswith(f"{name} "):
            return part
    return ""


@pytest.mark.parametrize("path", ["/", "/index.html", "/app.js", "/orders", "/webhooks/telegram/abc"])
def test_the_rest_of_the_app_keeps_the_strict_policy(path):
    policy = csp_for_path(path).decode()
    assert UNSAFE_EVAL not in policy, f"{path} was handed eval; it renders customer content"
    assert "razorpay" not in policy, f"{path} does not embed Razorpay and should not allow it"


@pytest.mark.parametrize("path", sorted(PAYMENT_PAGE_PATHS))
def test_the_payment_page_gets_what_the_button_needs(path):
    policy = csp_for_path(path)
    assert policy == CSP_PAYMENT_PAGE
    assert UNSAFE_EVAL in directive(policy, "script-src")


def test_both_razorpay_spellings_are_allowed():
    """A CSP wildcard matches subdomains only. The button's script comes from
    checkout.razorpay.com but the iframe it opens is on the apex, so allowing
    only *.razorpay.com renders the button and then blocks the payment."""
    frame_src = directive(CSP_PAYMENT_PAGE, "frame-src")
    assert "https://razorpay.com" in frame_src, "the apex is framed by checkout and must be listed"
    assert "https://*.razorpay.com" in frame_src, "the subdomains serve the script and assets"


def test_the_strict_policy_still_locks_the_basics_down():
    policy = CSP_STRICT.decode()
    for expected in ("default-src 'self'", "object-src 'none'", "frame-ancestors 'none'", "base-uri 'self'"):
        assert expected in policy, f"strict policy lost {expected!r}"


def test_an_unknown_path_is_not_treated_as_the_payment_page():
    """Substring matching would hand eval to anything with 'pay' in the URL."""
    for path in ("/payments", "/pay.html.evil", "/api/pay", "/paypal"):
        assert csp_for_path(path) == CSP_STRICT, f"{path} must not get the relaxed policy"
