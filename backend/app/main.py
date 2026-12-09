from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.v1.router import api_router
from app.core.config import get_settings
from app.db.session import SessionLocal
from app.seed.seeder import seed_plant_data

settings = get_settings()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    with SessionLocal() as db:
        seed_plant_data(db)
    yield


app = FastAPI(
    title="SmartPlant AI API",
    version="0.1.0",
    description=(
        "Advisory-only agentic manufacturing operations backend (synthetic demo). "
        "Connects Utilities, Energy, Workforce, and EHS into one unified case and recovery workflow."
    ),
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origin_list,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(api_router, prefix="/api/v1")
