"""ORM models — 18 tables, matching PLAN.md §3 plus the dispatch pick list (P2).

Importing this package registers every model on ``Base.metadata``; Alembic and
``Base.metadata.create_all`` therefore see the complete schema.
"""

from app.models.ai import AiGeneration, PromptTemplate
from app.models.dispatch import DispatchUnit
from app.models.ebay import (
    EbayCategory,
    EbayCategoryAspect,
    EbayNotification,
    EbayPolicy,
    InventorySyncRun,
    ListingSyncChange,
    ProductListing,
)
from app.models.ingestion import IngestionRun
from app.models.photo import Photo
from app.models.product import Product, ProductStatusHistory
from app.models.publish import PublishItem, PublishRun
from app.models.settings import AppSetting
from app.models.sku import Sku, SkuBatch, SkuSequence

__all__ = [
    "AiGeneration",
    "AppSetting",
    "DispatchUnit",
    "EbayCategory",
    "EbayCategoryAspect",
    "EbayNotification",
    "EbayPolicy",
    "IngestionRun",
    "InventorySyncRun",
    "ListingSyncChange",
    "Photo",
    "Product",
    "ProductListing",
    "ProductStatusHistory",
    "PromptTemplate",
    "PublishItem",
    "PublishRun",
    "Sku",
    "SkuBatch",
    "SkuSequence",
]
