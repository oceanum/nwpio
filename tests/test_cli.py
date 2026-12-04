"""Tests for the command-line interface."""

import re
from unittest.mock import patch

import pytest
import yaml
from typer.testing import CliRunner

from nwpio.cli import app

runner = CliRunner()

OPTIONS = {
    "download": [
        "--product",
        "--resolution",
        "--cycle",
        "--max-lead-time",
        "--file-type",
        "--source-bucket",
        "--dest-bucket",
        "--dest-prefix",
        "--overwrite",
        "--max-workers",
        "--dry-run",
    ],
    "process": [
        "--grib-path",
        "--variables",
        "--output",
        "--filter-keys",
        "--chunks",
        "--overwrite",
        "--write-local-first",
        "--local-temp-dir",
        "--max-upload-workers",
        "--upload-timeout",
        "--upload-max-retries",
        "--no-verify-upload",
        "--max-grib-workers",
        "--no-clean-coords",
        "--rename-vars",
        "--inspect",
    ],
    "run": [
        "--config",
        "--cycle",
        "--skip-download",
        "--process-from-source",
        "--skip-process",
        "--process-task",
        "--max-workers",
    ],
    "init-config": ["--product", "--resolution", "--output"],
}


def invoke(*args, **kwargs):
    # A wide terminal so rich does not wrap option names in --help output
    return runner.invoke(app, list(args), env={"COLUMNS": "200"}, **kwargs)


@pytest.fixture
def config_file(tmp_path):
    config = {
        "download": {"product": "gfs", "resolution": "0p25", "max_lead_time": 3},
        "process": {
            "wind10m": {"variables": ["u10"], "zarr_path": str(tmp_path / "a.zarr")},
            "tmp2m": {"variables": ["t2m"], "zarr_path": str(tmp_path / "b.zarr")},
        },
    }
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(config))
    return path


@pytest.mark.parametrize("command", OPTIONS)
def test_command_options(command):
    result = invoke(command, "--help")
    assert result.exit_code == 0
    # Help is styled with ANSI codes when a terminal is forced, as in GitHub Actions
    output = re.sub(r"\x1b\[[0-9;]*m", "", result.output)
    for option in OPTIONS[command]:
        assert option in output


def test_version():
    result = invoke("--version")
    assert result.exit_code == 0
    assert "version" in result.output


def test_run_without_config_fails():
    assert invoke("run", "--cycle", "2026-11-17T06:00:00").exit_code == 1


def test_run_without_cycle_fails(config_file):
    assert invoke("run", "--config", str(config_file)).exit_code == 1


def test_run_unknown_task_fails(config_file):
    result = invoke(
        "run",
        "--config",
        str(config_file),
        "--cycle",
        "2026-11-17T06:00:00",
        "--process-from-source",
        "--process-task",
        "nope",
    )
    assert result.exit_code == 1


def test_run_process_from_source_passes_source_files(config_file):
    with patch("nwpio.cli.GribProcessor") as processor:
        processor.return_value.process.return_value = "out.zarr"
        result = invoke(
            "run",
            "--config",
            str(config_file),
            "--cycle",
            "2026-11-17T06:00:00",
            "--process-from-source",
            "--process-task",
            "wind10m",
        )
    assert result.exit_code == 0, result.output
    assert processor.call_count == 1
    kwargs = processor.call_args.kwargs
    prefix = "gs://global-forecast-system/gfs.20261117/06/atmos/gfs.t06z.pgrb2.0p25"
    assert kwargs["grib_file_list"] == [f"{prefix}.f{h:03d}" for h in range(4)]
    assert processor.call_args.args[0].variables == ["u10"]


def test_run_environment_variables(config_file):
    with patch("nwpio.cli.GribProcessor") as processor:
        processor.return_value.process.return_value = "out.zarr"
        result = runner.invoke(
            app,
            ["run", "--process-from-source"],
            env={"CONFIG": str(config_file), "CYCLE": "2026-11-17T06:00:00"},
        )
    assert result.exit_code == 0, result.output
    assert processor.call_count == 2
