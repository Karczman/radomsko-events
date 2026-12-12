"""Cienka nakładka na parser JSON-LD: lista adresów listingów (biletyna, ebilet) z jedną nazwą źródła."""

from __future__ import annotations

import logging

from core.models import RawEvent
from sources.base import Fetcher, Source
from sources.jsonld import parse_jsonld_html

log = logging.getLogger(__name__)


class JsonLdListingSource(Source):
    def __init__(self, name: str, urls: list[str]):
        self.name = name
        self.urls = urls

    def fetch(self, fetcher: Fetcher) -> list[RawEvent]:
        """Każdy adres osobno: zepsuta albo zatruta strona nie odrzuca pozostałych. Gdy zawiodą wszystkie,
        błąd idzie dalej, żeby zadziałał bezpiecznik (cache) i status źródła."""
        events: list[RawEvent] = []
        errors: list[Exception] = []
        for url in self.urls:
            try:
                events += parse_jsonld_html(fetcher.get(url).text, self.name)
            except Exception as exc:  # noqa: BLE001 - izolacja pojedynczego adresu
                log.warning("%s: pominięto %s (%s: %s)", self.name, url, type(exc).__name__, str(exc)[:200])
                errors.append(exc)
        if errors and len(errors) == len(self.urls):
            raise errors[-1]
        return events
