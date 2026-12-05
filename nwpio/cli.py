"""Command-line interface for NWP download."""

import json
import logging
import sys
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Annotated, Optional

import typer

from nwpio import GribDownloader, GribProcessor, __version__
from nwpio.config import DownloadConfig, ProcessConfig, WorkflowConfig

# Default logging configuration (can be overridden by --log-level)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
logger = logging.getLogger(__name__)

app = typer.Typer(
    help="NWPIO - Download and process NWP forecast data.",
    no_args_is_help=True,
    add_completion=False,
    pretty_exceptions_enable=False,
)


class Product(str, Enum):
    gfs = "gfs"
    ecmwf_hres = "ecmwf-hres"
    ecmwf_ens = "ecmwf-ens"
    ecmwf_wave = "ecmwf-wave"


class FileType(str, Enum):
    sfc = "sfc"
    pl = "pl"


class LogLevel(str, Enum):
    DEBUG = "DEBUG"
    INFO = "INFO"
    WARNING = "WARNING"
    ERROR = "ERROR"


def set_log_level(level: str) -> None:
    """Set logging level for all nwpio loggers."""
    numeric_level = getattr(logging, level.upper(), None)
    if not isinstance(numeric_level, int):
        raise ValueError(f"Invalid log level: {level}")

    # Set root logger level
    logging.getLogger().setLevel(numeric_level)
    # Set nwpio package logger level
    logging.getLogger("nwpio").setLevel(numeric_level)


def _version_callback(value: bool) -> None:
    if value:
        typer.echo(f"nwpio, version {__version__}")
        raise typer.Exit()


@app.callback()
def cli(
    log_level: Annotated[
        LogLevel,
        typer.Option(
            envvar="LOG_LEVEL",
            case_sensitive=False,
            help="Set logging level. Reads from $LOG_LEVEL if not provided.",
        ),
    ] = LogLevel.INFO,
    version: Annotated[
        bool,
        typer.Option(
            "--version",
            callback=_version_callback,
            is_eager=True,
            help="Show the version and exit.",
        ),
    ] = False,
):
    """NWPIO - Download and process NWP forecast data."""
    set_log_level(log_level.value)


@app.command()
def download(
    product: Annotated[Product, typer.Option(help="NWP product to download")],
    resolution: Annotated[
        str, typer.Option(help="Model resolution (e.g., 0p25 for 0.25 degrees)")
    ],
    cycle: Annotated[
        str,
        typer.Option(
            help="Forecast initialization time/cycle (ISO format: "
            "YYYY-MM-DDTHH:MM:SS, hour must be 0, 6, 12, or 18)"
        ),
    ],
    max_lead_time: Annotated[int, typer.Option(help="Maximum lead time in hours")],
    source_bucket: Annotated[
        str, typer.Option(help="Source GCS bucket containing GRIB files")
    ],
    dest_bucket: Annotated[
        str, typer.Option(help="Destination GCS bucket for downloaded files")
    ],
    file_type: Annotated[
        Optional[FileType],
        typer.Option(help="ECMWF 0p1 only: surface (sfc) or pressure level (pl) files"),
    ] = None,
    dest_prefix: Annotated[
        str, typer.Option(help="Optional prefix for destination paths")
    ] = "",
    overwrite: Annotated[
        bool, typer.Option("--overwrite", help="Overwrite existing files")
    ] = False,
    max_workers: Annotated[
        int, typer.Option(help="Maximum number of parallel download workers")
    ] = 10,
    dry_run: Annotated[
        bool,
        typer.Option(
            "--dry-run",
            help="Show what would be downloaded without actually downloading",
        ),
    ] = False,
):
    """Download GRIB files from cloud archives."""
    try:
        # Parse cycle time
        cycle_time = datetime.fromisoformat(cycle)

        # Create configuration
        config = DownloadConfig(
            product=product.value,
            resolution=resolution,
            cycle=cycle_time,
            max_lead_time=max_lead_time,
            file_type=file_type.value if file_type else None,
            source_bucket=source_bucket,
            destination_bucket=dest_bucket,
            destination_prefix=dest_prefix,
            overwrite=overwrite,
        )

        # Create downloader
        downloader = GribDownloader(config, max_workers=max_workers)

        if dry_run:
            # Show manifest without downloading
            manifest = downloader.get_download_manifest()
            typer.echo(f"\nWould download {len(manifest)} files:")
            for item in manifest[:10]:  # Show first 10
                typer.echo(f"  {item['source_path']} -> {item['destination_path']}")
            if len(manifest) > 10:
                typer.echo(f"  ... and {len(manifest) - 10} more files")
        else:
            # Perform download
            downloaded_files = downloader.download()
            typer.echo(f"\nSuccessfully downloaded {len(downloaded_files)} files")

            # Verify downloads
            verification = downloader.verify_downloads(downloaded_files)
            typer.echo(
                f"Verification: {verification['exists']}/{verification['total']} files exist"
            )

    except Exception as e:
        logger.error(f"Download failed: {e}")
        raise typer.Exit(code=1)


@app.command()
def process(
    grib_path: Annotated[str, typer.Option(help="Path to GRIB files (local or GCS)")],
    variables: Annotated[
        str, typer.Option(help="Comma-separated list of variables to extract")
    ],
    output: Annotated[
        str, typer.Option(help="Output path for Zarr archive (local or GCS)")
    ],
    filter_keys: Annotated[
        Optional[str],
        typer.Option(
            help='GRIB filter keys as JSON string (e.g., \'{"typeOfLevel": "surface"}\')'
        ),
    ] = None,
    chunks: Annotated[
        Optional[str],
        typer.Option(
            help="Chunking specification as JSON string "
            '(e.g., \'{"time": 1, "latitude": 100}\')'
        ),
    ] = None,
    overwrite: Annotated[
        bool, typer.Option("--overwrite", help="Overwrite existing Zarr archive")
    ] = False,
    write_local_first: Annotated[
        bool,
        typer.Option(
            "--write-local-first",
            help="Write to local temp directory first, then upload to GCS "
            "(helps with network issues)",
        ),
    ] = False,
    local_temp_dir: Annotated[
        Optional[str],
        typer.Option(help="Local temporary directory for write-local-first"),
    ] = None,
    max_upload_workers: Annotated[
        int,
        typer.Option(help="Maximum number of parallel workers for uploading to GCS"),
    ] = 16,
    upload_timeout: Annotated[
        int,
        typer.Option(help="Timeout in seconds for individual file uploads to GCS"),
    ] = 600,
    upload_max_retries: Annotated[
        int, typer.Option(help="Maximum number of retries for failed uploads")
    ] = 3,
    no_verify_upload: Annotated[
        bool,
        typer.Option(
            "--no-verify-upload", help="Skip upload verification (not recommended)"
        ),
    ] = False,
    max_grib_workers: Annotated[
        int,
        typer.Option(help="Maximum number of parallel workers for loading GRIB files"),
    ] = 4,
    no_clean_coords: Annotated[
        bool,
        typer.Option(
            "--no-clean-coords",
            help="Skip cleaning coordinates (keep all GRIB metadata coordinates)",
        ),
    ] = False,
    rename_vars: Annotated[
        Optional[str],
        typer.Option(
            help='Rename variables as JSON string (e.g., \'{"u10": "u", "v10": "v"}\')'
        ),
    ] = None,
    inspect: Annotated[
        bool,
        typer.Option("--inspect", help="Inspect GRIB files without processing"),
    ] = False,
):
    """Process GRIB files and convert to Zarr."""
    try:
        # Parse variables
        variable_list = [v.strip() for v in variables.split(",")]

        # Parse optional JSON parameters
        filter_dict = json.loads(filter_keys) if filter_keys else None
        chunks_dict = json.loads(chunks) if chunks else None
        rename_dict = json.loads(rename_vars) if rename_vars else None

        # Create configuration
        config = ProcessConfig(
            grib_path=grib_path,
            variables=variable_list,
            zarr_path=output,
            filter_by_keys=filter_dict,
            chunks=chunks_dict,
            overwrite=overwrite,
            write_local_first=write_local_first,
            local_temp_dir=local_temp_dir,
            max_upload_workers=max_upload_workers,
            upload_timeout=upload_timeout,
            upload_max_retries=upload_max_retries,
            verify_upload=not no_verify_upload,
            max_grib_workers=max_grib_workers,
            clean_coords=not no_clean_coords,
            rename_vars=rename_dict,
        )

        # Create processor
        processor = GribProcessor(config)

        if inspect:
            # Inspect GRIB files
            metadata = processor.inspect_grib_files()
            typer.echo("\nGRIB File Metadata:")
            typer.echo(f"  Number of files: {metadata.get('num_files', 'N/A')}")
            typer.echo(f"  Variables: {', '.join(metadata.get('variables', []))}")
            typer.echo(f"  Dimensions: {metadata.get('dimensions', {})}")
            typer.echo(f"  Sample file: {metadata.get('sample_file', 'N/A')}")
        else:
            # Process GRIB files
            zarr_path = processor.process()
            typer.echo(f"\nSuccessfully created Zarr archive: {zarr_path}")

    except Exception as e:
        logger.error(f"Processing failed: {e}")
        raise typer.Exit(code=1)


@app.command()
def run(
    config: Annotated[
        Optional[Path],
        typer.Option(
            envvar="CONFIG",
            exists=True,
            help="Path to YAML configuration file. Reads from $CONFIG if not provided.",
        ),
    ] = None,
    cycle: Annotated[
        Optional[str],
        typer.Option(
            envvar="CYCLE",
            help="Forecast cycle (ISO format: YYYY-MM-DDTHH:MM:SS). Reads from "
            "$CYCLE if not provided. Overrides config file.",
        ),
    ] = None,
    skip_download: Annotated[
        bool, typer.Option("--skip-download", help="Skip download step")
    ] = False,
    process_from_source: Annotated[
        bool,
        typer.Option(
            "--process-from-source",
            help="Process GRIB files directly from source bucket "
            "(skips download, reads from source)",
        ),
    ] = False,
    skip_process: Annotated[
        bool, typer.Option("--skip-process", help="Skip process step")
    ] = False,
    process_task: Annotated[
        Optional[list[str]],
        typer.Option(
            help="Process only specific task(s) by name. Can be specified multiple "
            "times. If not provided, runs all tasks."
        ),
    ] = None,
    max_workers: Annotated[
        int, typer.Option(help="Maximum number of parallel download workers")
    ] = 10,
):
    """Run complete workflow from configuration file."""
    try:
        # Validate config is provided
        if config is None:
            raise ValueError(
                "Config file not specified. Provide via --config argument or $CONFIG environment variable."
            )

        # Load configuration
        workflow_config = WorkflowConfig.from_yaml(config)

        # Set cycle from CLI/env or validate it's in config
        if cycle:
            workflow_config.download.cycle = datetime.fromisoformat(cycle)
        elif workflow_config.download.cycle is None:
            raise ValueError(
                "Cycle not specified. Provide via --cycle argument, $CYCLE environment variable, or in config file."
            )

        # Log workflow information
        logger.info(f"Starting workflow for cycle: {workflow_config.download.cycle}")
        logger.info(
            f"Product: {workflow_config.download.product} {workflow_config.download.resolution}"
        )
        logger.info(f"Max lead time: {workflow_config.download.max_lead_time}h")
        logger.info(
            f"Source: {workflow_config.download.source_type.upper()} (bucket: {workflow_config.download.source_bucket})"
        )

        # Determine which process tasks to run
        tasks_to_run = {}
        if workflow_config.process and not skip_process:
            all_tasks = workflow_config.process
            if process_task:
                # Validate requested tasks exist
                invalid_tasks = set(process_task) - set(all_tasks.keys())
                if invalid_tasks:
                    available = ", ".join(all_tasks.keys())
                    raise ValueError(
                        f"Unknown process task(s): {', '.join(invalid_tasks)}. "
                        f"Available tasks: {available}"
                    )
                tasks_to_run = {k: all_tasks[k] for k in process_task}
            else:
                tasks_to_run = all_tasks
        range_tasks = [k for k, v in tasks_to_run.items() if v.fetch == "range"]
        if range_tasks and not process_from_source:
            raise ValueError(
                f"Task(s) {range_tasks} use fetch: range, which is only available "
                "with --process-from-source"
            )

        downloaded_files = []
        source_grib_files = None
        range_keys = None

        # Determine processing mode
        if process_from_source:
            # Process directly from source bucket - skip download entirely
            # Use data source to get the exact file list (respects max_lead_time)
            skip_download = True
            data_source = _data_source(workflow_config)
            typer.echo("=== Processing from Source ===")
            if range_tasks:
                # Paths come from the expected lead times, not from a listing of
                # the primary bucket: a file missing there is tried on the other
                # mirrors and the task fails if any lead time cannot be fetched
                range_keys = [key for _, key in data_source.get_source_keys()]
                typer.echo(f"Byte-range fetch for task(s): {', '.join(range_tasks)}")
                typer.echo(f"Files to process: {len(range_keys)}")
            if len(range_tasks) < len(tasks_to_run) or not tasks_to_run:
                file_specs = data_source.get_file_list()
                source_grib_files = [spec.source_path for spec in file_specs]
                typer.echo(f"Source: {workflow_config.download.source_bucket}")
                typer.echo(f"Files to process: {len(source_grib_files)}")
                logger.info("Processing directly from source bucket (no download)")
                for f in source_grib_files:
                    logger.debug(f"Source file: {f}")

        # Download step
        if not skip_download:
            typer.echo("=== Download Step ===")
            downloader = GribDownloader(
                workflow_config.download, max_workers=max_workers
            )

            # Clean destination files if requested
            if workflow_config.download.clean_destination:
                typer.echo("Cleaning existing destination files...")
                deleted = downloader.clean_destination_files()
                typer.echo(f"Deleted {deleted} existing files")

            # Validate file availability before downloading
            if workflow_config.download.validate_before_download:
                typer.echo("Validating file availability...")
                downloader.validate_availability()  # Raises FileNotFoundError if missing

            downloaded_files = downloader.download()
            typer.echo(f"Downloaded {len(downloaded_files)} files\n")

        # Process step(s) - can run multiple processes on the same downloaded files
        if skip_process:
            typer.echo("Skipping process step (--skip-process flag)\n")
        elif not workflow_config.process:
            typer.echo("No process configuration found - download only\n")
        elif workflow_config.process:
            # Determine GRIB files to process
            grib_file_list = None
            grib_dir = None

            if process_from_source:
                # Use explicit file list from source (respects max_lead_time)
                grib_file_list = source_grib_files
                if grib_file_list:
                    typer.echo(
                        f"Processing {len(grib_file_list)} GRIB files from source\n"
                    )
            elif downloaded_files:
                # Use the downloaded files directly
                grib_file_list = downloaded_files
                typer.echo(f"Processing {len(grib_file_list)} downloaded GRIB files\n")
            else:
                # Fall back to directory-based discovery
                grib_dir = workflow_config.get_default_grib_path()
                typer.echo(f"Processing GRIB files from: {grib_dir}\n")

            zarr_paths = []
            for idx, (task_name, process_config) in enumerate(tasks_to_run.items(), 1):
                typer.echo(
                    f"=== Process Step {idx}/{len(tasks_to_run)}: {task_name} ==="
                )

                # Set grib_path for directory-based discovery (fallback)
                if (
                    process_config.fetch != "range"
                    and not grib_file_list
                    and not process_config.grib_path
                ):
                    process_config.grib_path = grib_dir
                    typer.echo(f"Using grib_path: {process_config.grib_path}")

                # Pass cycle and explicit file list to processor
                if process_config.fetch == "range":
                    from nwpio.providers import get_provider
                    from nwpio.rangefetch import RangeFetcher

                    provider = get_provider(workflow_config.download.product)
                    mirrors = provider.get_mirrors(workflow_config.download.mirrors)
                    typer.echo(
                        "Byte-range fetch, mirrors in order: "
                        + ", ".join(m.name for m in mirrors)
                    )
                    processor = GribProcessor(
                        process_config,
                        cycle=workflow_config.download.cycle,
                        grib_file_list=range_keys,
                        fetcher=RangeFetcher(
                            provider,
                            mirrors,
                            retries=workflow_config.download.fetch_retries,
                            backoff=workflow_config.download.fetch_backoff,
                            max_backoff=workflow_config.download.fetch_max_backoff,
                        ),
                    )
                else:
                    processor = GribProcessor(
                        process_config,
                        cycle=workflow_config.download.cycle,
                        grib_file_list=grib_file_list,
                    )
                zarr_path = processor.process()
                zarr_paths.append(zarr_path)
                if processor.skipped:
                    typer.echo(f"Skipped, Zarr archive already complete: {zarr_path}\n")
                else:
                    typer.echo(f"Created Zarr archive: {zarr_path}\n")

            typer.echo(f"Finished {len(zarr_paths)} Zarr archives")

        # Cleanup step
        if workflow_config.cleanup_grib and downloaded_files:
            typer.echo("=== Cleanup Step ===")
            import os

            for file_path in downloaded_files:
                try:
                    os.remove(file_path)
                    logger.info(f"Deleted {file_path}")
                except Exception as e:
                    logger.warning(f"Failed to delete {file_path}: {e}")
            typer.echo(f"Cleaned up {len(downloaded_files)} GRIB files")

        typer.echo("=== Workflow Complete ===")

    except Exception as e:
        logger.error(f"Workflow failed: {e}")
        raise typer.Exit(code=1)


def _load_config(config: Optional[Path], cycle: Optional[str]) -> WorkflowConfig:
    """Load a workflow config and set its cycle from the command line."""
    if config is None:
        raise ValueError(
            "Config file not specified. Provide via --config argument or $CONFIG environment variable."
        )
    workflow_config = WorkflowConfig.from_yaml(config)
    if cycle:
        workflow_config.download.cycle = datetime.fromisoformat(cycle)
    elif workflow_config.download.cycle is None:
        raise ValueError(
            "Cycle not specified. Provide via --cycle argument, $CYCLE environment variable, or in config file."
        )
    return workflow_config


def _data_source(workflow_config: WorkflowConfig):
    """Data source of a workflow config, for reading from the source."""
    from nwpio.sources import create_data_source

    return create_data_source(
        product=workflow_config.download.product,
        resolution=workflow_config.download.resolution,
        cycle=workflow_config.download.cycle,
        max_lead_time=workflow_config.download.max_lead_time,
        source_bucket=workflow_config.download.source_bucket,
        destination_bucket=None,  # Not needed for source paths
        source_type=workflow_config.download.source_type,
        file_type=workflow_config.download.file_type,
    )


ConfigOption = Annotated[
    Optional[Path],
    typer.Option(
        envvar="CONFIG",
        exists=True,
        help="Path to YAML configuration file. Reads from $CONFIG if not provided.",
    ),
]
CycleOption = Annotated[
    Optional[str],
    typer.Option(
        envvar="CYCLE",
        help="Forecast cycle (ISO format: YYYY-MM-DDTHH:MM:SS). Reads from "
        "$CYCLE if not provided. Overrides config file.",
    ),
]


@app.command()
def inventory(
    config: ConfigOption = None,
    cycle: CycleOption = None,
    lead_time: Annotated[
        int, typer.Option(help="Lead time in hours of the file to inventory")
    ] = 3,
    task: Annotated[
        Optional[str],
        typer.Option(
            help="Process task whose filter_by_keys to derive a select block for"
        ),
    ] = None,
    filter_keys: Annotated[
        Optional[str],
        typer.Option(
            help="filter_by_keys as a JSON string to derive a select block for, "
            "instead of --task"
        ),
    ] = None,
    mirror: Annotated[
        Optional[str],
        typer.Option(help="Mirror to read from, default the first one configured"),
    ] = None,
    grib_file: Annotated[
        Optional[Path],
        typer.Option(
            help="Keep the downloaded GRIB file here, or reuse it if it exists"
        ),
    ] = None,
    show_all: Annotated[
        bool,
        typer.Option(
            "--all", help="With a filter, list every message, not only matches"
        ),
    ] = False,
):
    """Show the messages of one GRIB file next to their index entries.

    Downloads the whole file for one lead time of the configured product, reads
    the ecCodes keys of each message and joins them to the index by offset.
    With --task or --filter-keys, prints the select block for the messages the
    filter keeps, ready to paste into the task's config.
    """
    from nwpio import inventory as inv
    from nwpio.providers import get_provider
    from nwpio.rangefetch import RangeFetcher

    try:
        workflow_config = _load_config(config, cycle)
        if task and filter_keys:
            raise ValueError("Give --task or --filter-keys, not both")
        filter_by_keys = json.loads(filter_keys) if filter_keys else None
        variables = None
        if task:
            if task not in (workflow_config.process or {}):
                raise ValueError(f"Unknown process task: {task}")
            filter_by_keys = workflow_config.process[task].filter_by_keys
            variables = workflow_config.process[task].variables
            if not filter_by_keys:
                raise ValueError(f"Task {task} has no filter_by_keys")

        keys = dict(_data_source(workflow_config).get_source_keys())
        if lead_time not in keys:
            raise ValueError(
                f"Lead time {lead_time} is not one of the configured lead times"
            )
        provider = get_provider(workflow_config.download.product)
        names = [mirror] if mirror else workflow_config.download.mirrors
        fetcher = RangeFetcher(provider, provider.get_mirrors(names))
        result = inv.inventory(
            fetcher,
            keys[lead_time],
            filter_by_keys=filter_by_keys,
            grib_file=str(grib_file) if grib_file else None,
            variables=variables,
        )
    except Exception as e:
        logger.error(f"Inventory failed: {e}")
        raise typer.Exit(code=1)

    typer.echo(
        inv.format_inventory(
            result, only_selected=bool(filter_by_keys) and not show_all
        )
    )
    if filter_by_keys and not result.select:
        typer.echo(f"\nNo message matches filter_by_keys {filter_by_keys}")
    if result.problems or (filter_by_keys and not result.select):
        raise typer.Exit(code=1)


@app.command()
def check_select(
    config: ConfigOption = None,
    cycle: CycleOption = None,
    task: Annotated[
        Optional[list[str]],
        typer.Option(
            help="Process task(s) to check. Can be specified multiple times. "
            "Default is every task that has a select block."
        ),
    ] = None,
    mirror: Annotated[
        Optional[list[str]],
        typer.Option(
            help="Mirror(s) whose indexes to check. Can be specified multiple "
            "times. Default is the first one configured."
        ),
    ] = None,
    max_workers: Annotated[int, typer.Option(help="Parallel index downloads")] = 4,
):
    """Check select blocks against the index of every file of a cycle.

    Reads only the index files, for every configured lead time, and reports any
    select entry that does not match exactly one message in each file. Exits
    with status 1 if any entry fails.
    """
    from nwpio import inventory as inv
    from nwpio.providers import get_provider
    from nwpio.rangefetch import RangeFetcher

    try:
        workflow_config = _load_config(config, cycle)
        all_tasks = workflow_config.process or {}
        names = task or [k for k, v in all_tasks.items() if v.select]
        unknown = [n for n in names if n not in all_tasks]
        if unknown:
            raise ValueError(f"Unknown process task(s): {unknown}")
        missing = [n for n in names if not all_tasks[n].select]
        if missing or not names:
            raise ValueError(f"No select block to check in task(s): {missing or 'any'}")
        tasks = {n: all_tasks[n].select for n in names}

        download = workflow_config.download
        paths = _data_source(workflow_config).get_source_keys()
        provider = get_provider(download.product)
        configured = provider.get_mirrors(download.mirrors)
        mirrors = provider.get_mirrors(mirror) if mirror else configured[:1]
    except Exception as e:
        logger.error(f"check-select failed: {e}")
        raise typer.Exit(code=1)

    failed = False
    for m in mirrors:
        report = inv.check_select(
            RangeFetcher(provider, [m]), m, paths, tasks, max_workers=max_workers
        )
        typer.echo(
            f"=== {download.product} {download.resolution} cycle "
            f"{download.cycle:%Y-%m-%d %Hz}, mirror {m.name}, {len(paths)} files "
            f"(lead times {paths[0][0]}h to {paths[-1][0]}h) ==="
        )
        typer.echo(inv.format_check(report))
        failed |= any(not c.ok for checks in report.values() for c in checks)
    typer.echo("RESULT: " + ("FAILED" if failed else "all select entries OK"))
    if failed:
        raise typer.Exit(code=1)


@app.command()
def init_config(
    product: Annotated[Product, typer.Option(help="NWP product")] = Product.gfs,
    resolution: Annotated[str, typer.Option(help="Model resolution")] = "0p25",
    output: Annotated[Path, typer.Option(help="Output configuration file path")] = Path(
        "config.yaml"
    ),
):
    """Generate a sample configuration file."""
    # Create sample configuration
    config = WorkflowConfig(
        download=DownloadConfig(
            product=product.value,
            resolution=resolution,
            cycle=datetime(2024, 1, 1, 0),
            max_lead_time=120,
            source_bucket="gcp-public-data-arco-era5",
            destination_bucket="your-bucket-name",
            destination_prefix="nwp-data/",
        ),
        process={
            "surface": ProcessConfig(
                grib_path="gs://your-bucket-name/nwp-data/",
                variables=["t2m", "u10", "v10", "tp"],
                zarr_path="gs://your-bucket-name/output.zarr",
            ),
        },
        cleanup_grib=False,
    )

    # Save to file
    config.to_yaml(output)
    typer.echo(f"Created sample configuration file: {output}")
    typer.echo("\nEdit this file with your specific settings and run:")
    typer.echo(f"  nwpio run --config {output}")


def main() -> None:
    """Console script entry point."""
    app()


if __name__ == "__main__":
    main()
