"""Model registry.

Importing this module guarantees that ``Base.metadata`` contains every mapped table.
Alembic's ``env.py`` imports it before reading ``target_metadata``.
"""

from app.db.base import Base
from app.models.ai import AiGeneration, AiIdentification, AiModelLookup, PromptTemplate
from app.models.backup import BackupRun
from app.models.dispatch import DispatchUnit
from app.models.ebay import (
    EbayCategory,
    EbayCategoryAspect,
    EbayCategoryCondition,
    EbayCategorySuggestion,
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
    AiIdentification.__tablename__,
    AiModelLookup.__tablename__,
    PromptTemplate.__tablename__,
    PublishRun.__tablename__,
    PublishItem.__tablename__,
    EbayPolicy.__tablename__,
    EbayCategory.__tablename__,
    EbayCategoryAspect.__tablename__,
    EbayCategoryCondition.__tablename__,
    EbayCategorySuggestion.__tablename__,
    ProductListing.__tablename__,
    EbayNotification.__tablename__,
    AppSetting.__tablename__,
    DispatchUnit.__tablename__,
    InventorySyncRun.__tablename__,
    ListingSyncChange.__tablename__,
    EbayPayout.__tablename__,
    EbayFinanceTransaction.__tablename__,
    EbayTransactionFee.__tablename__,
    EbayFinanceSyncRun.__tablename__,
    BackupRun.__tablename__,
    XeroConnection.__tablename__,
    XeroDocument.__tablename__,
    VintedAccount.__tablename__,
    VintedOrder.__tablename__,
    VintedOrderItem.__tablename__,
    VintedEvent.__tablename__,
    VintedSyncRun.__tablename__,
    VintedInvoice.__tablename__,
    VintedPayout.__tablename__,
    VintedPayoutAdjustment.__tablename__,
    VintedListing.__tablename__,
)

__all__ = [
    "AiGeneration",
    "AiIdentification",
    "AiModelLookup",
    "AppSetting",
    "BackupRun",
    "Base",
    "DispatchUnit",
    "EbayCategory",
    "EbayCategoryAspect",
    "EbayCategoryCondition",
    "EbayCategorySuggestion",
    "EbayFinanceSyncRun",
    "EbayFinanceTransaction",
    "EbayNotification",
    "EbayPayout",
    "EbayPolicy",
    "EbayTransactionFee",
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
