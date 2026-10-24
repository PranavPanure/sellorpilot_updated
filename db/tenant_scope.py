"""Request-scoped tenant context enforced by SQLAlchemy on ORM reads and writes."""
from contextvars import ContextVar
from sqlalchemy import event, String, text
from sqlalchemy.orm import Session, with_loader_criteria
from sqlalchemy.orm import Mapped, mapped_column

current_tenant_id: ContextVar[str] = ContextVar("sellerpilot_tenant_id", default="default")


class TenantScopedMixin:
    tenant_id: Mapped[str] = mapped_column(String(64), index=True, nullable=False,
        default=lambda: current_tenant_id.get(), server_default=text("'default'"))


@event.listens_for(Session, "do_orm_execute")
def _scope_orm_reads(execute_state) -> None:
    if execute_state.is_select or execute_state.is_update or execute_state.is_delete:
        tenant_id = current_tenant_id.get()
        if tenant_id == "*":
            return
        execute_state.statement = execute_state.statement.options(
            with_loader_criteria(TenantScopedMixin, lambda model: model.tenant_id == tenant_id,
                                 include_aliases=True)
        )


@event.listens_for(Session, "before_flush")
def _validate_tenant_writes(session: Session, _flush_context, _instances) -> None:
    tenant_id = current_tenant_id.get()
    for item in (*session.new, *session.dirty):
        if isinstance(item, TenantScopedMixin):
            existing = getattr(item, "tenant_id", None)
            if existing not in (None, tenant_id):
                raise ValueError("Tenant-scoped data cannot be written across tenant boundaries.")
            item.tenant_id = tenant_id
            if hasattr(item, "customer_id_hash") and getattr(item, "customer_id", None):
                from db.pii import customer_lookup_hash
                item.customer_id_hash = customer_lookup_hash(item.customer_id, tenant_id)
