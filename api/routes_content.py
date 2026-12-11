"""FastAPI router for AI Content Generation and Brand Voice Engine.

Architectural Viva Notes:
1. Grounded Content Generation: Accepts product_id, resolves verified catalog product facts
   from SQLiteInventoryService, and generates Instagram captions strictly bounded to product truth.
2. Inversion of Control & Dependency Injection: Retrieves ContentService and InventoryService
   from FastAPI app.state, with clean standalone fallbacks.
3. Brand Voice Observability: Exposes GET /content/brand-voice for live dashboard monitoring
   and viva demonstration of the learned persona profile.
"""

import logging
import json
from typing import Optional
from fastapi import APIRouter, Depends, File, HTTPException, Query, Request, UploadFile, status
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session
from agents.content.agent import ContentAgent
from agents.content.brand_voice import BrandVoiceAnalyzer
from agents.inventory.service import SQLiteInventoryService
from core.interfaces import ContentService, InventoryService
from core.llm import LLMUnavailableError
from core.schemas import BrandVoiceProfile, CaptionRequest
from core.security import require_seller_access
from core.time import utcnow
from core.meta import MetaProviderError, meta_cloud
from db.base import get_db
from db.agent_models import CaptionDraftORM
from core.storage import ObjectStorageUnavailable, object_storage

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/content", tags=["content"])
MAX_PRODUCT_IMAGE_BYTES = 5 * 1024 * 1024
IMAGE_SIGNATURES = {
    "image/jpeg": (b"\xff\xd8\xff", ".jpg"),
    "image/png": (b"\x89PNG\r\n\x1a\n", ".png"),
    "image/gif": (b"GIF8", ".gif"),
    "image/webp": (b"RIFF", ".webp"),
}


# -------------------------------------------------------------
# Request & Response Schemas
# -------------------------------------------------------------

class GenerateCaptionPayload(BaseModel):
    """Payload to request an AI-generated on-brand caption for a catalog product."""
    product_id: str = Field(description="Unique product identifier from catalog (e.g. 'prod-101')")
    image_path: Optional[str] = Field(default=None, description="Optional path to local product image")
    image_paths: list[str] = Field(default_factory=list, max_length=5)
    extra_notes: Optional[str] = Field(default=None, description="Optional campaign context, drop notes, or seasonal hints")


class RegenerateCaptionPayload(BaseModel):
    tone_tweak: str = Field(min_length=2, max_length=500)


class CaptionStatusPayload(BaseModel):
    status: str = Field(pattern="^(draft|approved)$")


class PublishCaptionPayload(BaseModel):
    image_url: str = Field(pattern=r"^https://", max_length=2048)


# -------------------------------------------------------------
# Dependency Providers
# -------------------------------------------------------------

def get_content_service(request: Request) -> ContentService:
    """Retrieve ContentService instance configured on app.state or fallback to ContentAgent."""
    service = getattr(request.app.state, "content_service", None)
    if service is not None and isinstance(service, ContentService):
        return service
    return ContentAgent()


def get_inventory_service(request: Request) -> InventoryService:
    """Retrieve InventoryService instance configured on app.state or fallback to SQLiteInventoryService."""
    service = getattr(request.app.state, "inventory_service", None)
    if service is not None:
        return service
    return SQLiteInventoryService()


# -------------------------------------------------------------
# Endpoints
# -------------------------------------------------------------

@router.post("/image", status_code=status.HTTP_201_CREATED)
async def upload_product_image(image: UploadFile = File(...),
                               _seller: None = Depends(require_seller_access)) -> dict[str, str]:
    """Store a bounded, signature-checked product photo in tenant object storage."""
    image_type = image.content_type or ""
    signature = IMAGE_SIGNATURES.get(image_type)
    if not signature:
        raise HTTPException(status_code=415, detail="Use a JPEG, PNG, GIF, or WebP product image.")
    content = await image.read(MAX_PRODUCT_IMAGE_BYTES + 1)
    if len(content) > MAX_PRODUCT_IMAGE_BYTES:
        raise HTTPException(status_code=413, detail="Product images must be 5 MB or smaller.")
    magic, extension = signature
    if not content.startswith(magic) or (image_type == "image/webp" and content[8:12] != b"WEBP"):
        raise HTTPException(status_code=415, detail="The uploaded file does not match its declared image type.")
    try:
        image_path = object_storage.upload(content, extension, image_type)
        return {"image_path": image_path, "signed_url": object_storage.signed_url(image_path)}
    except ObjectStorageUnavailable as exc:
        raise HTTPException(status_code=503, detail="Product image storage is not configured.") from exc

@router.post("/caption")
def create_product_caption(
    payload: GenerateCaptionPayload,
    content_service: ContentService = Depends(get_content_service),
    inventory_service: SQLiteInventoryService = Depends(get_inventory_service),
    db: Session = Depends(get_db),
    _seller: None = Depends(require_seller_access),
) -> dict:
    """Generate an on-brand, fact-grounded Instagram caption and hashtags for a product."""
    product_id = payload.product_id.strip()

    # 1. Resolve product facts from catalog
    matches = inventory_service.find_products(product_id)
    product = next((p for p in matches if p.id == product_id), None)

    if not product:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Product with ID '{product_id}' was not found in catalog.",
        )

    # 2. Construct CaptionRequest
    caption_req = CaptionRequest(
        product=product,
        image_path=payload.image_path,
        image_paths=payload.image_paths,
        extra_notes=payload.extra_notes,
    )

    # 3. Generate caption via ContentService.
    # An unreachable or misconfigured model used to escape as a bare 500 -
    # "An unexpected error occurred" - which says nothing about the model
    # setting that actually needs attention.
    try:
        result = content_service.generate_caption(caption_req)
    except LLMUnavailableError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="The AI model did not answer. Check the server log for the provider error behind it.",
        ) from exc
    paths = list(dict.fromkeys(([payload.image_path] if payload.image_path else []) + payload.image_paths))[:5]
    draft = CaptionDraftORM(product_id=product.id, caption=result.caption,
        hashtags_json=json.dumps(result.hashtags), image_paths_json=json.dumps(paths), status="draft")
    db.add(draft)
    db.commit()
    db.refresh(draft)
    return {**result.model_dump(), "draft_id": draft.id, "status": draft.status}


def _draft_response(draft: CaptionDraftORM) -> dict:
    image_paths = json.loads(draft.image_paths_json)
    image_urls = []
    for image_path in image_paths:
        if image_path.startswith("s3://"):
            try:
                image_urls.append(object_storage.signed_url(image_path))
            except ObjectStorageUnavailable:
                continue
    return {"id": draft.id, "product_id": draft.product_id, "caption": draft.caption,
        "hashtags": json.loads(draft.hashtags_json), "image_paths": image_paths, "image_urls": image_urls,
        "tone_tweak": draft.tone_tweak, "status": draft.status,
        "external_media_id": draft.external_media_id, "created_at": draft.created_at.isoformat(),
        "updated_at": draft.updated_at.isoformat()}


@router.get("/drafts")
def list_caption_drafts(limit: int = Query(default=50, ge=1, le=100), offset: int = Query(default=0, ge=0),
                        _seller: None = Depends(require_seller_access), db: Session = Depends(get_db)) -> list[dict]:
    drafts = db.query(CaptionDraftORM).order_by(CaptionDraftORM.updated_at.desc()).offset(offset).limit(limit).all()
    return [_draft_response(draft) for draft in drafts]


@router.post("/drafts/{draft_id}/regenerate")
def regenerate_caption(draft_id: int, payload: RegenerateCaptionPayload,
        content_service: ContentService = Depends(get_content_service),
        inventory_service: InventoryService = Depends(get_inventory_service),
        _seller: None = Depends(require_seller_access), db: Session = Depends(get_db)) -> dict:
    draft = db.query(CaptionDraftORM).filter_by(id=draft_id).first()
    if not draft:
        raise HTTPException(status_code=404, detail="Caption draft not found.")
    product = next((item for item in inventory_service.find_products(draft.product_id) if item.id == draft.product_id), None)
    if not product:
        raise HTTPException(status_code=404, detail="Draft product is no longer available.")
    paths = json.loads(draft.image_paths_json)
    result = content_service.generate_caption(CaptionRequest(product=product, image_paths=paths,
        extra_notes=f"Tone adjustment requested by seller: {payload.tone_tweak}"))
    draft.caption = result.caption
    draft.hashtags_json = json.dumps(result.hashtags)
    draft.tone_tweak = payload.tone_tweak
    draft.status = "draft"
    draft.updated_at = utcnow()
    db.commit()
    return _draft_response(draft)


@router.patch("/drafts/{draft_id}")
def update_caption_status(draft_id: int, payload: CaptionStatusPayload,
        _seller: None = Depends(require_seller_access), db: Session = Depends(get_db)) -> dict:
    draft = db.query(CaptionDraftORM).filter_by(id=draft_id).first()
    if not draft:
        raise HTTPException(status_code=404, detail="Caption draft not found.")
    draft.status = payload.status
    draft.updated_at = utcnow()
    db.commit()
    return _draft_response(draft)


@router.post("/drafts/{draft_id}/publish")
def publish_approved_caption(draft_id: int, payload: PublishCaptionPayload,
        _seller: None = Depends(require_seller_access), db: Session = Depends(get_db)) -> dict:
    draft = db.query(CaptionDraftORM).filter_by(id=draft_id).first()
    if not draft:
        raise HTTPException(status_code=404, detail="Caption draft not found.")
    if draft.status != "approved":
        raise HTTPException(status_code=409, detail="Approve the caption draft before publishing.")
    try:
        media_id = meta_cloud.publish_instagram_image(payload.image_url,
            f"{draft.caption}\n\n{' '.join(json.loads(draft.hashtags_json))}")
    except MetaProviderError as exc:
        raise HTTPException(status_code=502, detail="Instagram publishing is temporarily unavailable.") from exc
    draft.status = "posted"
    draft.external_media_id = media_id
    draft.updated_at = utcnow()
    db.commit()
    return _draft_response(draft)


@router.get("/brand-voice", response_model=BrandVoiceProfile)
def get_brand_voice_profile(
    content_service: ContentService = Depends(get_content_service),
    _seller: None = Depends(require_seller_access),
) -> BrandVoiceProfile:
    """Return only the brand voice samples configured for this deployment."""
    if isinstance(content_service, ContentAgent):
        return content_service.profile

    analyzer = BrandVoiceAnalyzer()
    return analyzer.get_profile()
