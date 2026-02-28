"""Reorder router — on-demand reorder check and trigger."""

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.schemas import ReorderCheckResponse
from app.services.reorder_service import ReorderService

router = APIRouter(prefix="/reorder", tags=["Automatic Reorder"])


@router.post("/check/{product_id}", response_model=ReorderCheckResponse)
async def check_reorder(product_id: int, db: AsyncSession = Depends(get_db)):
    """Check if a product needs reordering and create a PO if needed."""
    async with db.begin():
        result = await ReorderService.check_and_reorder(db, product_id)
    return result


@router.post("/check-all")
async def check_all_reorder(db: AsyncSession = Depends(get_db)):
    """Run reorder check for all products with a reorder policy."""
    async with db.begin():
        results = await ReorderService.check_all_products(db)
    return {"results": results}
