"""Wspólny parser JSON-LD `Event` (schema.org) dla agregatorów: biletyna, ebilet itd."""

from __future__ import annotations

import json
from collections.abc import Iterable, Iterator
from datetime import datetime

from selectolax.lexbor import LexborHTMLParser

from core.models import Category, RawEvent
from core.normalize import clean_title, clean_url
from sources.base import each_safely

_CATEGORY_BY_TYPE: dict[str, Category] = {
    "MusicEvent": "scena",
    "TheaterEvent": "scena",
    "ComedyEvent": "scena",
    "DanceEvent": "scena",
    "ScreeningEvent": "kino",
    "EducationEvent": "edukacja",
    "ExhibitionEvent": "inne",
}


def extract_jsonld(html: str) -> list:
    """Wyciąga obiekty z `<script type="application/ld+json">`; uszkodzone bloki pomija."""
    out = []
    for node in LexborHTMLParser(html).css('script[type="application/ld+json"]'):
        try:
            out.append(json.loads(node.text(strip=False)))
        except (json.JSONDecodeError, RecursionError):  # skrajnie zagnieżdżony blok = uszkodzony
            continue
    return out


MAX_DEPTH = 32          # realne JSON-LD ma kilka poziomów; głębiej to śmieci albo atak
MAX_NODES = 100_000


def _is_event(obj: dict) -> bool:
    types = obj.get("@type")
    types = [types] if isinstance(types, str) else (types if isinstance(types, list) else [])
    return any(isinstance(t, str) and t.endswith("Event") for t in types)


def _walk(root) -> Iterator[dict]:
    """Obiekty `…Event` w kolejności dokumentu. Iteracyjnie, z limitem głębokości i liczby węzłów,
    więc złośliwie zagnieżdżony JSON nie wywoła RecursionError poza izolacją rekordów."""
    stack: list[tuple[object, int]] = [(root, 0)]
    seen = 0
    while stack:
        obj, depth = stack.pop()
        seen += 1
        if depth > MAX_DEPTH or seen > MAX_NODES:
            continue
        if isinstance(obj, list):
            stack.extend((item, depth + 1) for item in reversed(obj))
        elif isinstance(obj, dict):
            if _is_event(obj):
                yield obj
                continue
            stack.extend((v, depth + 1) for v in reversed(list(obj.values())) if isinstance(v, list | dict))


def _dt(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _number(value) -> float | None:
    """Cena z JSON-LD bywa liczbą, napisem „138.06” albo „od 50 zł”. Nieczytelna = brak ceny."""
    if isinstance(value, bool) or value in (None, ""):
        return None
    try:
        number = float(str(value).replace(",", ".").strip())
    except ValueError:
        return None
    return number if 0 <= number < 100_000 else None


def _price_text(offers) -> tuple[str | None, str | None]:
    """Zwraca (price_text, ticket_url) z `offers` (obiekt albo lista)."""
    items = offers if isinstance(offers, list) else [offers] if offers else []
    prices, url = [], None
    for o in items:
        if not isinstance(o, dict):
            continue
        url = url or o.get("url")
        currency = str(o.get("priceCurrency") or "PLN")[:3]
        for key in ("price", "lowPrice"):
            if (value := _number(o.get(key))) is not None:
                prices.append((value, currency))
                break
        if (value := _number(o.get("highPrice"))) is not None:
            prices.append((value, currency))
    if not prices:
        return None, clean_url(url)
    lo, hi = min(p for p, _ in prices), max(p for p, _ in prices)
    cur = prices[0][1].replace("PLN", "zł")
    fmt = lambda x: f"{x:g}"  # noqa: E731
    text = f"{fmt(lo)} {cur}" if lo == hi else f"{fmt(lo)}–{fmt(hi)} {cur}"
    return text, clean_url(url)


def parse_jsonld_events(objects: Iterable, source: str, default_category: Category = "inne") -> list[RawEvent]:
    return each_safely(source, _walk(list(objects)), lambda obj: _event(obj, source, default_category))


def _event(obj: dict, source: str, default_category: Category) -> RawEvent | None:
    start = _dt(obj.get("startDate"))
    title = clean_title(str(obj.get("name") or ""))
    if not start or not title:
        return None
    location = obj.get("location")
    location = location if isinstance(location, dict) else {}
    address = location.get("address") if isinstance(location.get("address"), dict) else {}
    types = obj.get("@type")
    type_name = types if isinstance(types, str) else (types or [""])[0]
    price_text, ticket_url = _price_text(obj.get("offers"))
    cancelled = str(obj.get("eventStatus", "")).endswith("EventCancelled")
    return RawEvent(
        title=title,
        start=start,
        end=_dt(obj.get("endDate")),
        venue=location.get("name"),
        place=address.get("addressLocality"),
        category=_CATEGORY_BY_TYPE.get(type_name, default_category),
        url=clean_url(obj.get("url")),
        ticket_url=ticket_url,
        price_text=price_text,
        source=source,
        status="cancelled" if cancelled else "active",
    )


def parse_jsonld_html(html: str, source: str, default_category: Category = "inne") -> list[RawEvent]:
    return parse_jsonld_events(extract_jsonld(html), source, default_category)
