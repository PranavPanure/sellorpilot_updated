"""Browser-level onboarding smoke coverage; install Chromium with playwright install."""
from __future__ import annotations

import json
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

import pytest


def test_owner_can_create_workspace_and_import_catalog_csv():
    pytest.importorskip("playwright.sync_api")
    from playwright.sync_api import Error as PlaywrightError
    from playwright.sync_api import sync_playwright

    class WebHandler(SimpleHTTPRequestHandler):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, directory=str(Path("web").resolve()), **kwargs)

        def log_message(self, _format, *args):
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), WebHandler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    products = []
    try:
        with sync_playwright() as playwright:
            try:
                browser = playwright.chromium.launch()
            except PlaywrightError as exc:
                pytest.skip(f"Playwright Chromium is not installed: {exc}")
            page = browser.new_page()

            def mock_api(route):
                from urllib.parse import urlparse
                path = urlparse(route.request.url).path.lstrip("/")
                if path in {"", "index.html", "styles.css", "app.js"} or path.endswith((".woff2", ".woff", ".ttf")):
                    route.continue_()
                    return
                if path == "auth/me":
                    route.fulfill(status=401, content_type="application/json", body='{"detail":"Sign in"}')
                elif path == "auth/register":
                    route.fulfill(status=201, content_type="application/json",
                                  headers={"Set-Cookie":"seller_session=browser-session; Path=/; HttpOnly; SameSite=Strict; Max-Age=2700"},
                                  body=json.dumps({"authenticated":True,"tenant_id":"atelier-store","role":"owner"}))
                elif path == "health":
                    route.fulfill(json={"database_healthy":True,"llm_configured":False,"integrations":{},"mocks_enabled":False})
                elif path.startswith("inventory/products/import"):
                    products[:] = [{"product_id":"linen-shirt","name":"Linen shirt","price":1400,"category":"Apparel","material":"Linen","description":"Relaxed linen shirt","quantity":8,"low_stock_threshold":2}]
                    route.fulfill(json={"imported":1})
                elif path.startswith("inventory"):
                    route.fulfill(json=products)
                elif path.startswith("orders") or path.startswith("conversations"):
                    route.fulfill(json=[])
                elif path == "analytics/overview":
                    route.fulfill(json={"catalog_items":len(products),"low_stock_items":0,"active_orders":0,
                        "active_conversations":0,"messages_handled":0,"auto_resolved":0,"escalated_conversations":0,
                        "estimated_hours_saved":0,"revenue_from_dms":0})
                elif path == "tenant/settings":
                    route.fulfill(json={"updated":["brand_voice_captions"],"tenant_id":"atelier-store"})
                else:
                    route.fulfill(status=200, content_type="application/json", body="{}")

            page.route("**/*", mock_api)
            page.goto(f"http://127.0.0.1:{server.server_port}/")
            page.get_by_role("button", name="Open workspace").click()
            page.get_by_role("tab", name="Create a store").click()
            page.locator('[name="store_name"]').fill("Atelier Store")
            page.locator('[name="tenant_id"]').fill("atelier-store")
            page.locator('[name="email"]').fill("owner@example.test")
            page.locator('[name="password"]').fill("a secure test password 123")
            page.locator('[name="accept_terms"]').check()
            page.get_by_role("button", name="Create workspace").click()
            page.locator("#onboarding-wizard").get_by_role("heading", name="Make this workspace yours.").wait_for()
            page.locator("#catalog-import-file").set_input_files({
                "name":"catalog.csv", "mimeType":"text/csv",
                "buffer":b"name,price,category,quantity,description\nLinen shirt,1400,Apparel,8,Relaxed linen shirt\n",
            })
            page.get_by_text("Imported 1 catalog items.").wait_for()
            assert page.get_by_text("Imported 1 catalog items.").is_visible()
            browser.close()
    finally:
        server.shutdown()
        thread.join(timeout=2)
        server.server_close()

