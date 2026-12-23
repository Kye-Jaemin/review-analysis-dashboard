from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.db import get_session
from app.models.category import Category
from app.models import CategoryReasonCard
from app.services.category_reviews import (
    card_to_result,
    delete_reason_card,
    extract_category_reasons,
    list_category_reviews,
    list_reason_cards,
    save_reason_card,
)
from app.templating import render

router = APIRouter()


class CategoryIn(BaseModel):
    name: str
    description: str = ""
    parent_id: Optional[int] = None


class CategoryPatch(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None
    parent_id: Optional[int] = None


async def _compute_path(session: AsyncSession, cat: Category) -> str:
    parts = [cat.name]
    cur = cat
    while cur.parent_id is not None:
        cur = await session.get(Category, cur.parent_id)
        if cur is None:
            break
        parts.append(cur.name)
    return " > ".join(reversed(parts))


async def _refresh_subtree_paths(session: AsyncSession, node_id: int) -> None:
    node = await session.get(Category, node_id)
    if node is None:
        return
    node.path = await _compute_path(session, node)
    result = await session.execute(select(Category).where(Category.parent_id == node_id))
    for child in result.scalars().all():
        await _refresh_subtree_paths(session, child.id)


def _build_tree(rows):
    by_id = {r.id: {"id": r.id, "name": r.name, "description": r.description, "path": r.path, "parent_id": r.parent_id, "children": []} for r in rows}
    roots = []
    for r in rows:
        node = by_id[r.id]
        if r.parent_id and r.parent_id in by_id:
            by_id[r.parent_id]["children"].append(node)
        else:
            roots.append(node)
    return roots


@router.get("/categories")
async def categories_page(request: Request, session: AsyncSession = Depends(get_session)):
    result = await session.execute(select(Category).order_by(Category.path))
    rows = result.scalars().all()
    tree = _build_tree(rows)
    return render(request, "categories.html", tree=tree)


@router.get("/api/categories")
async def categories_api(session: AsyncSession = Depends(get_session)):
    result = await session.execute(select(Category).order_by(Category.path))
    rows = result.scalars().all()
    return {"tree": _build_tree(rows)}


@router.post("/categories")
async def create_category(payload: CategoryIn, session: AsyncSession = Depends(get_session)):
    cat = Category(name=payload.name.strip(), description=payload.description or "", parent_id=payload.parent_id)
    session.add(cat)
    await session.flush()
    cat.path = await _compute_path(session, cat)
    await session.commit()
    return {"id": cat.id, "path": cat.path}


@router.patch("/categories/{cat_id}")
async def update_category(cat_id: int, payload: CategoryPatch, session: AsyncSession = Depends(get_session)):
    cat = await session.get(Category, cat_id)
    if cat is None:
        raise HTTPException(404, "category not found")
    if payload.name is not None:
        cat.name = payload.name.strip()
    if payload.description is not None:
        cat.description = payload.description
    if payload.parent_id is not None:
        if payload.parent_id == cat_id:
            raise HTTPException(400, "cannot set self as parent")
        cat.parent_id = payload.parent_id
    await session.flush()
    await _refresh_subtree_paths(session, cat.id)
    await session.commit()
    return {"id": cat.id, "path": cat.path}


@router.delete("/categories/{cat_id}")
async def delete_category(cat_id: int, session: AsyncSession = Depends(get_session)):
    cat = await session.get(Category, cat_id)
    if cat is None:
        raise HTTPException(404, "category not found")
    await session.delete(cat)
    await session.commit()
    return {"ok": True}


# ----------------------------------------------------------------------------
# Drill-down: the reviews behind a category, and why they feel that way
# ----------------------------------------------------------------------------


@router.get("/api/categories/{cat_id}/reviews")
async def category_reviews(
    cat_id: int,
    investigation_id: Optional[int] = None,
    sentiment: List[str] = Query(default_factory=list),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    session: AsyncSession = Depends(get_session),
):
    """Reviews classified into this manual category. Pass the active
    card's investigation_id so the list matches the dashboard's counts
    (which are per-card); `sentiment` may repeat to select several bands."""
    data = await list_category_reviews(
        session,
        category_id=cat_id,
        investigation_id=investigation_id,
        sentiments=[s for s in sentiment if s],
        limit=limit,
        offset=offset,
    )
    if data is None:
        raise HTTPException(404, "category not found")
    return data


class CategoryReasonsBody(BaseModel):
    band: str = Field(..., pattern="^(positive|negative)$")
    investigation_id: Optional[int] = None
    model: Optional[str] = None
    force: bool = False


@router.post("/api/categories/{cat_id}/reasons")
async def category_reasons(
    cat_id: int,
    body: CategoryReasonsBody,
    request: Request,
    session: AsyncSession = Depends(get_session),
):
    """LLM extraction of what people like / dislike within this category."""
    try:
        data = await extract_category_reasons(
            session,
            category_id=cat_id,
            investigation_id=body.investigation_id,
            band=body.band,
            summary_lang=getattr(request.state, "lang", "en"),
            model=body.model,
            force=body.force,
        )
    except RuntimeError as e:
        raise HTTPException(503, str(e))
    except Exception as e:  # noqa: BLE001 — LLM/JSON failures surface as a message
        raise HTTPException(502, f"reason extraction failed: {e}")
    if data is None:
        raise HTTPException(404, "category not found")
    return data


# Saved reason cards. Plain DB reads/writes — no LLM, so not gated.


@router.get("/api/category-reason-cards")
async def category_reason_cards(
    investigation_id: Optional[int] = None,
    category_id: Optional[int] = None,
    session: AsyncSession = Depends(get_session),
):
    return {
        "cards": await list_reason_cards(
            session, investigation_id=investigation_id, category_id=category_id
        )
    }


@router.get("/api/category-reason-cards/{card_id}")
async def category_reason_card(card_id: int, session: AsyncSession = Depends(get_session)):
    card = await session.get(CategoryReasonCard, card_id)
    if card is None:
        raise HTTPException(404, "card not found")
    return card_to_result(card)


class SaveCategoryReasonCardBody(BaseModel):
    category_id: int
    investigation_id: Optional[int] = None
    band: str = Field(..., pattern="^(positive|negative)$")
    # The blob the client got back from POST /api/categories/{id}/reasons.
    result: dict


@router.post("/api/category-reason-cards")
async def save_category_reason_card(
    body: SaveCategoryReasonCardBody, session: AsyncSession = Depends(get_session)
):
    try:
        card = await save_reason_card(
            session,
            category_id=body.category_id,
            investigation_id=body.investigation_id,
            band=body.band,
            result=body.result,
        )
    except ValueError as e:
        raise HTTPException(422, str(e))
    if card is None:
        raise HTTPException(404, "category or card not found")
    return card_to_result(card)


@router.delete("/api/category-reason-cards/{card_id}")
async def delete_category_reason_card(card_id: int, session: AsyncSession = Depends(get_session)):
    if not await delete_reason_card(session, card_id):
        raise HTTPException(404, "card not found")
    return {"ok": True}
