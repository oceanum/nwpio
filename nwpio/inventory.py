"""Authoring tools for byte-range ``select`` blocks.

:func:`inventory` shows what one GRIB file holds, joining what its index says
about each message to what ecCodes reads from the message itself, and derives
the ``select`` entries matching a ``filter_by_keys``. :func:`check_select` tests
selectors against the index of every file of a cycle without fetching any GRIB.
"""

import re
import tempfile
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import yaml

from nwpio.providers import IndexRecord, Mirror
from nwpio.rangefetch import FetchError, RangeFetcher, Selector, prepare_records

# Keys read from every message, besides those named by a filter
GRIB_KEYS = ("shortName", "typeOfLevel", "level", "stepType", "cfVarName")


@dataclass
class InventoryRow:
    """One GRIB message: its place in the file, its index record if the index
    has one at that offset, its ecCodes keys and whether the filter keeps it."""

    offset: int
    length: int
    record: Optional[IndexRecord]
    keys: Dict[str, object]
    selected: bool


@dataclass
class Inventory:
    path: str
    mirror: str
    rows: List[InventoryRow]
    problems: List[str]
    select: List[Selector]
    notes: List[str] = field(default_factory=list)


def format_selector(selector: Selector) -> str:
    """A selector as the YAML flow mapping to paste into a config."""
    text = yaml.safe_dump(selector, default_flow_style=True, sort_keys=False, width=500)
    return text.strip()


def scan_grib(path: str, keys: Sequence[str]) -> List[Tuple[int, int, dict]]:
    """Offset, length and the given ecCodes keys of every message in a file."""
    import eccodes

    messages = []
    with open(path, "rb") as f:
        while True:
            gid = eccodes.codes_grib_new_from_file(f)
            if gid is None:
                break
            try:
                values = {}
                for key in keys:
                    try:
                        values[key] = eccodes.codes_get(gid, key)
                    except eccodes.KeyValueNotFoundError:
                        values[key] = None
                messages.append(
                    (
                        eccodes.codes_get_message_offset(gid),
                        eccodes.codes_get_message_size(gid),
                        values,
                    )
                )
            finally:
                eccodes.codes_release(gid)
    return messages


def passes_filter(keys: dict, filter_by_keys: Optional[dict]) -> bool:
    """Apply filter_by_keys the way cfgrib does: equality, or membership for a
    list of values."""
    for key, wanted in (filter_by_keys or {}).items():
        wanted = wanted if isinstance(wanted, (list, tuple)) else [wanted]
        if keys.get(key) not in wanted:
            return False
    return True


def inventory(
    fetcher: RangeFetcher,
    path: str,
    filter_by_keys: Optional[dict] = None,
    grib_file: Optional[str] = None,
    variables: Optional[Sequence[str]] = None,
) -> Inventory:
    """Download one whole GRIB file and join its messages to its index.

    Args:
        fetcher: Fetcher for the product's provider and mirrors.
        path: Path of the GRIB file relative to the mirrors.
        filter_by_keys: Decode filter to derive ``select`` entries for.
        variables: Variables the task extracts. A message the filter keeps but
            that decodes to another variable is left out of the select block:
            the filter is looser than the task needs and there is no reason to
            download it.
        grib_file: Where to keep the downloaded file, default a temp file that
            is removed afterwards. An existing file is reused.
    """
    provider = fetcher.provider
    keys = list(dict.fromkeys([*GRIB_KEYS, *(filter_by_keys or {})]))
    with tempfile.TemporaryDirectory() as tmp:
        local = grib_file or str(Path(tmp) / "inventory.grib")
        if grib_file and Path(grib_file).exists():
            mirror = fetcher.mirrors[0]
        else:
            mirror = fetcher.download_file(path, local)
        messages = scan_grib(local, keys)
    records = prepare_records(fetcher.read_index(mirror, path))
    by_offset = {r.offset: r for r in records}

    rows, problems = [], []
    for offset, length, values in messages:
        record = by_offset.pop(offset, None)
        if record is None:
            problems.append(f"message at offset {offset} has no index entry")
        elif record.length not in (None, length):
            problems.append(
                f"index gives {record.length} bytes at offset {offset}, the "
                f"message has {length}"
            )
        selected = bool(filter_by_keys) and passes_filter(values, filter_by_keys)
        rows.append(InventoryRow(offset, length, record, values, selected))
    for offset in by_offset:
        problems.append(f"index entry at offset {offset} is not a message start")

    select, notes = [], []
    for row in rows:
        if not row.selected:
            continue
        if variables and row.keys["cfVarName"] not in variables:
            notes.append(
                f"message {row.keys['shortName']} ({row.keys['cfVarName']}) at "
                f"offset {row.offset} passes the filter but is not one of the "
                f"task's variables {list(variables)}: left out of select"
            )
            continue
        if row.record is None:
            problems.append(f"filtered message at offset {row.offset} is not indexed")
            continue
        selector = provider.selector_for(row.record)
        nmatch = sum(provider.matches(r, selector) for r in records)
        if nmatch != 1:
            problems.append(
                f"selector {format_selector(selector)} matches {nmatch} index "
                "entries in this file, add fields to make it unique"
            )
        select.append(selector)
    return Inventory(path, mirror.name, rows, problems, select, notes)


def format_inventory(inv: Inventory, only_selected: bool = False) -> str:
    """Table of index fields and ecCodes keys side by side, then the select block."""
    index_cols: List[str] = []
    for row in inv.rows:
        if row.record is not None:
            for name in [*row.record.fields, *row.record.info]:
                if name not in index_cols:
                    index_cols.append(name)
    grib_cols = list(inv.rows[0].keys) if inv.rows else list(GRIB_KEYS)
    header = ["", "#", "offset", "length", *index_cols, "|", *grib_cols]
    table = [header]
    for number, row in enumerate(inv.rows, 1):
        if only_selected and not row.selected:
            continue
        both = {**row.record.fields, **row.record.info} if row.record else {}
        table.append(
            [
                "*" if row.selected else "",
                str(number),
                str(row.offset),
                str(row.length),
                *(both.get(c, "-") for c in index_cols),
                "|",
                *("-" if row.keys[c] is None else str(row.keys[c]) for c in grib_cols),
            ]
        )
    widths = [max(len(r[i]) for r in table) for i in range(len(header))]
    lines = [
        f"{inv.path} from {inv.mirror}: {len(inv.rows)} messages "
        "(index fields | ecCodes keys, * = kept by the filter)",
        *("  ".join(c.ljust(w) for c, w in zip(r, widths)).rstrip() for r in table),
    ]
    if inv.problems:
        lines += ["", "PROBLEMS:", *(f"  {p}" for p in inv.problems)]
    if inv.notes:
        lines += ["", "NOTES:", *(f"  {n}" for n in inv.notes)]
    if inv.select:
        lines += ["", "select:", *(f"  - {format_selector(s)}" for s in inv.select)]
    return "\n".join(lines)


@dataclass
class SelectorCheck:
    """Result of one selector over every file of a cycle."""

    selector: Selector
    nfiles: int = 0
    failures: Dict[int, str] = field(default_factory=dict)
    # How the index describes the matched message, counted over lead times
    descriptions: Counter = field(default_factory=Counter)
    examples: Dict[str, int] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return not self.failures


def check_select(
    fetcher: RangeFetcher,
    mirror: Mirror,
    paths: Sequence[Tuple[int, str]],
    tasks: Dict[str, Sequence[Selector]],
    max_workers: int = 4,
) -> Dict[str, List[SelectorCheck]]:
    """Match every selector against the index of every file on one mirror.

    Args:
        fetcher: Fetcher for the product's provider.
        mirror: Mirror whose indexes are read.
        paths: Lead time and relative path of each GRIB file of the cycle.
        tasks: Selectors to check, by task name.
        max_workers: Parallel index downloads.

    Returns:
        A SelectorCheck per selector, by task name. A selector fails for a lead
        time if it does not match exactly one index entry there, or if the index
        could not be read or is unsound.
    """
    provider = fetcher.provider

    def read(item):
        lead_time, path = item
        try:
            return lead_time, prepare_records(fetcher.read_index(mirror, path)), None
        except (FetchError, ValueError) as e:
            return lead_time, None, str(e)

    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        indexes = list(executor.map(read, paths))

    report = {}
    for name, select in tasks.items():
        checks = []
        for selector in select:
            check = SelectorCheck(selector, nfiles=len(indexes))
            for lead_time, records, error in indexes:
                if records is None:
                    check.failures[lead_time] = f"index unavailable: {error}"
                    continue
                matches = [r for r in records if provider.matches(r, selector)]
                if len(matches) != 1:
                    labels = sorted({provider.describe(r, selector) for r in matches})
                    detail = f" ({'; '.join(labels)})" if labels else ""
                    check.failures[lead_time] = f"{len(matches)} matches{detail}"
                    continue
                description = provider.describe(matches[0], selector)
                check.descriptions[description] += 1
                check.examples.setdefault(description, lead_time)
            checks.append(check)
        report[name] = checks
    return report


def format_check(report: Dict[str, List[SelectorCheck]]) -> str:
    """Per task and selector: OK or FAIL, how the index labels the message
    across lead times, and the lead times that failed."""
    lines = []
    for name, checks in report.items():
        lines.append(f"{name}:")
        for check in checks:
            good = check.nfiles - len(check.failures)
            status = "OK  " if check.ok else "FAIL"
            lines.append(
                f"  {status} {format_selector(check.selector)}: exactly one match "
                f"in {good}/{check.nfiles} files"
            )
            for description, count in check.descriptions.items():
                first = check.examples[description]
                lines.append(
                    f"         index entry: {description or '(nothing else)'} "
                    f"[{count} files, first at {first}h]"
                )
            grouped: Dict[str, List[int]] = {}
            for lead_time, reason in sorted(check.failures.items()):
                grouped.setdefault(re.sub(r"\d+-\d+ ", "N-N ", reason), []).append(
                    lead_time
                )
            for reason, lead_times in grouped.items():
                shown = ", ".join(f"{lt}h" for lt in lead_times[:12])
                more = (
                    f" (+{len(lead_times) - 12} more)" if len(lead_times) > 12 else ""
                )
                lines.append(f"         FAILED at {shown}{more}: {reason[:300]}")
    return "\n".join(lines)
