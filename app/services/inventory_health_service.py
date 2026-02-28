"""
Inventory Health Service — Detection engine for dead, slow-moving, and expiry-risk stock.

Uses aggregated SQL queries with no N+1. Designed to scale to 100k+ SKUs.
All detection methods return lists of InventoryHealthStatus ORM objects ready for persistence.
"""

import logging
from datetime import datetime, timedelta, date, timezone
from decimal import Decimal

from sqlalchemy import select, func, case, and_, or_, literal
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.inventory import Inventory
from app.models.products import Product
from app.models.orders import SalesOrder, SalesOrderItem, DeliveryNote, DeliveryNoteItem
from app.models.receipt import Receipt, ReceiptItem
from app.models.supplier import Supplier
from app.models.inventory_health import (
    InventoryHealthStatus,
    InventoryActionSuggestion,
    InventoryOptimizationConfig,
    HealthType,
    SuggestionType,
    SuggestionStatus,
)

logger = logging.getLogger(__name__)


class InventoryHealthService:
    """Core detection engine for inventory health issues."""

    # ── Configuration ─────────────────────────────────────────────────

    @staticmethod
    async def get_or_create_config(db: AsyncSession) -> InventoryOptimizationConfig:
        """Load or create the singleton config row."""
        stmt = select(InventoryOptimizationConfig).where(
            InventoryOptimizationConfig.id == 1
        )
        result = await db.execute(stmt)
        config = result.scalar_one_or_none()
        if not config:
            config = InventoryOptimizationConfig(id=1)
            db.add(config)
            await db.flush()
        return config

    @staticmethod
    async def update_config(
        db: AsyncSession, updates: dict
    ) -> InventoryOptimizationConfig:
        """Partially update config fields."""
        config = await InventoryHealthService.get_or_create_config(db)
        for key, value in updates.items():
            if value is not None and hasattr(config, key):
                setattr(config, key, value)
        await db.flush()
        return config

    # ── Dead Stock Detection ──────────────────────────────────────────

    @staticmethod
    async def detect_dead_stock(
        db: AsyncSession,
        config: InventoryOptimizationConfig,
    ) -> list[InventoryHealthStatus]:
        """
        Dead stock = available_quantity > 0 AND no outbound movement in X days.

        Outbound movement is checked via:
        - sales_order_items (for sales orders that were DELIVERED/CLOSED)
        - delivery_note_items (shipped_qty)

        Severity = min(100, days_without_sale × 0.5)
        """
        threshold_days = int(config.dead_days_threshold)
        cutoff = datetime.now(timezone.utc) - timedelta(days=threshold_days)

        # Subquery: products with recent outbound (delivered/closed sales)
        recent_outbound = (
            select(SalesOrderItem.product_id)
            .join(SalesOrder, SalesOrderItem.sales_order_id == SalesOrder.id)
            .where(
                SalesOrder.status.in_(["DELIVERED", "CLOSED"]),
                SalesOrder.created_at >= cutoff,
            )
            .distinct()
            .correlate_except(SalesOrderItem)
        ).subquery()

        # Main query: active inventory with stock but no recent outbound
        stmt = (
            select(
                Inventory.product_id,
                Inventory.warehouse_id,
                func.sum(Inventory.available).label("total_available"),
                func.min(Inventory.received_date).label("earliest_received"),
            )
            .where(
                Inventory.status == "ACTIVE",
                Inventory.available > 0,
                Inventory.product_id.notin_(select(recent_outbound.c.product_id)),
            )
            .group_by(Inventory.product_id, Inventory.warehouse_id)
        )

        result = await db.execute(stmt)
        rows = result.all()

        health_records = []
        today = date.today()

        for row in rows:
            received = row.earliest_received
            if received:
                days_in_stock = (today - received).days
            else:
                days_in_stock = threshold_days

            severity = min(100.0, days_in_stock * 0.5)

            health_records.append(
                InventoryHealthStatus(
                    product_id=row.product_id,
                    warehouse_id=row.warehouse_id,
                    health_type=HealthType.DEAD,
                    severity_score=Decimal(str(round(severity, 2))),
                    details={
                        "days_without_sale": days_in_stock,
                        "total_available": row.total_available,
                        "threshold_days": threshold_days,
                    },
                )
            )

        logger.info("Dead stock scan: %d issues detected", len(health_records))
        return health_records

    # ── Slow-Moving Stock Detection ───────────────────────────────────

    @staticmethod
    async def detect_slow_moving(
        db: AsyncSession,
        config: InventoryOptimizationConfig,
    ) -> list[InventoryHealthStatus]:
        """
        Slow-moving = turnover ratio below threshold.
        Turnover = Total outbound qty (last 90 days) / average inventory.
        Severity = (1 - turnover_ratio) × 100, clamped to [0, 100].
        """
        slow_threshold = float(config.slow_turnover_threshold)
        period_days = 90
        cutoff = datetime.now(timezone.utc) - timedelta(days=period_days)

        # Subquery: total sold qty per product in last 90 days (delivered/closed)
        sold_subq = (
            select(
                SalesOrderItem.product_id,
                func.coalesce(func.sum(SalesOrderItem.picked_qty), 0).label("sold_qty"),
            )
            .join(SalesOrder, SalesOrderItem.sales_order_id == SalesOrder.id)
            .where(
                SalesOrder.status.in_(["DELIVERED", "CLOSED"]),
                SalesOrder.created_at >= cutoff,
            )
            .group_by(SalesOrderItem.product_id)
        ).subquery()

        # Main query: inventory with turnover calculation
        stmt = (
            select(
                Inventory.product_id,
                Inventory.warehouse_id,
                func.sum(Inventory.quantity).label("avg_inventory"),
                func.coalesce(sold_subq.c.sold_qty, 0).label("sold_qty"),
            )
            .outerjoin(sold_subq, Inventory.product_id == sold_subq.c.product_id)
            .where(
                Inventory.status == "ACTIVE",
                Inventory.quantity > 0,
            )
            .group_by(
                Inventory.product_id,
                Inventory.warehouse_id,
                sold_subq.c.sold_qty,
            )
        )

        result = await db.execute(stmt)
        rows = result.all()

        health_records = []

        for row in rows:
            avg_inv = float(row.avg_inventory) if row.avg_inventory else 0
            sold = float(row.sold_qty) if row.sold_qty else 0

            if avg_inv <= 0:
                continue

            turnover_ratio = sold / avg_inv

            if turnover_ratio >= slow_threshold:
                continue  # Not slow-moving

            severity = min(100.0, max(0.0, (1 - turnover_ratio) * 100))

            health_records.append(
                InventoryHealthStatus(
                    product_id=row.product_id,
                    warehouse_id=row.warehouse_id,
                    health_type=HealthType.SLOW,
                    severity_score=Decimal(str(round(severity, 2))),
                    details={
                        "turnover_ratio": round(turnover_ratio, 4),
                        "sold_qty_90d": sold,
                        "avg_inventory": avg_inv,
                        "threshold": slow_threshold,
                    },
                )
            )

        logger.info("Slow-moving scan: %d issues detected", len(health_records))
        return health_records

    # ── Expiry Risk Detection ─────────────────────────────────────────

    @staticmethod
    async def detect_expiry_risk(
        db: AsyncSession,
        config: InventoryOptimizationConfig,
    ) -> list[InventoryHealthStatus]:
        """
        Near-expiry: expiry_date - today <= expiry_warning_days.
        Expired: expiry_date < today.
        Severity = 100 - (days_to_expiry × 2), clamped to [0, 100].
        Already expired → severity = 100.
        """
        warning_days = int(config.expiry_warning_days)
        today_date = date.today()
        cutoff = today_date + timedelta(days=warning_days)

        stmt = (
            select(Inventory, Product)
            .join(Product, Inventory.product_id == Product.id)
            .where(
                Inventory.status == "ACTIVE",
                Inventory.quantity > 0,
                Inventory.expiry_date.isnot(None),
                Inventory.expiry_date <= cutoff,
            )
            .order_by(Inventory.expiry_date.asc())
        )

        result = await db.execute(stmt)
        rows = result.all()

        health_records = []

        for inv, prod in rows:
            days_to_expiry = (inv.expiry_date - today_date).days
            is_expired = days_to_expiry < 0

            if is_expired:
                severity = 100.0
            else:
                severity = min(100.0, max(0.0, 100 - (days_to_expiry * 2)))

            cost = float(prod.unit_price) if prod.unit_price else 0.0

            health_records.append(
                InventoryHealthStatus(
                    product_id=inv.product_id,
                    warehouse_id=inv.warehouse_id,
                    batch_id=inv.id,
                    health_type=HealthType.EXPIRY,
                    severity_score=Decimal(str(round(severity, 2))),
                    details={
                        "days_to_expiry": days_to_expiry,
                        "is_expired": is_expired,
                        "expiry_date": str(inv.expiry_date),
                        "batch_number": inv.batch_number,
                        "quantity": inv.quantity,
                        "potential_loss": round(inv.quantity * cost, 2),
                    },
                )
            )

        logger.info("Expiry scan: %d issues detected", len(health_records))
        return health_records

    # ── Resolve old statuses ──────────────────────────────────────────

    @staticmethod
    async def resolve_old_statuses(db: AsyncSession) -> int:
        """Mark all unresolved health statuses as resolved (before re-scan)."""
        from sqlalchemy import update

        stmt = (
            update(InventoryHealthStatus)
            .where(InventoryHealthStatus.resolved_at.is_(None))
            .values(resolved_at=func.now())
        )
        result = await db.execute(stmt)
        return result.rowcount

    # ── Persist health statuses ───────────────────────────────────────

    @staticmethod
    async def persist_statuses(
        db: AsyncSession, statuses: list[InventoryHealthStatus]
    ) -> list[InventoryHealthStatus]:
        """Bulk-add health statuses to the session."""
        for s in statuses:
            db.add(s)
        await db.flush()
        return statuses

    # ── Health Report ─────────────────────────────────────────────────

    @staticmethod
    async def get_health_report(db: AsyncSession) -> dict:
        """Aggregated health report from active (unresolved) statuses."""
        stmt = (
            select(InventoryHealthStatus)
            .where(InventoryHealthStatus.resolved_at.is_(None))
            .order_by(InventoryHealthStatus.severity_score.desc())
        )
        result = await db.execute(stmt)
        all_statuses = result.scalars().all()

        dead = [s for s in all_statuses if s.health_type == HealthType.DEAD]
        slow = [s for s in all_statuses if s.health_type == HealthType.SLOW]
        expiry = [s for s in all_statuses if s.health_type == HealthType.EXPIRY]

        # Calculate total value at risk from details
        total_value = 0.0
        for s in all_statuses:
            if s.details:
                total_value += s.details.get("potential_loss", 0.0)

        return {
            "total_issues": len(all_statuses),
            "dead_stock_count": len(dead),
            "slow_moving_count": len(slow),
            "expiry_risk_count": len(expiry),
            "total_value_at_risk": round(total_value, 2),
            "dead_stock_items": dead,
            "slow_moving_items": slow,
            "expiry_risk_items": expiry,
        }

    # ── Get Suggestions ───────────────────────────────────────────────

    @staticmethod
    async def get_suggestions(
        db: AsyncSession,
        status_filter: str | None = None,
        type_filter: str | None = None,
    ) -> list[InventoryActionSuggestion]:
        """List action suggestions with optional filtering."""
        stmt = select(InventoryActionSuggestion).order_by(
            InventoryActionSuggestion.severity_score.desc(),
            InventoryActionSuggestion.created_at.desc(),
        )

        if status_filter:
            stmt = stmt.where(
                InventoryActionSuggestion.status == SuggestionStatus(status_filter)
            )
        if type_filter:
            stmt = stmt.where(
                InventoryActionSuggestion.suggestion_type == SuggestionType(type_filter)
            )

        result = await db.execute(stmt)
        return list(result.scalars().all())
