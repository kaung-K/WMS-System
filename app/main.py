"""
WMS Backend — FastAPI Application Entry Point.

Registers all routers, exception handlers, CORS middleware,
and creates database tables on startup.
"""

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.core.database import engine, Base
from app.core.exceptions import WMSError, wms_exception_handler

# Import all models so they are registered with Base.metadata
import app.models  # noqa: F401

from app.routers.inventory import router as inventory_router
from app.routers.sales import router as sales_router
from app.routers.purchase import router as purchase_router
from app.routers.warehouse import router as warehouse_router
from app.routers.receipt import router as receipt_router
from app.routers.reorder import router as reorder_router
from app.routers.analytics import router as analytics_router
from app.routers.inventory_health import router as inventory_health_router
from app.routers.demand_analysis import router as demand_analysis_router

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Startup: create all tables. Shutdown: dispose engine."""
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    logger.info("Database tables created.")
    yield
    await engine.dispose()
    logger.info("Database engine disposed.")


app = FastAPI(
    title="OptiWare WMS",
    description="Production-grade Warehouse Management System API",
    version="2.0.0",
    lifespan=lifespan,
)

# ── Middleware ────────────────────────────────────────────────────────
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# ── Exception handlers ───────────────────────────────────────────────
app.add_exception_handler(WMSError, wms_exception_handler)

# ── Routers ──────────────────────────────────────────────────────────
app.include_router(warehouse_router)
app.include_router(inventory_router)
app.include_router(sales_router)
app.include_router(purchase_router)
app.include_router(receipt_router)
app.include_router(reorder_router)
app.include_router(analytics_router)
app.include_router(inventory_health_router)
app.include_router(demand_analysis_router)


@app.get("/")
async def root():
    return {"service": "OptiWare WMS", "version": "2.0.0", "status": "running"}
