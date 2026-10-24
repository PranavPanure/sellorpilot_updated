"""Initial tenant-aware schema and additive migration from the single-merchant schema."""
import hashlib
import hmac
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect, select, text
from core.config import settings
from db.base import Base
import db.agent_models  # noqa: F401
import db.conversation_models  # noqa: F401
import db.inventory_models  # noqa: F401
import db.security_models  # noqa: F401
import db.tenant_models  # noqa: F401

revision = "0001_tenant_schema"
down_revision = None
branch_labels = None
depends_on = None

LEGACY_COLUMNS = {
    "products": {"is_active": sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true())},
    "conversations": {
        "last_customer_message_at": sa.Column("last_customer_message_at", sa.DateTime(), nullable=True),
        "opted_out": sa.Column("opted_out", sa.Boolean(), nullable=False, server_default=sa.false()),
        "assigned_to": sa.Column("assigned_to", sa.String(128), nullable=True),
        "resolved_at": sa.Column("resolved_at", sa.DateTime(), nullable=True),
        "customer_id_hash": sa.Column("customer_id_hash", sa.String(64), nullable=False, server_default=""),
    },
    "messages": {
        "delivery_status": sa.Column("delivery_status", sa.String(32), nullable=True),
        "delivery_error": sa.Column("delivery_error", sa.String(128), nullable=True),
        "provider_message_id": sa.Column("provider_message_id", sa.String(128), nullable=True),
    },
    "orders": {
        "shipping_address": sa.Column("shipping_address", sa.Text(), nullable=True),
        "shipping_city": sa.Column("shipping_city", sa.Text(), nullable=True),
        "shipping_state": sa.Column("shipping_state", sa.Text(), nullable=True),
        "customer_email": sa.Column("customer_email", sa.Text(), nullable=True),
        "postal_code": sa.Column("postal_code", sa.Text(), nullable=True),
        "razorpay_order_id": sa.Column("razorpay_order_id", sa.String(64), nullable=True),
        "razorpay_payment_id": sa.Column("razorpay_payment_id", sa.String(64), nullable=True),
        "razorpay_payment_link_id": sa.Column("razorpay_payment_link_id", sa.String(64), nullable=True),
        "payment_url": sa.Column("payment_url", sa.Text(), nullable=True),
        "shipment_id": sa.Column("shipment_id", sa.String(64), nullable=True),
        "awb_code": sa.Column("awb_code", sa.String(64), nullable=True),
        "courier_name": sa.Column("courier_name", sa.String(128), nullable=True),
        "label_url": sa.Column("label_url", sa.Text(), nullable=True),
        "tracking_url": sa.Column("tracking_url", sa.Text(), nullable=True),
        "stock_restored": sa.Column("stock_restored", sa.Boolean(), nullable=False, server_default=sa.false()),
        "customer_id_hash": sa.Column("customer_id_hash", sa.String(64), nullable=False, server_default=""),
    },
    "inventory_alerts": {
        "resolved_at": sa.Column("resolved_at", sa.DateTime(), nullable=True),
        "dispatched_at": sa.Column("dispatched_at", sa.DateTime(), nullable=True),
    },
    "razorpay_events": {},
}
PII_COLUMNS = {
    "conversations": ("customer_id",),
    "orders": ("customer_id", "customer_name", "customer_phone", "shipping_address", "shipping_city",
               "shipping_state", "customer_email", "postal_code"),
    "messages": ("text",),
}


def _pii_key() -> bytes | None:
    if not settings.PII_ENCRYPTION_KEY:
        return None
    return settings.PII_ENCRYPTION_KEY.encode("ascii")


def upgrade() -> None:
    bind = op.get_bind()
    # Tables added by later revisions must not be created by this baseline,
    # because Alembic will apply those revisions immediately afterwards.
    Base.metadata.create_all(bind=bind, tables=[
        table for table in Base.metadata.sorted_tables if table.name != "auth_sessions"
    ])
    inspector = inspect(bind)
    table_names = set(inspector.get_table_names())
    for table_name, table in Base.metadata.tables.items():
        if table_name not in table_names:
            continue
        columns = {col["name"] for col in inspector.get_columns(table_name)}
        if "tenant_id" in table.c and "tenant_id" not in columns:
            op.add_column(table_name, sa.Column("tenant_id", sa.String(64), nullable=False,
                server_default=sa.text("'default'")))
        columns = {col["name"] for col in inspect(bind).get_columns(table_name)}
        for column_name, column in LEGACY_COLUMNS.get(table_name, {}).items():
            if column_name not in columns:
                op.add_column(table_name, column)
    tenant_table = Base.metadata.tables["tenants"]
    exists = bind.execute(select(tenant_table.c.id).where(tenant_table.c.id == "default")).first()
    if not exists:
        bind.execute(tenant_table.insert().values(id="default", name=settings.STORE_NAME or "Default Store",
                                                   slug="default", encrypted_settings=""))
    if settings.TENANT_ENCRYPTION_KEY:
        from core.tenants import encrypt_tenant_settings
        legacy_names = {
            "STORE_NAME": "STORE_NAME", "STORE_DESCRIPTION": "STORE_DESCRIPTION",
            "STORE_CURRENCY": "STORE_CURRENCY", "STORE_LOCALE": "STORE_LOCALE",
            "STORE_CHECKOUT_URL": "STORE_CHECKOUT_URL", "META_ACCESS_TOKEN": "META_ACCESS_TOKEN",
            "META_WHATSAPP_PHONE_NUMBER_ID": "META_WHATSAPP_PHONE_NUMBER_ID",
            "META_INSTAGRAM_PAGE_ID": "META_INSTAGRAM_PAGE_ID", "META_GRAPH_API_VERSION": "META_GRAPH_API_VERSION",
            "RAZORPAY_KEY_ID": "RAZORPAY_KEY_ID", "RAZORPAY_KEY_SECRET": "RAZORPAY_KEY_SECRET",
            "RAZORPAY_WEBHOOK_SECRET": "RAZORPAY_WEBHOOK_SECRET", "SHIPROCKET_EMAIL": "SHIPROCKET_EMAIL",
            "SHIPROCKET_PASSWORD": "SHIPROCKET_PASSWORD", "SHIPROCKET_PICKUP_LOCATION": "SHIPROCKET_PICKUP_LOCATION",
            "SMTP_HOST": "SMTP_HOST", "SMTP_PORT": "SMTP_PORT", "SMTP_USERNAME": "SMTP_USERNAME",
            "SMTP_PASSWORD": "SMTP_PASSWORD", "SMTP_FROM_EMAIL": "SMTP_FROM_EMAIL",
            "SELLER_ALERT_EMAIL": "SELLER_ALERT_EMAIL", "SELLER_WHATSAPP_NUMBER": "SELLER_WHATSAPP_NUMBER",
            "WHATSAPP_APPROVED_TEMPLATE": "WHATSAPP_APPROVED_TEMPLATE",
            "WHATSAPP_TEMPLATE_LANGUAGE": "WHATSAPP_TEMPLATE_LANGUAGE",
        }
        legacy_settings = {key: getattr(settings, key) for key in legacy_names
                           if getattr(settings, key, None) not in (None, "")}
        if settings.BRAND_VOICE_CAPTIONS_PATH:
            try:
                from pathlib import Path
                legacy_settings["BRAND_VOICE_CAPTIONS"] = Path(settings.BRAND_VOICE_CAPTIONS_PATH).read_text(encoding="utf-8")
            except OSError:
                pass
        current = bind.execute(select(tenant_table.c.encrypted_settings).where(
            tenant_table.c.id == "default")).scalar_one()
        if legacy_settings and not current:
            bind.execute(tenant_table.update().where(tenant_table.c.id == "default").values(
                encrypted_settings=encrypt_tenant_settings(legacy_settings),
                meta_phone_number_id=legacy_settings.get("META_WHATSAPP_PHONE_NUMBER_ID"),
                meta_page_id=legacy_settings.get("META_INSTAGRAM_PAGE_ID")))
    key = _pii_key()
    if key:
        from cryptography.fernet import Fernet
        fernet = Fernet(key)
        lookup_key = hashlib.sha256(settings.PII_ENCRYPTION_KEY.encode()).digest()
        for table_name, columns in PII_COLUMNS.items():
            available = {col["name"] for col in inspect(bind).get_columns(table_name)}
            usable = [name for name in columns if name in available]
            if not usable:
                continue
            rows = bind.execute(text(f"SELECT id, tenant_id, {', '.join(usable)} FROM {table_name}")).mappings().all()
            for row in rows:
                changes = {}
                for column in usable:
                    value = row[column]
                    if value is not None and not str(value).startswith("gAAAA"):
                        changes[column] = fernet.encrypt(str(value).encode()).decode()
                if table_name in ("conversations", "orders") and row.get("customer_id"):
                    index_text = f"{row['tenant_id']}:{row['customer_id']}".encode()
                    changes["customer_id_hash"] = hmac.new(lookup_key, index_text, hashlib.sha256).hexdigest()
                if changes:
                    bind.execute(text(f"UPDATE {table_name} SET " + ", ".join(f"{name} = :{name}" for name in changes) + " WHERE id = :row_id"),
                        {**changes, "row_id": row["id"]})
    if bind.dialect.name == "postgresql":
        for table_name, columns in PII_COLUMNS.items():
            available = {col["name"] for col in inspect(bind).get_columns(table_name)}
            for column in columns:
                if column in available:
                    op.alter_column(table_name, column, type_=sa.Text(), existing_nullable=True)
    for table in Base.metadata.tables.values():
        if table.name not in set(inspect(bind).get_table_names()):
            continue
        names = {item["name"] for item in inspect(bind).get_indexes(table.name)}
        names |= {item.get("name") for item in inspect(bind).get_unique_constraints(table.name)}
        for index in table.indexes:
            if index.name not in names:
                index.create(bind=bind, checkfirst=True)


def downgrade() -> None:
    raise RuntimeError("The tenant baseline is intentionally irreversible; restore from a database backup instead.")
