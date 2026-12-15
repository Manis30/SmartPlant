from fastapi import APIRouter

from app.api.v1 import auth, cases, config_copilot, domains, ehs_assurance, integrations, maintenance_optimization, operations, optimization, replay, staffing_optimization, v2_endpoints

api_router = APIRouter()
api_router.include_router(auth.router, tags=["auth"])
api_router.include_router(operations.router, tags=["operations"])
api_router.include_router(cases.router, tags=["cases"])
api_router.include_router(domains.router, tags=["domains"])
api_router.include_router(ehs_assurance.router, tags=["ehs"])
api_router.include_router(replay.router, tags=["replay"])
api_router.include_router(config_copilot.router, tags=["config-copilot"])
api_router.include_router(integrations.router, tags=["integrations"])
api_router.include_router(optimization.router, tags=["optimization"])
api_router.include_router(staffing_optimization.router, tags=["optimization"])
api_router.include_router(maintenance_optimization.router, tags=["optimization"])
api_router.include_router(v2_endpoints.router, tags=["v2-operations"])
