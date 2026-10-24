"""FastAPI router for inventory management, stock levels, alerts, and adjustments.

Architectural Viva Notes:
1. Pydantic-Validated Boundaries: All inputs and outputs are strictly typed with Pydantic
   response models, preventing raw ORM exposure and enforcing API contract guarantees.
2. RESTful HTTP Status Codes:
   - 200: Successful read or adjustment
   - 400: Invalid inputs (e.g. quantity <= 0)
   - 404: Nonexistent product ID
   - 409: Conflict on overselling or negative inventory attempts
   - 422: Schema validation failure
3. Route Ordering Guard: GET /inventory/alerts is explicitly registered before
   GET /inventory/{product_id} to avoid parameterized path collision in FastAPI.
"""

import logging
import csv
import io
import math
from typing import Optional
from fastapi import APIRouter, Depends, HTTPException, Request, UploadFile, File, Query, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session
from core.time import utcnow
import re
import uuid
from agents.inventory.service import SQLiteInventoryService
from core.interfaces import InventoryService
from core.security import require_seller_access
from core.schemas import InventoryAlert, Product, StockStatus
from db.base import get_db
from db.inventory_models import InventoryAlertORM, InventoryAuditORM, InventoryItemORM, ProductORM
from core.storage import ObjectStorageUnavailable, object_storage

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/inventory", tags=["inventory"])


# -------------------------------------------------------------
# Request & Response Schemas
# -------------------------------------------------------------

class InventoryItemResponse(BaseModel):
    """Product catalog details combined with real-time stock levels for dashboards and clients."""
    model_config = ConfigDict(from_attributes=True)

    product_id: str
    name: str
    price: float
    category: str
    material: str
    description: str
    sizes: list[str] = Field(default_factory=list)
    colors: list[str] = Field(default_factory=list)
    image_path: Optional[str] = None
    image_url: Optional[str] = None
    quantity: int
    in_stock: bool
    low_stock: bool
    low_stock_threshold: int
    posted_on_instagram: bool
    alert_status: Optional[str] = None


class ProductStockResponse(BaseModel):
    """Detailed response for a single product with full stock status."""
    model_config = ConfigDict(from_attributes=True)

    product: Product
    stock: StockStatus


class ReserveRequest(BaseModel):
    """Payload to request an atomic stock reservation."""
    quantity: int = Field(gt=0, description="Quantity to reserve (must be greater than 0)")


class ReserveResponse(BaseModel):
    """Response indicating the outcome of a reservation request."""
    success: bool
    product_id: str
    requested_quantity: int
    remaining_quantity: int
    alert_generated: Optional[str] = None
    message: str


class StockAdjustRequest(BaseModel):
    """Payload to manually adjust product inventory levels."""
    quantity_delta: int = Field(description="Quantity to adjust by (positive or negative, non-zero)")
    reason: str = Field(default="Manual adjustment", description="Operational rationale for stock change")


class ProductCreatePayload(BaseModel):
    name: str = Field(min_length=2, max_length=255)
    price: float = Field(gt=0)
    category: str = Field(min_length=2, max_length=64)
    material: str = Field(min_length=2, max_length=255)
    description: str = Field(min_length=5, max_length=4000)
    quantity: int = Field(ge=0, le=100000)
    sizes: list[str] = Field(default_factory=list, max_length=30)
    colors: list[str] = Field(default_factory=list, max_length=30)
    image_path: Optional[str] = Field(default=None, max_length=255)
    low_stock_threshold: int = Field(default=3, ge=0, le=10000)
    posted_on_instagram: bool = False


class ProductUpdatePayload(BaseModel):
    name: Optional[str] = Field(default=None, min_length=2, max_length=255)
    price: Optional[float] = Field(default=None, gt=0)
    category: Optional[str] = Field(default=None, min_length=2, max_length=64)
    material: Optional[str] = Field(default=None, min_length=2, max_length=255)
    description: Optional[str] = Field(default=None, min_length=5, max_length=4000)
    sizes: Optional[list[str]] = Field(default=None, max_length=30)
    colors: Optional[list[str]] = Field(default=None, max_length=30)
    image_path: Optional[str] = Field(default=None, max_length=255)
    low_stock_threshold: Optional[int] = Field(default=None, ge=0, le=10000)
    posted_on_instagram: Optional[bool] = None


class InstagramPostedPayload(BaseModel):
    posted_on_instagram: bool


def _inventory_row(product: ProductORM, stock: InventoryItemORM) -> dict:
    quantity = stock.quantity
    try:
        image_url = object_storage.signed_url(product.image_path) if product.image_path and product.image_path.startswith("s3://") else None
    except ObjectStorageUnavailable:
        image_url = None
    return {
        "product_id": product.id, "name": product.name, "price": product.price,
        "category": product.category, "material": product.material, "description": product.description,
        "sizes": product.sizes, "colors": product.colors, "image_path": product.image_path, "image_url": image_url,
        "quantity": quantity, "in_stock": quantity > 0,
        "low_stock": 0 < quantity <= stock.low_stock_threshold,
        "low_stock_threshold": stock.low_stock_threshold,
        "posted_on_instagram": stock.posted_on_instagram,
        "alert_status": "posted_but_out_of_stock" if quantity == 0 and stock.posted_on_instagram else
                        "low_stock" if 0 < quantity <= stock.low_stock_threshold else
                        "out_of_stock" if quantity == 0 else None,
    }


def _set_posted_state(db: Session, product: ProductORM, stock: InventoryItemORM, posted: bool) -> None:
    stock.posted_on_instagram = posted
    active_alerts = db.query(InventoryAlertORM).filter_by(
        product_id=product.id, type="posted_but_out_of_stock", resolved=False
    ).all()
    if posted and stock.quantity == 0 and not active_alerts:
        db.add(InventoryAlertORM(product_id=product.id, type="posted_but_out_of_stock",
                                 message=f"{product.name} is posted on Instagram but has no stock.",
                                 resolved=False, created_at=utcnow()))
    elif not posted:
        for alert in active_alerts:
            alert.resolved = True
            alert.resolved_at = utcnow()


class StockAdjustResponse(BaseModel):
    """Outcome of manual inventory adjustment."""
    success: bool
    product_id: str
    previous_quantity: int
    new_quantity: int
    quantity_delta: int
    reason: str
    message: str


# -------------------------------------------------------------
# Dependency Provider
# -------------------------------------------------------------

def get_inventory_service(request: Request) -> InventoryService:
    """Use the configured inventory provider for the active tenant or app state."""
    from db.tenant_scope import current_tenant_id
    from agents.inventory.factory import get_inventory_service_for_tenant
    tenant_id = current_tenant_id.get()
    if tenant_id and tenant_id not in ("*", "default"):
        return get_inventory_service_for_tenant(tenant_id)
    service = getattr(request.app.state, "inventory_service", None)
    if service is not None:
        return service
    return SQLiteInventoryService()


# -------------------------------------------------------------
# Endpoints
# -------------------------------------------------------------

@router.post("/products", response_model=InventoryItemResponse, status_code=status.HTTP_201_CREATED)
def create_product(payload: ProductCreatePayload,
                   _seller: None = Depends(require_seller_access),
                   db: Session = Depends(get_db)) -> dict:
    """Add a catalog item and its initial stock record as one database transaction."""
    slug = re.sub(r"[^a-z0-9]+", "-", payload.name.lower()).strip("-")[:48] or "product"
    product_id = f"{slug}-{uuid.uuid4().hex[:8]}"
    product = ProductORM(
        id=product_id, name=payload.name.strip(), price=payload.price,
        category=payload.category.strip(), material=payload.material.strip(),
        description=payload.description.strip(), sizes=payload.sizes, colors=payload.colors,
        image_path=payload.image_path,
        is_active=True,
    )
    stock = InventoryItemORM(
        product_id=product_id, quantity=payload.quantity,
        low_stock_threshold=payload.low_stock_threshold,
        posted_on_instagram=payload.posted_on_instagram,
    )
    try:
        db.add(product)
        db.add(stock)
        if payload.posted_on_instagram and payload.quantity == 0:
            db.add(InventoryAlertORM(product_id=product_id, type="posted_but_out_of_stock",
                                     message=f"{product.name} is posted on Instagram but has no stock.",
                                     resolved=False, created_at=utcnow()))
        db.commit()
    except Exception:
        db.rollback()
        raise
    return _inventory_row(product, stock)


@router.patch("/products/{product_id}", response_model=InventoryItemResponse)
def update_product(product_id: str, payload: ProductUpdatePayload,
                   _seller: None = Depends(require_seller_access), db: Session = Depends(get_db)) -> dict:
    product = db.query(ProductORM).filter_by(id=product_id, is_active=True).first()
    if not product:
        raise HTTPException(status_code=404, detail="Product not found.")
    stock = db.query(InventoryItemORM).filter_by(product_id=product_id).first()
    values = {key: value for key, value in payload.model_dump(exclude_unset=True).items()
              if value is not None or key == "image_path"}
    old_price = product.price
    new_threshold = values.pop("low_stock_threshold", None)
    posted = values.pop("posted_on_instagram", None)
    for field, value in values.items():
        setattr(product, field, value)
    if new_threshold is not None and stock:
        stock.low_stock_threshold = new_threshold
    if posted is not None and stock:
        _set_posted_state(db, product, stock, posted)
    if "price" in values and product.price != old_price:
        db.add(InventoryAuditORM(product_id=product_id, field="price", old_value=str(old_price),
                                 new_value=str(product.price), reason="Product catalog update"))
    db.commit()
    return _inventory_row(product, stock)


@router.delete("/products/{product_id}", status_code=status.HTTP_204_NO_CONTENT)
def archive_product(product_id: str, _seller: None = Depends(require_seller_access),
                    db: Session = Depends(get_db)) -> None:
    product = db.query(ProductORM).filter_by(id=product_id, is_active=True).first()
    if not product:
        raise HTTPException(status_code=404, detail="Product not found.")
    product.is_active = False
    db.commit()


@router.patch("/products/{product_id}/posted-on-instagram", response_model=InventoryItemResponse)
def set_instagram_posted(product_id: str, payload: InstagramPostedPayload,
                         _seller: None = Depends(require_seller_access), db: Session = Depends(get_db)) -> dict:
    product = db.query(ProductORM).filter_by(id=product_id, is_active=True).first()
    stock = db.query(InventoryItemORM).filter_by(product_id=product_id).first()
    if not product or not stock:
        raise HTTPException(status_code=404, detail="Product not found.")
    _set_posted_state(db, product, stock, payload.posted_on_instagram)
    db.commit()
    return _inventory_row(product, stock)

@router.get("", response_model=list[InventoryItemResponse])
@router.get("/", response_model=list[InventoryItemResponse])
def get_all_inventory(
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    service: InventoryService = Depends(get_inventory_service),
    _seller: None = Depends(require_seller_access),
) -> list[dict]:
    """Return the authenticated seller's products and current stock details."""
    return service.get_all_products_with_stock()[offset:offset + limit]


@router.post("/products/import")
async def import_products_csv(file: UploadFile = File(...), _seller: None = Depends(require_seller_access),
                             db: Session = Depends(get_db)) -> dict:
    if not file.filename or not file.filename.lower().endswith(".csv"):
        raise HTTPException(status_code=415, detail="Upload a CSV file.")
    content = await file.read(1_000_001)
    if len(content) > 1_000_000:
        raise HTTPException(status_code=413, detail="CSV files must be smaller than 1 MB.")
    try:
        reader = csv.DictReader(io.StringIO(content.decode("utf-8-sig")))
        required = {"name", "price", "category", "quantity"}
        if not reader.fieldnames or not required.issubset({name.strip().lower() for name in reader.fieldnames}):
            raise ValueError("CSV needs name, price, category, and quantity columns.")
        headers = {name.strip().lower(): name for name in reader.fieldnames}
        imported = 0
        for index, row in enumerate(reader, start=1):
            if index > 1000:
                raise ValueError("CSV can contain at most 1,000 product rows.")
            values = {key: (row.get(original) or "").strip() for key, original in headers.items()}
            name = values["name"]
            price = float(values["price"])
            quantity = int(values["quantity"])
            threshold = int(values.get("low_stock_threshold") or 3)
            if len(name) < 2 or len(name) > 255 or not math.isfinite(price) or price <= 0 or quantity < 0 or threshold < 0:
                raise ValueError(f"Invalid name, price, or quantity in row {index + 1}.")
            product_id = values.get("product_id") or f"{re.sub(r'[^a-z0-9]+', '-', name.lower()).strip('-')[:48]}-{uuid.uuid4().hex[:8]}"
            product = db.query(ProductORM).filter_by(id=product_id).first()
            if product:
                product.name, product.price, product.category = name, price, values["category"] or "General"
                product.description = values.get("description", "")
            else:
                product = ProductORM(id=product_id, name=name, price=price, category=values["category"] or "General",
                    material=values.get("material", "General"), description=values.get("description", ""), is_active=True)
                db.add(product)
            stock = db.query(InventoryItemORM).filter_by(product_id=product_id).first()
            if not stock:
                stock = InventoryItemORM(product_id=product_id, quantity=quantity,
                    low_stock_threshold=int(values.get("low_stock_threshold") or 3))
                db.add(stock)
            else:
                stock.quantity = quantity
                stock.low_stock_threshold = threshold
            imported += 1
        db.commit()
        return {"imported": imported}
    except (UnicodeDecodeError, csv.Error, ValueError, TypeError) as exc:
        db.rollback()
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get("/products/export.csv")
def export_products_csv(_seller: None = Depends(require_seller_access), db: Session = Depends(get_db)) -> StreamingResponse:
    output = io.StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow(["product_id", "name", "price", "category", "material", "description", "quantity", "low_stock_threshold"])
    rows = db.query(ProductORM, InventoryItemORM).join(InventoryItemORM, ProductORM.id == InventoryItemORM.product_id).filter(
        ProductORM.is_active.is_(True)).order_by(ProductORM.name).all()
    for product, stock in rows:
        writer.writerow([product.id, product.name, product.price, product.category, product.material,
                         product.description, stock.quantity, stock.low_stock_threshold])
    return StreamingResponse(iter([output.getvalue()]), media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=sellerpilot-catalog.csv"})


@router.get("/alerts", response_model=list[InventoryAlert])
def get_inventory_alerts(
    service: InventoryService = Depends(get_inventory_service),
    _seller: None = Depends(require_seller_access),
) -> list[InventoryAlert]:
    """Return current unresolved inventory alerts (low stock, oversold, posted but out of stock)."""
    return service.get_alerts()


@router.get("/{product_id}", response_model=ProductStockResponse)
def get_product_stock(
    product_id: str,
    service: InventoryService = Depends(get_inventory_service),
    _seller: None = Depends(require_seller_access),
) -> ProductStockResponse:
    """Return a single product and its real-time StockStatus."""
    matches = service.find_products(product_id)
    product = next((p for p in matches if p.id == product_id), None)

    if not product:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Product '{product_id}' not found in catalog.",
        )

    stock = service.get_stock(product_id)
    if not stock:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Inventory record for product '{product_id}' not found.",
        )

    return ProductStockResponse(product=product, stock=stock)


@router.post("/{product_id}/reserve", response_model=ReserveResponse)
def reserve_product_stock(
    product_id: str,
    payload: ReserveRequest,
    service: InventoryService = Depends(get_inventory_service),
    _seller: None = Depends(require_seller_access),
) -> ReserveResponse:
    """Atomically reserve inventory for an order. Prevents negative stock and overselling."""
    if payload.quantity <= 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Reservation quantity must be greater than 0.",
        )

    stock = service.get_stock(product_id)
    if not stock:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Product '{product_id}' not found in inventory.",
        )

    success = service.reserve(product_id, payload.quantity)
    if not success:
        # 409 Conflict: Request exceeds available stock
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "success": False,
                "product_id": product_id,
                "requested_quantity": payload.quantity,
                "remaining_quantity": stock.quantity,
                "alert_generated": "oversold",
                "message": f"Reservation failed: requested {payload.quantity} units, but only {stock.quantity} in stock.",
            },
        )

    updated_stock = service.get_stock(product_id)
    remaining_qty = updated_stock.quantity if updated_stock else 0

    alert_type = None
    if updated_stock and updated_stock.quantity == 0 and updated_stock.posted_on_instagram:
        alert_type = "posted_but_out_of_stock"
    elif updated_stock and updated_stock.low_stock:
        alert_type = "low_stock"

    return ReserveResponse(
        success=True,
        product_id=product_id,
        requested_quantity=payload.quantity,
        remaining_quantity=remaining_qty,
        alert_generated=alert_type,
        message=f"Successfully reserved {payload.quantity} unit(s) of '{product_id}'. Remaining stock: {remaining_qty}.",
    )


@router.post("/{product_id}/adjust", response_model=StockAdjustResponse)
def adjust_product_stock(
    product_id: str,
    payload: StockAdjustRequest,
    service: InventoryService = Depends(get_inventory_service),
    _seller: None = Depends(require_seller_access),
) -> StockAdjustResponse:
    """Manually adjust product inventory levels (e.g. supplier restock, damaged loss)."""
    if payload.quantity_delta == 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Adjustment quantity delta cannot be 0.",
        )

    stock = service.get_stock(product_id)
    if not stock:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Product '{product_id}' not found in inventory.",
        )

    success, updated_stock, prev_qty, error_msg = service.adjust_stock(
        product_id=product_id,
        quantity_delta=payload.quantity_delta,
        reason=payload.reason,
    )

    if not success or updated_stock is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "success": False,
                "product_id": product_id,
                "previous_quantity": prev_qty,
                "new_quantity": prev_qty,
                "quantity_delta": payload.quantity_delta,
                "reason": payload.reason,
                "message": error_msg or "Stock adjustment failed.",
            },
        )

    return StockAdjustResponse(
        success=True,
        product_id=product_id,
        previous_quantity=prev_qty,
        new_quantity=updated_stock.quantity,
        quantity_delta=payload.quantity_delta,
        reason=payload.reason,
        message=f"Stock adjusted by {payload.quantity_delta:+d} ({prev_qty} -> {updated_stock.quantity}). Reason: {payload.reason}",
    )
