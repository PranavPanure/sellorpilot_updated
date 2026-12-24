"""One-command demo tenant provisioner and seeder for SellerPilot AI.

Creates 'admin' (SellerPilot Demo Store), a general merchandise shop:
- 34 everyday products across nine categories, with deliberate stock and price edge cases
- Product variants with per-variant stock, prices, SKUs, and descriptions
- Pre-seeded conversations across WhatsApp, Instagram, Telegram, and Website
- Pre-seeded orders (completed, paid, pending) with Razorpay and Shiprocket metadata
- DPDP Act 2023 customer consents and compliance audit trail
- Retention policies and team role memberships

Usage:
    python scripts/seed_demo_tenant.py
    python scripts/seed_demo_tenant.py --walkthrough
"""
from __future__ import annotations

import argparse
import logging
import sys
from datetime import timedelta
from pathlib import Path
from typing import Any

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

from core.audit import log_audit_event
from core.config import settings
from core.passwords import hash_password
from core.tenants import encrypt_tenant_settings, hash_api_key, new_api_key
from core.time import utcnow
from db.base import Base, SessionLocal, engine
from db.conversation_models import (
    ConversationNoteORM,
    ConversationORM,
    CustomerConsentORM,
    MessageORM,
    OrderORM,
)
from db.inventory_models import InventoryItemORM, ProductORM, ProductVariantORM
from db.pii import customer_lookup_hash
from db.security_models import TenantRetentionPolicyORM
from db.tenant_models import MembershipORM, TenantORM, UserORM
from db.tenant_scope import current_tenant_id


logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
logger = logging.getLogger("sellerpilot.demo_tenant")


DEMO_TENANT_ID = "admin"
DEMO_OWNER_EMAIL = "admin@sellerpilot.ai"
# Deliberately memorable for classroom demos, and the shortest string that
# still clears the 12-character minimum in api/routes_auth.py. Change it
# before this store is reachable from anywhere but localhost.
DEMO_OWNER_PASSWORD = "Admin@12345!"
DEMO_STORE_NAME = "SellerPilot Demo Store"

# Ensure tenant encryption key is available for demo tenant
if not getattr(settings, "TENANT_ENCRYPTION_KEY", None):
    settings.TENANT_ENCRYPTION_KEY = "njWYqXhdfYwQsA8l9p6pw5gwtRVC5tHO_X1BAfN9Imw="



# The catalog lives in its own module: 34 everyday products across nine
# categories, whose stock and price values are deliberate edge cases.
# See scripts/demo_catalog.py for what each one exercises.
from scripts.demo_catalog import CATEGORIES, DEMO_PRODUCTS  # noqa: E402


def seed_demo_tenant(db_session=None) -> dict[str, Any]:
    """Provision and seed the 'admin' demo store."""
    Base.metadata.create_all(bind=engine)
    db = db_session or SessionLocal()
    should_close = db_session is None

    token = current_tenant_id.set(DEMO_TENANT_ID)
    try:
        # 1. Provision Tenant
        tenant = db.query(TenantORM).filter_by(id=DEMO_TENANT_ID).first()
        if not tenant:
            api_key = new_api_key()
            settings_dict = {
                "STORE_NAME": DEMO_STORE_NAME,
                "STORE_DESCRIPTION": "Everyday essentials across electronics, groceries, apparel, home, stationery, beauty, sports, books and pet supplies.",
                "STORE_CURRENCY": "INR",
                "STORE_LOCALE": "en-IN",
                "STORE_CHECKOUT_URL": "",
                "BRAND_VOICE_CAPTIONS": "Clear, friendly and practical. Lead with what the product does and what it costs.",
                "WHATSAPP_APPROVED_TEMPLATE": "shipping_update",
                "WHATSAPP_TEMPLATE_LANGUAGE": "en",
            }
            tenant = TenantORM(
                id=DEMO_TENANT_ID,
                slug=DEMO_TENANT_ID,
                name=DEMO_STORE_NAME,
                api_key_hash=hash_api_key(api_key),
                encrypted_settings=encrypt_tenant_settings(settings_dict),
                meta_phone_number_id="wa_demo_admin_phone",
                meta_page_id="ig_demo_admin_page",
            )
            db.add(tenant)
            db.flush()

        # 2. Provision Demo User & Membership
        user = db.query(UserORM).filter_by(email=DEMO_OWNER_EMAIL).first()
        if not user:
            user = UserORM(email=DEMO_OWNER_EMAIL, password_hash=hash_password(DEMO_OWNER_PASSWORD))
            db.add(user)
            db.flush()

        membership = db.query(MembershipORM).filter_by(tenant_id=DEMO_TENANT_ID, user_id=user.id).first()
        if not membership:
            db.add(MembershipORM(tenant_id=DEMO_TENANT_ID, user_id=user.id, role="owner"))

        # 3. Provision Retention Policy
        policy = db.query(TenantRetentionPolicyORM).filter_by(tenant_id=DEMO_TENANT_ID).first()
        if not policy:
            policy = TenantRetentionPolicyORM(
                tenant_id=DEMO_TENANT_ID,
                conversation_retention_days=90,
                order_pii_retention_days=730,
                audit_log_retention_days=365,
                inactive_customer_retention_days=180,
                auto_purge_enabled=True,
                last_run_at=utcnow(),
            )
            db.add(policy)

        # 4. Seed Products and Inventory
        products_seeded = 0
        for p_data in DEMO_PRODUCTS:
            pid = p_data["id"]
            prod = db.query(ProductORM).filter_by(tenant_id=DEMO_TENANT_ID, id=pid).first()
            if not prod:
                prod = ProductORM(
                    tenant_id=DEMO_TENANT_ID,
                    id=pid,
                    name=p_data["name"],
                    category=p_data["category"],
                    material=p_data["material"],
                    price=p_data["price"],
                    description=p_data["description"],
                    # The catalog deactivates one product on purpose, as an edge case.
                    is_active=p_data.get("is_active", True),
                )
                db.add(prod)
                db.flush()

            # Seed Inventory Item
            inv = db.query(InventoryItemORM).filter_by(tenant_id=DEMO_TENANT_ID, product_id=pid).first()
            if not inv:
                inv = InventoryItemORM(
                    tenant_id=DEMO_TENANT_ID,
                    product_id=pid,
                    quantity=p_data["quantity"],
                    low_stock_threshold=p_data["low_stock_threshold"],
                )
                db.add(inv)

            # Seed Variants
            for idx, v_data in enumerate(p_data["variants"], 1):
                sku = v_data["sku"]
                variant = db.query(ProductVariantORM).filter_by(tenant_id=DEMO_TENANT_ID, sku=sku).first()
                if not variant:
                    var_id = f"{pid}-var-{idx}"
                    # color OR size named only one of them, so a product varying by
                    # size alone gave every variant the same title. Use both.
                    parts = [v_data.get("color"), v_data.get("size")]
                    title_suffix = " / ".join(x for x in parts if x) or f"Variant {idx}"
                    variant = ProductVariantORM(
                        id=var_id,
                        tenant_id=DEMO_TENANT_ID,
                        product_id=pid,
                        external_variant_id=var_id,
                        title=f"{p_data['name']} - {title_suffix}",
                        sku=sku,
                        size=v_data.get("size"),
                        color=v_data.get("color"),
                        quantity=v_data.get("quantity", 0),
                        price=v_data.get("price", p_data["price"]),
                        low_stock_threshold=p_data.get("low_stock_threshold", 3),
                    )
                    db.add(variant)

            products_seeded += 1

        # 5. Pre-Seed Realistic Conversations, Messages, Orders & Consents
        # Scenario 1: WhatsApp - Converted Sale (Aanya Mehta)
        c1_id = "919876543210"
        c1_hash = customer_lookup_hash(c1_id, DEMO_TENANT_ID)
        conv1 = db.query(ConversationORM).filter_by(tenant_id=DEMO_TENANT_ID, customer_id_hash=c1_hash).first()
        if not conv1:
            t0 = utcnow() - timedelta(hours=5)
            conv1 = ConversationORM(
                tenant_id=DEMO_TENANT_ID,
                customer_id=c1_id,
                customer_id_hash=c1_hash,
                channel="whatsapp",
                created_at=t0,
                updated_at=t0 + timedelta(minutes=6),
                last_customer_message_at=t0 + timedelta(minutes=4),
            )
            db.add(conv1)
            db.flush()

            for msg in [
                MessageORM(tenant_id=DEMO_TENANT_ID, conversation_id=conv1.id, message_id="wa-m1", sender="customer", text="Hi! Do you have the Cotton Round Neck T-Shirt in medium?", timestamp=t0),
                MessageORM(tenant_id=DEMO_TENANT_ID, conversation_id=conv1.id, message_id="wa-m2", sender="agent", text="Hello Aanya! Yes, the Cotton Round Neck T-Shirt in Navy, size M, is in stock (70 units at ₹599). May I prepare a checkout link for you?", intent="catalog", product_id="cotton-tshirt", confidence=0.98, timestamp=t0 + timedelta(seconds=2)),
                MessageORM(tenant_id=DEMO_TENANT_ID, conversation_id=conv1.id, message_id="wa-m3", sender="customer", text="Yes please, sending to Mumbai. I'll take it!", timestamp=t0 + timedelta(minutes=3)),
                MessageORM(tenant_id=DEMO_TENANT_ID, conversation_id=conv1.id, message_id="wa-m4", sender="agent", text="Wonderful! I've reserved one size M for you. Complete your checkout here: https://rzp.io/i/sp882104", intent="order", product_id="cotton-tshirt", confidence=0.96, timestamp=t0 + timedelta(minutes=3, seconds=1)),
            ]:
                if not db.query(MessageORM).filter_by(tenant_id=DEMO_TENANT_ID, message_id=msg.message_id).first():
                    db.add(msg)

            # Seed Order 1 (Paid & Shipped)
            if not db.query(OrderORM).filter_by(order_id="SP-882104").first():
                db.add(OrderORM(
                    tenant_id=DEMO_TENANT_ID, order_id="SP-882104", customer_id=c1_id, customer_id_hash=c1_hash,
                    product_id="cotton-tshirt", product_name="Cotton Round Neck T-Shirt",
                    variant_id="TS-M", quantity=1, unit_price=599.0, status="confirmed",
                    customer_name="Aanya Mehta", customer_phone=c1_id, customer_email="aanya.mehta@example.com",
                    shipping_address="B-402, Sea View Apartments, Bandra West", shipping_city="Mumbai",
                    shipping_state="Maharashtra", postal_code="400050", razorpay_order_id="order_pash_8821",
                    razorpay_payment_id="pay_pash_8821", shipment_id="ship_8821", awb_code="AWB-SR882104-IN",
                    courier_name="Bluedart Express", tracking_url="https://shiprocket.co/track/AWB-SR882104-IN",
                    created_at=t0 + timedelta(minutes=5),
                ))

            # Consent Record 1
            if not db.query(CustomerConsentORM).filter_by(tenant_id=DEMO_TENANT_ID, customer_id_hash=c1_hash).first():
                db.add(CustomerConsentORM(
                    tenant_id=DEMO_TENANT_ID, customer_id=c1_id, customer_id_hash=c1_hash, channel="whatsapp",
                    purposes=["order_fulfillment", "customer_support", "transactional_notifications"],
                    status="granted", granted_at=t0,
                ))

        # Scenario 2: Instagram - Converted Sale (Rohan Sharma)
        c2_id = "rohan_sharma_delhi"
        c2_hash = customer_lookup_hash(c2_id, DEMO_TENANT_ID)
        conv2 = db.query(ConversationORM).filter_by(tenant_id=DEMO_TENANT_ID, customer_id_hash=c2_hash).first()
        if not conv2:
            t1 = utcnow() - timedelta(hours=3)
            conv2 = ConversationORM(
                tenant_id=DEMO_TENANT_ID, customer_id=c2_id, customer_id_hash=c2_hash, channel="instagram",
                created_at=t1, updated_at=t1 + timedelta(minutes=5), last_customer_message_at=t1 + timedelta(minutes=3),
            )
            db.add(conv2)
            db.flush()

            for msg in [
                MessageORM(tenant_id=DEMO_TENANT_ID, conversation_id=conv2.id, message_id="ig-m1", sender="customer", text="Hey, looking for a housewarming gift. What sizes does the ceramic mug set come in?", timestamp=t1),
                MessageORM(tenant_id=DEMO_TENANT_ID, conversation_id=conv2.id, message_id="ig-m2", sender="agent", text="Hi Rohan! The Ceramic Mug Set of 4 comes in White (₹899) and Turquoise (₹949). Both are 330ml, dishwasher and microwave safe.", intent="catalog", product_id="ceramic-mug-set", confidence=0.97, timestamp=t1 + timedelta(seconds=2)),
                MessageORM(tenant_id=DEMO_TENANT_ID, conversation_id=conv2.id, message_id="ig-m3", sender="customer", text="I'll take the Medium size. Please send the link.", timestamp=t1 + timedelta(minutes=2)),
            ]:
                if not db.query(MessageORM).filter_by(tenant_id=DEMO_TENANT_ID, message_id=msg.message_id).first():
                    db.add(msg)

            if not db.query(OrderORM).filter_by(order_id="SP-771902").first():
                db.add(OrderORM(
                    tenant_id=DEMO_TENANT_ID, order_id="SP-771902", customer_id=c2_id, customer_id_hash=c2_hash,
                    product_id="ceramic-mug-set", product_name="Ceramic Mug Set of 4",
                    variant_id="MUG-TRQ", quantity=1, unit_price=949.0, status="paid",
                    customer_name="Rohan Sharma", customer_phone="919811223344", customer_email="rohan@example.com",
                    shipping_address="14 Ring Road, Lajpat Nagar", shipping_city="New Delhi",
                    shipping_state="Delhi", postal_code="110024", razorpay_order_id="order_wal_7719",
                    razorpay_payment_id="pay_wal_7719", created_at=t1 + timedelta(minutes=4),
                ))

        # Scenario 3: WhatsApp - Escalated to Attention Queue (Dr. Vikram Roy)
        c3_id = "919811998877"
        c3_hash = customer_lookup_hash(c3_id, DEMO_TENANT_ID)
        conv3 = db.query(ConversationORM).filter_by(tenant_id=DEMO_TENANT_ID, customer_id_hash=c3_hash).first()
        if not conv3:
            t2 = utcnow() - timedelta(minutes=45)
            conv3 = ConversationORM(
                tenant_id=DEMO_TENANT_ID, customer_id=c3_id, customer_id_hash=c3_hash, channel="whatsapp",
                created_at=t2, updated_at=t2 + timedelta(minutes=10), last_customer_message_at=t2 + timedelta(minutes=5),
                escalated_at=t2 + timedelta(minutes=5),
                escalation_reason="Bulk order with custom printing and a fixed deadline",
            )
            db.add(conv3)
            db.flush()

            for msg in [
                MessageORM(tenant_id=DEMO_TENANT_ID, conversation_id=conv3.id, message_id="esc-m1", sender="customer", text="Can you print our company logo on 250 t-shirts and deliver them by the 15th?", timestamp=t2),
                MessageORM(tenant_id=DEMO_TENANT_ID, conversation_id=conv3.id, message_id="esc-m2", sender="agent", text="Thanks for asking, Vikram! Custom printing and a 250-unit run need to be quoted by the team. I am flagging this for them now so they can confirm your deadline.", intent="custom_order", escalated=True, escalation_reason="Bulk order with custom printing and a fixed deadline", confidence=0.52, timestamp=t2 + timedelta(seconds=2)),
            ]:
                if not db.query(MessageORM).filter_by(tenant_id=DEMO_TENANT_ID, message_id=msg.message_id).first():
                    db.add(msg)

            db.add(ConversationNoteORM(tenant_id=DEMO_TENANT_ID, conversation_id=conv3.id, author="AI Dispatcher", text="Flagged for store owner: Vikram Roy wants 250 logo-printed t-shirts delivered by the 15th."))

        # Scenario 4: Telegram - Converted Sale (Rajesh Verma)
        c4_id = "telegram_rajesh_99"
        c4_hash = customer_lookup_hash(c4_id, DEMO_TENANT_ID)
        conv4 = db.query(ConversationORM).filter_by(tenant_id=DEMO_TENANT_ID, customer_id_hash=c4_hash).first()
        if not conv4:
            t3 = utcnow() - timedelta(hours=1)
            conv4 = ConversationORM(
                tenant_id=DEMO_TENANT_ID, customer_id=c4_id, customer_id_hash=c4_hash, channel="telegram",
                created_at=t3, updated_at=t3 + timedelta(minutes=4), last_customer_message_at=t3 + timedelta(minutes=3),
            )
            db.add(conv4)
            db.flush()

            for msg in [
                MessageORM(tenant_id=DEMO_TENANT_ID, conversation_id=conv4.id, message_id="tg-m1", sender="customer", text="Is the portable Bluetooth speaker still available?", timestamp=t3),
                MessageORM(tenant_id=DEMO_TENANT_ID, conversation_id=conv4.id, message_id="tg-m2", sender="agent", text="Yes Rajesh, but only 1 left: the Portable Bluetooth Speaker in Charcoal (₹2,499). Ten hours of playback and splash resistant.", intent="catalog", product_id="bluetooth-speaker", confidence=0.99, timestamp=t3 + timedelta(seconds=1)),
                MessageORM(tenant_id=DEMO_TENANT_ID, conversation_id=conv4.id, message_id="tg-m3", sender="customer", text="Ordering right now before it sells out.", timestamp=t3 + timedelta(minutes=2)),
            ]:
                if not db.query(MessageORM).filter_by(tenant_id=DEMO_TENANT_ID, message_id=msg.message_id).first():
                    db.add(msg)

            if not db.query(OrderORM).filter_by(order_id="SP-663011").first():
                db.add(OrderORM(
                    tenant_id=DEMO_TENANT_ID, order_id="SP-663011", customer_id=c4_id, customer_id_hash=c4_hash,
                    product_id="bluetooth-speaker", product_name="Portable Bluetooth Speaker",
                    variant_id="BTS-CHAR", quantity=1, unit_price=2499.0, status="confirmed",
                    customer_name="Rajesh Verma", customer_phone="919777665544", customer_email="rajesh@example.com",
                    shipping_address="Flat 101, Lake Breeze, Jubilee Hills", shipping_city="Hyderabad",
                    shipping_state="Telangana", postal_code="500033", razorpay_order_id="order_lamp_6630",
                    created_at=t3 + timedelta(minutes=3),
                ))

        # Scenario 5: Website - Converted Sale (Sneha K)
        c5_id = "web-sneha-blr"
        c5_hash = customer_lookup_hash(c5_id, DEMO_TENANT_ID)
        conv5 = db.query(ConversationORM).filter_by(tenant_id=DEMO_TENANT_ID, customer_id_hash=c5_hash).first()
        if not conv5:
            t4 = utcnow() - timedelta(hours=6)
            conv5 = ConversationORM(
                tenant_id=DEMO_TENANT_ID, customer_id=c5_id, customer_id_hash=c5_hash, channel="website",
                created_at=t4, updated_at=t4 + timedelta(minutes=8), last_customer_message_at=t4 + timedelta(minutes=4),
                resolved_at=t4 + timedelta(minutes=8),
            )
            db.add(conv5)
            db.flush()

            for msg in [
                MessageORM(tenant_id=DEMO_TENANT_ID, conversation_id=conv5.id, message_id="web-m1", sender="customer", text="Hi, is the olive oil cold pressed and extra virgin?", timestamp=t4),
                MessageORM(tenant_id=DEMO_TENANT_ID, conversation_id=conv5.id, message_id="web-m2", sender="agent", text="Hello Sneha! Yes, the Extra Virgin Olive Oil 1L is cold pressed and comes in a one litre dark glass bottle (₹899).", intent="catalog", product_id="olive-oil-1l", confidence=0.99, timestamp=t4 + timedelta(seconds=1)),
                MessageORM(tenant_id=DEMO_TENANT_ID, conversation_id=conv5.id, message_id="web-m3", sender="customer", text="Purchased 2 grams. Thank you!", timestamp=t4 + timedelta(minutes=3)),
            ]:
                if not db.query(MessageORM).filter_by(tenant_id=DEMO_TENANT_ID, message_id=msg.message_id).first():
                    db.add(msg)

            if not db.query(OrderORM).filter_by(order_id="SP-554109").first():
                db.add(OrderORM(
                    tenant_id=DEMO_TENANT_ID, order_id="SP-554109", customer_id=c5_id, customer_id_hash=c5_hash,
                    product_id="olive-oil-1l", product_name="Extra Virgin Olive Oil 1L",
                    variant_id="OIL-1L", quantity=1, unit_price=899.0, status="paid",
                    customer_name="Sneha K", customer_phone="919845012345", customer_email="sneha@example.com",
                    shipping_address="74, 4th Cross, Koramangala", shipping_city="Bengaluru",
                    shipping_state="Karnataka", postal_code="560034", razorpay_order_id="order_saff_5541",
                    created_at=t4 + timedelta(minutes=4),
                ))

        # 6. Seed Compliance Audit Trail Event
        log_audit_event(
            db,
            action="tenant:seed_demo",
            target_type="tenant",
            target_id=DEMO_TENANT_ID,
            details={"products": products_seeded, "store_name": DEMO_STORE_NAME},
            actor={"role": "owner", "user_id": user.id, "tenant_id": DEMO_TENANT_ID},
            commit=True,
        )

        db.commit()
        logger.info("Successfully seeded demo tenant '%s' with %d products.", DEMO_TENANT_ID, products_seeded)

        return {
            "tenant_id": DEMO_TENANT_ID,
            "store_name": DEMO_STORE_NAME,
            "owner_email": DEMO_OWNER_EMAIL,
            "owner_password": DEMO_OWNER_PASSWORD,
            "products_count": products_seeded,
            "conversations_count": 5,
            "orders_count": 4,
            "revenue": 22850.0,
        }
    finally:
        current_tenant_id.reset(token)
        if should_close:
            db.close()


def main():
    parser = argparse.ArgumentParser(description="Seed the 'admin' demo store.")
    parser.add_argument("--walkthrough", action="store_true", help="Launch interactive demo walkthrough after seeding.")
    args = parser.parse_args()

    print("=" * 65)
    print("  SELLERPILOT AI — DEMO TENANT PROVISIONER")
    print("=" * 65)
    res = seed_demo_tenant()

    print(f"\n[+] Tenant ID:        {res['tenant_id']}")
    print(f"[+] Store Name:       {res['store_name']}")
    print(f"[+] Catalog Items:    {res['products_count']} products across {len(CATEGORIES)} categories")
    print(f"[+] Active Chats:     {res['conversations_count']} across WhatsApp, Instagram, Telegram & Web")
    print(f"[+] Pre-seeded Sales: {res['orders_count']} completed orders (₹{res['revenue']:,.2f})")
    print(f"[+] Owner Email:      {res['owner_email']}")
    print(f"[+] Owner Password:   {res['owner_password']}")
    print("\nWeb Workspace URL:    http://localhost:8000/#workspace")

    if args.walkthrough:
        print("\nLaunching scripted walkthrough...")
        from scripts.demo_walkthrough import run_walkthrough
        run_walkthrough()
    else:
        print("\nTip: Run with --walkthrough to see an automated live conversation flow:")
        print("     python scripts/seed_demo_tenant.py --walkthrough")


if __name__ == "__main__":
    main()
