"""Tests for processing with byte-range fetch, against the whole-file path."""

import sys
from unittest.mock import MagicMock, patch

import pytest
import xarray as xr

from nwpio.config import ProcessConfig
from nwpio.processor import GribProcessor
from tests import fakes

pytestmark = pytest.mark.skipif(
    sys.platform == "win32",
    reason="decoding GRIB with cfgrib crashes the interpreter on the Windows CI runner",
)

GFS_TASKS = {
    "wind10m": dict(
        variables=["u10", "v10"],
        filter_by_keys={
            "typeOfLevel": "heightAboveGround",
            "level": 10,
            "shortName": ["10u", "10v"],
        },
        select=[
            {"var": "UGRD", "level": "10 m above ground"},
            {"var": "VGRD", "level": "10 m above ground"},
        ],
    ),
    "pratesfc": dict(
        variables=["prate"],
        filter_by_keys={
            "stepType": "instant",
            "typeOfLevel": "surface",
            "shortName": "prate",
        },
        select=[{"var": "PRATE", "level": "surface", "step": "instant"}],
    ),
}
ECMWF_WIND = dict(
    variables=["u10", "v10"],
    filter_by_keys={"typeOfLevel": "heightAboveGround", "level": 10},
    select=[{"param": "10u", "levtype": "sfc"}, {"param": "10v", "levtype": "sfc"}],
)


def run_range(cycle, make_fetcher, tmp_path, task, name="range", **kwargs):
    config = ProcessConfig(
        zarr_path=str(tmp_path / f"{name}.zarr"), fetch="range", **{**task, **kwargs}
    )
    fetcher = make_fetcher(cycle)
    processor = GribProcessor(
        config, cycle=fakes.CYCLE, grib_file_list=cycle.paths, fetcher=fetcher
    )
    return processor.process(), fetcher


def run_whole(cycle, tmp_path, task):
    """The existing path, on local copies of the complete files."""
    files = []
    for number, path in enumerate(cycle.paths):
        local = tmp_path / f"whole{number:03d}.grib"
        local.write_bytes(b"".join(cycle.messages[path]))
        files.append(str(local))
    task = {k: v for k, v in task.items() if k != "select"}
    config = ProcessConfig(zarr_path=str(tmp_path / "whole.zarr"), **task)
    return GribProcessor(config, cycle=fakes.CYCLE, grib_file_list=files).process()


def assert_same_output(range_path, whole_path):
    """Identical values, coordinates, dtypes, encodings and attributes.

    Only the cfgrib history attribute may differ: it holds the time of decoding
    and the name of the temp file decoded, different on every run of either path.
    """
    ranged, whole = xr.open_zarr(range_path), xr.open_zarr(whole_path)
    assert "history" in ranged.attrs and "history" in whole.attrs
    del ranged.attrs["history"], whole.attrs["history"]
    xr.testing.assert_identical(ranged, whole)
    for name in whole.variables:
        assert ranged[name].dtype == whole[name].dtype
        assert ranged[name].encoding == whole[name].encoding
    return ranged


@pytest.mark.parametrize("task", GFS_TASKS)
def test_gfs_range_output_identical_to_whole_file(gfs, make_fetcher, tmp_path, task):
    range_path, fetcher = run_range(gfs, make_fetcher, tmp_path, GFS_TASKS[task])
    whole_path = run_whole(gfs, tmp_path, GFS_TASKS[task])
    ranged = assert_same_output(range_path, whole_path)
    assert ranged.sizes["time"] == len(gfs.paths)
    # Only the selected messages travelled
    nselect = len(GFS_TASKS[task]["select"])
    assert fetcher.messages == nselect * len(gfs.paths)
    assert fetcher.message_bytes == 215 * fetcher.messages


def test_ecmwf_range_output_identical_to_whole_file(ecmwf, make_fetcher, tmp_path):
    range_path, _ = run_range(ecmwf, make_fetcher, tmp_path, ECMWF_WIND)
    whole_path = run_whole(ecmwf, tmp_path, ECMWF_WIND)
    assert_same_output(range_path, whole_path)


def test_output_identical_after_fallback(gfs, make_fetcher, tmp_path):
    gfs.remove("gcs", gfs.paths[1])
    gfs.remove("gcs", gfs.paths[2])
    gfs.remove("aws", gfs.paths[2])
    range_path, fetcher = run_range(gfs, make_fetcher, tmp_path, GFS_TASKS["wind10m"])
    whole_path = run_whole(gfs, tmp_path, GFS_TASKS["wind10m"])
    assert_same_output(range_path, whole_path)
    assert fetcher.files_by_mirror == {"gcs": 2, "aws": 1, "nomads": 1}


class TestSelectMustAgreeWithFilter:
    def fails(self, gfs, make_fetcher, tmp_path, match, **overrides):
        task = {**GFS_TASKS["pratesfc"], **overrides}
        with pytest.raises(RuntimeError, match=match):
            run_range(gfs, make_fetcher, tmp_path, task)
        assert not (tmp_path / "range.zarr").exists()

    def test_selector_picks_the_averaged_field(self, gfs, make_fetcher, tmp_path):
        """The averaged PRATE where the filter wants the instantaneous one."""
        gfs.paths = gfs.paths[1:]  # the analysis has no averaged field
        self.fails(
            gfs,
            make_fetcher,
            tmp_path,
            "select names 1 messages, 1 were fetched and 0 pass filter_by_keys",
            select=[{"var": "PRATE", "level": "surface", "step": "average"}],
        )

    def test_extra_message_not_kept_by_the_filter(self, gfs, make_fetcher, tmp_path):
        self.fails(
            gfs,
            make_fetcher,
            tmp_path,
            "select names 2 messages, 2 were fetched and 1 pass filter_by_keys",
            select=[
                {"var": "PRATE", "level": "surface", "step": "instant"},
                {"var": "TMP", "level": "2 m above ground"},
            ],
        )

    def test_requested_variable_not_fetched(self, gfs, make_fetcher, tmp_path):
        """Filter and select agree on u10 alone, but the task also wants v10."""
        self.fails(
            gfs,
            make_fetcher,
            tmp_path,
            r"requested variables \['v10'\] missing from the fetched messages",
            variables=["u10", "v10"],
            filter_by_keys={"typeOfLevel": "heightAboveGround", "level": 10},
            select=[{"var": "UGRD", "level": "10 m above ground"}],
        )


class TestAllOrNothing:
    @pytest.mark.parametrize("workers", [1, 4])
    def test_one_unfetchable_file_fails_the_task(
        self, gfs, make_fetcher, tmp_path, workers
    ):
        for name in ("gcs", "aws", "nomads"):
            gfs.remove(name, gfs.paths[2])
        with pytest.raises(RuntimeError, match="f002.*not available complete"):
            run_range(
                gfs,
                make_fetcher,
                tmp_path,
                GFS_TASKS["wind10m"],
                max_grib_workers=workers,
            )
        assert not (tmp_path / "range.zarr").exists()

    def test_selector_absent_at_one_lead_time_fails_the_task(
        self, gfs, make_fetcher, tmp_path
    ):
        """An averaged field does not exist in the analysis file."""
        task = dict(
            variables=["prate"],
            filter_by_keys={"stepType": "avg", "shortName": "prate"},
            select=[{"var": "PRATE", "level": "surface", "step": "average"}],
        )
        with pytest.raises(RuntimeError, match="f000.*matches 0 messages"):
            run_range(gfs, make_fetcher, tmp_path, task)
        assert not (tmp_path / "range.zarr").exists()

    def test_remaining_files_not_requested_after_a_failure(
        self, make_fetcher, tmp_path
    ):
        cycle = fakes.Cycle("gfs", max_lead_time=40)
        for name in ("gcs", "aws", "nomads"):
            cycle.remove(name, cycle.paths[0], index=True)
        with pytest.raises(RuntimeError, match="Failed to load 1/41"):
            run_range(
                cycle, make_fetcher, tmp_path, GFS_TASKS["wind10m"], max_grib_workers=2
            )
        requested = {url.split(".f")[-1][:3] for url, _ in cycle.session.requests}
        assert len(requested) < 10

    def test_temp_files_removed(self, gfs, make_fetcher, tmp_path, monkeypatch):
        monkeypatch.setattr("tempfile.tempdir", str(tmp_path / "tmp"))
        (tmp_path / "tmp").mkdir()
        gfs.remove("gcs", gfs.paths[2])
        run_range(gfs, make_fetcher, tmp_path, GFS_TASKS["wind10m"])
        with pytest.raises(RuntimeError):
            run_range(
                gfs,
                make_fetcher,
                tmp_path,
                {**GFS_TASKS["wind10m"], "variables": ["u10", "nope"]},
                name="bad",
            )
        assert list((tmp_path / "tmp").iterdir()) == []


def test_fetcher_requires_select(gfs, make_fetcher, tmp_path):
    config = ProcessConfig(variables=["u10"], zarr_path=str(tmp_path / "a.zarr"))
    with pytest.raises(ValueError, match="requires select and filter_by_keys"):
        GribProcessor(config, grib_file_list=gfs.paths, fetcher=make_fetcher(gfs))


def test_missing_blob_error_is_not_masked(tmp_path):
    """Whole-file path: the not-found error must reach the log, not Errno 2."""
    from google.api_core.exceptions import NotFound

    def download(path, checksum=None):
        # google-cloud-storage removes the partial file when a download fails
        import os

        os.unlink(path)
        raise NotFound("No such object: bucket/gfs.f119")

    client = MagicMock()
    blob = client.bucket.return_value.blob.return_value
    blob.download_to_filename.side_effect = download
    config = ProcessConfig(variables=["u10"], zarr_path=str(tmp_path / "a.zarr"))
    with patch("nwpio.utils.get_gcs_client", return_value=client):
        with pytest.raises(NotFound, match="No such object"):
            GribProcessor(config)._load_grib_file("gs://bucket/gfs.f119")
