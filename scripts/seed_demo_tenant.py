"""One-command demo tenant provisioner and seeder for SellerPilot AI.

Creates 'kashmir-artisans' (Kashmir Heritage Artisans), a realistic luxury D2C brand:
- Complete artisan catalog: Pashmina shawls, walnut wood boxes, organic saffron, Sozni silk stoles, papier-mâché lamps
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
from db.security_models import AuditLogORM, TenantRetentionPolicyORM
from db.tenant_models import MembershipORM, TenantORM, UserORM
from db.tenant_scope import current_tenant_id

from cryptography.fernet import Fernet

logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
logger = logging.getLogger("sellerpilot.demo_tenant")


DEMO_TENANT_ID = "kashmir-artisans"
DEMO_OWNER_EMAIL = "demo@kashmirartisans.in"
DEMO_OWNER_PASSWORD = "DemoPassword123!"

# Ensure tenant encryption key is available for demo tenant
if not getattr(settings, "TENANT_ENCRYPTION_KEY", None):
    settings.TENANT_ENCRYPTION_KEY = "njWYqXhdfYwQsA8l9p6pw5gwtRVC5tHO_X1BAfN9Imw="



DEMO_PRODUCTS = [
    {
        "id": "pashmina-shawl-ruby",
        "name": "Handwoven Pure Pashmina Shawl",
        "category": "Apparel & Luxury",
        "material": "100% Changthangi Cashmere Pashmina",
        "price": 14500.0,
        "quantity": 18,
        "low_stock_threshold": 3,
        "description": "Authentic hand-spun and handwoven pure Kashmiri Pashmina shawl certified with GI (Geographical Indication) tag. Featherlight warmth, measuring 200cm x 100cm with delicate eyelash fringe. Hand-dyed using organic valley pigments.",
        "variants": [
            {"sku": "PASH-RUBY", "size": "One Size", "color": "Ruby Red", "quantity": 8, "price": 14500.0},
            {"sku": "PASH-NAVY", "size": "One Size", "color": "Royal Navy", "quantity": 6, "price": 14500.0},
            {"sku": "PASH-IVORY", "size": "One Size", "color": "Natural Ivory", "quantity": 4, "price": 14500.0},
        ],
    },
    {
        "id": "walnut-jewelry-box",
        "name": "Carved Kashmiri Walnut Wood Box",
        "category": "Home & Heritage Decor",
        "material": "Seasoned Walnut Wood, Velvet Lining",
        "price": 3800.0,
        "quantity": 12,
        "low_stock_threshold": 3,
        "description": "Masterfully hand-carved solid walnut wood jewelry box featuring traditional Chinar leaf motifs and brass lock with key. Velvet interior with dual ring slots and keepsake partition.",
        "variants": [
            {"sku": "WAL-BOX-MED", "size": "8x5 inch", "color": "Natural Walnut", "quantity": 8, "price": 3800.0},
            {"sku": "WAL-BOX-LRG", "size": "10x6 inch", "color": "Dark Walnut", "quantity": 4, "price": 4900.0},
        ],
    },
    {
        "id": "kashmiri-mongra-saffron",
        "name": "Pure Pampore Mongra Saffron (2g)",
        "category": "Gourmet & Wellness",
        "material": "100% Grade A1 Mongra Saffron",
        "price": 1650.0,
        "quantity": 45,
        "low_stock_threshold": 5,
        "description": "Pampore heritage harvest certified pure Grade A1 Mongra red stigmas with high crocin content. Deep crimson color, intense floral aroma, and unmatched flavor for festive delicacies, milk, and Ayurvedic wellness.",
        "variants": [
            {"sku": "SAFF-2G", "size": "2 Grams", "color": "Crimson", "quantity": 30, "price": 1650.0},
            {"sku": "SAFF-5G", "size": "5 Grams", "color": "Crimson", "quantity": 15, "price": 3850.0},
        ],
    },
    {
        "id": "sozni-silk-stole",
        "name": "Sozni Embroidered Mulberry Silk Stole",
        "category": "Apparel & Luxury",
        "material": "Pure Mulberry Silk with Fine Needle Sozni",
        "price": 6200.0,
        "quantity": 8,
        "low_stock_threshold": 2,
        "description": "Intricate needlepoint Sozni embroidery handcrafted over 40 days on pure Mulberry silk. Paisley border and delicate floral jaal.",
        "variants": [
            {"sku": "SOZ-EMERALD", "size": "70x200 cm", "color": "Emerald Green", "quantity": 5, "price": 6200.0},
            {"sku": "SOZ-PLUM", "size": "70x200 cm", "color": "Deep Plum", "quantity": 3, "price": 6200.0},
        ],
    },
    {
        "id": "papier-mache-lamp",
        "name": "Handpainted Srinagar Papier-Mâché Lamp",
        "category": "Home & Lighting",
        "material": "Recycled Paper Pulp, Organic Lacquer, Gold Foil",
        "price": 2900.0,
        "quantity": 4,
        "low_stock_threshold": 5,  # Trigger low stock!
        "description": "Traditional papier-mâché table lamp handpainted by artisan families in Srinagar. Sealed with organic protective lacquer and accented with fine gold foil.",
        "variants": [
            {"sku": "PAP-AZURE", "size": "12 inch", "color": "Floral Azure", "quantity": 4, "price": 2900.0},
        ],
    },
]


def seed_demo_tenant(db_session=None) -> dict[str, Any]:
    """Provision and seed the 'kashmir-artisans' demo store."""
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
                "STORE_NAME": "Kashmir Heritage Artisans",
                "STORE_DESCRIPTION": "Luxury handwoven Pashmina shawls, carved walnut wood decor, and pure saffron from Srinagar, Kashmir.",
                "STORE_CURRENCY": "INR",
                "STORE_LOCALE": "en-IN",
                "STORE_CHECKOUT_URL": "https://kashmirartisans.in/checkout",
                "BRAND_VOICE_CAPTIONS": "Artisan heritage, timeless elegance, crafted in the heart of Kashmir.",
                "WHATSAPP_APPROVED_TEMPLATE": "shipping_update",
                "WHATSAPP_TEMPLATE_LANGUAGE": "en",
            }
            tenant = TenantORM(
                id=DEMO_TENANT_ID,
                slug=DEMO_TENANT_ID,
                name="Kashmir Heritage Artisans",
                api_key_hash=hash_api_key(api_key),
                encrypted_settings=encrypt_tenant_settings(settings_dict),
                meta_phone_number_id="wa_demo_kashmir_phone",
                meta_page_id="ig_demo_kashmir_page",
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
                    is_active=True,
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
                    title_suffix = v_data.get("color") or v_data.get("size") or f"Variant {idx}"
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
                MessageORM(tenant_id=DEMO_TENANT_ID, conversation_id=conv1.id, message_id="wa-m1", sender="customer", text="Hi! Do you have the Handwoven Pure Pashmina Shawl in Ruby Red?", timestamp=t0),
                MessageORM(tenant_id=DEMO_TENANT_ID, conversation_id=conv1.id, message_id="wa-m2", sender="agent", text="Hello Aanya! Yes, our GI-certified Handwoven Pure Pashmina Shawl in Ruby Red is in stock (8 units available at ₹14,500). May I prepare a checkout link for you?", intent="catalog", product_id="pashmina-shawl-ruby", confidence=0.98, timestamp=t0 + timedelta(seconds=2)),
                MessageORM(tenant_id=DEMO_TENANT_ID, conversation_id=conv1.id, message_id="wa-m3", sender="customer", text="Yes please, sending to Mumbai. I'll take it!", timestamp=t0 + timedelta(minutes=3)),
                MessageORM(tenant_id=DEMO_TENANT_ID, conversation_id=conv1.id, message_id="wa-m4", sender="agent", text="Wonderful! I've reserved the Ruby Red shawl for you. Complete your checkout here: https://rzp.io/i/sp882104", intent="order", product_id="pashmina-shawl-ruby", confidence=0.96, timestamp=t0 + timedelta(minutes=3, seconds=1)),
            ]:
                if not db.query(MessageORM).filter_by(tenant_id=DEMO_TENANT_ID, message_id=msg.message_id).first():
                    db.add(msg)

            # Seed Order 1 (Paid & Shipped)
            if not db.query(OrderORM).filter_by(order_id="SP-882104").first():
                db.add(OrderORM(
                    tenant_id=DEMO_TENANT_ID, order_id="SP-882104", customer_id=c1_id, customer_id_hash=c1_hash,
                    product_id="pashmina-shawl-ruby", product_name="Handwoven Pure Pashmina Shawl",
                    variant_id="PASH-RUBY", quantity=1, unit_price=14500.0, status="confirmed",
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
                MessageORM(tenant_id=DEMO_TENANT_ID, conversation_id=conv2.id, message_id="ig-m1", sender="customer", text="Hey, looking for a wedding gift. What size is the carved walnut jewelry box?", timestamp=t1),
                MessageORM(tenant_id=DEMO_TENANT_ID, conversation_id=conv2.id, message_id="ig-m2", sender="agent", text="Hi Rohan! Our Carved Kashmiri Walnut Wood Box comes in Medium (8x5 in, ₹3,800) and Large (10x6 in, ₹4,900). Both feature hand-carved Chinar leaf motifs and brass locks.", intent="catalog", product_id="walnut-jewelry-box", confidence=0.97, timestamp=t1 + timedelta(seconds=2)),
                MessageORM(tenant_id=DEMO_TENANT_ID, conversation_id=conv2.id, message_id="ig-m3", sender="customer", text="I'll take the Medium size. Please send the link.", timestamp=t1 + timedelta(minutes=2)),
            ]:
                if not db.query(MessageORM).filter_by(tenant_id=DEMO_TENANT_ID, message_id=msg.message_id).first():
                    db.add(msg)

            if not db.query(OrderORM).filter_by(order_id="SP-771902").first():
                db.add(OrderORM(
                    tenant_id=DEMO_TENANT_ID, order_id="SP-771902", customer_id=c2_id, customer_id_hash=c2_hash,
                    product_id="walnut-jewelry-box", product_name="Carved Kashmiri Walnut Wood Box",
                    variant_id="WAL-BOX-MED", quantity=1, unit_price=3800.0, status="paid",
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
                escalation_reason="Custom bridal embroidery & expedited wedding timeline requested",
            )
            db.add(conv3)
            db.flush()

            for msg in [
                MessageORM(tenant_id=DEMO_TENANT_ID, conversation_id=conv3.id, message_id="esc-m1", sender="customer", text="Can you do bespoke gold zari embroidery with our family initials on two pure Pashmina shawls by Nov 15th?", timestamp=t2),
                MessageORM(tenant_id=DEMO_TENANT_ID, conversation_id=conv3.id, message_id="esc-m2", sender="agent", text="Thank you for reaching out, Dr. Roy! Custom artisanal embroidery requires Master Artisan consultation. I am alerting our master weaver team to review your wedding timeline right away.", intent="custom_order", escalated=True, escalation_reason="Custom bridal embroidery & expedited wedding timeline requested", confidence=0.52, timestamp=t2 + timedelta(seconds=2)),
            ]:
                if not db.query(MessageORM).filter_by(tenant_id=DEMO_TENANT_ID, message_id=msg.message_id).first():
                    db.add(msg)

            db.add(ConversationNoteORM(tenant_id=DEMO_TENANT_ID, conversation_id=conv3.id, author="AI Dispatcher", text="Flagged for store owner: Dr. Vikram Roy requested gold zari personalization on 2 shawls for mid-November wedding."))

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
                MessageORM(tenant_id=DEMO_TENANT_ID, conversation_id=conv4.id, message_id="tg-m1", sender="customer", text="Is the Papier-Mâché lamp in Floral Azure still available?", timestamp=t3),
                MessageORM(tenant_id=DEMO_TENANT_ID, conversation_id=conv4.id, message_id="tg-m2", sender="agent", text="Yes Rajesh! We have only 4 units remaining of the Handpainted Srinagar Papier-Mâché Lamp in Floral Azure (₹2,900). It includes brass fittings.", intent="catalog", product_id="papier-mache-lamp", confidence=0.99, timestamp=t3 + timedelta(seconds=1)),
                MessageORM(tenant_id=DEMO_TENANT_ID, conversation_id=conv4.id, message_id="tg-m3", sender="customer", text="Ordering right now before it sells out.", timestamp=t3 + timedelta(minutes=2)),
            ]:
                if not db.query(MessageORM).filter_by(tenant_id=DEMO_TENANT_ID, message_id=msg.message_id).first():
                    db.add(msg)

            if not db.query(OrderORM).filter_by(order_id="SP-663011").first():
                db.add(OrderORM(
                    tenant_id=DEMO_TENANT_ID, order_id="SP-663011", customer_id=c4_id, customer_id_hash=c4_hash,
                    product_id="papier-mache-lamp", product_name="Handpainted Srinagar Papier-Mâché Lamp",
                    variant_id="PAP-AZURE", quantity=1, unit_price=2900.0, status="confirmed",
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
                MessageORM(tenant_id=DEMO_TENANT_ID, conversation_id=conv5.id, message_id="web-m1", sender="customer", text="Hi, is the Pampore saffron certified Grade A1 Mongra?", timestamp=t4),
                MessageORM(tenant_id=DEMO_TENANT_ID, conversation_id=conv5.id, message_id="web-m2", sender="agent", text="Hello Sneha! Yes, our saffron is 100% Grade A1 Mongra red stigmas from Pampore, Kashmir with high natural crocin levels. It comes with airtight brass packaging.", intent="catalog", product_id="kashmiri-mongra-saffron", confidence=0.99, timestamp=t4 + timedelta(seconds=1)),
                MessageORM(tenant_id=DEMO_TENANT_ID, conversation_id=conv5.id, message_id="web-m3", sender="customer", text="Purchased 2 grams. Thank you!", timestamp=t4 + timedelta(minutes=3)),
            ]:
                if not db.query(MessageORM).filter_by(tenant_id=DEMO_TENANT_ID, message_id=msg.message_id).first():
                    db.add(msg)

            if not db.query(OrderORM).filter_by(order_id="SP-554109").first():
                db.add(OrderORM(
                    tenant_id=DEMO_TENANT_ID, order_id="SP-554109", customer_id=c5_id, customer_id_hash=c5_hash,
                    product_id="kashmiri-mongra-saffron", product_name="Pure Pampore Mongra Saffron (2g)",
                    variant_id="SAFF-2G", quantity=1, unit_price=1650.0, status="paid",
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
            details={"products": products_seeded, "store_name": "Kashmir Heritage Artisans"},
            actor={"role": "owner", "user_id": user.id, "tenant_id": DEMO_TENANT_ID},
            commit=True,
        )

        db.commit()
        logger.info("Successfully seeded demo tenant '%s' with %d products.", DEMO_TENANT_ID, products_seeded)

        return {
            "tenant_id": DEMO_TENANT_ID,
            "store_name": "Kashmir Heritage Artisans",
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
    parser = argparse.ArgumentParser(description="Seed the 'kashmir-artisans' demo store.")
    parser.add_argument("--walkthrough", action="store_true", help="Launch interactive demo walkthrough after seeding.")
    args = parser.parse_args()

    print("=" * 65)
    print("  SELLERPILOT AI — DEMO TENANT PROVISIONER")
    print("=" * 65)
    res = seed_demo_tenant()

    print(f"\n[+] Tenant ID:        {res['tenant_id']}")
    print(f"[+] Store Name:       {res['store_name']}")
    print(f"[+] Catalog Items:    {res['products_count']} luxury products with variants & stock")
    print(f"[+] Active Chats:     {res['conversations_count']} across WhatsApp, Instagram, Telegram & Web")
    print(f"[+] Pre-seeded Sales: {res['orders_count']} completed orders (₹{res['revenue']:,.2f})")
    print(f"[+] Owner Email:      {res['owner_email']}")
    print(f"[+] Owner Password:   {res['owner_password']}")
    print(f"\nWeb Workspace URL:    http://localhost:8000/#workspace")

    if args.walkthrough:
        print("\nLaunching scripted walkthrough...")
        from scripts.demo_walkthrough import run_walkthrough
        run_walkthrough()
    else:
        print("\nTip: Run with --walkthrough to see an automated live conversation flow:")
        print("     python scripts/seed_demo_tenant.py --walkthrough")


if __name__ == "__main__":
    main()
