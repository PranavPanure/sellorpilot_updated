"""Browser authentication with short-lived, revocable, CSRF-protected sessions."""
from fastapi import APIRouter, Cookie, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field, model_validator
from sqlalchemy.orm import Session

from core.config import settings
from core.passwords import hash_password, verify_password
from core.security import authenticate_tenant, create_auth_session, require_seller_access
from core.tenants import encrypt_tenant_settings
from core.rate_limit import limiter
from core.time import utcnow
from db.base import get_db
from db.tenant_models import AuthSessionORM, MembershipORM, TenantORM, UserORM

router = APIRouter(prefix="/auth", tags=["authentication"])


class PasswordLogin(BaseModel):
    email: str = Field(min_length=5, max_length=255, pattern=r"^[^\s@]+@[^\s@]+\.[^\s@]+$")
    password: str = Field(min_length=1, max_length=256)


class LegacySessionLogin(BaseModel):
    token: str = Field(min_length=1, max_length=512)


class StoreRegistration(BaseModel):
    store_name: str = Field(min_length=2, max_length=160)
    tenant_id: str = Field(min_length=3, max_length=64, pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
    email: str = Field(min_length=5, max_length=255, pattern=r"^[^\s@]+@[^\s@]+\.[^\s@]+$")
    password: str = Field(min_length=12, max_length=256)
    accept_terms: bool

    @model_validator(mode="after")
    def require_terms_consent(self):
        if not self.accept_terms:
            raise ValueError("You must accept the Terms and Privacy Policy to create a store.")
        return self


@router.post("/register", status_code=201)
@limiter.limit(settings.REGISTER_IP_RATE_LIMIT)
def register(payload: StoreRegistration, request: Request, response: Response,
             db: Session = Depends(get_db)) -> dict:
    if not settings.TENANT_ENCRYPTION_KEY:
        raise HTTPException(status_code=503, detail="Store encryption is not configured. Contact your platform administrator.")
    tenant_id = payload.tenant_id.lower()
    email = payload.email.lower()
    if db.query(TenantORM).filter_by(id=tenant_id).first():
        raise HTTPException(status_code=409, detail="That store address is already in use.")
    if db.query(UserORM).filter_by(email=email).first():
        raise HTTPException(status_code=409, detail="That email already has an account.")
    tenant = TenantORM(id=tenant_id, slug=tenant_id, name=payload.store_name.strip(),
                       encrypted_settings=encrypt_tenant_settings({"STORE_NAME": payload.store_name.strip()}))
    user = UserORM(email=email, password_hash=hash_password(payload.password))
    db.add(tenant)
    db.flush()
    db.add(user)
    db.flush()
    db.add(MembershipORM(tenant_id=tenant_id, user_id=user.id, role="owner"))
    token, csrf, _session = create_auth_session(db, tenant_id=tenant_id, user_id=user.id)
    db.commit()
    _set_browser_cookies(response, token, csrf)
    return {"authenticated": True, "tenant_id": tenant_id, "email": email, "role": "owner"}


def _set_browser_cookies(response: Response, token: str, csrf: str | None = None) -> None:
    response.set_cookie("seller_session", token, httponly=True,
                        secure=settings.APP_ENV == "production", samesite="strict",
                        max_age=45 * 60, path="/")
    if csrf:
        response.set_cookie("seller_csrf", csrf, httponly=False,
                            secure=settings.APP_ENV == "production", samesite="strict",
                            max_age=45 * 60, path="/")


@router.post("/login")
@limiter.limit(settings.AUTH_IP_RATE_LIMIT)
def login(payload: PasswordLogin, request: Request, response: Response,
          db: Session = Depends(get_db)) -> dict:
    tenant_id = request.headers.get("x-tenant-id", settings.TENANT_ID)
    user = db.query(UserORM).filter_by(email=str(payload.email).lower()).first()
    membership = db.query(MembershipORM).filter_by(tenant_id=tenant_id, user_id=user.id).first() if user else None
    if not user or not membership or membership.role not in {"owner", "staff", "member"}:
        raise HTTPException(status_code=401, detail="Email or password is incorrect.")
    valid, upgraded_hash = verify_password(payload.password, user.password_hash)
    if not valid:
        raise HTTPException(status_code=401, detail="Email or password is incorrect.")
    if upgraded_hash:
        user.password_hash = upgraded_hash
    token, csrf, _session = create_auth_session(db, tenant_id=tenant_id, user_id=user.id)
    db.commit()
    _set_browser_cookies(response, token, csrf)
    return {"authenticated": True, "tenant_id": tenant_id, "email": user.email, "role": membership.role}


@router.get("/me")
def me(request: Request, _seller: dict = Depends(require_seller_access),
       db: Session = Depends(get_db)) -> dict:
    seller = request.state.seller
    if seller["auth_type"] != "session":
        return {"authenticated": True, "tenant_id": seller["tenant_id"], "role": seller["role"]}
    user = db.query(UserORM).filter_by(id=seller["user_id"]).first()
    tenant = db.query(TenantORM).filter_by(id=seller["tenant_id"]).first()
    return {"authenticated": True, "tenant_id": seller["tenant_id"], "email": user.email if user else None,
            "store_name": tenant.name if tenant else None, "role": seller["role"]}


@router.post("/logout")
def logout(request: Request, response: Response, seller_session: str | None = Cookie(default=None, alias="seller_session"),
           _seller: dict = Depends(require_seller_access), db: Session = Depends(get_db)) -> dict[str, bool]:
    if seller_session:
        from core.security import _digest
        session = db.query(AuthSessionORM).filter_by(token_hash=_digest(seller_session)).first()
        if session and session.revoked_at is None:
            session.revoked_at = utcnow()
            db.commit()
    for name in ("seller_session", "seller_csrf"):
        response.delete_cookie(name, path="/", secure=settings.APP_ENV == "production", samesite="strict")
    return {"authenticated": False}


# Compatibility bridge for API-key clients during migration. Browser login uses
# /login and does not receive an API credential.
@router.post("/session")
def create_legacy_seller_session(payload: LegacySessionLogin, request: Request, response: Response,
                                 db: Session = Depends(get_db)) -> dict[str, bool]:
    tenant_id = request.headers.get("x-tenant-id", settings.TENANT_ID)
    if not authenticate_tenant(db, tenant_id, payload.token):
        raise HTTPException(status_code=401, detail="Seller authentication required.")
    response.set_cookie("seller_session", payload.token, httponly=True,
                        secure=settings.APP_ENV == "production", samesite="strict",
                        max_age=45 * 60, path="/")
    return {"authenticated": True}


@router.get("/session")
def seller_session_status(_seller: dict = Depends(require_seller_access)) -> dict[str, bool]:
    return {"authenticated": True}


@router.delete("/session")
def delete_legacy_session(response: Response) -> dict[str, bool]:
    for name in ("seller_session", "seller_csrf"):
        response.delete_cookie(name, path="/", httponly=name == "seller_session",
                               secure=settings.APP_ENV == "production", samesite="strict")
    return {"authenticated": False}
