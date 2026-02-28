"""
Inventory Health Intelligence router.

Provides endpoints for health reports, action suggestions, approval workflow,
manual bundle creation, configuration management, and health scan triggers.
"""

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.schemas.inventory_health import (
    HealthReportResponse,
    HealthStatusItem,
    ActionSuggestionResponse,
    ActionSuggestionListResponse,
    ApproveRejectRequest,
    ConfigResponse,
    ConfigUpdateRequest,
    ManualBundleCreateRequest,
    ManualBundleResponse,
    ScanResultResponse,
)
from app.services.inventory_health_service import InventoryHealthService
from app.services.action_suggestion_engine import ActionSuggestionEngine

router = APIRouter(prefix="/analytics", tags=["Inventory Health Intelligence"])


# ── Health Report ─────────────────────────────────────────────────────

@router.get("/health-report", response_model=HealthReportResponse)
async def health_report(db: AsyncSession = Depends(get_db)):
    """
    Full health report: aggregated counts, value-at-risk breakdown,
    dead stock, slow-moving, and expiry-risk items.
    """
    report = await InventoryHealthService.get_health_report(db)
    return HealthReportResponse(
        total_issues=report["total_issues"],
        dead_stock_count=report["dead_stock_count"],
        slow_moving_count=report["slow_moving_count"],
        expiry_risk_count=report["expiry_risk_count"],
        total_value_at_risk=report["total_value_at_risk"],
        dead_stock_items=[
            HealthStatusItem.model_validate(s) for s in report["dead_stock_items"]
        ],
        slow_moving_items=[
            HealthStatusItem.model_validate(s) for s in report["slow_moving_items"]
        ],
        expiry_risk_items=[
            HealthStatusItem.model_validate(s) for s in report["expiry_risk_items"]
        ],
    )


# ── Action Suggestions ───────────────────────────────────────────────

@router.get("/action-suggestions", response_model=ActionSuggestionListResponse)
async def action_suggestions(
    status: str | None = Query(None, description="Filter by status: PENDING, APPROVED, REJECTED, EXECUTED"),
    suggestion_type: str | None = Query(None, description="Filter by type: DISCOUNT, BUNDLE, DISPOSAL, RETURN"),
    db: AsyncSession = Depends(get_db),
):
    """List action suggestions with optional filtering."""
    suggestions = await InventoryHealthService.get_suggestions(
        db, status_filter=status, type_filter=suggestion_type
    )
    return ActionSuggestionListResponse(
        total=len(suggestions),
        suggestions=[
            ActionSuggestionResponse.model_validate(s) for s in suggestions
        ],
    )


# ── Approve / Reject / Execute ───────────────────────────────────────

@router.post("/approve-action/{suggestion_id}", response_model=ActionSuggestionResponse)
async def approve_action(
    suggestion_id: int,
    payload: ApproveRejectRequest | None = None,
    db: AsyncSession = Depends(get_db),
):
    """Approve a suggestion — activates linked Promotion or Bundle."""
    async with db.begin():
        approved_by = payload.approved_by if payload else None
        suggestion = await ActionSuggestionEngine.approve_action(
            db, suggestion_id, approved_by
        )
    return ActionSuggestionResponse.model_validate(suggestion)


@router.post("/reject-action/{suggestion_id}", response_model=ActionSuggestionResponse)
async def reject_action(
    suggestion_id: int,
    payload: ApproveRejectRequest | None = None,
    db: AsyncSession = Depends(get_db),
):
    """Reject a suggestion."""
    async with db.begin():
        reason = payload.reason if payload else None
        suggestion = await ActionSuggestionEngine.reject_action(
            db, suggestion_id, reason
        )
    return ActionSuggestionResponse.model_validate(suggestion)


@router.post("/execute-action/{suggestion_id}", response_model=ActionSuggestionResponse)
async def execute_action(
    suggestion_id: int,
    db: AsyncSession = Depends(get_db),
):
    """Mark an approved suggestion as executed."""
    async with db.begin():
        suggestion = await ActionSuggestionEngine.execute_action(db, suggestion_id)
    return ActionSuggestionResponse.model_validate(suggestion)


# ── Trigger Health Scan ──────────────────────────────────────────────

@router.post("/run-health-scan", response_model=ScanResultResponse)
async def run_health_scan(db: AsyncSession = Depends(get_db)):
    """
    Manually trigger a full inventory health scan.
    Resolves old statuses, runs all 3 detectors, generates suggestions.
    """
    async with db.begin():
        result = await ActionSuggestionEngine.run_full_scan(db)
    return ScanResultResponse(**result)


# ── Configuration ────────────────────────────────────────────────────

@router.get("/optimization-config", response_model=ConfigResponse)
async def get_config(db: AsyncSession = Depends(get_db)):
    """Read current optimization configuration."""
    config = await InventoryHealthService.get_or_create_config(db)
    return ConfigResponse.model_validate(config)


@router.put("/optimization-config", response_model=ConfigResponse)
async def update_config(
    payload: ConfigUpdateRequest,
    db: AsyncSession = Depends(get_db),
):
    """Update optimization configuration thresholds and automation flags."""
    async with db.begin():
        config = await InventoryHealthService.update_config(
            db, payload.model_dump(exclude_unset=True)
        )
    return ConfigResponse.model_validate(config)


# ── Manual Bundle Creation ───────────────────────────────────────────

@router.post("/manual-bundle", response_model=ManualBundleResponse)
async def create_manual_bundle(
    payload: ManualBundleCreateRequest,
    db: AsyncSession = Depends(get_db),
):
    """
    Manager creates a bundle manually.
    Optionally links to an existing health suggestion.
    """
    async with db.begin():
        bundle = await ActionSuggestionEngine.create_manual_bundle(
            db,
            bundle_name=payload.bundle_name,
            bundle_price=payload.bundle_price,
            items=[item.model_dump() for item in payload.items],
            linked_suggestion_id=payload.linked_suggestion_id,
        )
    return ManualBundleResponse(
        id=bundle.id,
        bundle_name=bundle.bundle_name,
        bundle_price=float(bundle.bundle_price),
        is_active=bundle.is_active,
        linked_suggestion_id=payload.linked_suggestion_id,
        created_at=bundle.created_at,
    )
