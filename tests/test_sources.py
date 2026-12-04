"""Tests for ECMWF data source discovery."""

from datetime import datetime
from unittest.mock import patch

import pytest

from nwpio.sources import ECMWFSource

BUCKET = "ecmwf-open-data"
PREFIX = f"{BUCKET}/20261021/00z/ifs/0p1/oper"


def make_source(max_lead_time, file_type="sfc"):
    return ECMWFSource(
        product="ecmwf-hres",
        resolution="0p1",
        cycle=datetime(2026, 10, 21, 0),
        max_lead_time=max_lead_time,
        source_bucket=BUCKET,
        destination_bucket=None,
        local_download_dir="/tmp",
        source_type="gcs",
        file_type=file_type,
    )


def listing(lead_times):
    files = []
    for lt in lead_times:
        for kind in ("sfc", "pl"):
            name = f"20261021000000-{lt}h-oper-fc-{kind}"
            files += [f"{PREFIX}/{name}.grib2", f"{PREFIX}/{name}.index"]
    return files


def test_lead_times():
    assert make_source(12)._generate_lead_times() == [0, 3, 6, 9, 12]
    lead_times = make_source(360)._generate_lead_times()
    assert len(lead_times) == 85
    assert lead_times[48:50] == [144, 150]


@pytest.mark.parametrize("file_type", ["sfc", "pl"])
def test_discovers_file_type(file_type):
    with patch("fsspec.filesystem") as fs:
        fs.return_value.ls.return_value = listing(range(0, 13, 3))
        files = make_source(12, file_type).get_file_list()
    assert [f.lead_time for f in files] == [0, 3, 6, 9, 12]
    assert all(f.source_path.endswith(f"-{file_type}.grib2") for f in files)
    assert all(f"0p1-{file_type}.f" in f.destination_path for f in files)


def test_incomplete_cycle_raises():
    with patch("fsspec.filesystem") as fs:
        fs.return_value.ls.return_value = listing([0, 3, 9, 12])
        with pytest.raises(FileNotFoundError, match=r"missing up to 12h: \[6\]"):
            make_source(12).get_file_list()


def test_unpublished_cycle_raises():
    with patch("fsspec.filesystem") as fs:
        fs.return_value.ls.side_effect = FileNotFoundError
        with pytest.raises(FileNotFoundError, match="5 lead times missing"):
            make_source(12).get_file_list()


def test_gfs_source_keys():
    from nwpio.sources import GFSSource

    source = GFSSource(
        product="gfs",
        resolution="0p25",
        cycle=datetime(2026, 11, 17, 12),
        max_lead_time=240,
        source_bucket="global-forecast-system",
        destination_bucket=None,
    )
    keys = source.get_source_keys()
    assert len(keys) == 161
    assert keys[0] == (0, "gfs.20261117/12/atmos/gfs.t12z.pgrb2.0p25.f000")
    assert keys[-1] == (240, "gfs.20261117/12/atmos/gfs.t12z.pgrb2.0p25.f240")
    # The same files as the whole-file path, relative to the bucket
    bucket = "gs://global-forecast-system/"
    assert [bucket + key for _, key in keys] == [
        f.source_path for f in source.get_file_list()
    ]


def test_ecmwf_source_keys_need_no_listing():
    """Expected lead times, even ones the primary bucket has not listed."""
    with patch("fsspec.filesystem") as fs:
        keys = make_source(12).get_source_keys()
    fs.assert_not_called()
    prefix = "20261021/00z/ifs/0p1/oper/20261021000000"
    assert keys == [
        (lt, f"{prefix}-{lt}h-oper-fc-sfc.grib2") for lt in (0, 3, 6, 9, 12)
    ]


def test_ecmwf_ens_source_keys():
    source = ECMWFSource(
        product="ecmwf-ens",
        resolution="0p25",
        cycle=datetime(2026, 11, 17, 12),
        max_lead_time=3,
        source_bucket=BUCKET,
        destination_bucket=None,
    )
    assert source.get_source_keys() == [
        (0, "20261117/12z/ifs/0p25/enfo/20261117120000-0h-enfo-ef.grib2"),
        (3, "20261117/12z/ifs/0p25/enfo/20261117120000-3h-enfo-ef.grib2"),
    ]


def wave_keys(resolution, cycle, file_type=None, max_lead_time=3):
    from nwpio.sources import create_data_source

    source = create_data_source(
        product="ecmwf-wave",
        resolution=resolution,
        cycle=cycle,
        max_lead_time=max_lead_time,
        source_bucket=BUCKET,
        destination_bucket=None,
        file_type=file_type,
    )
    return source.get_source_keys()


@pytest.mark.parametrize(
    "resolution, cycle, file_type, first",
    [
        # resolution directly under the cycle until 2024-02-28 00z
        (
            "0p4-beta",
            datetime(2023, 1, 18, 0),
            None,
            "20230118/00z/0p4-beta/wave/20230118000000-0h-wave-fc.grib2",
        ),
        (
            "0p25",
            datetime(2024, 2, 28, 0),
            None,
            "20240228/00z/0p25/wave/20240228000000-0h-wave-fc.grib2",
        ),
        # under ifs/ from 2024-02-28 06z, 06z and 18z in the scwv stream
        (
            "0p25",
            datetime(2024, 2, 28, 6),
            None,
            "20240228/06z/ifs/0p25/scwv/20240228060000-0h-scwv-fc.grib2",
        ),
        (
            "0p4-beta",
            datetime(2023, 7, 13, 18),
            None,
            "20230713/18z/0p4-beta/scwv/20230713180000-0h-scwv-fc.grib2",
        ),
        (
            "0p25",
            datetime(2026, 5, 11, 18),
            None,
            "20260511/18z/ifs/0p25/scwv/20260511180000-0h-scwv-fc.grib2",
        ),
        # every cycle in the wave stream from 2026-05-12 06z
        (
            "0p25",
            datetime(2026, 5, 12, 6),
            None,
            "20260512/06z/ifs/0p25/wave/20260512060000-0h-wave-fc.grib2",
        ),
        (
            "0p1",
            datetime(2026, 12, 1, 18),
            "sfc",
            "20261201/18z/ifs/0p1/wave/20261201180000-0h-wave-fc-sfc.grib2",
        ),
    ],
)
def test_ecmwf_wave_source_keys_follow_bucket_layout(
    resolution, cycle, file_type, first
):
    keys = wave_keys(resolution, cycle, file_type)
    assert [lt for lt, _ in keys] == [0, 3]
    assert keys[0][1] == first
    assert keys[1][1] == first.replace("-0h-", "-3h-")


def test_ecmwf_wave_lead_times():
    keys = wave_keys("0p25", datetime(2026, 12, 1, 0), max_lead_time=360)
    lead_times = [lt for lt, _ in keys]
    assert lead_times == list(range(0, 145, 3)) + list(range(150, 361, 6))


def test_ecmwf_wave_has_no_whole_file_listing():
    from nwpio.sources import ECMWFWaveSource

    source = ECMWFWaveSource(
        product="ecmwf-wave",
        resolution="0p25",
        cycle=datetime(2026, 12, 1, 0),
        max_lead_time=3,
        source_bucket=BUCKET,
        destination_bucket=None,
    )
    with pytest.raises(NotImplementedError, match="fetch: range"):
        source.get_file_list()
