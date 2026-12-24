"""Rename a tenant, carrying all of its data across.

tenant_id is a foreign key on 23 tables, so a rename is a migration rather than
an UPDATE. Two things make it more than a bulk rewrite:

1.  db/pii.py derives customer_id_hash as an HMAC over "{tenant_id}:{value}".
    Every stored hash is therefore wrong the moment the tenant id changes, and
    lookups by customer - orders for a customer, the conversation a message
    belongs to - stop matching. The encrypted customer_id column is NOT
    tenant-keyed, so each hash is recomputed from the decrypted value.

2.  SQLite would cascade the child rows away when the old tenants row is
    deleted. Foreign keys are therefore disabled for the rewrite, inside one
    transaction.

Sessions for the tenant are deleted: they are bound to the old identity, and
anyone holding one should sign in again.

    python scripts/rename_tenant.py kashmir-artisans admin
    python scripts/rename_tenant.py kashmir-artisans admin --slug admin --name "SellerPilot Demo Store"
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import text  # noqa: E402

from core.config import settings  # noqa: E402
from db.base import SessionLocal, engine  # noqa: E402
from db.conversation_models import ConversationORM, CustomerConsentORM, OrderORM  # noqa: E402
from db.pii import customer_lookup_hash  # noqa: E402
from db.tenant_scope import current_tenant_id  # noqa: E402

# Every model carrying customer_id_hash, with the encrypted column it is
# derived from. Miss one and its lookups break silently after the rename.
HASHED_MODELS = (ConversationORM, OrderORM, CustomerConsentORM)


def tables_with_tenant_id() -> list[str]:
    with engine.connect() as conn:
        names = [
            row[0]
            for row in conn.execute(
                text("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")
            )
        ]
        out = []
        for name in names:
            cols = [r[1] for r in conn.execute(text(f'PRAGMA table_info("{name}")'))]
            if "tenant_id" in cols:
                out.append(name)
    return sorted(out)


def rename(old: str, new: str, slug: str | None, name: str | None) -> int:
    if engine.dialect.name != "sqlite":
        print("This script only knows how to do the SQLite rewrite.")
        return 2
    if old == new:
        print("Old and new tenant ids are the same; nothing to do.")
        return 0

    with engine.connect() as conn:
        exists = conn.execute(text("SELECT 1 FROM tenants WHERE id = :i"), {"i": old}).first()
        clash = conn.execute(text("SELECT 1 FROM tenants WHERE id = :i"), {"i": new}).first()
    if not exists:
        print(f"No tenant '{old}'.")
        return 1
    if clash:
        print(f"Tenant '{new}' already exists; pick another id or remove it first.")
        return 1

    if not settings.PII_ENCRYPTION_KEY:
        print(
            "PII_ENCRYPTION_KEY is not set. Without it the stored customer ids cannot be\n"
            "read back, so the tenant-salted hashes cannot be recomputed. Set it and retry."
        )
        return 2

    # 1. Read the plaintext customer ids BEFORE the rename, while the rows are
    #    still reachable under the old tenant scope.
    scope = current_tenant_id.set(old)
    plaintext: dict[tuple[str, int], str] = {}
    with SessionLocal() as db:
        for model in HASHED_MODELS:
            for row in db.query(model).filter(model.tenant_id == old).all():
                if row.customer_id:
                    plaintext[(model.__tablename__, row.id)] = row.customer_id
    current_tenant_id.reset(scope)
    print(f"Read {len(plaintext)} customer id(s) that need re-hashing.")

    # 2. Rewrite every tenant_id in one transaction, with cascades disabled so
    #    deleting the old tenants row cannot take the children with it.
    tables = tables_with_tenant_id()
    moved: dict[str, int] = {}
    raw = engine.raw_connection()
    try:
        cur = raw.cursor()
        cur.execute("PRAGMA foreign_keys=OFF")
        cur.execute("BEGIN")
        cur.execute("UPDATE tenants SET id=? WHERE id=?", (new, old))
        if slug:
            cur.execute("UPDATE tenants SET slug=? WHERE id=?", (slug, new))
        if name:
            cur.execute("UPDATE tenants SET name=? WHERE id=?", (name, new))
        for table in tables:
            cur.execute(f'UPDATE "{table}" SET tenant_id=? WHERE tenant_id=?', (new, old))
            if cur.rowcount:
                moved[table] = cur.rowcount
        cur.execute('DELETE FROM auth_sessions WHERE tenant_id=?', (new,))
        sessions_cleared = cur.rowcount
        raw.commit()
    except Exception:
        raw.rollback()
        raise
    finally:
        raw.close()

    # 3. Recompute the hashes under the new identity.
    scope = current_tenant_id.set(new)
    rehashed = 0
    with SessionLocal() as db:
        for model in HASHED_MODELS:
            for row in db.query(model).filter(model.tenant_id == new).all():
                value = plaintext.get((model.__tablename__, row.id))
                if value:
                    row.customer_id_hash = customer_lookup_hash(value, new)
                    rehashed += 1
        db.commit()
    current_tenant_id.reset(scope)

    print(f"Renamed '{old}' -> '{new}'")
    for table, count in sorted(moved.items()):
        print(f"    {table:<30} {count}")
    print(f"    {'(hashes recomputed)':<30} {rehashed}")
    print(f"    {'(sessions cleared)':<30} {sessions_cleared}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("old_id")
    parser.add_argument("new_id")
    parser.add_argument("--slug", help="Also set the tenant's slug.")
    parser.add_argument("--name", help="Also set the tenant's display name.")
    args = parser.parse_args()
    return rename(args.old_id, args.new_id, args.slug, args.name)


if __name__ == "__main__":
    raise SystemExit(main())
