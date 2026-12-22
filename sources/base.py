"""Wspólny interfejs adapterów i grzeczny klient HTTP (robots.txt, limit 1 żądanie/s na domenę)."""

from __future__ import annotations

import ipaddress
import logging
import socket
import time
import urllib.robotparser
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterable
from urllib.parse import urljoin, urlsplit

import httpx

from core.models import RawEvent

log = logging.getLogger(__name__)
USER_AGENT = "radomsko-events/1.0 (+https://github.com/Karczman/radomsko-events)"


class UnsafeURL(Exception):
    """Adres, którego nie pobieramy: nie-HTTPS, localhost albo adres prywatny/link-local (SSRF, np. przez
    przekierowanie na 169.254.169.254) lub pętla przekierowań."""


REDIRECT_CODES = (301, 302, 303, 307, 308)


Resolver = Callable[[str, int], list[str]]


def system_resolve(host: str, port: int) -> list[str]:
    """Adresy IP, z którymi faktycznie połączy się klient (getaddrinfo, jak httpx)."""
    return [info[4][0] for info in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)]


def check_url_is_public_https(url: str, resolve: Resolver = system_resolve) -> None:
    """Tylko HTTPS do publicznych adresów. Sprawdzamy adresy PO rozwiązaniu nazwy: zapisy liczbowe
    (2852039166, 0xA9FEA9FE, 127.1) i nazwy DNS wskazujące adres prywatny (np. *.nip.io) też odpadają."""
    parts = urlsplit(url)
    host = (parts.hostname or "").lower().rstrip(".")
    if parts.scheme != "https":
        raise UnsafeURL(f"tylko https: {url}")
    if not host or host == "localhost" or host.endswith((".localhost", ".local", ".internal")):
        raise UnsafeURL(f"host lokalny: {url}")
    try:
        addresses = resolve(host, parts.port or 443)
    except OSError:
        return  # nazwa się nie rozwiązuje: połączenie i tak się nie uda (błąd sieci, nie SSRF)
    for address in addresses:
        if not ipaddress.ip_address(address.split("%")[0]).is_global:
            raise UnsafeURL(f"adres niepubliczny: {url} -> {address}")


class RobotsDisallowed(Exception):
    """Adres zabroniony przez robots.txt. Nie omijamy blokad."""


class ResponseTooLarge(Exception):
    """Odpowiedź większa niż limit (ochrona runnera przed zapchaniem pamięci przez obcy serwer)."""


_DISALLOW_ALL = "disallow-all"  # robots.txt niedostępny (5xx, błąd sieci) = zakaz, zgodnie z RFC 9309


class Fetcher:
    MAX_BYTES = 5 * 1024 * 1024
    MAX_REDIRECTS = 5

    def __init__(self, user_agent: str = USER_AGENT, min_interval: float = 1.0,
                 timeout: float = 15.0, retries: int = 3, client: httpx.Client | None = None,
                 resolve: Resolver = system_resolve):
        self.user_agent = user_agent
        self.resolve = resolve
        self.min_interval = min_interval
        self.retries = retries
        self.client = client or httpx.Client(
            headers={"User-Agent": user_agent}, timeout=timeout, follow_redirects=False,
        )
        self._last: dict[str, float] = {}
        self._robots: dict[str, urllib.robotparser.RobotFileParser | str | None] = {}

    def _wait(self, host: str) -> None:
        delay = self.min_interval - (time.monotonic() - self._last.get(host, 0.0))
        if delay > 0:
            time.sleep(delay)
        self._last[host] = time.monotonic()

    def _robots_for(self, scheme: str, host: str) -> urllib.robotparser.RobotFileParser | str | None:
        """RobotFileParser, None (brak pliku = brak ograniczeń) albo _DISALLOW_ALL (serwer niedostępny)."""
        if host not in self._robots:
            try:
                resp = self._read_robots(f"{scheme}://{host}/robots.txt")
            except UnsafeURL as exc:
                # robots.txt przekierowuje na http:// lub adres niepubliczny: nie podążamy, traktujemy jak brak
                # pliku (jak 4xx), zamiast blokować całą domenę na cały przebieg.
                log.warning("robots.txt %s: niebezpieczne przekierowanie (%s), traktuję jak brak pliku", host, exc)
                self._robots[host] = None
                return None
            except (httpx.HTTPError, ResponseTooLarge):
                self._robots[host] = _DISALLOW_ALL
                return _DISALLOW_ALL
            if resp.status_code >= 500 or resp.status_code == 429:
                result: urllib.robotparser.RobotFileParser | str | None = _DISALLOW_ALL
            elif resp.status_code == 200 and "text/plain" in resp.headers.get("content-type", "text/plain"):
                result = urllib.robotparser.RobotFileParser()
                result.parse(resp.text.splitlines())
            else:
                result = None  # 4xx albo HTML zamiast robots.txt = brak pliku = brak ograniczeń
            self._robots[host] = result
        return self._robots[host]

    def _read_robots(self, url: str) -> httpx.Response:
        """robots.txt z podążaniem za maks. 5 przekierowaniami (RFC 9309 2.3.1.2), każde sprawdzone jak zwykły
        adres. Niebezpieczne przekierowanie = UnsafeURL (wywołujący traktuje je jak brak pliku)."""
        current = url
        for _ in range(5 + 1):
            check_url_is_public_https(current, self.resolve)
            self._wait(urlsplit(current).netloc)
            resp = self._read(current)
            location = resp.headers.get("location")
            if resp.status_code not in REDIRECT_CODES or not location:
                return resp
            current = urljoin(current, location)
        raise UnsafeURL(f"za dużo przekierowań robots.txt: {url}")

    def _check_robots(self, url: str) -> None:
        parts = urlsplit(url)
        rp = self._robots_for(parts.scheme, parts.netloc)
        if rp == _DISALLOW_ALL or (rp is not None and not rp.can_fetch(self.user_agent, url)):
            raise RobotsDisallowed(url)

    def _read(self, url: str, **kwargs) -> httpx.Response:
        """GET z limitem rozmiaru: czytamy strumieniowo i przerywamy po przekroczeniu MAX_BYTES."""
        with self.client.stream("GET", url, follow_redirects=False, **kwargs) as resp:
            declared = resp.headers.get("content-length")
            if declared and declared.isdigit() and int(declared) > self.MAX_BYTES:
                raise ResponseTooLarge(f"{url}: {declared} B")
            body = bytearray()
            for chunk in resp.iter_bytes():
                body += chunk
                if len(body) > self.MAX_BYTES:
                    raise ResponseTooLarge(f"{url}: > {self.MAX_BYTES} B")
            # iter_bytes() zwraca już rozpakowane dane: bez content-encoding/length, inaczej podwójne dekodowanie
            headers = [(k, v) for k, v in resp.headers.multi_items()
                       if k.lower() not in ("content-encoding", "content-length", "transfer-encoding")]
            return httpx.Response(resp.status_code, headers=headers, content=bytes(body),
                                  request=httpx.Request("GET", resp.url))

    def get(self, url: str, **kwargs) -> httpx.Response:
        """GET z ręczną obsługą przekierowań: przed KAŻDYM skokiem sprawdzamy, czy adres jest publiczny
        i HTTPS, oraz robots.txt jego domeny, a dopiero potem pobieramy stronę."""
        current = url
        for _ in range(self.MAX_REDIRECTS + 1):
            check_url_is_public_https(current, self.resolve)
            self._check_robots(current)
            resp = self._get_once(current, **kwargs)
            location = resp.headers.get("location")
            if resp.status_code in REDIRECT_CODES and location:
                current = urljoin(str(resp.url), location)
                kwargs.pop("params", None)  # parametry są już w adresie docelowym
                continue
            resp.raise_for_status()
            return resp
        raise UnsafeURL(f"za dużo przekierowań: {url}")

    def _get_once(self, url: str, **kwargs) -> httpx.Response:
        """Jedno zapytanie (bez podążania za przekierowaniem) z ponawianiem przy 5xx/429/błędzie sieci."""
        host = urlsplit(url).netloc
        last_exc: Exception | None = None
        for attempt in range(self.retries):
            self._wait(host)
            try:
                resp = self._read(url, **kwargs)
                if resp.status_code < 500 and resp.status_code != 429:
                    return resp
                last_exc = httpx.HTTPStatusError(str(resp.status_code), request=resp.request, response=resp)
            except httpx.TransportError as exc:
                last_exc = exc
            time.sleep(2**attempt)
        raise last_exc  # type: ignore[misc]


def each_safely(source: str, items: Iterable, parse: Callable) -> list:
    """Parsuje rekordy osobno: jeden zepsuty (np. cena „od 50 zł”, godzina „25:00”) nie wyłącza całego źródła.
    Wynik `parse`: RawEvent, lista RawEvent albo None. Błędy logujemy; systemową awarię (0 wyników) łapie
    bezpiecznik i test dymny."""
    out: list = []
    for i, item in enumerate(items):
        try:
            result = parse(item)
        except Exception as exc:  # noqa: BLE001 - celowo szeroko, izolacja pojedynczego rekordu
            log.warning("%s: pominięto rekord %d (%s: %s)", source, i, type(exc).__name__, str(exc)[:200])
            continue
        if result is None:
            continue
        out.extend(result if isinstance(result, list) else [result])
    return out


class Source(ABC):
    """Jeden adapter = jedno źródło. `fetch` zwraca RawEvent; błędy propaguje (runner je łapie)."""

    name: str

    @abstractmethod
    def fetch(self, fetcher: Fetcher) -> list[RawEvent]: ...
