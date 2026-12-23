from fastapi import APIRouter, Request

from app.config import settings
from app.templating import render

router = APIRouter()


@router.get("/")
async def dashboard(request: Request):
    return render(
        request,
        "dashboard.html",
        allowed_models=settings.allowed_models,
        default_model=settings.ANTHROPIC_MODEL,
    )


@router.get("/howto")
async def howto(request: Request):
    return render(request, "howto.html")
