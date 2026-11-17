"""Tests for the provider index parsers, selectors and mirrors."""

import json

import pytest

from nwpio.providers import (
    ECMWFProvider,
    GFSProvider,
    IndexFormatError,
    get_provider,
)

IDX = """\
1:0:d=2026111712:PRMSL:mean sea level:118 hour fcst:
2:990253:d=2026111712:UGRD:10 m above ground:118 hour fcst:
3:1947499:d=2026111712:PRATE:surface:118 hour fcst:
4:2625000:d=2026111712:PRATE:surface:114-118 hour ave fcst:
5:3300000:d=2026111712:APCP:surface:0-5 day acc fcst:
6:3400000:d=2026111712:TMAX:2 m above ground:114-118 hour max fcst:
7:3500000:d=2026111712:TMIN:2 m above ground:114-118 hour min fcst:
"""


def index_line(**fields):
    row = {"date": "20261117", "time": "0000", "step": "3", "levtype": "sfc"}
    return json.dumps({**row, **fields})


class TestGFS:
    def test_parse(self):
        records = GFSProvider().parse_index(IDX)
        assert [r.offset for r in records] == [
            0,
            990253,
            1947499,
            2625000,
            3300000,
            3400000,
            3500000,
        ]
        # idx files carry start offsets only
        assert all(r.length is None for r in records)
        assert records[1].fields == {
            "var": "UGRD",
            "level": "10 m above ground",
            "step": "instant",
        }
        assert records[1].info == {"date": "d=2026111712", "forecast": "118 hour fcst"}
        assert [r.fields["step"] for r in records] == [
            "instant",
            "instant",
            "instant",
            "average",
            "accumulation",
            "max",
            "min",
        ]

    @pytest.mark.parametrize(
        "forecast, kind",
        [
            ("anl", "instant"),
            ("0 hour fcst", "instant"),
            ("384 hour fcst", "instant"),
            ("0-6 hour ave fcst", "average"),
            ("120-123 hour acc fcst", "accumulation"),
            ("0-16 day acc fcst", "accumulation"),
            ("6-12 hour max fcst", "max"),
            ("6-12 hour min fcst", "min"),
        ],
    )
    def test_step_kind(self, forecast, kind):
        assert GFSProvider().step_kind(forecast) == kind

    @pytest.mark.parametrize(
        "forecast",
        ["", "118 hour", "6 hour ave fcst", "0-6 hour avg fcst", "3 min fcst", "ANL"],
    )
    def test_unrecognised_forecast_field_raises(self, forecast):
        line = f"1:0:d=2026111712:PRATE:surface:{forecast}:\n"
        with pytest.raises(IndexFormatError, match="Unrecognised forecast field"):
            GFSProvider().parse_index(line)

    def test_sub_message_entries_raise(self):
        text = (
            "1.1:0:d=2026111712:UGRD:10 m above ground:anl:\n"
            "1.2:0:d=2026111712:VGRD:10 m above ground:anl:\n"
        )
        with pytest.raises(IndexFormatError, match="Sub-message"):
            GFSProvider().parse_index(text)

    @pytest.mark.parametrize(
        "text, match",
        [
            ("", "Empty"),
            ("1:0:d=2026111712:UGRD:10 m above ground\n", "Malformed"),
            ("1:0:d=2026111712:UGRD:10 m above ground:anl:ENS=low-res ctl:\n", "Malf"),
            ("1:x:d=2026111712:UGRD:10 m above ground:anl:\n", "Malformed"),
            ("<html>Over rate limit</html>\n", "Malformed"),
            # A truncated or spliced idx: numbering does not run 1, 2, 3...
            ("2:0:d=2026111712:UGRD:10 m above ground:anl:\n", "numbered 2"),
        ],
    )
    def test_malformed_idx_raises(self, text, match):
        with pytest.raises(IndexFormatError, match=match):
            GFSProvider().parse_index(text)

    def test_index_path(self):
        assert GFSProvider().index_path("a/gfs.t12z.f118") == "a/gfs.t12z.f118.idx"

    def test_matching_is_exact(self):
        provider = GFSProvider()
        records = provider.parse_index(IDX)

        def match(selector):
            return [r.offset for r in records if provider.matches(r, selector)]

        assert match({"var": "UGRD", "level": "10 m above ground"}) == [990253]
        assert match({"var": "PRATE", "level": "surface"}) == [1947499, 2625000]
        assert match({"var": "PRATE", "level": "surface", "step": "instant"}) == [
            1947499
        ]
        # No prefix, case or pattern matching
        assert match({"var": "UGRD", "level": "10 m"}) == []
        assert match({"var": "ugrd"}) == []
        assert match({"var": "PRA.*"}) == []

    def test_check_selector(self):
        provider = GFSProvider()
        provider.check_selector({"var": "PRATE", "level": "surface", "step": "max"})
        with pytest.raises(ValueError, match="Unknown select field"):
            provider.check_selector({"var": "PRATE", "forecast": "118 hour fcst"})
        with pytest.raises(ValueError, match="Unknown step kind"):
            provider.check_selector({"var": "PRATE", "step": "avg"})

    def test_selector_for_and_describe(self):
        provider = GFSProvider()
        record = provider.parse_index(IDX)[3]
        selector = provider.selector_for(record)
        assert selector == {"var": "PRATE", "level": "surface", "step": "average"}
        assert provider.describe(record, selector) == "N-N hour ave fcst"


class TestECMWF:
    def test_parse(self):
        text = "\n".join(
            [
                index_line(param="10u", _offset=0, _length=100),
                index_line(
                    param="t", levtype="pl", levelist="850", _offset=100, _length=50
                ),
                index_line(param="10u", number="7", _offset=150, _length=25),
            ]
        )
        records = ECMWFProvider().parse_index(text)
        assert [(r.offset, r.length) for r in records] == [
            (0, 100),
            (100, 50),
            (150, 25),
        ]
        assert records[0].fields == {"levtype": "sfc", "param": "10u"}
        # Cycle and lead time are not matchable
        assert records[0].info == {"date": "20261117", "time": "0000", "step": "3"}
        assert records[1].fields["levelist"] == "850"
        assert records[2].fields["number"] == "7"

    @pytest.mark.parametrize(
        "text",
        [
            "",
            "not json",
            "[1, 2]",
            index_line(param="10u", _offset=0),
            index_line(param="10u", _offset="0", _length=10),
            index_line(param="10u", _offset=0, _length=0),
            index_line(param="10u", _offset=-1, _length=10),
            index_line(_offset=0, _length=10),
        ],
    )
    def test_malformed_index_raises(self, text):
        with pytest.raises(IndexFormatError):
            ECMWFProvider().parse_index(text)

    def test_index_path(self):
        provider = ECMWFProvider()
        assert provider.index_path("a/x-3h-oper-fc.grib2") == "a/x-3h-oper-fc.index"
        assert (
            provider.index_path("a/x-3h-oper-fc-sfc.grib2")
            == "a/x-3h-oper-fc-sfc.index"
        )
        with pytest.raises(ValueError):
            provider.index_path("a/x.grib")

    def test_check_selector_rejects_cycle_and_lead_time(self):
        provider = ECMWFProvider()
        provider.check_selector({"param": "10u", "levtype": "sfc", "number": "3"})
        for key in ("step", "date", "time"):
            with pytest.raises(ValueError, match="change with the cycle"):
                provider.check_selector({"param": "10u", key: "3"})

    def test_selector_for(self):
        provider = ECMWFProvider()
        line = index_line(
            param="t",
            levtype="pl",
            levelist="850",
            number="7",
            stream="enfo",
            _offset=0,
            _length=5,
        )
        record = provider.parse_index(line)[0]
        selector = provider.selector_for(record)
        assert selector == {
            "param": "t",
            "levtype": "pl",
            "levelist": "850",
            "number": "7",
        }
        assert provider.describe(record, selector) == "stream=enfo"


class TestMirrors:
    def test_order(self):
        assert [m.name for m in get_provider("gfs").get_mirrors()] == [
            "gcs",
            "aws",
            "nomads",
        ]
        for product in ("ecmwf-hres", "ecmwf-ens"):
            assert [m.name for m in get_provider(product).get_mirrors()] == [
                "gcs",
                "aws",
                "ecmwf",
            ]

    def test_rate_limited_servers_are_last_and_capped(self):
        for product in ("gfs", "ecmwf-hres"):
            *cloud, last = get_provider(product).get_mirrors()
            assert all(m.max_files is None for m in cloud)
            assert last.max_files is not None

    def test_named_subset_keeps_given_order(self):
        provider = get_provider("gfs")
        assert [m.name for m in provider.get_mirrors(["aws", "gcs"])] == ["aws", "gcs"]
        with pytest.raises(ValueError, match="Unknown mirror"):
            provider.get_mirrors(["gcs", "azure"])
        with pytest.raises(ValueError, match="Duplicate"):
            provider.get_mirrors(["gcs", "gcs"])

    def test_url(self):
        mirror = get_provider("gfs").get_mirrors(["aws"])[0]
        assert mirror.url("a/b") == "https://noaa-gfs-bdp-pds.s3.amazonaws.com/a/b"

    def test_unknown_product(self):
        with pytest.raises(ValueError, match="No byte-range provider"):
            get_provider("icon")
