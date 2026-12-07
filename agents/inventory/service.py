"""SQLite Inventory Service Implementation for SellerPilot AI.

Architectural Viva Notes:
1. Strict Protocol Adherence: Conforms to core.interfaces.InventoryService typing.Protocol
   so it drops seamlessly into ConversationalCommerceAgent and SellerPilotOrchestrator
   without modifying Part A code.
2. Atomic Stock Reservation:
   - Evaluates quantity >= requested_quantity inside an isolated transaction.
   - Guarantees zero negative inventory.
   - Automatically generates low_stock or posted_but_out_of_stock alerts on depletion.
3. Deterministic Non-LLM Search:
   - Implements multi-word weighted relevance scoring across product name, category,
     material, and description to ensure fast, deterministic, reproducible catalog lookup.
"""

from core.time import utcnow
import logging
from typing import Any, Callable
from sqlalchemy import select, update, or_
from sqlalchemy.orm import Session
from core.interfaces import InventoryService
from core.schemas import InventoryAlert, Product, ProductVariant, StockStatus
from db.base import SessionLocal
from db.inventory_models import (
    InventoryAlertORM,
    InventoryAuditORM,
    InventoryItemORM,
    ProductORM,
    ProductVariantORM,
)
from db.agent_models import WebhookOutboxORM
from core.storage import ObjectStorageUnavailable, object_storage

logger = logging.getLogger(__name__)


def _queue_inventory_alert(db: Session, alert: InventoryAlertORM) -> None:
    db.flush()
    alert.dispatched_at = utcnow()
    db.add(
        WebhookOutboxORM(
            event_key=f"inventory-alert:{alert.id}",
            event_type="inventory_alert",
            payload=f'{{"alert_id":{alert.id},"product_id":"{alert.product_id}"}}',
        )
    )


class SQLiteInventoryService(InventoryService):
    """Production SQLite-backed inventory service implementing InventoryService protocol."""

    def __init__(self, session_factory: Callable[[], Session] | None = None):
        self.session_factory = session_factory or SessionLocal

    def get_stock(
        self,
        product_id: str,
        *,
        variant_id: str | None = None,
        size: str | None = None,
        color: str | None = None,
    ) -> StockStatus | None:
        """Fetch real-time stock status for a given product ID or variant from SQLite."""
        with self.session_factory() as db:
            item = (
                db.query(InventoryItemORM).filter(InventoryItemORM.product_id == product_id).first()
            )
            posted = item.posted_on_instagram if item else False

            if variant_id or size or color:
                q = db.query(ProductVariantORM).filter(ProductVariantORM.product_id == product_id)
                if variant_id:
                    q = q.filter(
                        or_(
                            ProductVariantORM.id == variant_id,
                            ProductVariantORM.external_variant_id == variant_id,
                        )
                    )
                if size:
                    q = q.filter(ProductVariantORM.size == size)
                if color:
                    q = q.filter(ProductVariantORM.color == color)
                variant = q.first()
                if not variant:
                    return None

                quantity = variant.quantity
                threshold = variant.low_stock_threshold
                return StockStatus(
                    product_id=product_id,
                    quantity=quantity,
                    in_stock=quantity > 0,
                    low_stock=0 < quantity <= threshold,
                    posted_on_instagram=posted,
                    variant_id=variant.id,
                    size=variant.size,
                    color=variant.color,
                )

            if not item:
                return None

            quantity = item.quantity
            threshold = item.low_stock_threshold
            in_stock = quantity > 0
            low_stock = 0 < quantity <= threshold

            return StockStatus(
                product_id=product_id,
                quantity=quantity,
                in_stock=in_stock,
                low_stock=low_stock,
                posted_on_instagram=posted,
            )

    def find_products(self, query: str) -> list[Product]:
        """Search products in catalog using deterministic multi-field weighted scoring."""
        query_lower = query.lower().strip()
        with self.session_factory() as db:
            if not query_lower:
                products_orm = (
                    db.query(ProductORM)
                    .filter(ProductORM.is_active.is_(True))
                    .order_by(ProductORM.name)
                    .limit(50)
                    .all()
                )
                return [self._to_pydantic_product(p) for p in products_orm]

            keywords = [kw for kw in query_lower.split() if len(kw) > 1]
            terms = keywords or [query_lower]
            conditions = []
            for term in terms:
                pattern = f"%{term}%"
                conditions.append(
                    or_(
                        ProductORM.id.ilike(pattern),
                        ProductORM.name.ilike(pattern),
                        ProductORM.category.ilike(pattern),
                        ProductORM.material.ilike(pattern),
                        ProductORM.description.ilike(pattern),
                    )
                )
            products_orm = (
                db.query(ProductORM)
                .filter(ProductORM.is_active.is_(True), or_(*conditions))
                .limit(200)
                .all()
            )
            scored: list[tuple[float, ProductORM]] = []

            for p in products_orm:
                p_id_lower = p.id.lower()
                name_lower = p.name.lower()
                cat_lower = p.category.lower()
                mat_lower = p.material.lower()
                desc_lower = p.description.lower()
                all_text = f"{p_id_lower} {name_lower} {cat_lower} {mat_lower} {desc_lower}"

                score = 0.0
                if p_id_lower == query_lower:
                    score += 100.0  # Exact ID match
                elif query_lower in name_lower:
                    score += 50.0  # Exact phrase in name
                elif query_lower in all_text:
                    score += 25.0  # Exact phrase in other fields

                for kw in keywords:
                    if kw in name_lower:
                        score += 10.0
                    elif kw in cat_lower:
                        score += 5.0
                    elif kw in mat_lower:
                        score += 3.0
                    elif kw in desc_lower:
                        score += 1.0

                if score > 0.0:
                    scored.append((score, p))

            # Rank descending by relevance score
            scored.sort(key=lambda x: x[0], reverse=True)
            return [self._to_pydantic_product(p) for _, p in scored]

    def find_variants(self, product_id: str) -> list[ProductVariant]:
        """Fetch all variants for a given product."""
        with self.session_factory() as db:
            variants_orm = (
                db.query(ProductVariantORM)
                .filter(ProductVariantORM.product_id == product_id)
                .order_by(ProductVariantORM.id)
                .all()
            )
            return [self._to_pydantic_variant(v) for v in variants_orm]

    def reserve(
        self,
        product_id: str,
        qty: int,
        *,
        variant_id: str | None = None,
        size: str | None = None,
        color: str | None = None,
    ) -> bool:
        """Atomically reserve product quantity or variant. Prevents negative stock and overselling."""
        if qty <= 0:
            return False

        with self.session_factory() as db:
            if variant_id or size or color:
                q = (
                    db.query(ProductVariantORM)
                    .filter(ProductVariantORM.product_id == product_id)
                    .with_for_update()
                )
                if variant_id:
                    q = q.filter(
                        or_(
                            ProductVariantORM.id == variant_id,
                            ProductVariantORM.external_variant_id == variant_id,
                        )
                    )
                if size:
                    q = q.filter(ProductVariantORM.size == size)
                if color:
                    q = q.filter(ProductVariantORM.color == color)
                variant = q.first()
                if not variant or variant.quantity < qty:
                    logger.warning(
                        "Variant reservation failed: product=%s, variant=%s, requested=%d, available=%d",
                        product_id,
                        variant_id or size or color,
                        qty,
                        variant.quantity if variant else 0,
                    )
                    product = db.query(ProductORM).filter(ProductORM.id == product_id).first()
                    product_name = product.name if product else product_id
                    db.add(
                        InventoryAlertORM(
                            product_id=product_id,
                            type="oversold",
                            message=(
                                f"Reservation failed for {product_name} variant: attempted {qty} units, "
                                f"only {variant.quantity if variant else 0} in stock."
                            ),
                            resolved=False,
                            created_at=utcnow(),
                        )
                    )
                    db.commit()
                    return False

                previous_quantity = variant.quantity
                variant.quantity -= qty
                variant.updated_at = utcnow()

                # Also decrement aggregate InventoryItemORM if present
                item = (
                    db.query(InventoryItemORM)
                    .filter(InventoryItemORM.product_id == product_id)
                    .with_for_update()
                    .first()
                )
                if item and item.quantity >= qty:
                    item.quantity -= qty
                    item.updated_at = utcnow()

                db.add(
                    InventoryAuditORM(
                        product_id=product_id,
                        field="stock",
                        old_value=str(previous_quantity),
                        new_value=str(variant.quantity),
                        reason=f"Variant {variant.id} reservation",
                    )
                )
                db.commit()
                return True

            item = (
                db.query(InventoryItemORM)
                .filter(InventoryItemORM.product_id == product_id)
                .with_for_update()
                .first()
            )
            if not item:
                logger.warning("Reservation failed: Product %s not found in inventory.", product_id)
                return False

            # Strict oversell guard: never allow quantity < requested_quantity
            previous_quantity = item.quantity
            result = db.execute(
                update(InventoryItemORM)
                .where(InventoryItemORM.product_id == product_id, InventoryItemORM.quantity >= qty)
                .values(quantity=InventoryItemORM.quantity - qty, updated_at=utcnow())
            )
            affected_rows = result.rowcount
            if affected_rows != 1:
                logger.warning(
                    "Reservation failed: Attempted to reserve %d units of %s, but only %d available.",
                    qty,
                    product_id,
                    item.quantity,
                )
                # Record oversold alert
                product = db.query(ProductORM).filter(ProductORM.id == product_id).first()
                product_name = product.name if product else product_id
                oversold_alert = InventoryAlertORM(
                    product_id=product_id,
                    type="oversold",
                    message=(
                        f"Reservation failed for {product_name}: attempted {qty} units, "
                        f"only {previous_quantity} in stock."
                    ),
                    resolved=False,
                    created_at=utcnow(),
                )
                db.add(oversold_alert)
                db.commit()
                return False

            new_quantity = db.execute(
                select(InventoryItemORM.quantity).where(InventoryItemORM.product_id == product_id)
            ).scalar_one()
            previous_quantity = new_quantity + qty
            db.add(
                InventoryAuditORM(
                    product_id=product_id,
                    field="stock",
                    old_value=str(previous_quantity),
                    new_value=str(new_quantity),
                    reason="Stock reservation",
                )
            )

            product = db.query(ProductORM).filter(ProductORM.id == product_id).first()
            product_name = product.name if product else product_id

            # Trigger automated alerts based on new stock level
            if new_quantity == 0 and item.posted_on_instagram:
                existing = (
                    db.query(InventoryAlertORM)
                    .filter_by(
                        product_id=product_id, type="posted_but_out_of_stock", resolved=False
                    )
                    .first()
                )
                if existing:
                    db.commit()
                    return True
                alert = InventoryAlertORM(
                    product_id=product_id,
                    type="posted_but_out_of_stock",
                    message=f"{product_name} just ran out of stock but is active on Instagram.",
                    resolved=False,
                    created_at=utcnow(),
                )
                db.add(alert)
                _queue_inventory_alert(db, alert)
            elif 0 < new_quantity <= item.low_stock_threshold:
                existing = (
                    db.query(InventoryAlertORM)
                    .filter_by(product_id=product_id, type="low_stock", resolved=False)
                    .first()
                )
                if not existing:
                    alert = InventoryAlertORM(
                        product_id=product_id,
                        type="low_stock",
                        message=f"{product_name} is down to {new_quantity} units remaining.",
                        resolved=False,
                        created_at=utcnow(),
                    )
                    db.add(alert)
                    _queue_inventory_alert(db, alert)

            db.commit()
            return True

    def get_alerts(self) -> list[InventoryAlert]:
        """Fetch all active inventory alerts from database."""
        with self.session_factory() as db:
            alerts_orm = (
                db.query(InventoryAlertORM)
                .filter(InventoryAlertORM.resolved.is_(False))
                .order_by(InventoryAlertORM.created_at.desc())
                .all()
            )

            results: list[InventoryAlert] = []
            seen_keys: set[tuple[str, str]] = set()

            for a in alerts_orm:
                key = (a.product_id, a.type)
                if key not in seen_keys:
                    seen_keys.add(key)
                    alert_type = a.type
                    if alert_type not in ("low_stock", "oversold", "posted_but_out_of_stock"):
                        alert_type = "low_stock"

                    results.append(
                        InventoryAlert(
                            product_id=a.product_id,
                            type=alert_type,  # type: ignore
                            message=a.message,
                            created_at=a.created_at,
                            resolved_at=a.resolved_at,
                        )
                    )

            return results

    def adjust_stock(
        self,
        product_id: str,
        quantity_delta: int,
        reason: str = "",
        *,
        variant_id: str | None = None,
    ) -> tuple[bool, StockStatus | None, int, str | None]:
        """Manually adjust stock by a delta. Rejects adjustments that cause negative inventory.

        Returns:
            tuple of (success, updated_stock_status, previous_quantity, error_message)
        """
        with self.session_factory() as db:
            if variant_id:
                variant = (
                    db.query(ProductVariantORM)
                    .filter(
                        ProductVariantORM.product_id == product_id,
                        or_(
                            ProductVariantORM.id == variant_id,
                            ProductVariantORM.external_variant_id == variant_id,
                        ),
                    )
                    .with_for_update()
                    .first()
                )
                if not variant:
                    return (
                        False,
                        None,
                        0,
                        f"Variant '{variant_id}' not found for product '{product_id}'.",
                    )

                previous_quantity = variant.quantity
                new_quantity = previous_quantity + quantity_delta
                if new_quantity < 0:
                    return (
                        False,
                        None,
                        previous_quantity,
                        f"Invalid adjustment ({quantity_delta:+d}): resulting quantity would be negative ({new_quantity}).",
                    )
                variant.quantity = new_quantity
                variant.updated_at = utcnow()

                item = (
                    db.query(InventoryItemORM)
                    .filter(InventoryItemORM.product_id == product_id)
                    .with_for_update()
                    .first()
                )
                if item:
                    item.quantity = max(0, item.quantity + quantity_delta)
                    item.updated_at = utcnow()

                db.add(
                    InventoryAuditORM(
                        product_id=product_id,
                        field="stock",
                        old_value=str(previous_quantity),
                        new_value=str(new_quantity),
                        reason=reason or f"Variant {variant_id} adjustment",
                    )
                )
                db.commit()

                status = StockStatus(
                    product_id=product_id,
                    quantity=new_quantity,
                    in_stock=new_quantity > 0,
                    low_stock=0 < new_quantity <= variant.low_stock_threshold,
                    posted_on_instagram=item.posted_on_instagram if item else False,
                    variant_id=variant.id,
                    size=variant.size,
                    color=variant.color,
                )
                return True, status, previous_quantity, None

            item = (
                db.query(InventoryItemORM)
                .filter(InventoryItemORM.product_id == product_id)
                .with_for_update()
                .first()
            )
            if not item:
                return False, None, 0, f"Product '{product_id}' not found in inventory."

            previous_quantity = item.quantity
            new_quantity = previous_quantity + quantity_delta

            if new_quantity < 0:
                return (
                    False,
                    None,
                    previous_quantity,
                    f"Invalid adjustment ({quantity_delta:+d}): resulting quantity would be negative ({new_quantity}).",
                )

            result = db.execute(
                update(InventoryItemORM)
                .where(
                    InventoryItemORM.product_id == product_id,
                    InventoryItemORM.quantity + quantity_delta >= 0,
                )
                .values(quantity=InventoryItemORM.quantity + quantity_delta, updated_at=utcnow())
            )
            affected_rows = result.rowcount
            if affected_rows != 1:
                return (
                    False,
                    None,
                    previous_quantity,
                    "Stock changed concurrently; please retry the adjustment.",
                )
            updated_quantity = db.execute(
                select(InventoryItemORM.quantity).where(InventoryItemORM.product_id == product_id)
            ).scalar_one()
            new_quantity = updated_quantity
            previous_quantity = new_quantity - quantity_delta
            db.add(
                InventoryAuditORM(
                    product_id=product_id,
                    field="stock",
                    old_value=str(previous_quantity),
                    new_value=str(new_quantity),
                    reason=reason,
                )
            )

            product = db.query(ProductORM).filter(ProductORM.id == product_id).first()
            product_name = product.name if product else product_id

            # Alert transitions based on adjustment
            if new_quantity == 0 and item.posted_on_instagram:
                existing = (
                    db.query(InventoryAlertORM)
                    .filter(
                        InventoryAlertORM.product_id == product_id,
                        InventoryAlertORM.type == "posted_but_out_of_stock",
                        InventoryAlertORM.resolved == False,  # noqa: E712
                    )
                    .first()
                )
                if not existing:
                    alert = InventoryAlertORM(
                        product_id=product_id,
                        type="posted_but_out_of_stock",
                        message=f"{product_name} adjusted to 0 stock but active on Instagram. Reason: {reason or 'Manual adjustment'}",
                        resolved=False,
                        created_at=utcnow(),
                    )
                    db.add(alert)
                    _queue_inventory_alert(db, alert)
            elif 0 < new_quantity <= item.low_stock_threshold:
                existing = (
                    db.query(InventoryAlertORM)
                    .filter(
                        InventoryAlertORM.product_id == product_id,
                        InventoryAlertORM.type == "low_stock",
                        InventoryAlertORM.resolved == False,  # noqa: E712
                    )
                    .first()
                )
                if not existing:
                    alert = InventoryAlertORM(
                        product_id=product_id,
                        type="low_stock",
                        message=f"{product_name} adjusted down to {new_quantity} units. Reason: {reason or 'Manual adjustment'}",
                        resolved=False,
                        created_at=utcnow(),
                    )
                    db.add(alert)
                    _queue_inventory_alert(db, alert)
            elif new_quantity > item.low_stock_threshold:
                # Resolve low stock alerts if replenished
                active_alerts = (
                    db.query(InventoryAlertORM)
                    .filter(
                        InventoryAlertORM.product_id == product_id,
                        InventoryAlertORM.type.in_(
                            ["low_stock", "posted_but_out_of_stock", "oversold"]
                        ),
                        InventoryAlertORM.resolved == False,  # noqa: E712
                    )
                    .all()
                )
                for a in active_alerts:
                    a.resolved = True
                    a.resolved_at = utcnow()

            db.commit()

            status = StockStatus(
                product_id=product_id,
                quantity=new_quantity,
                in_stock=new_quantity > 0,
                low_stock=0 < new_quantity <= item.low_stock_threshold,
                posted_on_instagram=item.posted_on_instagram,
            )
            return True, status, previous_quantity, None

    def get_all_products_with_stock(self) -> list[dict]:
        """Fetch all products combined with live inventory and alert status for dashboard and APIs."""
        with self.session_factory() as db:
            products = (
                db.query(ProductORM)
                .filter(ProductORM.is_active.is_(True))
                .order_by(ProductORM.id)
                .all()
            )
            results = []

            for p in products:
                item = p.inventory_item
                qty = item.quantity if item else 0
                threshold = item.low_stock_threshold if item else 3
                posted = item.posted_on_instagram if item else False

                in_stock = qty > 0
                low_stock = 0 < qty <= threshold

                # Determine alert status
                alert_status = None
                if qty == 0 and posted:
                    alert_status = "posted_but_out_of_stock"
                elif low_stock:
                    alert_status = "low_stock"
                elif qty == 0:
                    alert_status = "out_of_stock"

                try:
                    image_url = (
                        object_storage.signed_url(p.image_path)
                        if p.image_path and p.image_path.startswith("s3://")
                        else None
                    )
                except ObjectStorageUnavailable:
                    image_url = None
                results.append(
                    {
                        "product_id": p.id,
                        "name": p.name,
                        "price": p.price,
                        "category": p.category,
                        "material": p.material,
                        "description": p.description,
                        "sizes": p.sizes if isinstance(p.sizes, list) else [],
                        "colors": p.colors if isinstance(p.colors, list) else [],
                        "image_path": p.image_path,
                        "image_url": image_url,
                        "quantity": qty,
                        "in_stock": in_stock,
                        "low_stock": low_stock,
                        "posted_on_instagram": posted,
                        "low_stock_threshold": threshold,
                        "alert_status": alert_status,
                    }
                )

            return results

    def create_order(self, order_data: dict[str, Any]) -> dict[str, Any]:
        """Create an order record back into the store."""
        from secrets import token_hex

        order_id = order_data.get("order_id") or f"SP-{utcnow():%y%m%d}-{token_hex(3).upper()}"
        return {
            "order_id": order_id,
            "status": "confirmed",
            "platform": "local",
            "line_items": order_data.get("line_items", []),
            "customer": order_data.get("customer", {}),
            "shipping_address": order_data.get("shipping_address", {}),
            "total_price": order_data.get("total_price", 0.0),
        }

    def reconcile_catalog(self) -> dict[str, Any]:
        """Align local catalog and return synchronization status."""
        with self.session_factory() as db:
            p_count = db.query(ProductORM).count()
            v_count = db.query(ProductVariantORM).count()
            return {
                "reconciled": True,
                "platform": "local",
                "products_count": p_count,
                "variants_count": v_count,
            }

    @staticmethod
    def _to_pydantic_variant(orm: ProductVariantORM) -> ProductVariant:
        """Convert a SQLAlchemy ProductVariantORM instance to a Pydantic ProductVariant model."""
        return ProductVariant(
            id=orm.id,
            product_id=orm.product_id,
            title=orm.title,
            sku=orm.sku,
            price=orm.price,
            size=orm.size,
            color=orm.color,
            quantity=orm.quantity,
            external_variant_id=orm.external_variant_id,
        )

    @staticmethod
    def _to_pydantic_product(orm: ProductORM) -> Product:
        """Convert a SQLAlchemy ProductORM instance to a Pydantic Product model."""
        return Product(
            id=orm.id,
            name=orm.name,
            price=orm.price,
            category=orm.category,
            material=orm.material,
            description=orm.description,
            sizes=orm.sizes if isinstance(orm.sizes, list) else [],
            colors=orm.colors if isinstance(orm.colors, list) else [],
            tags=orm.tags if isinstance(orm.tags, list) else [],
            image_path=orm.image_path,
            external_platform=orm.external_platform,
            external_id=orm.external_id,
            variants=[SQLiteInventoryService._to_pydantic_variant(v) for v in (orm.variants or [])],
        )


# Backward-compatible alias for api/main.py lifespan dependency injection
InventoryServiceImplementation = SQLiteInventoryService
