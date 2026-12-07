"""Standalone process for persisted async work and periodic agents."""

import asyncio
import logging
from types import SimpleNamespace

from agents.content.agent import ContentAgent
from agents.inventory.service import SQLiteInventoryService
from api.agent_scheduler import agent_scheduler
from api.meta_worker import outbox_worker
from api.routes_orders import order_expiry_scheduler
from api.webhook_worker import webhook_worker_loop
from core.config import settings
from core.logging_redactor import PiiRedactingJsonFormatter
from core.mocks import MockInventoryService
from db.base import init_db, engine
from orchestrator.graph import SellerPilotOrchestrator


async def run() -> None:
    if settings.APP_ENV in ("production", "staging"):
        settings.validate_production()
        if engine.dialect.name != "postgresql":
            raise RuntimeError(f"{settings.APP_ENV.capitalize()} worker requires PostgreSQL.")
    await asyncio.to_thread(init_db)
    inventory = MockInventoryService() if settings.USE_MOCKS else SQLiteInventoryService()
    content = ContentAgent()
    app = SimpleNamespace(
        state=SimpleNamespace(
            inventory_service=inventory,
            content_service=content,
            orchestrator=SellerPilotOrchestrator(inventory=inventory, content=content),
        )
    )
    await asyncio.gather(
        outbox_worker(app),
        agent_scheduler(app),
        order_expiry_scheduler(),
        webhook_worker_loop(app),
    )


if __name__ == "__main__":
    handler = logging.StreamHandler()
    handler.setFormatter(PiiRedactingJsonFormatter())
    logging.basicConfig(level=logging.INFO, handlers=[handler], force=True)
    asyncio.run(run())
