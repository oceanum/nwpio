"""Tests for byte-range fetching: resolution, integrity, retries and fallback."""

import pytest

from nwpio.providers import IndexFormatError, IndexRecord, get_provider
from nwpio.rangefetch import (
    FetchError,
    RangeFetchError,
    RetryableError,
    SelectionError,
    prepare_records,
    resolve_selection,
    verify_message,
)
from tests import fakes
from tests.fakes import make_message

WIND = [
    {"var": "UGRD", "level": "10 m above ground"},
    {"var": "VGRD", "level": "10 m above ground"},
]
PRATE = [{"var": "PRATE", "level": "surface", "step": "instant"}]
TMP = [{"var": "TMP", "level": "2 m above ground"}]
EC_WIND = [{"param": "10u", "levtype": "sfc"}, {"param": "10v", "levtype": "sfc"}]


def record(offset, length=None, **fields):
    return IndexRecord(offset, length, fields)


def fetch(fetcher, path, select, tmp_path):
    dest = tmp_path / "out.grib"
    result = fetcher.fetch_file(path, select, str(dest))
    return result, dest.read_bytes()


class TestPrepareRecords:
    def test_lengths_derived_from_next_offset(self):
        out = prepare_records([record(0), record(100), record(250)])
        assert [(r.offset, r.length) for r in out] == [
            (0, 100),
            (100, 150),
            (250, None),
        ]

    def test_explicit_lengths_kept_and_sorted(self):
        out = prepare_records([record(100, 40), record(0, 100)])
        assert [(r.offset, r.length) for r in out] == [(0, 100), (100, 40)]

    def test_gap_between_explicit_ranges_is_allowed(self):
        out = prepare_records([record(0, 90), record(100, 40)])
        assert out[0].length == 90

    def test_duplicate_offsets_raise(self):
        with pytest.raises(IndexFormatError, match="more than one entry at offset 100"):
            prepare_records([record(0), record(100), record(100)])

    def test_overlapping_ranges_raise(self):
        with pytest.raises(IndexFormatError, match="overlap"):
            prepare_records([record(0, 101), record(100, 40)])


class TestResolveSelection:
    provider = get_provider("gfs")
    records = [
        record(0, var="UGRD", level="10 m above ground", step="instant"),
        record(10, var="PRATE", level="surface", step="instant"),
        record(20, var="PRATE", level="surface", step="average"),
        record(30, var="VGRD", level="10 m above ground", step="instant"),
    ]

    def test_one_record_per_selector_in_file_order(self):
        out = resolve_selection(self.provider, self.records, list(reversed(WIND)))
        assert [(r.offset, r.length) for r in out] == [(0, 10), (30, None)]

    def test_last_message_has_no_known_length(self):
        out = resolve_selection(self.provider, self.records, [WIND[1]])
        assert out[0].length is None

    def test_zero_matches_raise(self):
        with pytest.raises(SelectionError, match="matches 0 messages"):
            resolve_selection(self.provider, self.records, [{"var": "GUST"}])

    def test_zero_matches_show_closest_records(self):
        selector = {"var": "PRATE", "level": "surface", "step": "max"}
        with pytest.raises(SelectionError, match="closest: .*average"):
            resolve_selection(self.provider, self.records, [selector])

    def test_multiple_matches_raise(self):
        selector = {"var": "PRATE", "level": "surface"}
        with pytest.raises(SelectionError, match="matches 2 messages"):
            resolve_selection(self.provider, self.records, [selector])

    def test_two_selectors_for_one_message_raise(self):
        select = [{"var": "UGRD"}, {"level": "10 m above ground", "var": "UGRD"}]
        with pytest.raises(SelectionError, match="already selected"):
            resolve_selection(self.provider, self.records, select)


class TestVerifyMessage:
    message = make_message("10u", 3)

    def test_good_message(self):
        verify_message(self.message)

    @pytest.mark.parametrize(
        "mutate, match",
        [
            (lambda m: m[:10], "too short"),
            (lambda m: b"XRIB" + m[4:], "does not start with GRIB"),
            (lambda m: m[:7] + b"\x01" + m[8:], "edition is 1"),
            (lambda m: m[:-10], "header declares"),
            (lambda m: m + bytes(10), "header declares"),
            (lambda m: m[:-4] + b"0000", "does not end with 7777"),
        ],
    )
    def test_bad_message(self, mutate, match):
        with pytest.raises(RetryableError, match=match):
            verify_message(mutate(self.message))


class TestFetch:
    def test_gfs_messages_fetched_from_primary(self, gfs, make_fetcher, tmp_path):
        fetcher = make_fetcher(gfs)
        path = gfs.paths[2]
        result, data = fetch(fetcher, path, WIND, tmp_path)
        messages = gfs.messages[path]
        assert data == messages[0] + messages[1]
        assert result.mirror == "gcs"
        assert fetcher.files_by_mirror == {"gcs": 1}
        assert fetcher.message_bytes == len(data)
        assert fetcher.messages == 2
        # Explicit, exact ranges and nothing from the other mirrors
        ranges = [r for url, r in gfs.session.requests if r]
        assert ranges == ["bytes=0-214", "bytes=215-429"]
        assert gfs.session.count("amazonaws|nomads") == 0

    def test_last_message_uses_open_ended_range(self, gfs, make_fetcher, tmp_path):
        path = gfs.paths[2]
        result, data = fetch(make_fetcher(gfs), path, TMP, tmp_path)
        assert data == gfs.messages[path][-1]
        assert result.records[0].length is None
        offset = sum(len(m) for m in gfs.messages[path][:-1])
        assert gfs.session.requests[-1][1] == f"bytes={offset}-"

    def test_ecmwf_messages_fetched(self, ecmwf, make_fetcher, tmp_path):
        path = ecmwf.paths[1]
        result, data = fetch(make_fetcher(ecmwf), path, EC_WIND, tmp_path)
        assert data == ecmwf.messages[path][0] + ecmwf.messages[path][1]
        assert [r.length for r in result.records] == [215, 215]
        assert ecmwf.session.count(r"\.index$") == 1

    def test_instant_and_averaged_fields_are_told_apart(
        self, gfs, make_fetcher, tmp_path
    ):
        path = gfs.paths[2]
        average = [{"var": "PRATE", "level": "surface", "step": "average"}]
        _, instant = fetch(make_fetcher(gfs), path, PRATE, tmp_path)
        _, averaged = fetch(make_fetcher(gfs), path, average, tmp_path)
        assert instant == gfs.messages[path][2]
        assert averaged == gfs.messages[path][3]


class TestIntegrity:
    """Each failure must be detected on every mirror, raise, and write nothing."""

    def fails(self, cycle, make_fetcher, tmp_path, match, path=None, select=WIND):
        fetcher = make_fetcher(cycle)
        dest = tmp_path / "out.grib"
        with pytest.raises(RangeFetchError, match=match) as error:
            fetcher.fetch_file(path or cycle.paths[2], select, str(dest))
        assert not dest.exists()
        # Every mirror is named in the error
        for mirror in fetcher.mirrors:
            assert f"{mirror.name}: " in str(error.value)
        return fetcher

    def test_short_read(self, gfs, make_fetcher, tmp_path):
        gfs.session.fail(r"f002$", fakes.short_read, times=99)
        fetcher = self.fails(gfs, make_fetcher, tmp_path, "short read: 208 of 215")
        # Retried on each mirror before giving up
        assert fetcher.retried == fetcher.retries * len(fetcher.mirrors)

    def test_200_instead_of_206(self, gfs, make_fetcher, tmp_path):
        gfs.session.fail(r"f002$", fakes.ignore_range, times=99)
        fetcher = self.fails(gfs, make_fetcher, tmp_path, "ignored the Range header")
        # A server ignoring Range will not change its mind: no retries
        assert fetcher.retried == 0

    def test_wrong_content_range(self, gfs, make_fetcher, tmp_path):
        gfs.session.fail(r"f002$", fakes.shifted_range, times=99)
        self.fails(gfs, make_fetcher, tmp_path, "does not match the requested")

    def test_missing_content_range(self, gfs, make_fetcher, tmp_path):
        def fault(response):
            return fakes.FakeResponse(206, response.content, {})

        gfs.session.fail(r"f002$", fault, times=99)
        self.fails(gfs, make_fetcher, tmp_path, "malformed Content-Range")

    def test_wrong_header_length(self, gfs, make_fetcher, tmp_path):
        fault = fakes.corrupt(8, (9999).to_bytes(8, "big"))
        gfs.session.fail(r"f002$", fault, times=99)
        self.fails(gfs, make_fetcher, tmp_path, "header declares 9999 bytes")

    def test_missing_7777(self, gfs, make_fetcher, tmp_path):
        gfs.session.fail(r"f002$", fakes.corrupt(-4, b"abcd"), times=99)
        self.fails(gfs, make_fetcher, tmp_path, "does not end with 7777")

    def test_not_a_grib_message(self, gfs, make_fetcher, tmp_path):
        gfs.session.fail(r"f002$", fakes.corrupt(0, b"<htm"), times=99)
        self.fails(gfs, make_fetcher, tmp_path, "does not start with GRIB")

    def test_wrong_edition(self, gfs, make_fetcher, tmp_path):
        gfs.session.fail(r"f002$", fakes.corrupt(7, b"\x01"), times=99)
        self.fails(gfs, make_fetcher, tmp_path, "edition is 1")

    def test_stale_index_is_caught_by_the_message_checks(
        self, gfs, make_fetcher, tmp_path
    ):
        # Indexes describing some other file: offsets land mid-message
        for name in ("gcs", "aws", "nomads"):
            url = gfs.url(name, gfs.paths[2], index=True)
            text = gfs.session.objects[url].decode()
            gfs.session.objects[url] = text.replace(":215:", ":200:").encode()
        self.fails(gfs, make_fetcher, tmp_path, "GRIB")

    def test_ecmwf_length_disagreeing_with_message(self, ecmwf, make_fetcher, tmp_path):
        for name in ("gcs", "aws", "ecmwf"):
            url = ecmwf.url(name, ecmwf.paths[1], index=True)
            text = ecmwf.session.objects[url].decode()
            ecmwf.session.objects[url] = text.replace(
                '"_offset": 0, "_length": 215', '"_offset": 0, "_length": 200'
            ).encode()
        self.fails(
            ecmwf,
            make_fetcher,
            tmp_path,
            "header declares 215 bytes, received 200",
            path=ecmwf.paths[1],
            select=EC_WIND,
        )

    def test_zero_matches_for_a_selector(self, gfs, make_fetcher, tmp_path):
        select = [*WIND, {"var": "GUST", "level": "surface"}]
        self.fails(gfs, make_fetcher, tmp_path, "matches 0 messages", select=select)
        # Nothing is fetched for the selectors that did match
        assert gfs.session.count(r"f002$") == 0

    def test_multiple_matches_for_a_selector(self, gfs, make_fetcher, tmp_path):
        select = [{"var": "PRATE", "level": "surface"}]
        self.fails(gfs, make_fetcher, tmp_path, "matches 2 messages", select=select)
        assert gfs.session.count(r"f002$") == 0

    def test_index_present_but_grib_missing(self, gfs, make_fetcher, tmp_path):
        for name in ("gcs", "aws", "nomads"):
            gfs.remove(name, gfs.paths[2])
        fetcher = self.fails(gfs, make_fetcher, tmp_path, r"not found \(HTTP 404\)")
        # Not found is final for a mirror: no retries, no waiting
        assert fetcher.retried == 0 and fetcher.sleeps == []

    def test_index_missing(self, gfs, make_fetcher, tmp_path):
        for name in ("gcs", "aws", "nomads"):
            gfs.remove(name, gfs.paths[2], index=True)
        self.fails(gfs, make_fetcher, tmp_path, r"index .*not found \(HTTP 404\)")
        assert gfs.session.count(r"f002$") == 0

    def test_truncated_index(self, gfs, make_fetcher, tmp_path):
        gfs.session.fail(r"f002\.idx$", fakes.short_read, times=99)
        self.fails(gfs, make_fetcher, tmp_path, "short read")

    def test_unsound_index(self, gfs, make_fetcher, tmp_path):
        for name in ("gcs", "aws", "nomads"):
            url = gfs.url(name, gfs.paths[2], index=True)
            text = gfs.session.objects[url].decode()
            gfs.session.objects[url] = text.replace("2:215:", "2:0:").encode()
        self.fails(gfs, make_fetcher, tmp_path, "more than one entry at offset 0")

    def test_object_replaced_during_fetch(self, gfs, make_fetcher, tmp_path):
        def new_etag(response):
            return fakes.FakeResponse(
                206, response.content, {**response.headers, "ETag": "other"}
            )

        for name in ("gcs", "aws", "nomads"):
            gfs.session.fail(rf"{gfs.mirror(name).base_url}.*f002$", new_etag)
        self.fails(gfs, make_fetcher, tmp_path, "changed during the fetch")


class TestRetries:
    @pytest.mark.parametrize(
        "fault",
        [
            fakes.connection_error,
            fakes.status(503),
            fakes.status(429),
            fakes.short_read,
            fakes.corrupt(-4, b"abcd"),
        ],
    )
    def test_retry_then_success(self, gfs, make_fetcher, tmp_path, fault):
        gfs.session.fail(r"storage.googleapis.*f002$", fault, times=2)
        fetcher = make_fetcher(gfs)
        result, data = fetch(fetcher, gfs.paths[2], WIND, tmp_path)
        assert data == b"".join(gfs.messages[gfs.paths[2]][:2])
        # Recovered on the primary, with growing waits, without touching a mirror
        assert result.mirror == "gcs"
        assert fetcher.retried == 2
        assert len(fetcher.sleeps) == 2 and fetcher.sleeps[1] > fetcher.sleeps[0] >= 1
        assert gfs.session.count("amazonaws|nomads") == 0

    def test_index_retry_then_success(self, gfs, make_fetcher, tmp_path):
        gfs.session.fail(r"storage.googleapis.*f002\.idx$", fakes.status(500))
        fetcher = make_fetcher(gfs)
        result, _ = fetch(fetcher, gfs.paths[2], WIND, tmp_path)
        assert result.mirror == "gcs" and fetcher.retried == 1

    def test_gives_up_after_configured_retries(self, gfs, make_fetcher, tmp_path):
        gfs.session.fail(r"storage.googleapis.*f002$", fakes.status(503), times=99)
        fetcher = make_fetcher(gfs, mirrors=["gcs"], retries=2)
        with pytest.raises(RangeFetchError, match="gave up after 3 attempts"):
            fetcher.fetch_file(gfs.paths[2], WIND, str(tmp_path / "out.grib"))
        assert gfs.session.count(r"f002$") == 3

    def test_waits_are_capped(self, gfs, make_fetcher, tmp_path):
        """A throttled mirror is waited out with evenly spaced attempts."""
        gfs.session.fail(r"storage.googleapis.*f002$", fakes.status(503), times=8)
        fetcher = make_fetcher(gfs, retries=10, backoff=2, max_backoff=10)
        result, _ = fetch(fetcher, gfs.paths[2], WIND, tmp_path)
        assert result.mirror == "gcs" and fetcher.retried == 8
        # 2, 4, 8, then capped at 10, each with up to a quarter of jitter
        assert all(s <= 10 * 1.25 for s in fetcher.sleeps)
        assert all(s >= 10 for s in fetcher.sleeps[3:])
        assert fetcher.sleeps[0] < 2 * 1.25


class TestFallback:
    def test_grib_missing_on_primary(self, gfs, make_fetcher, tmp_path, caplog):
        """The 2026-11-17 incident: idx present on the primary, GRIB gone."""
        path = gfs.paths[2]
        gfs.remove("gcs", path)
        fetcher = make_fetcher(gfs)
        with caplog.at_level("WARNING"):
            result, data = fetch(fetcher, path, WIND, tmp_path)
        assert data == b"".join(gfs.messages[path][:2])
        assert result.mirror == "aws"
        assert fetcher.files_by_mirror == {"aws": 1}
        assert f"FALLBACK {path}: served by mirror aws after gcs:" in caplog.text
        assert "served by: aws=1" in fetcher.summary()

    def test_falls_through_to_last_mirror(self, gfs, make_fetcher, tmp_path):
        """f119 of the incident: nothing on gcs, nothing at all on aws."""
        path = gfs.paths[2]
        gfs.remove("gcs", path)
        gfs.remove("aws", path)
        gfs.remove("aws", path, index=True)
        result, data = fetch(make_fetcher(gfs), path, WIND, tmp_path)
        assert result.mirror == "nomads"
        assert data == b"".join(gfs.messages[path][:2])

    def test_next_mirror_uses_its_own_index(self, gfs, make_fetcher, tmp_path):
        path = gfs.paths[2]
        gfs.remove("gcs", path)
        # Same messages laid out in another order on aws
        gfs.publish("aws", 2, order=[4, 3, 2, 1, 0])
        result, data = fetch(make_fetcher(gfs), path, WIND, tmp_path)
        assert result.mirror == "aws"
        assert data == gfs.messages[path][1] + gfs.messages[path][0]
        assert gfs.session.count(r"amazonaws.*\.idx$") == 1

    def test_file_never_mixes_mirrors(self, gfs, make_fetcher, tmp_path):
        path = gfs.paths[2]
        # First message is served by the primary, the second keeps failing
        served = []

        def fault(response):
            served.append(response)
            return response if len(served) == 1 else fakes.FakeResponse(503)

        gfs.session.fail(r"storage.googleapis.*f002$", fault, times=99)
        fetcher = make_fetcher(gfs)
        result, data = fetch(fetcher, path, WIND, tmp_path)
        assert result.mirror == "aws"
        # Both messages were requested again from aws
        assert gfs.session.count(r"amazonaws.*f002$") == 2
        assert fetcher.message_bytes == len(data)

    def test_selector_failing_on_one_mirror_only(self, gfs, make_fetcher, tmp_path):
        """Mirrors can name a field differently, as the GFS idx on AWS does."""
        path = gfs.paths[2]
        url = gfs.url("gcs", path, index=True)
        text = gfs.session.objects[url].decode()
        gfs.session.objects[url] = text.replace("UGRD", "UWND").encode()
        result, _ = fetch(make_fetcher(gfs), path, WIND, tmp_path)
        assert result.mirror == "aws"

    def test_other_files_still_start_at_the_primary(self, gfs, make_fetcher, tmp_path):
        gfs.remove("gcs", gfs.paths[1])
        fetcher = make_fetcher(gfs)
        for path in gfs.paths:
            fetch(fetcher, path, WIND, tmp_path)
        assert fetcher.files_by_mirror == {"gcs": 3, "aws": 1}

    def test_configured_mirror_order(self, gfs, make_fetcher, tmp_path):
        result, _ = fetch(
            make_fetcher(gfs, ["aws", "gcs"]), gfs.paths[2], WIND, tmp_path
        )
        assert result.mirror == "aws"
        assert gfs.session.count("storage.googleapis") == 0

    def test_capped_mirror_serves_a_limited_number_of_files(
        self, make_fetcher, tmp_path
    ):
        """A rate-limited last resort must not become the feed for a cycle."""
        cycle = fakes.Cycle("gfs", max_lead_time=12, mirrors=["nomads"])
        fetcher = make_fetcher(cycle)
        limit = cycle.mirror("nomads").max_files
        for path in cycle.paths[:limit]:
            assert fetch(fetcher, path, WIND, tmp_path)[0].mirror == "nomads"
        before = cycle.session.count("nomads")
        with pytest.raises(RangeFetchError, match=f"limited to {limit} files per task"):
            fetcher.fetch_file(cycle.paths[limit], WIND, str(tmp_path / "x.grib"))
        # Refused without sending it another request
        assert cycle.session.count("nomads") == before


class TestWholeFileDownload:
    def test_download(self, gfs, make_fetcher, tmp_path):
        dest = tmp_path / "whole.grib"
        mirror = make_fetcher(gfs).download_file(gfs.paths[2], str(dest))
        assert mirror.name == "gcs"
        assert dest.read_bytes() == b"".join(gfs.messages[gfs.paths[2]])

    def test_skips_capped_mirrors(self, gfs, make_fetcher, tmp_path):
        gfs.remove("gcs", gfs.paths[2])
        gfs.remove("aws", gfs.paths[2])
        with pytest.raises(RangeFetchError):
            make_fetcher(gfs).download_file(gfs.paths[2], str(tmp_path / "w.grib"))
        assert gfs.session.count("nomads") == 0

    def test_read_index_error_names_the_url(self, gfs, make_fetcher):
        gfs.remove("gcs", gfs.paths[2], index=True)
        with pytest.raises(FetchError, match=r"f002\.idx: not found"):
            make_fetcher(gfs).read_index(gfs.mirror("gcs"), gfs.paths[2])
