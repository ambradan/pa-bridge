from __future__ import annotations

from .base import Connector, run_connector
from .cassetto_browser import CassettoBrowserConnector
from .cassetto_http import CassettoHttpConnector
from .catasto import CatastoConnector
from .documenti_http import DocumentiHttpConnector
from .vies import ViesConnector

REGISTRY: dict[str, type[Connector]] = {
    c.name: c for c in (ViesConnector, CatastoConnector, CassettoHttpConnector, CassettoBrowserConnector, DocumentiHttpConnector)
}

__all__ = ["REGISTRY", "Connector", "run_connector"]
