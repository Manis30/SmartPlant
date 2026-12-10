from fastapi import APIRouter

from app.api.v1 import auth, cases, config_copilot, domains, integrations, operations, replay

api_router = APIRouter()
api_router.include_router(auth.router, tags=["auth"])
api_router.include_router(operations.router, tags=["operations"])
api_router.include_router(cases.router, tags=["cases"])
api_router.include_router(domains.router, tags=["domains"])
api_router.include_router(replay.router, tags=["replay"])
api_router.include_router(config_copilot.router, tags=["config-copilot"])
api_router.include_router(integrations.router, tags=["integrations"])
