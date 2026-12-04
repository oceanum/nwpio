"""Provider-specific parts of byte-range fetching.

A provider knows four things about a family of products: where the index of a
GRIB file lives, how to parse it into message records, which record fields a
task's ``select`` entries are matched against, and the ordered mirrors serving
the files. Range fetching, verification, retries and mirror fallback live in
:mod:`nwpio.rangefetch` and are shared by all providers.
"""

import json
import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple


class IndexFormatError(ValueError):
    """An index file that cannot be parsed or trusted."""


@dataclass(frozen=True)
class IndexRecord:
    """One GRIB message as described by an index file.

    ``fields`` are the values ``select`` entries are matched against. ``info``
    holds whatever else the index says about the message, for display only.
    """

    offset: int
    length: Optional[int]
    fields: Dict[str, str]
    info: Dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class Mirror:
    """A server holding the provider's files under the same relative paths.

    ``max_files`` caps how many files one task may take from this mirror. It is
    for servers that must stay a last resort for the odd missing file and never
    become the feed for a whole cycle.
    """

    name: str
    base_url: str
    max_files: Optional[int] = None

    def url(self, path: str) -> str:
        return f"{self.base_url.rstrip('/')}/{path}"


class Provider:
    """Base class, see the module docstring for what a subclass supplies."""

    name: str = ""
    mirrors: Tuple[Mirror, ...] = ()

    def index_path(self, grib_path: str) -> str:
        """Relative path of the index for the GRIB file at ``grib_path``."""
        raise NotImplementedError

    def parse_index(self, text: str) -> List[IndexRecord]:
        """Parse index text into records, raising IndexFormatError if it is unsound."""
        raise NotImplementedError

    def check_selector(self, selector: Dict[str, str]) -> None:
        """Raise ValueError for a selector that could never match a record."""

    def matches(self, record: IndexRecord, selector: Dict[str, str]) -> bool:
        """Exact equality on every field the selector names."""
        return all(record.fields.get(k) == v for k, v in selector.items())

    def selector_for(self, record: IndexRecord) -> Dict[str, str]:
        """The selector to put in a config to pick this record."""
        return dict(record.fields)

    def describe(self, record: IndexRecord, selector: Dict[str, str]) -> str:
        """What the index says about a matched record besides the selector,
        with anything that changes from one lead time to the next removed."""
        rest = {k: v for k, v in record.fields.items() if k not in selector}
        return " ".join(f"{k}={v}" for k, v in rest.items())

    def get_mirrors(self, names: Optional[List[str]] = None) -> List[Mirror]:
        """Mirrors in the order to try them, optionally a named subset."""
        if not names:
            return list(self.mirrors)
        known = {m.name: m for m in self.mirrors}
        unknown = [n for n in names if n not in known]
        if unknown:
            raise ValueError(
                f"Unknown mirror(s) for {self.name}: {unknown}, known: {list(known)}"
            )
        if len(set(names)) != len(names):
            raise ValueError(f"Duplicate mirrors: {names}")
        return [known[n] for n in names]


class GFSProvider(Provider):
    """NCEP products indexed by wgrib2 ``.idx`` files.

    Lines look like ``588:424732772:d=2026111712:UGRD:10 m above ground:119 hour
    fcst:``. They give start offsets only, so lengths are derived from the next
    record by the shared code and the last record has none.
    """

    name = "gfs"
    mirrors = (
        Mirror("gcs", "https://storage.googleapis.com/global-forecast-system"),
        Mirror("aws", "https://noaa-gfs-bdp-pds.s3.amazonaws.com"),
        # NOMADS rate-limits heavy clients: last, and only for a few files
        Mirror(
            "nomads",
            "https://nomads.ncep.noaa.gov/pub/data/nccf/com/gfs/prod",
            max_files=8,
        ),
    )

    SELECT_FIELDS = ("var", "level", "step")
    STEP_KINDS = {
        "ave": "average",
        "acc": "accumulation",
        "max": "max",
        "min": "min",
    }
    _INSTANT = re.compile(r"^(anl|\d+ hour fcst)$")
    _RANGED = re.compile(r"^\d+-\d+ (?:hour|day) (ave|acc|max|min) fcst$")

    def index_path(self, grib_path: str) -> str:
        return f"{grib_path}.idx"

    def step_kind(self, forecast: str) -> str:
        """Step kind from the forecast field of an idx line."""
        if self._INSTANT.match(forecast):
            return "instant"
        ranged = self._RANGED.match(forecast)
        if ranged:
            return self.STEP_KINDS[ranged.group(1)]
        raise IndexFormatError(f"Unrecognised forecast field in idx: {forecast!r}")

    def parse_index(self, text: str) -> List[IndexRecord]:
        records = []
        for lineno, line in enumerate(text.splitlines(), 1):
            parts = line.split(":")
            if len(parts) != 7 or parts[6] != "":
                raise IndexFormatError(f"Malformed idx line {lineno}: {line!r}")
            number, offset, date, var, level, forecast, _ = parts
            if not number.isdigit():
                # wgrib2 writes N.1, N.2 for the fields of a multi-field message
                raise IndexFormatError(
                    f"Sub-message or non-numeric entry at idx line {lineno}: {line!r}"
                )
            if int(number) != lineno:
                raise IndexFormatError(
                    f"idx line {lineno} is numbered {number}, entries are missing "
                    "or out of order"
                )
            if not offset.isdigit() or not var or not level:
                raise IndexFormatError(f"Malformed idx line {lineno}: {line!r}")
            records.append(
                IndexRecord(
                    offset=int(offset),
                    length=None,
                    fields={
                        "var": var,
                        "level": level,
                        "step": self.step_kind(forecast),
                    },
                    info={"date": date, "forecast": forecast},
                )
            )
        if not records:
            raise IndexFormatError("Empty idx")
        return records

    def check_selector(self, selector: Dict[str, str]) -> None:
        unknown = set(selector) - set(self.SELECT_FIELDS)
        if unknown:
            raise ValueError(
                f"Unknown select field(s) {sorted(unknown)} for {self.name}, "
                f"use {list(self.SELECT_FIELDS)}"
            )
        kinds = ["instant", *self.STEP_KINDS.values()]
        if "step" in selector and selector["step"] not in kinds:
            raise ValueError(
                f"Unknown step kind {selector['step']!r} in select, use one of {kinds}"
            )

    def describe(self, record: IndexRecord, selector: Dict[str, str]) -> str:
        return re.sub(r"\d+", "N", record.info.get("forecast", ""))


class ECMWFProvider(Provider):
    """ECMWF open data, indexed by ``.index`` files of one JSON object per line
    with an explicit ``_offset`` and ``_length`` for each message."""

    name = "ecmwf"
    mirrors = (
        Mirror("gcs", "https://storage.googleapis.com/ecmwf-open-data"),
        Mirror("aws", "https://ecmwf-forecasts.s3.amazonaws.com"),
        # ECMWF's own server limits connections and asks users to prefer the
        # cloud mirrors: last, and only for a few files
        Mirror("ecmwf", "https://data.ecmwf.int/forecasts", max_files=8),
    )

    # Fields that change with the cycle or lead time, never valid in a selector
    VOLATILE_FIELDS = ("date", "time", "step")
    # Order in which selector_for emits fields, when the record has them
    SELECT_FIELDS = ("param", "levtype", "levelist", "number")

    def index_path(self, grib_path: str) -> str:
        if not grib_path.endswith(".grib2"):
            raise ValueError(f"Expected a .grib2 path, got {grib_path}")
        return f"{grib_path[: -len('.grib2')]}.index"

    def parse_index(self, text: str) -> List[IndexRecord]:
        records = []
        for lineno, line in enumerate(text.splitlines(), 1):
            try:
                row = json.loads(line)
                if not isinstance(row, dict):
                    raise ValueError("not an object")
                offset, length = row.pop("_offset"), row.pop("_length")
            except (ValueError, KeyError) as e:
                raise IndexFormatError(
                    f"Malformed index line {lineno}: {line!r}"
                ) from e
            good = all(type(v) is int and v >= 0 for v in (offset, length))
            if not good or length == 0 or "param" not in row:
                raise IndexFormatError(f"Malformed index line {lineno}: {line!r}")
            row = {k: str(v) for k, v in row.items()}
            records.append(
                IndexRecord(
                    offset=offset,
                    length=length,
                    fields={
                        k: v for k, v in row.items() if k not in self.VOLATILE_FIELDS
                    },
                    info={k: v for k, v in row.items() if k in self.VOLATILE_FIELDS},
                )
            )
        if not records:
            raise IndexFormatError("Empty index")
        return records

    def check_selector(self, selector: Dict[str, str]) -> None:
        volatile = set(selector) & set(self.VOLATILE_FIELDS)
        if volatile:
            raise ValueError(
                f"select field(s) {sorted(volatile)} change with the cycle or lead "
                "time, a selector must hold for every file"
            )

    def selector_for(self, record: IndexRecord) -> Dict[str, str]:
        return {k: record.fields[k] for k in self.SELECT_FIELDS if k in record.fields}


PROVIDERS = {
    "gfs": GFSProvider,
    "ecmwf-hres": ECMWFProvider,
    "ecmwf-ens": ECMWFProvider,
    "ecmwf-wave": ECMWFProvider,
}


def get_provider(product: str) -> Provider:
    """Provider serving a product."""
    if product not in PROVIDERS:
        raise ValueError(
            f"No byte-range provider for product {product!r}, known: {list(PROVIDERS)}"
        )
    return PROVIDERS[product]()
