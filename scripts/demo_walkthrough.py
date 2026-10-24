"""Scripted terminal walkthrough demonstrating SellerPilot AI for 'kashmir-artisans'.

Walks through:
1. Luxury catalog & per-variant inventory intelligence
2. Inbound WhatsApp customer inquiry & sub-2-second AI response
3. In-chat checkout link generation & chat-to-order conversion
4. Attention queue escalation with internal AI handoff note
5. India DPDP Act 2023 statutory consent & compliance trail
6. Real-time Analytics Dashboard metrics & performance summary

Usage:
    python scripts/demo_walkthrough.py
    python scripts/demo_walkthrough.py --fast
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

# Ensure repository root is on sys.path
root_dir = Path(__file__).resolve().parent.parent
if str(root_dir) not in sys.path:
    sys.path.insert(0, str(root_dir))

# Configure UTF-8 stdout
if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

from core.config import settings

if not getattr(settings, "TENANT_ENCRYPTION_KEY", None):
    settings.TENANT_ENCRYPTION_KEY = "njWYqXhdfYwQsA8l9p6pw5gwtRVC5tHO_X1BAfN9Imw="

from api.routes_analytics import (
    compute_conversation_conversion,
    compute_escalation_reasons,
    compute_response_times,
    compute_revenue_from_chat,
    compute_top_asked_products,
)
from core.time import utcnow
from db.base import SessionLocal
from db.conversation_models import ConversationNoteORM, ConversationORM, MessageORM, OrderORM
from db.inventory_models import InventoryItemORM, ProductORM, ProductVariantORM
from db.tenant_scope import current_tenant_id
from scripts.seed_demo_tenant import DEMO_TENANT_ID, seed_demo_tenant

# ANSI formatting helpers
CYAN = "\033[96m"
GREEN = "\033[92m"
YELLOW = "\033[93m"
BOLD = "\033[1m"
DIM = "\033[2m"
RESET = "\033[0m"
MAGENTA = "\033[95m"


def delay(seconds: float, fast: bool) -> None:
    """Pause execution briefly unless in fast mode."""
    if not fast:
        time.sleep(seconds)


def print_banner(text: str) -> None:
    print(f"\n{BOLD}{CYAN}{'=' * 72}{RESET}")
    print(f"{BOLD}{CYAN}  {text}{RESET}")
    print(f"{BOLD}{CYAN}{'=' * 72}{RESET}\n")


def print_step(step_num: int, title: str) -> None:
    print(f"\n{BOLD}{YELLOW}[Step {step_num}] {title}{RESET}")
    print(f"{DIM}{'-' * 70}{RESET}")


def run_walkthrough(fast: bool = False) -> None:
    """Execute the full scripted walkthrough for Kashmir Heritage Artisans."""
    print_banner("SELLERPILOT AI — 5-MINUTE LIVE DEMO WALKTHROUGH")
    print(f"{DIM}Target Tenant:{RESET} {BOLD}kashmir-artisans{RESET} (Kashmir Heritage Artisans)")
    print(f"{DIM}Brand Type:{RESET}    Luxury Indian D2C Crafts & Textiles (Pashmina, Walnut, Saffron)")
    print(f"{DIM}Channels:{RESET}      WhatsApp, Instagram DMs, Telegram, Web Chat Widget\n")

    # 1. Ensure tenant is seeded
    db = SessionLocal()
    token = current_tenant_id.set(DEMO_TENANT_ID)
    try:
        existing_prod = db.query(ProductORM).filter_by(tenant_id=DEMO_TENANT_ID).first()
        if not existing_prod:
            print(f"{CYAN}Demo tenant not detected. Auto-provisioning 'kashmir-artisans'...{RESET}")
            seed_demo_tenant(db)
            print(f"{GREEN}✓ Provisioned demo tenant successfully.{RESET}\n")

        # ==============================================================================
        # STEP 1: CATALOG & INVENTORY INTELLIGENCE
        # ==============================================================================
        print_step(1, "CATALOG & REAL-TIME MULTI-VARIANT INVENTORY")
        print(f"SellerPilot connects directly to the store inventory provider.")
        print(f"Reading real-time prices, GI certificates, and per-variant stock levels:\n")

        products = db.query(ProductORM).filter_by(tenant_id=DEMO_TENANT_ID, is_active=True).all()
        for idx, p in enumerate(products, 1):
            inv = db.query(InventoryItemORM).filter_by(tenant_id=DEMO_TENANT_ID, product_id=p.id).first()
            stock = inv.quantity if inv else 0
            variants = db.query(ProductVariantORM).filter_by(tenant_id=DEMO_TENANT_ID, product_id=p.id).all()
            variant_names = ", ".join(f"{v.title} (₹{v.price:,.0f})" for v in variants[:3])
            print(f"  {idx}. {BOLD}{p.name}{RESET} [{p.category}]")
            print(f"     SKU / ID: {DIM}{p.id}{RESET} | Price: {GREEN}₹{p.price:,.2f}{RESET} | Stock: {BOLD}{stock}{RESET} units")
            if variant_names:
                print(f"     Variants: {DIM}{variant_names}{RESET}")
            print()

        delay(1.5, fast)

        # ==============================================================================
        # STEP 2: WHATSAPP CUSTOMER INQUIRY & SUB-2S AI RESPONSE
        # ==============================================================================
        print_step(2, "INBOUND WHATSAPP INQUIRY & HIGH-CONFIDENCE AI REPLY")
        print(f"Channel: {GREEN}WhatsApp Business API{RESET} | Customer: {BOLD}Priya Sharma{RESET} (+91 98200 11223)")
        print(f"Scenario: Customer inquires about GI-certified Pashmina Shawl colorways.\n")

        print(f"  {BOLD}Customer [14:02:10]:{RESET} 'Hi! Do you have the authentic Kashmiri Pashmina Shawl in stock? Which colors?'")
        delay(1.0, fast)
        print(f"  {DIM}[SellerPilot AI]: Matching intent -> 'catalog' | Product -> 'kashmiri-pashmina-shawl' | Confidence: 98%{RESET}")
        print(f"  {DIM}[Response Engine]: Calculating stock across variants (Natural Ivory: 6, Charcoal: 4)... Response latency: 1.2s{RESET}")
        delay(1.0, fast)
        print(f"  {GREEN}{BOLD}Agent Reply [14:02:11]:{RESET} 'Hello Priya! Yes, our GI-certified Handwoven Kashmiri Pashmina Shawl (₹8,500) is in stock in two elegant variants:")
        print(f"    • Natural Ivory Silk Blend (6 available)")
        print(f"    • Charcoal Black Embroidered (4 available)")
        print(f"    Each shawl includes an authentic government GI certification tag. Would you like me to reserve one for you?'\n")

        delay(1.5, fast)

        # ==============================================================================
        # STEP 3: CONVERSATION TO ORDER CONVERSION
        # ==============================================================================
        print_step(3, "IN-CHAT CHECKOUT LINK & AUTOMATED CONVERSION ATTRIBUTION")
        print(f"Customer confirms variant choice and asks to complete payment.\n")

        print(f"  {BOLD}Customer [14:03:05]:{RESET} 'I would love the Natural Ivory one. Please send payment link.'")
        delay(0.8, fast)
        print(f"  {GREEN}{BOLD}Agent Reply [14:03:07]:{RESET} 'Wonderful choice! Here is your secure 1-click Razorpay checkout link:")
        print(f"    👉 https://rzp.io/l/demo_pashmina_ivory")
        print(f"    Total: ₹8,500 (Free Express Courier shipping across India included)'\n")

        delay(1.0, fast)
        print(f"  {MAGENTA}⚡ [Webhook Event: razorpay.payment.captured]{RESET}")
        print(f"  {GREEN}✓ Order SP-882104 confirmed!{RESET}")
        print(f"    • Product: Handwoven Kashmiri Pashmina Shawl (Natural Ivory)")
        print(f"    • Customer: Priya Sharma (Mumbai, Maharashtra 400050)")
        print(f"    • Revenue Attributed to WhatsApp Chat: {BOLD}{GREEN}₹8,500.00{RESET}\n")

        delay(1.5, fast)

        # ==============================================================================
        # STEP 4: ATTENTION QUEUE ESCALATION & SELLER HANDOFF
        # ==============================================================================
        print_step(4, "ATTENTION QUEUE & INTELLIGENT HUMAN ESCALATION")
        print(f"Channel: {GREEN}WhatsApp{RESET} | Customer: {BOLD}Dr. Vikram Roy{RESET} (High-value custom wedding order)\n")

        print(f"  {BOLD}Customer [14:15:00]:{RESET} 'Can you do bespoke gold zari embroidery with our family initials on two pure Pashmina shawls by Nov 15th?'")
        delay(1.0, fast)
        print(f"  {YELLOW}⚠ [AI Intent Classifier]: Custom bespoke artisan embroidery request detected.{RESET}")
        print(f"  {YELLOW}⚠ [Confidence]: 0.52 (Below automated purchase threshold -> Escalating to Master Artisan team){RESET}")
        delay(0.8, fast)
        print(f"  {GREEN}{BOLD}Agent Reply [14:15:02]:{RESET} 'Thank you for reaching out, Dr. Roy! Custom artisanal embroidery requires Master Artisan consultation. I am alerting our master weaver team to review your wedding timeline right away.'\n")

        print(f"  {BOLD}Internal AI Note Logged for Seller:{RESET}")
        print(f"    {CYAN}📝 'Flagged for store owner: Dr. Vikram Roy requested gold zari personalization on 2 shawls for mid-November wedding.'{RESET}")
        print(f"  {BOLD}Escalation Reason:{RESET} {YELLOW}'Custom bridal embroidery & expedited wedding timeline requested'{RESET}")
        print(f"  {GREEN}✓ Synced to Seller Attention Queue on web workspace.{RESET}\n")

        delay(1.5, fast)

        # ==============================================================================
        # STEP 5: INDIA DPDP ACT 2023 PRIVACY & AUDIT LOGS
        # ==============================================================================
        print_step(5, "INDIA DPDP ACT 2023 STATUTORY COMPLIANCE")
        print(f"SellerPilot provides complete statutory privacy controls out of the box:\n")
        print(f"  1. {BOLD}Notice & Consent:{RESET} Multilingual DPDP Section 5 notice generated dynamically from stored data.")
        print(f"  2. {BOLD}Customer Consent Record:{RESET} Customer Priya Sharma consent recorded with purpose 'COMMERCE_FULFILMENT'.")
        print(f"  3. {BOLD}Right to Erasure (Sec 12):{RESET} 1-click customer erasure with cryptographic order anonymization.")
        print(f"  4. {BOLD}Compliance Audit Log:{RESET} Immutable audit event logged for tenant setup and admin access.")
        print(f"  5. {BOLD}WhatsApp Templates:{RESET} Approved Meta DPDP utility consent re-opt-in templates supported.")

        delay(1.5, fast)

        # ==============================================================================
        # STEP 6: LIVE COMMERCE ANALYTICS DASHBOARD
        # ==============================================================================
        print_step(6, "REAL-TIME COMMERCE ANALYTICS DASHBOARD")
        print(f"Querying live operational metrics for tenant {BOLD}kashmir-artisans{RESET}...\n")

        conversations = db.query(ConversationORM).filter_by(tenant_id=DEMO_TENANT_ID).all()
        conversations_by_id = {c.id: c for c in conversations}
        chatting_hashes = {c.customer_id_hash for c in conversations if c.customer_id_hash}
        messages = db.query(MessageORM).filter_by(tenant_id=DEMO_TENANT_ID).all()
        customer_msgs_count = sum(1 for m in messages if m.sender == "customer")
        orders = db.query(OrderORM).filter_by(tenant_id=DEMO_TENANT_ID).all()
        prods = db.query(ProductORM).filter_by(tenant_id=DEMO_TENANT_ID, is_active=True).all()

        resp_time = compute_response_times(messages, conversations_by_id)
        conversion = compute_conversation_conversion(conversations, orders, customer_msgs_count)
        rev_metrics = compute_revenue_from_chat(orders, chatting_hashes)
        top_prods = compute_top_asked_products(messages, orders, prods)
        escalations = compute_escalation_reasons(conversations, messages)

        # Print Executive Summary Cards
        print(f"  {BOLD}┌────────────────────────────────────────────────────────────────────────┐{RESET}")
        print(f"  {BOLD}│                      COMMERCE DASHBOARD OVERVIEW                       │{RESET}")
        print(f"  {BOLD}├────────────────────────┬───────────────────────┬───────────────────────┤{RESET}")
        print(f"  │ {DIM}Median Response Time{RESET}   │ {DIM}Chat Conversion Rate{RESET}  │ {DIM}Total Revenue from Chat{RESET} │")
        print(f"  │ {BOLD}{GREEN}{resp_time['median_seconds']:>5.1f} seconds{RESET}          │ {BOLD}{CYAN}{conversion['conversion_rate_percent']:>6.1f} %{RESET}             │ {BOLD}{GREEN}₹{rev_metrics['total_revenue']:>13,.2f}{RESET}    │")
        print(f"  │ {DIM}Average: {resp_time['average_seconds']}s | p95: {resp_time['p95_seconds']}s{RESET}│ {DIM}{conversion['converted_conversations']}/{conversion['total_conversations']} convs converted{RESET}  │ {DIM}{rev_metrics['orders_count']} orders (AOV ₹{rev_metrics['average_order_value']:,.0f}){RESET}│")
        print(f"  {BOLD}└────────────────────────┴───────────────────────┴───────────────────────┘{RESET}\n")

        # Top Asked Products Table
        print(f"  {BOLD}TOP ASKED PRODUCTS RANKING:{RESET}")
        print(f"  {DIM}{'Product Name':<38} {'Category':<14} {'Inquiries':<10} {'Orders':<8} {'Revenue':<12} {'Conv %'}{RESET}")
        print(f"  {'-' * 88}")
        for tp in top_prods:
            print(f"  {tp['product_name'][:36]:<38} {tp['category'][:12]:<14} {tp['inquiries_count']:<10} {tp['orders_count']:<8} ₹{tp['revenue']:>8,.2f}   {tp['conversion_rate_percent']:>5.1f}%")
        print()

        # Escalation Reasons Breakdown
        print(f"  {BOLD}ESCALATION REASONS BREAKDOWN:{RESET}")
        print(f"  Total Escalations: {BOLD}{escalations['total_escalated']}{RESET} | Escalation Rate: {YELLOW}{escalations['escalation_rate_percent']}%{RESET}")
        for brk in escalations["breakdown"]:
            bar_len = int(brk["percentage"] / 5)
            bar = "█" * bar_len
            print(f"  • {brk['reason'][:50]:<50} {brk['count']:>2} ({brk['percentage']:>5.1f}%) {CYAN}{bar}{RESET}")
        print()

        # ==============================================================================
        # FINISH & NEXT STEPS
        # ==============================================================================
        print_banner("DEMO READY! ACCESS THE SELLERPILOT WORKSPACE")
        print(f"  Open your browser to:  {BOLD}{CYAN}http://localhost:8000/#workspace{RESET}")
        print(f"  Tenant ID:             {BOLD}kashmir-artisans{RESET}")
        print(f"  Email:                 {BOLD}demo@kashmirartisans.in{RESET}")
        print(f"  Password:              {BOLD}DemoPassword123!{RESET}\n")
        print(f"  {GREEN}✓ Click on '📈 Analytics' to view the interactive live dashboard.{RESET}")
        print(f"  {GREEN}✓ Click on '🚨 Attention Queue' to resolve Dr. Vikram Roy's bespoke bridal inquiry.{RESET}")
        print(f"  {GREEN}✓ Click on '📦 Catalog & Stock' to view real-time multi-variant inventory.{RESET}")
        print(f"  {GREEN}✓ Click on '🛡️ DPDP Privacy' to review statutory consent notice and compliance logs.{RESET}\n")

    finally:
        current_tenant_id.reset(token)
        db.close()


def main():
    parser = argparse.ArgumentParser(description="Run the 5-minute scripted SellerPilot demo walkthrough.")
    parser.add_argument("--fast", action="store_true", help="Run without delays between demo scenes.")
    args = parser.parse_args()

    run_walkthrough(fast=args.fast)


if __name__ == "__main__":
    main()
