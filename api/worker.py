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


logger = logging.getLogger("sellerpilot.worker")


async def run() -> None:
    # This process always runs the schedulers; RUN_BACKGROUND_WORKERS only gates the
    # copies embedded in the API process. Both compose files set it false for every
    # service, so warn when a local run would schedule the same jobs twice.
    if settings.RUN_BACKGROUND_WORKERS:
        logger.warning(
            "RUN_BACKGROUND_WORKERS is true: if the API process is also running, "
            "outbox/agent/expiry/webhook jobs are scheduled twice. Set it to false "
            "for the API when running this worker separately."
        )
    logger.info("Standalone worker starting: outbox, agent scheduler, order expiry, webhook loop.")
    if settings.APP_ENV in ("production", "staging"):
        settings.validate_production()
        if engine.dialect.name != "postgresql":
            raise RuntimeError(f"{settings.APP_ENV.capitalize()} worker requires PostgreSQL.")
    init_db()
    inventory = MockInventoryService() if settings.USE_MOCKS else SQLiteInventoryService()
    app = SimpleNamespace(state=SimpleNamespace(orchestrator=SellerPilotOrchestrator(
        inventory=inventory, content=ContentAgent())))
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
