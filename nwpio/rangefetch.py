"""Fetch selected GRIB messages by byte range, with verification and fallback.

Nothing here knows about a particular product: a :class:`~nwpio.providers.Provider`
supplies the index location, the index parser, selector matching and the mirror
list, and this module does the rest. For each file it reads the index, resolves
every ``select`` entry to one message, fetches the byte ranges and writes them
concatenated to a local GRIB file. Every message must pass all the checks in
:meth:`RangeFetcher._fetch_message` and :func:`verify_message`; failures are
retried, then the next mirror is tried with its own index, and if no mirror
delivers the whole file the fetch raises. A file is never written partially.
"""

import logging
import random
import re
import threading
import time
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence

import requests

from nwpio.providers import IndexFormatError, IndexRecord, Mirror, Provider

logger = logging.getLogger(__name__)

Selector = Dict[str, str]


class FetchError(Exception):
    """A failure that retrying the same request on the same mirror cannot fix."""


class RetryableError(FetchError):
    """A failure worth retrying on the same mirror."""


class SelectionError(FetchError):
    """A select entry that does not match exactly one message of an index."""


class RangeFetchError(RuntimeError):
    """A file could not be fetched and verified from any mirror."""


@dataclass
class FileResult:
    """What was fetched for one file."""

    path: str
    mirror: str
    records: List[IndexRecord]
    nbytes: int


def prepare_records(records: Sequence[IndexRecord]) -> List[IndexRecord]:
    """Order index records by offset and settle their lengths.

    A record without a length gets the distance to the next record, and the last
    one keeps ``None`` (fetched with an open-ended range). Duplicate offsets and
    overlapping ranges raise: both mean the index does not describe a plain
    sequence of messages, and guessing would risk fetching the wrong bytes.
    """
    ordered = sorted(records, key=lambda r: r.offset)
    out = []
    for record, following in zip(ordered, [*ordered[1:], None]):
        length = record.length
        if following is not None:
            gap = following.offset - record.offset
            if gap == 0:
                raise IndexFormatError(
                    f"Index has more than one entry at offset {record.offset}"
                )
            if length is None:
                length = gap
            elif length > gap:
                raise IndexFormatError(
                    f"Index entries overlap: {length} bytes at offset "
                    f"{record.offset} run past the next entry at {following.offset}"
                )
        if length is not None and length <= 0:
            raise IndexFormatError(f"Index entry at offset {record.offset} is empty")
        out.append(IndexRecord(record.offset, length, record.fields, record.info))
    return out


def resolve_selection(
    provider: Provider, records: Sequence[IndexRecord], select: Sequence[Selector]
) -> List[IndexRecord]:
    """Resolve each selector to exactly one record, returned in file order.

    Zero or several matches for a selector is an error, never a skip, and so is
    two selectors picking the same message.
    """
    prepared = prepare_records(records)
    chosen: Dict[int, IndexRecord] = {}
    for selector in select:
        matches = [r for r in prepared if provider.matches(r, selector)]
        if len(matches) != 1:
            raise SelectionError(
                f"select entry {selector} matches {len(matches)} messages, "
                f"expected exactly 1{_match_hint(provider, prepared, matches, selector)}"
            )
        if matches[0].offset in chosen:
            raise SelectionError(
                f"select entry {selector} picks a message already selected by "
                "another entry"
            )
        chosen[matches[0].offset] = matches[0]
    return [chosen[offset] for offset in sorted(chosen)]


def _match_hint(provider, records, matches, selector) -> str:
    """Records worth showing next to a selection error."""
    shown = matches
    if not shown and selector:
        # Nothing matched: show records agreeing on the selector's first field
        key, value = next(iter(selector.items()))
        shown = [r for r in records if r.fields.get(key) == value]
    if not shown:
        return ""
    lines = [f"{r.fields} {provider.describe(r, {})}".rstrip() for r in shown[:8]]
    more = f" (+{len(shown) - 8} more)" if len(shown) > 8 else ""
    label = "matched" if matches else "closest"
    return f"; {label}: " + "; ".join(lines) + more


def verify_message(data: bytes) -> None:
    """Raise unless ``data`` is exactly one complete GRIB edition 2 message."""
    if len(data) < 20:
        raise RetryableError(f"message too short: {len(data)} bytes")
    if data[:4] != b"GRIB":
        raise RetryableError(f"message does not start with GRIB: {data[:4]!r}")
    if data[7] != 2:
        raise RetryableError(f"GRIB edition is {data[7]}, expected 2")
    declared = int.from_bytes(data[8:16], "big")
    if declared != len(data):
        raise RetryableError(
            f"GRIB header declares {declared} bytes, received {len(data)}"
        )
    if data[-4:] != b"7777":
        raise RetryableError(f"message does not end with 7777: {data[-4:]!r}")


_CONTENT_RANGE = re.compile(r"^bytes (\d+)-(\d+)/(\d+)$")


class RangeFetcher:
    """Fetch selected messages of GRIB files from a provider's mirrors.

    One instance serves one task: it is thread safe, counts what it transfers
    and enforces each mirror's ``max_files`` across the task's files.

    Args:
        provider: Provider of the files.
        mirrors: Mirrors to try in order, default the provider's own order.
        retries: Extra attempts for a request that fails in a retryable way.
            The default rides out about half a minute of trouble per request.
            The S3 mirrors can answer HTTP 503 (SlowDown) for minutes at a
            time, which needs more retries.
        backoff: Seconds before the first retry, doubling for each later one.
        max_backoff: Longest wait in seconds between two attempts, so that
            many retries stay evenly spaced instead of doubling forever.
        timeout: Connect and read timeouts in seconds.
        session: Object with a requests-like ``get``, default one
            ``requests.Session`` per thread.
        sleep: Function called to wait between retries.
    """

    def __init__(
        self,
        provider: Provider,
        mirrors: Optional[Sequence[Mirror]] = None,
        retries: int = 5,
        backoff: float = 1.0,
        max_backoff: float = 60.0,
        timeout: tuple = (10, 120),
        session=None,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self.provider = provider
        self.mirrors = list(mirrors) if mirrors else provider.get_mirrors()
        self.retries = retries
        self.backoff = backoff
        self.max_backoff = max_backoff
        self.timeout = timeout
        self._session = session
        self._sleep = sleep
        self._local = threading.local()
        self._lock = threading.Lock()
        self.files_by_mirror: Counter = Counter()
        self._attempts_by_mirror: Counter = Counter()
        self.message_bytes = 0
        self.index_bytes = 0
        self.messages = 0
        self.retried = 0

    # ------------------------------------------------------------------ public

    def fetch_file(
        self, path: str, select: Sequence[Selector], dest: str
    ) -> FileResult:
        """Fetch the selected messages of one GRIB file into ``dest``.

        Mirrors are tried in order. A mirror must deliver every selected message,
        verified, using its own index; otherwise it is abandoned for this file
        and the next one starts from scratch, so a file never mixes mirrors.

        Raises:
            RangeFetchError: If no mirror delivered the complete file.
        """
        failures = []
        for mirror in self.mirrors:
            try:
                self._claim(mirror)
                records, chunks = self._fetch_from(mirror, path, select)
            except FetchError as e:
                failures.append(f"{mirror.name}: {e}")
                logger.warning(f"{path}: mirror {mirror.name} failed: {e}")
                continue
            Path(dest).write_bytes(b"".join(chunks))
            nbytes = sum(len(c) for c in chunks)
            with self._lock:
                self.files_by_mirror[mirror.name] += 1
                self.message_bytes += nbytes
                self.messages += len(chunks)
            if failures:
                logger.warning(
                    f"FALLBACK {path}: served by mirror {mirror.name} after "
                    + "; ".join(failures)
                )
            logger.debug(
                f"{path}: {len(chunks)} messages, {nbytes} bytes from {mirror.name}"
            )
            return FileResult(path, mirror.name, records, nbytes)
        raise RangeFetchError(
            f"{path}: not available complete and verified from any mirror: "
            + "; ".join(failures)
        )

    def read_index(self, mirror: Mirror, path: str) -> List[IndexRecord]:
        """Fetch and parse the index of the GRIB file at ``path`` from one mirror."""
        url = mirror.url(self.provider.index_path(path))
        text = self._retry(f"index {url}", lambda: self._get_index(url))
        try:
            return self.provider.parse_index(text)
        except IndexFormatError as e:
            raise FetchError(f"bad index {url}: {e}") from e

    def download_file(self, path: str, dest: str) -> Mirror:
        """Download a whole file from the first uncapped mirror that has it."""
        failures = []
        for mirror in self.mirrors:
            if mirror.max_files is not None and len(self.mirrors) > 1:
                continue
            url = mirror.url(path)
            try:
                self._retry(f"file {url}", lambda: self._get_file(url, dest))
            except FetchError as e:
                failures.append(f"{mirror.name}: {e}")
                continue
            return mirror
        raise RangeFetchError(f"{path}: whole-file download failed: {failures}")

    def summary(self) -> str:
        """One line describing what this fetcher transferred."""
        served = ", ".join(f"{k}={v}" for k, v in sorted(self.files_by_mirror.items()))
        return (
            f"{sum(self.files_by_mirror.values())} files, {self.messages} messages, "
            f"{self.message_bytes} message bytes + {self.index_bytes} index bytes "
            f"transferred, {self.retried} retries, served by: {served or 'none'}"
        )

    # ----------------------------------------------------------------- per file

    def _claim(self, mirror: Mirror) -> None:
        """Count a file against the mirror's cap, raising once it is used up."""
        if mirror.max_files is None:
            return
        with self._lock:
            if self._attempts_by_mirror[mirror.name] >= mirror.max_files:
                raise FetchError(
                    f"not tried, {mirror.name} is limited to {mirror.max_files} "
                    "files per task and that many have already been requested"
                )
            self._attempts_by_mirror[mirror.name] += 1

    def _fetch_from(self, mirror: Mirror, path: str, select: Sequence[Selector]):
        records = self.read_index(mirror, path)
        try:
            chosen = resolve_selection(self.provider, records, select)
        except IndexFormatError as e:
            raise FetchError(f"bad index: {e}") from e
        url = mirror.url(path)
        chunks, identities = [], set()
        for record in chosen:
            data, identity = self._retry(
                f"{url} bytes {record.offset}+{record.length}",
                lambda record=record: self._fetch_message(url, record),
            )
            chunks.append(data)
            identities.add(identity)
        if len(identities) > 1:
            # Size or ETag differed between requests: the object was replaced
            # while we read it, so the messages may not belong together
            raise FetchError(f"{url} changed during the fetch: {sorted(identities)}")
        return chosen, chunks

    def _fetch_message(self, url: str, record: IndexRecord):
        """Fetch and verify one message, returning its bytes and the object's
        identity (total size and ETag) as reported by the server."""
        start, length = record.offset, record.length
        last = "" if length is None else str(start + length - 1)
        headers = {"Range": f"bytes={start}-{last}", "Accept-Encoding": "identity"}
        response = self._get(url, headers)
        try:
            if response.status_code == 200:
                raise FetchError(
                    "server ignored the Range header (HTTP 200, whole file)"
                )
            if response.status_code != 206:
                raise FetchError(f"unexpected HTTP {response.status_code}")
            content_range = response.headers.get("Content-Range", "")
            match = _CONTENT_RANGE.match(content_range)
            if not match:
                raise FetchError(
                    f"missing or malformed Content-Range {content_range!r}"
                )
            got_start, got_last, total = (int(g) for g in match.groups())
            want_last = total - 1 if length is None else start + length - 1
            if (got_start, got_last) != (start, want_last):
                raise FetchError(
                    f"Content-Range {content_range!r} does not match the requested "
                    f"bytes {start}-{want_last}"
                )
            expected = want_last - start + 1
            declared = response.headers.get("Content-Length")
            if declared is not None and int(declared) != expected:
                raise FetchError(
                    f"Content-Length {declared} does not match the {expected} "
                    "bytes requested"
                )
            data = self._read(response)
        finally:
            response.close()
        if len(data) != expected:
            raise RetryableError(f"short read: {len(data)} of {expected} bytes")
        verify_message(data)
        return data, (total, response.headers.get("ETag"))

    # --------------------------------------------------------------------- http

    def _get_index(self, url: str) -> str:
        response = self._get(url, {"Accept-Encoding": "identity"})
        try:
            if response.status_code != 200:
                raise FetchError(f"unexpected HTTP {response.status_code}")
            data = self._read(response)
        finally:
            response.close()
        declared = response.headers.get("Content-Length")
        if declared is not None and int(declared) != len(data):
            raise RetryableError(f"short read: {len(data)} of {declared} bytes")
        with self._lock:
            self.index_bytes += len(data)
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError as e:
            raise RetryableError(f"index is not text: {e}") from e

    def _get_file(self, url: str, dest: str) -> None:
        response = self._get(url, {"Accept-Encoding": "identity"})
        try:
            if response.status_code != 200:
                raise FetchError(f"unexpected HTTP {response.status_code}")
            size = 0
            try:
                with open(dest, "wb") as f:
                    for chunk in response.iter_content(chunk_size=4 * 1024 * 1024):
                        f.write(chunk)
                        size += len(chunk)
            except requests.RequestException as e:
                raise RetryableError(f"transfer failed: {e}") from e
        finally:
            response.close()
        declared = response.headers.get("Content-Length")
        if declared is None or int(declared) != size:
            raise RetryableError(f"short read: {size} of {declared} bytes")

    def _get(self, url: str, headers: Dict[str, str]):
        """GET with the status codes sorted into retryable and not."""
        session = self._session
        if session is None:
            session = getattr(self._local, "session", None)
            if session is None:
                session = self._local.session = requests.Session()
        try:
            response = session.get(
                url, headers=headers, stream=True, timeout=self.timeout
            )
        except requests.RequestException as e:
            raise RetryableError(f"request failed: {e}") from e
        status = response.status_code
        if status in (408, 425, 429) or status >= 500:
            response.close()
            raise RetryableError(f"HTTP {status}")
        if status in (403, 404):
            # Public buckets answer 403 or 404 for a missing object
            response.close()
            raise FetchError(f"not found (HTTP {status})")
        return response

    @staticmethod
    def _read(response) -> bytes:
        try:
            return response.content
        except requests.RequestException as e:
            raise RetryableError(f"transfer failed: {e}") from e

    def _retry(self, what: str, func: Callable):
        for attempt in range(self.retries + 1):
            try:
                return func()
            except RetryableError as e:
                if attempt == self.retries:
                    raise FetchError(
                        f"{what}: {e} (gave up after {attempt + 1} attempts)"
                    ) from e
                delay = min(self.backoff * 2**attempt, self.max_backoff)
                delay *= 1 + random.random() / 4
                logger.warning(
                    f"{what}: {e}, retry {attempt + 1}/{self.retries} in {delay:.1f}s"
                )
                with self._lock:
                    self.retried += 1
                self._sleep(delay)
            except FetchError as e:
                raise FetchError(f"{what}: {e}") from e
