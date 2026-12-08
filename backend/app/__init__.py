"""eBay Lister backend application package."""

__all__ = ["__version__", "API_PREFIX"]

__version__ = "0.1.0"

#: Versioned API mount point. All application routers live under this prefix.
API_PREFIX = "/api/v1"
