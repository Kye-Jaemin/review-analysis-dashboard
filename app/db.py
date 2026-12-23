from typing import AsyncIterator

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase

from app.config import settings


class Base(DeclarativeBase):
    pass


engine = create_async_engine(
    settings.database_url,
    echo=False,
    future=True,
    pool_pre_ping=True,
)

AsyncSessionLocal = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)


async def get_session() -> AsyncIterator[AsyncSession]:
    async with AsyncSessionLocal() as session:
        yield session


async def init_db() -> None:
    from app.models import (  # noqa: F401
        analysis,
        auto_category,
        category,
        category_reason_card,
        competitive_card,
        competitive_v2_card,
        competitive_v3_card,
        investigation,
        review,
        source,
        theme_snapshot,
        vendor_category,
        vendor_category_alias,
        vendor_reason_card,
    )

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
