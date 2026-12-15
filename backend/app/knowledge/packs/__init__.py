from app.knowledge.packs.eu.rules import EU_PACK_SKELETON
from app.knowledge.packs.india.rules import INDIA_PACK_SKELETON

PACK_SKELETONS = {
    "india": INDIA_PACK_SKELETON,
    "eu": EU_PACK_SKELETON,
}

__all__ = ["EU_PACK_SKELETON", "INDIA_PACK_SKELETON", "PACK_SKELETONS"]
