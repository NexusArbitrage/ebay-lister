"""ORM models — every mapped table (PLAN.md §3 plus the later phases' audit tables).

Importing this package registers every model on ``Base.metadata``; Alembic and
``Base.metadata.create_all`` therefore see the complete schema. The table count is asserted in
``tests/test_schema.py`` against :data:`app.db.models.MODEL_TABLES`.
"""

from app.models.ai import AiGeneration, AiIdentification, AiModelLookup, PromptTemplate
from app.models.dispatch import DispatchUnit
from app.models.ebay import (
    EbayCategory,
    EbayCategoryAspect,
    EbayCategoryCondition,
    EbayNotification,
    EbayPolicy,
    InventorySyncRun,
    ListingSyncChange,
    ProductListing,
)
from app.models.finance import (
    EbayFinanceSyncRun,
    EbayFinanceTransaction,
    EbayPayout,
    EbayTransactionFee,
)
from app.models.ingestion import IngestionRun
from app.models.photo import Photo
from app.models.product import Product, ProductStatusHistory
from app.models.publish import PublishItem, PublishRun
from app.models.settings import AppSetting
from app.models.sku import Sku, SkuBatch, SkuSequence
from app.models.vinted import (
    VintedAccount,
    VintedEvent,
    VintedInvoice,
    VintedListing,
    VintedOrder,
    VintedOrderItem,
    VintedPayout,
    VintedPayoutAdjustment,
    VintedSyncRun,
)
from app.models.xero import XeroConnection, XeroDocument

__all__ = [
    "AiGeneration",
    "AiIdentification",
    "AiModelLookup",
    "AppSetting",
    "DispatchUnit",
    "EbayCategory",
    "EbayCategoryAspect",
    "EbayCategoryCondition",
    "EbayFinanceSyncRun",
    "EbayFinanceTransaction",
    "EbayNotification",
    "EbayPayout",
    "EbayPolicy",
    "EbayTransactionFee",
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
    "VintedAccount",
    "VintedEvent",
    "VintedInvoice",
    "VintedListing",
    "VintedOrder",
    "VintedOrderItem",
    "VintedPayout",
    "VintedPayoutAdjustment",
    "VintedSyncRun",
    "XeroConnection",
    "XeroDocument",
]
