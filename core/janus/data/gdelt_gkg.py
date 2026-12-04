"""GDELT GKG 2.1 extraction.

Exact surface: the Global Knowledge Graph slices GDELT publishes every 15
minutes at ``https://data.gdeltproject.org/gdeltv2/<YYYYMMDDHHMMSS>.gkg.csv.zip``
(listed in ``masterfilelist.txt``). The DOC 2.0 ``artlist`` payload used by
``gdelt.py`` carries no actor/theme/location/tone columns; this module reads the
surface that does.

One archive record becomes one ``Observation`` with the same id scheme as the
DOC adapter (``gdelt:<entity>:<sha256(url)[:24]>``), so the enrichment rides on
the row the news adapter would have written for the same URL. Only records that
mention the requested entity are kept: matching is done by resolving a person or
organization name through ``EntityGraph`` and comparing the id, never by
rewriting a name into a link.
"""

from __future__ import annotations

import csv
import hashlib
import io
import time
import zipfile
from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import Any, Optional
from urllib.parse import urlsplit

import httpx

from ..memory.entities import EntityGraph, normalize_alias
from ..memory.models import Observation, ObservationKind
from .base import DataSource, DataUnavailable
from .cache import HttpCache

GKG_BASE_URL = "https://data.gdeltproject.org/gdeltv2"
GKG_SCALE = "gdelt -100..100"
SLICE = timedelta(minutes=15)

# Column positions in a GKG 2.1 CSV row (tab separated, 27 columns). The
# published slice carries a V1 *and* a V2 column for each extraction
# (`Locations` / `V2Locations`, `Persons` / `V2Persons`, ...); this adapter
# reads the V2 column when it is populated and falls back to V1, because on a
# 2.1 slice the V1 extraction is often empty while V2 is not. The V1
# `Locations` layout has 7 tokens (`type#name#cc#adm1#lat#lon#feature`), the
# V2 layout has 8+ (`type#name#cc#adm1#adm2#lat#lon#feature[#offset]`); the
# difference is the coordinate position, so `parse_locations` dispatches on the
# token count instead of guessing.
COL_DATE = 1
COL_SOURCE = 3
COL_URL = 4
COL_THEMES = 7
COL_V2_THEMES = 8
COL_LOCATIONS = 9
COL_V2_LOCATIONS = 10
COL_PERSONS = 11
COL_V2_PERSONS = 12
COL_ORGANIZATIONS = 13
COL_V2_ORGANIZATIONS = 14
COL_TONE = 15
COL_ALL_NAMES = 23
COL_MIN_WIDTH = 16  # through V2Tone; trailing columns may be absent


def _column(row: list[str], index: int) -> str:
    return row[index].strip() if index < len(row) else ""


def _v2_or_v1(row: list[str], v2_index: int, v1_index: int) -> str:
    """The V2 extraction when the slice populated it, else the V1 column.

    On a GKG 2.1 slice one of the two is usually empty; reading only one of
    them silently loses every record of the other. V1 stays a fallback, not a
    second source, so a slice can never report the same name twice.
    """

    return _column(row, v2_index) or _column(row, v1_index)


def _items(raw: str, separator: str) -> list[str]:
    return [part.strip() for part in raw.split(separator) if part.strip()]


def decode_url(raw: str) -> Optional[str]:
    """Return a usable absolute http(s) URL, or ``None`` when unusable."""

    candidate = raw.strip()
    if not candidate:
        return None
    parts = urlsplit(candidate)
    if parts.scheme.lower() not in ("http", "https") or not parts.netloc:
        return None
    return candidate


def parse_persons(raw: str, resolve) -> list[dict[str, Any]]:
    """``V2Persons`` -> ``[{name, kind, entity_id}]`` in payload order."""

    actors: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for entry in _items(raw, ";"):
        name = entry.split(",", 1)[0].strip()
        if not name or (name, "person") in seen:
            continue
        seen.add((name, "person"))
        entity = resolve(name) if resolve is not None else None
        actors.append(
            {"name": name, "kind": "person", "entity_id": getattr(entity, "id", None)}
        )
    return actors


def parse_organizations(raw: str, resolve) -> list[dict[str, Any]]:
    actors: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for entry in _items(raw, ";"):
        name = entry.split(",", 1)[0].strip()
        if not name or (name, "organization") in seen:
            continue
        seen.add((name, "organization"))
        entity = resolve(name) if resolve is not None else None
        actors.append(
            {
                "name": name,
                "kind": "organization",
                "entity_id": getattr(entity, "id", None),
            }
        )
    return actors


def parse_themes(raw: str) -> list[str]:
    themes: list[str] = []
    for entry in _items(raw, ";"):
        code = entry.split(",", 1)[0].strip()
        if code and code not in themes:
            themes.append(code)
    return themes


def parse_locations(raw: str) -> list[dict[str, Any]]:
    """``V2Locations`` (or V1 ``Locations``) -> typed rows.

    One bad coordinate drops one location, never the record. The two layouts
    put latitude/longitude at different indexes, so the token count decides:
    7 tokens is V1 (lat 4, lon 5), 8+ is V2 (lat 5, lon 6, optional adm2).
    """

    locations: list[dict[str, Any]] = []
    for entry in _items(raw, ";"):
        parts = entry.split("#")
        if len(parts) == 7:
            lat_index, lon_index = 4, 5
        elif len(parts) >= 8:
            lat_index, lon_index = 5, 6
        else:
            continue
        name = parts[1].strip()
        if not name:
            continue
        try:
            lat = float(parts[lat_index])
            lon = float(parts[lon_index])
        except (TypeError, ValueError):
            continue
        if lat != lat or lon != lon or abs(lat) > 90 or abs(lon) > 180:
            continue
        country = parts[2].strip().upper()
        locations.append(
            {
                "name": name,
                "country_code": country if len(country) == 2 else "",
                "lat": lat,
                "lon": lon,
            }
        )
    return locations


def parse_tone(raw: str) -> Optional[dict[str, Any]]:
    """``V2Tone`` -> tone, or ``None`` when the field is absent or truncated.

    An omitted tone is honest; a fabricated ``0.0`` is a real value that was
    never published, so a truncated field yields ``None`` rather than a guess.
    """

    fields = [part.strip() for part in raw.split(",")]
    if len(fields) < 7 or not fields[0]:
        return None
    try:
        value = float(fields[0])
    except ValueError:
        return None
    if value != value or value in (float("inf"), float("-inf")):
        return None
    return {"raw": value, "scale": GKG_SCALE}


def _stamp(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime("%Y%m%d%H%M%S")


def slice_timestamps(start: datetime, end: datetime) -> list[datetime]:
    """Every 15-minute slice that can hold a record in ``[start, end]``."""

    # Floor the value *after* converting to UTC: flooring the local minute and
    # then converting lands on a slice that can be up to 15 minutes late, so
    # the first one or two slices of the window are never fetched and their
    # records vanish without an error or a skip counter.
    utc_start = start.astimezone(timezone.utc)
    first = utc_start.replace(
        minute=utc_start.minute - utc_start.minute % 15, second=0, microsecond=0
    )
    last = end.astimezone(timezone.utc)
    stamps: list[datetime] = []
    cursor = first
    while cursor <= last:
        stamps.append(cursor)
        cursor += SLICE
    return stamps


class GDELTKGSource(DataSource):
    """GDELT GKG 2.1 ingestion with typed extraction and explicit skips."""

    name = "gdelt"
    base_url = GKG_BASE_URL

    def __init__(
        self,
        *,
        client: Optional[httpx.Client] = None,
        cache: Optional[HttpCache] = None,
        graph: Optional[EntityGraph] = None,
        min_interval: float = 0.0,
        max_slices: int = 8,
    ) -> None:
        if max_slices < 1:
            raise ValueError("max_slices must be >= 1")
        self._client = client
        self._owns_client = client is None
        self.cache = cache
        self.graph = graph
        self.min_interval = min_interval
        self.max_slices = max_slices
        self._last_request = 0.0
        self.skipped: Counter[str] = Counter()

    @property
    def client(self) -> httpx.Client:
        if self._client is None:
            self._client = httpx.Client(timeout=30.0)
        return self._client

    def close(self) -> None:
        if self._owns_client and self._client is not None:
            self._client.close()

    def health(self) -> dict[str, str]:
        return {"name": self.name, "status": "configured"}

    def skipped_reasons(self) -> dict[str, int]:
        return dict(sorted(self.skipped.items()))

    def _resolve(self, name: str):
        return self.graph.resolve(name) if self.graph is not None else None

    def _mentions(self, row: list[str], entity_id: str) -> bool:
        """Whether any listed name resolves to ``entity_id``.

        Without an ``EntityGraph`` only an exact normalized match counts, so a
        source built without a graph cannot silently link strangers.
        """

        names: list[str] = []
        for column in (
            _v2_or_v1(row, COL_V2_PERSONS, COL_PERSONS),
            _v2_or_v1(row, COL_V2_ORGANIZATIONS, COL_ORGANIZATIONS),
            _column(row, COL_ALL_NAMES),
        ):
            names.extend(_items(column, ";"))
        for name in names:
            plain = name.split(",", 1)[0].strip()
            if not plain:
                continue
            entity = self._resolve(plain)
            if entity is not None:
                if entity.id == entity_id:
                    return True
            elif normalize_alias(plain) == normalize_alias(entity_id):
                return True
        return False

    def _rows(self, start: datetime, end: datetime) -> list[list[str]]:
        stamps = slice_timestamps(start, end)
        if len(stamps) > self.max_slices:
            raise DataUnavailable(
                f"GDELT GKG window spans {len(stamps)} slices; "
                f"max_slices={self.max_slices}; narrow the window"
            )
        rows: list[list[str]] = []
        for stamp in stamps:
            rows.extend(self._slice_rows(stamp))
        return rows

    def _slice_rows(self, stamp: datetime) -> list[list[str]]:
        key = f"{self.base_url}/{_stamp(stamp)}.gkg.csv.zip"
        if self.cache is not None:
            cached = self.cache.get(key)
            if isinstance(cached, list):
                return [[str(cell) for cell in row] for row in cached if isinstance(row, list)]
        last_error = ""
        for attempt in range(3):
            self._wait()
            response = self.client.get(key)
            if response.status_code == 404:
                # GDELT publishes with a lag: an absent slice is not an error,
                # but it must be counted, or "the window had nothing" and "the
                # slice was never published" look the same in the report.
                self.skipped["absent slice"] += 1
                return []
            if response.status_code == 429 or 500 <= response.status_code < 600:
                last_error = f"HTTP {response.status_code}"
                time.sleep(0.5 * (2**attempt))
                continue
            if response.status_code >= 400:
                raise DataUnavailable(
                    f"GDELT GKG request failed: HTTP {response.status_code}"
                )
            try:
                rows = self._decode(response.content)
            except DataUnavailable:
                # One broken payload is counted and skipped; the rest of the
                # window still has to land.
                self.skipped["undecodable payload"] += 1
                return []
            if self.cache is not None:
                self.cache.set(key, rows)
            return rows
        raise DataUnavailable(f"GDELT GKG request failed after retries: {last_error}")

    def _decode(self, content: bytes) -> list[list[str]]:
        try:
            archive = zipfile.ZipFile(io.BytesIO(content))
            member = next(
                name for name in archive.namelist() if name.lower().endswith(".csv")
            )
            raw = archive.read(member)
        except (zipfile.BadZipFile, KeyError, StopIteration) as exc:
            raise DataUnavailable(f"GDELT GKG payload is not a CSV zip: {exc}") from exc
        except OSError as exc:
            raise DataUnavailable(f"GDELT GKG payload cannot be read: {exc}") from exc
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise DataUnavailable(f"GDELT GKG payload is not UTF-8: {exc}") from exc
        return [
            [cell.strip() for cell in line]
            for line in csv.reader(io.StringIO(text), delimiter="\t")
            if line
        ]

    def fetch(self, entity_id: str, start: datetime, end: datetime) -> list[Observation]:
        observations: dict[str, Observation] = {}
        for row in self._rows(start, end):
            if len(row) < COL_MIN_WIDTH:
                self.skipped["truncated row"] += 1
                continue
            url = decode_url(_column(row, COL_URL))
            if url is None:
                self.skipped["unusable url"] += 1
                continue
            try:
                published_at = datetime.strptime(
                    _column(row, COL_DATE)[:14], "%Y%m%d%H%M%S"
                ).replace(tzinfo=timezone.utc)
            except ValueError:
                self.skipped["unparsable date"] += 1
                continue
            if not start <= published_at <= end:
                continue
            if not self._mentions(row, entity_id):
                continue
            digest = hashlib.sha256(url.encode("utf-8")).hexdigest()
            observation_id = f"gdelt:{entity_id}:{digest[:24]}"
            if observation_id in observations:
                continue
            value: dict[str, Any] = {
                "url": url,
                "domain": _column(row, COL_SOURCE),
                "actors": [
                    *parse_persons(
                        _v2_or_v1(row, COL_V2_PERSONS, COL_PERSONS), self._resolve
                    ),
                    *parse_organizations(
                        _v2_or_v1(row, COL_V2_ORGANIZATIONS, COL_ORGANIZATIONS),
                        self._resolve,
                    ),
                ],
                # V1 themes is the bare code list; V2 repeats it with counts
                # and is only a fallback, so the typed value has no counts.
                "themes": parse_themes(
                    _column(row, COL_THEMES) or _column(row, COL_V2_THEMES)
                ),
                "locations": parse_locations(
                    _v2_or_v1(row, COL_V2_LOCATIONS, COL_LOCATIONS)
                ),
            }
            tone = parse_tone(_column(row, COL_TONE))
            if tone is not None:
                value["tone"] = tone
            observations[observation_id] = Observation(
                id=observation_id,
                entity_id=entity_id,
                kind=ObservationKind.news,
                source=self.name,
                published_at=published_at,
                observed_at=datetime.now(timezone.utc),
                value=value,
                confidence=0.5,
                raw_hash=hashlib.sha256(
                    "\t".join(row).encode("utf-8", errors="replace")
                ).hexdigest(),
                raw_uri=url,
            )
        return sorted(observations.values(), key=lambda item: (item.published_at, item.id))

    def _wait(self) -> None:
        if self.min_interval <= 0:
            return
        elapsed = time.monotonic() - self._last_request
        if elapsed < self.min_interval:
            time.sleep(self.min_interval - elapsed)
        self._last_request = time.monotonic()
