"""Tests for the select authoring tools: inventory and check-select."""

import sys

import pytest
import yaml
from typer.testing import CliRunner

from nwpio import inventory as inv
from nwpio.cli import app
from tests import fakes

runner = CliRunner()
PRATE_FILTER = {"stepType": "instant", "typeOfLevel": "surface", "shortName": "prate"}
WIND_FILTER = {"typeOfLevel": "heightAboveGround", "level": 10}
GOOD = {"var": "PRATE", "level": "surface", "step": "instant"}
AMBIGUOUS = {"var": "PRATE", "level": "surface"}
AVERAGE = {"var": "PRATE", "level": "surface", "step": "average"}


def test_format_selector_is_valid_yaml():
    for selector in (GOOD, {"param": "t", "levelist": "850"}, {"var": "NO"}):
        text = inv.format_selector(selector)
        assert text.startswith("{") and "\n" not in text
        assert yaml.safe_load(text) == selector


class TestInventory:
    def test_joins_index_records_to_messages(self, gfs, make_fetcher):
        result = inv.inventory(make_fetcher(gfs), gfs.paths[2])
        assert result.mirror == "gcs"
        assert result.problems == [] and result.select == []
        assert [r.offset for r in result.rows] == [0, 215, 430, 645, 884]
        row = result.rows[3]
        assert row.record.fields == AVERAGE
        assert row.record.info["forecast"] == "1-2 hour ave fcst"
        assert row.keys == {
            "shortName": "prate",
            "typeOfLevel": "surface",
            "level": 0,
            "stepType": "avg",
            "cfVarName": "prate",
        }

    def test_select_block_for_a_filter(self, gfs, make_fetcher):
        result = inv.inventory(make_fetcher(gfs), gfs.paths[2], PRATE_FILTER)
        assert result.select == [GOOD]
        assert [r.selected for r in result.rows] == [False, False, True, False, False]
        text = inv.format_inventory(result, only_selected=True)
        assert "select:\n  - {var: PRATE, level: surface, step: instant}" in text
        assert "2 hour fcst" in text and "ave fcst" not in text

    def test_filter_with_list_values(self, gfs, make_fetcher):
        filter_by_keys = {**WIND_FILTER, "shortName": ["10u", "10v"]}
        result = inv.inventory(make_fetcher(gfs), gfs.paths[2], filter_by_keys)
        assert result.select == [
            {"var": "UGRD", "level": "10 m above ground", "step": "instant"},
            {"var": "VGRD", "level": "10 m above ground", "step": "instant"},
        ]

    def test_message_kept_by_a_loose_filter_but_not_wanted(self, gfs, make_fetcher):
        """Like GFS wind100m: the level filter also keeps TMP at that level."""
        loose = {"typeOfLevel": "heightAboveGround"}
        result = inv.inventory(
            make_fetcher(gfs), gfs.paths[2], loose, variables=["u10", "v10"]
        )
        assert [s["var"] for s in result.select] == ["UGRD", "VGRD"]
        assert len(result.notes) == 1 and "2t (t2m)" in result.notes[0]
        assert "NOTES:" in inv.format_inventory(result)

    def test_ecmwf_select_block(self, ecmwf, make_fetcher):
        result = inv.inventory(make_fetcher(ecmwf), ecmwf.paths[1], WIND_FILTER)
        assert result.select == [
            {"param": "10u", "levtype": "sfc"},
            {"param": "10v", "levtype": "sfc"},
        ]
        assert result.problems == []

    def test_index_disagreeing_with_file_is_reported(self, gfs, make_fetcher):
        url = gfs.url("gcs", gfs.paths[2], index=True)
        text = gfs.session.objects[url].decode()
        gfs.session.objects[url] = text.replace(":430:", ":440:").encode()
        result = inv.inventory(make_fetcher(gfs), gfs.paths[2], PRATE_FILTER)
        assert "message at offset 430 has no index entry" in result.problems
        assert "index entry at offset 440 is not a message start" in result.problems
        assert "PROBLEMS:" in inv.format_inventory(result)

    def test_keeps_and_reuses_the_grib_file(self, gfs, make_fetcher, tmp_path):
        kept = tmp_path / "kept.grib"
        inv.inventory(make_fetcher(gfs), gfs.paths[2], grib_file=str(kept))
        assert kept.read_bytes() == b"".join(gfs.messages[gfs.paths[2]])
        before = gfs.session.count(r"f002$")
        inv.inventory(make_fetcher(gfs), gfs.paths[2], grib_file=str(kept))
        assert gfs.session.count(r"f002$") == before


class TestCheckSelect:
    def check(self, cycle, make_fetcher, select, mirror="gcs"):
        report = inv.check_select(
            make_fetcher(cycle), cycle.mirror(mirror), cycle.keys, {"task": select}
        )
        return report["task"]

    def test_reads_only_indexes(self, gfs, make_fetcher):
        (check,) = self.check(gfs, make_fetcher, [GOOD])
        assert check.ok and check.nfiles == 4
        assert all(url.endswith(".idx") for url, _ in gfs.session.requests)
        assert len(gfs.session.requests) == 4

    def test_reports_how_the_index_entry_varies_with_lead_time(self, gfs, make_fetcher):
        (check,) = self.check(gfs, make_fetcher, [GOOD])
        assert check.descriptions == {"anl": 1, "N hour fcst": 3}
        assert check.examples == {"anl": 0, "N hour fcst": 1}

    def test_ambiguous_selector_passes_only_at_the_analysis(self, gfs, make_fetcher):
        """What an inventory of f000 alone would not reveal."""
        (check,) = self.check(gfs, make_fetcher, [AMBIGUOUS])
        assert not check.ok
        assert sorted(check.failures) == [1, 2, 3]
        assert check.failures[2].startswith("2 matches")

    def test_field_absent_from_the_analysis(self, gfs, make_fetcher):
        (check,) = self.check(gfs, make_fetcher, [AVERAGE])
        assert check.failures == {0: "0 matches"}

    def test_missing_index_fails(self, gfs, make_fetcher):
        gfs.remove("gcs", gfs.paths[3], index=True)
        (check,) = self.check(gfs, make_fetcher, [GOOD])
        assert list(check.failures) == [3]
        assert "index unavailable" in check.failures[3]

    def test_ecmwf(self, ecmwf, make_fetcher):
        select = [{"param": "10u", "levtype": "sfc"}, {"param": "nope"}]
        good, bad = self.check(ecmwf, make_fetcher, select)
        assert good.ok and good.descriptions == {"domain=g type=fc stream=oper": 3}
        assert sorted(bad.failures) == [0, 3, 6]

    def test_format(self, gfs, make_fetcher):
        report = {"pratesfc": self.check(gfs, make_fetcher, [GOOD, AMBIGUOUS])}
        text = inv.format_check(report)
        assert "OK   {var: PRATE, level: surface, step: instant}" in text
        assert "exactly one match in 4/4 files" in text
        assert "index entry: anl [1 files, first at 0h]" in text
        assert "FAIL {var: PRATE, level: surface}" in text
        assert (
            "FAILED at 1h, 2h, 3h: 2 matches (N hour fcst; N-N hour ave fcst)" in text
        )


@pytest.fixture
def cli(gfs, tmp_path, monkeypatch):
    """Invoke the CLI on a config for the fake GFS cycle, with the network faked."""
    monkeypatch.setattr("nwpio.rangefetch.requests.Session", lambda: gfs.session)
    monkeypatch.setattr("nwpio.rangefetch.time.sleep", lambda seconds: None)

    def invoke(*args, tasks=None, download=None):
        common = dict(variables=["prate"], filter_by_keys=PRATE_FILTER)
        tasks = tasks or {"pratesfc": {"select": [GOOD]}}
        config = {
            "download": {
                "product": "gfs",
                "resolution": "0p25",
                "max_lead_time": 3,
                **(download or {}),
            },
            "process": {
                name: {**common, "zarr_path": str(tmp_path / f"{name}.zarr"), **task}
                for name, task in tasks.items()
            },
        }
        path = tmp_path / "config.yaml"
        path.write_text(yaml.safe_dump(config, sort_keys=False))
        args = [args[0], "--config", str(path), "--cycle", "2026-11-17T06:00:00"] + [
            *args[1:]
        ]
        return runner.invoke(app, args, env={"COLUMNS": "200"})

    return invoke


class TestCommands:
    def test_check_select_ok(self, cli, gfs):
        result = cli("check-select")
        assert result.exit_code == 0, result.output
        assert "gfs 0p25 cycle 2026-11-17 06z, mirror gcs, 4 files" in result.output
        assert "RESULT: all select entries OK" in result.output
        assert gfs.session.count("amazonaws|nomads") == 0

    def test_check_select_failure_exits_1(self, cli):
        tasks = {"good": {"select": [GOOD]}, "bad": {"select": [AMBIGUOUS]}}
        result = cli("check-select", tasks=tasks)
        assert result.exit_code == 1
        assert "RESULT: FAILED" in result.output
        assert "FAIL {var: PRATE, level: surface}" in result.output

    def test_check_select_task_and_mirrors(self, cli, gfs):
        tasks = {"good": {"select": [GOOD]}, "bad": {"select": [AMBIGUOUS]}}
        result = cli(
            "check-select", "--task", "good", "--mirror", "aws", "--mirror", "gcs",
            tasks=tasks,
        )  # fmt: skip
        assert result.exit_code == 0, result.output
        assert "mirror aws" in result.output and "mirror gcs" in result.output
        assert "bad:" not in result.output
        assert gfs.session.count("nomads") == 0

    def test_check_select_without_select_fails(self, cli):
        assert cli("check-select", tasks={"plain": {}}).exit_code == 1

    def test_inventory_prints_select_block(self, cli):
        result = cli("inventory", "--lead-time", "2", "--task", "pratesfc")
        assert result.exit_code == 0, result.output
        assert "- {var: PRATE, level: surface, step: instant}" in result.output

    def test_inventory_filter_keys_and_all(self, cli):
        result = cli(
            "inventory", "--lead-time", "2", "--all",
            "--filter-keys", '{"shortName": "2t"}',
        )  # fmt: skip
        assert result.exit_code == 0, result.output
        assert "- {var: TMP, level: 2 m above ground, step: instant}" in result.output
        assert "UGRD" in result.output

    def test_inventory_no_match_exits_1(self, cli):
        result = cli("inventory", "--filter-keys", '{"shortName": "gust"}')
        assert result.exit_code == 1
        assert "No message matches" in result.output

    def test_inventory_unknown_lead_time(self, cli):
        assert cli("inventory", "--lead-time", "7").exit_code == 1


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="decoding GRIB with cfgrib crashes the interpreter on the Windows CI runner",
)
class TestRunWithRangeFetch:
    def test_run(self, cli, gfs, tmp_path):
        tasks = {"pratesfc": {"select": [GOOD], "fetch": "range"}}
        result = cli("run", "--process-from-source", tasks=tasks)
        assert result.exit_code == 0, result.output
        assert "Byte-range fetch, mirrors in order: gcs, aws, nomads" in result.output
        assert (tmp_path / "pratesfc.zarr" / ".zmetadata").exists()
        # One index and one message per file, nothing else
        assert len(gfs.session.requests) == 8

    def test_configured_mirrors(self, cli, gfs):
        tasks = {"pratesfc": {"select": [GOOD], "fetch": "range"}}
        result = cli(
            "run", "--process-from-source", tasks=tasks,
            download={"mirrors": ["aws", "gcs"]},
        )  # fmt: skip
        assert result.exit_code == 0, result.output
        assert gfs.session.count("storage.googleapis|nomads") == 0

    def test_configured_retries(self, cli, gfs):
        # One 503 on the primary: without retries the file goes to the next mirror
        gfs.session.fail(r"storage.googleapis.*f002$", fakes.status(503))
        tasks = {"pratesfc": {"select": [GOOD], "fetch": "range"}}
        result = cli(
            "run", "--process-from-source", tasks=tasks,
            download={"fetch_retries": 0},
        )  # fmt: skip
        assert result.exit_code == 0, result.output
        assert gfs.session.count(r"storage.googleapis.*f002$") == 1
        assert gfs.session.count(r"amazonaws.*f002$") == 1

    def test_failure_exits_1_without_output(self, cli, gfs, tmp_path):
        for name in ("gcs", "aws", "nomads"):
            gfs.remove(name, gfs.paths[2])
        tasks = {"pratesfc": {"select": [GOOD], "fetch": "range"}}
        result = cli("run", "--process-from-source", tasks=tasks)
        assert result.exit_code == 1
        assert not (tmp_path / "pratesfc.zarr").exists()

    def test_requires_process_from_source(self, cli):
        tasks = {"pratesfc": {"select": [GOOD], "fetch": "range"}}
        assert cli("run", "--skip-download", tasks=tasks).exit_code == 1

    def test_shadow_task_beside_a_whole_file_task(self, cli, gfs, tmp_path):
        """One task switched to range fetch with its own output path, the other
        left on the whole-file path, in the same config."""
        from unittest.mock import patch

        tasks = {
            "pratesfc": {},
            "pratesfc-shadow": {"select": [GOOD], "fetch": "range"},
        }
        # The shadow task must not depend on the primary bucket's file list
        with patch("nwpio.sources.GFSSource.get_file_list") as listing:
            listing.side_effect = RuntimeError("whole-file listing used")
            result = cli(
                "run", "--process-from-source", "--process-task", "pratesfc-shadow",
                tasks=tasks,
            )  # fmt: skip
        assert result.exit_code == 0, result.output
        assert (tmp_path / "pratesfc-shadow.zarr").exists()
        assert not (tmp_path / "pratesfc.zarr").exists()
