import asyncio
from sqlalchemy import select
from app.core.database import async_session_factory
from app.models.bundle import Bundle, BundleItem


async def create_bundle():
    async with async_session_factory() as db:
        bundle = Bundle(
            bundle_name="Starter Pack",
            bundle_price=100.00,
            is_active=True,
        )
        db.add(bundle)
        await db.flush()  # get bundle.id

        # Replace product_id with real product IDs in your DB
        db.add_all([
            BundleItem(
                bundle_id=bundle.id,
                product_id=1,
                quantity=2,
            ),
            BundleItem(
                bundle_id=bundle.id,
                product_id=2,
                quantity=1,
            )
        ])

        await db.commit()
        print("Bundle created with ID:", bundle.id)


if __name__ == "__main__":
    asyncio.run(create_bundle())