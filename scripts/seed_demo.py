"""Demo tenant provisioning script for SellerPilot AI.

Enforces Rule 1:
- A tenant's catalog is exactly its active rows in its own products table.
- Demo/sample products exist ONLY in an explicitly created demo tenant via this separate script.
- Demo products never load automatically and are never visible to any real tenant or in production.

Usage:
    python scripts/seed_demo.py
    python scripts/seed_demo.py --walkthrough
"""
import sys
from pathlib import Path

# Ensure repository root is on sys.path
root_dir = Path(__file__).resolve().parent.parent
if str(root_dir) not in sys.path:
    sys.path.insert(0, str(root_dir))

from scripts.seed_demo_tenant import DEMO_TENANT_ID, main, seed_demo_tenant

__all__ = ["DEMO_TENANT_ID", "seed_demo_tenant", "main"]

if __name__ == "__main__":
    main()
