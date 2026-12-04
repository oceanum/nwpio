"""Tests for configuration models."""

import pytest
from datetime import datetime
from nwpio.config import DownloadConfig, ProcessConfig, WorkflowConfig


def test_download_config_valid():
    """Test valid download configuration."""
    config = DownloadConfig(
        product="gfs",
        resolution="0p25",
        cycle=datetime(2024, 1, 1, 0),  # 00z cycle
        max_lead_time=120,
        source_bucket="source-bucket",
        destination_bucket="dest-bucket",
    )
    assert config.product == "gfs"
    assert config.max_lead_time == 120
    assert config.cycle.hour == 0


def test_download_config_invalid_cycle():
    """Test invalid cycle for ECMWF."""
    with pytest.raises(ValueError, match="ECMWF only supports"):
        DownloadConfig(
            product="ecmwf-hres",
            resolution="0p1",
            cycle=datetime(2024, 1, 1, 6),  # 06z - Invalid for ECMWF
            max_lead_time=120,
            source_bucket="source-bucket",
            destination_bucket="dest-bucket",
        )


def test_download_config_invalid_lead_time():
    """Test invalid lead time for GFS."""
    with pytest.raises(ValueError, match="GFS max lead time"):
        DownloadConfig(
            product="gfs",
            resolution="0p25",
            cycle=datetime(2024, 1, 1, 0),
            max_lead_time=500,  # Exceeds GFS limit
            source_bucket="source-bucket",
            destination_bucket="dest-bucket",
        )


def test_process_config_valid():
    """Test valid process configuration."""
    config = ProcessConfig(
        grib_path="gs://bucket/grib/",
        variables=["t2m", "u10", "v10"],
        zarr_path="gs://bucket/output.zarr",
    )
    assert len(config.variables) == 3
    assert config.write_local_first is True


def test_workflow_config():
    """Test workflow configuration."""
    download_config = DownloadConfig(
        product="gfs",
        resolution="0p25",
        cycle=datetime(2024, 1, 1, 0),
        max_lead_time=120,
        source_bucket="source-bucket",
        destination_bucket="dest-bucket",
    )

    process_config = ProcessConfig(
        grib_path="gs://bucket/grib/",
        variables=["t2m"],
        zarr_path="gs://bucket/output.zarr",
    )

    workflow_config = WorkflowConfig(
        download=download_config,
        process={
            "default": process_config
        },  # process expects a dict with named configs
        cleanup_grib=True,
    )

    assert workflow_config.cleanup_grib is True
    assert workflow_config.download.product == "gfs"


def test_ecmwf_0p1_requires_file_type():
    """ECMWF 0p1 is split into sfc/pl files, so file_type is required."""
    with pytest.raises(ValueError, match="set file_type"):
        DownloadConfig(product="ecmwf-hres", resolution="0p1", max_lead_time=120)
    config = DownloadConfig(
        product="ecmwf-hres", resolution="0p1", file_type="sfc", max_lead_time=240
    )
    assert config.file_type == "sfc"


def test_file_type_rejected_for_unsplit_products():
    """file_type is only meaningful for ECMWF 0p1."""
    with pytest.raises(ValueError, match="only valid for ECMWF 0p1"):
        DownloadConfig(
            product="ecmwf-hres", resolution="0p25", file_type="sfc", max_lead_time=120
        )


class TestRangeFetchConfig:
    """Byte-range fetch options."""

    def task(self, **kwargs):
        base = dict(variables=["u10"], zarr_path="out.zarr")
        return ProcessConfig(**{**base, **kwargs})

    def workflow(self, product="gfs", **task):
        return WorkflowConfig(
            download=dict(product=product, resolution="0p25", max_lead_time=6),
            process={"task": dict(variables=["u10"], zarr_path="out.zarr", **task)},
        )

    def test_whole_file_is_the_default(self):
        config = self.task()
        assert config.fetch == "file"
        assert config.select is None

    def test_range_requires_select_and_filter(self):
        select = [{"var": "UGRD", "level": "10 m above ground"}]
        with pytest.raises(ValueError, match="requires a non-empty select"):
            self.task(fetch="range", filter_by_keys={"level": 10})
        with pytest.raises(ValueError, match="requires a non-empty select"):
            self.task(fetch="range", filter_by_keys={"level": 10}, select=[])
        with pytest.raises(ValueError, match="requires filter_by_keys"):
            self.task(fetch="range", select=select)
        config = self.task(fetch="range", select=select, filter_by_keys={"level": 10})
        assert config.select == select

    def test_select_allowed_without_range(self):
        """select can sit in a config before the task is switched over."""
        config = self.task(select=[{"var": "UGRD"}])
        assert config.fetch == "file"

    def test_select_numbers_become_text(self):
        config = self.task(select=[{"param": "t", "levelist": 850, "number": 7}])
        assert config.select == [{"param": "t", "levelist": "850", "number": "7"}]

    @pytest.mark.parametrize(
        "select, match",
        [
            ({"var": "UGRD"}, "list of mappings"),
            (["UGRD"], "list of mappings"),
            ([{}], "cannot be empty"),
            ([{"var": True}], "must be text or an integer"),
            ([{"var": None}], "must be text or an integer"),
            ([{"var": ["UGRD", "VGRD"]}], "must be text or an integer"),
            ([{"var": "UGRD", "level": "a"}, {"level": "a", "var": "UGRD"}], "duplic"),
        ],
    )
    def test_bad_select(self, select, match):
        with pytest.raises(ValueError, match=match):
            self.task(select=select)

    def test_gfs_select_fields_checked(self):
        self.workflow(select=[{"var": "PRATE", "level": "surface", "step": "instant"}])
        with pytest.raises(ValueError, match="'task'.*Unknown select field"):
            self.workflow(select=[{"param": "10u"}])
        with pytest.raises(ValueError, match="Unknown step kind"):
            self.workflow(select=[{"var": "PRATE", "step": "avg"}])

    def test_ecmwf_select_cannot_name_a_lead_time(self):
        self.workflow("ecmwf-hres", select=[{"param": "10u", "levtype": "sfc"}])
        with pytest.raises(ValueError, match="change with the cycle or lead time"):
            self.workflow("ecmwf-hres", select=[{"param": "10u", "step": 3}])

    def test_mirrors(self):
        download = dict(product="gfs", resolution="0p25", max_lead_time=6)
        assert DownloadConfig(**download).mirrors is None
        assert DownloadConfig(**download, mirrors=["aws", "gcs"]).mirrors == [
            "aws",
            "gcs",
        ]
        with pytest.raises(ValueError, match="Unknown mirror"):
            DownloadConfig(**download, mirrors=["gcs", "ecmwf"])

    def test_fetch_retries(self):
        download = dict(product="gfs", resolution="0p25", max_lead_time=6)
        config = DownloadConfig(**download)
        assert (config.fetch_retries, config.fetch_backoff) == (5, 1.0)
        assert config.fetch_max_backoff == 60.0
        assert DownloadConfig(**download, fetch_retries=0).fetch_retries == 0
        for bad in ({"fetch_retries": -1}, {"fetch_backoff": 0}):
            with pytest.raises(ValueError):
                DownloadConfig(**download, **bad)


def wave_workflow(resolution="0p25", fetch="range", **download):
    task = {
        "variables": ["swh"],
        "zarr_path": "/tmp/wave.zarr",
        "filter_by_keys": {"shortName": "swh"},
    }
    if fetch == "range":
        task.update(fetch="range", select=[{"param": "swh"}])
    return WorkflowConfig(
        download={
            "product": "ecmwf-wave",
            "resolution": resolution,
            "max_lead_time": 3,
            **download,
        },
        process={"wave": task},
    )


@pytest.mark.parametrize("hour", [0, 6, 12, 18])
def test_ecmwf_wave_accepts_all_four_cycles(hour):
    config = wave_workflow(cycle=datetime(2026, 12, 1, hour))
    assert config.download.cycle.hour == hour


def test_ecmwf_hres_still_rejects_06z():
    with pytest.raises(ValueError, match="00z and 12z"):
        DownloadConfig(
            product="ecmwf-hres",
            resolution="0p25",
            cycle=datetime(2026, 12, 1, 6),
            max_lead_time=3,
        )


def test_ecmwf_wave_0p1_defaults_to_sfc():
    assert wave_workflow("0p1").download.file_type == "sfc"
    assert wave_workflow("0p25").download.file_type is None


@pytest.mark.parametrize(
    "resolution, download, match",
    [
        ("0p5", {}, "resolution must be one of"),
        ("0p1", {"file_type": "pl"}, "only has 'sfc'"),
        ("0p25", {"file_type": "sfc"}, "only valid for ECMWF 0p1"),
        ("0p25", {"max_lead_time": 366}, "360"),
    ],
)
def test_ecmwf_wave_rejects_bad_download(resolution, download, match):
    with pytest.raises(ValueError, match=match):
        wave_workflow(resolution, **download)


def test_ecmwf_wave_requires_range_fetch():
    with pytest.raises(ValueError, match="only available with fetch: range"):
        wave_workflow(fetch="file")
