"""Model registry.

Importing this module guarantees that ``Base.metadata`` contains all 18 tables.
Alembic's ``env.py`` imports it before reading ``target_metadata``.
"""

from app.db.base import Base
from app.models.ai import AiGeneration, PromptTemplate
from app.models.dispatch import DispatchUnit
from app.models.ebay import (
    EbayCategory,
    EbayCategoryAspect,
    EbayCategorySuggestion,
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

#: Every mapped table name, in a stable order (handy for tests and health output).
MODEL_TABLES: tuple[str, ...] = (
    SkuSequence.__tablename__,
    SkuBatch.__tablename__,
    Sku.__tablename__,
    Product.__tablename__,
    ProductStatusHistory.__tablename__,
    Photo.__tablename__,
    IngestionRun.__tablename__,
    AiGeneration.__tablename__,
    PromptTemplate.__tablename__,
    PublishRun.__tablename__,
    PublishItem.__tablename__,
    EbayPolicy.__tablename__,
    EbayCategory.__tablename__,
    EbayCategoryAspect.__tablename__,
    EbayCategorySuggestion.__tablename__,
    ProductListing.__tablename__,
    EbayNotification.__tablename__,
    AppSetting.__tablename__,
    DispatchUnit.__tablename__,
    InventorySyncRun.__tablename__,
    ListingSyncChange.__tablename__,
)

__all__ = [
    "AiGeneration",
    "AppSetting",
    "Base",
    "DispatchUnit",
    "EbayCategory",
    "EbayCategoryAspect",
    "EbayCategorySuggestion",
    "EbayNotification",
    "EbayPolicy",
    "IngestionRun",
    "InventorySyncRun",
    "ListingSyncChange",
    "MODEL_TABLES",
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
