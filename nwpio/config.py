"""Configuration models for NWP download and processing."""

from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, Field, field_validator, model_validator


class DownloadConfig(BaseModel):
    """Configuration for downloading GRIB files."""

    product: Literal["gfs", "ecmwf-hres", "ecmwf-ens", "ecmwf-wave"] = Field(
        description="NWP product. 'ecmwf-wave' is the ECMWF deterministic wave "
        "forecast, available for byte-range fetch only (process tasks with "
        "fetch: range), at resolutions 0p4-beta, 0p25 and 0p1 and for the 00z, "
        "06z, 12z and 18z cycles."
    )
    resolution: str = Field(
        description="Model resolution (e.g., '0p25' for 0.25 degrees)"
    )
    cycle: Optional[datetime] = Field(
        default=None,
        description="Forecast initialization time (cycle). Can be set via CLI --cycle or $CYCLE environment variable.",
    )
    max_lead_time: int = Field(description="Maximum lead time in hours", gt=0)
    source_bucket: Optional[str] = Field(
        default=None,
        description="Source bucket name containing GRIB files. If not specified, uses default bucket for the product. "
        "GFS: 'global-forecast-system', ECMWF: 'ecmwf-open-data' (gcs) or 'ecmwf-forecasts' (aws)",
    )
    source_type: Optional[Literal["gcs", "aws"]] = Field(
        default="gcs",
        description="Source type for ECMWF data: 'gcs' (default, uses ecmwf-open-data) or 'aws' (uses ecmwf-forecasts). "
        "Only relevant for ECMWF products. GFS always uses GCS.",
    )
    file_type: Optional[Literal["sfc", "pl"]] = Field(
        default=None,
        description="ECMWF 0p1 only: which split file to fetch, 'sfc' (surface) or 'pl' (pressure levels). "
        "Required for ECMWF 0p1, must be unset otherwise. ecmwf-wave 0p1 only "
        "has 'sfc' files and defaults to it.",
    )
    mirrors: Optional[List[str]] = Field(
        default=None,
        description="Byte-range fetch only (process tasks with fetch: range): names "
        "of the mirrors to try, in order. Default is every mirror of the product "
        "in its built-in order, GFS: [gcs, aws, nomads], ECMWF: [gcs, aws, ecmwf]. "
        "source_type and source_bucket do not apply to byte-range fetch.",
    )
    fetch_retries: int = Field(
        default=5,
        ge=0,
        description="Byte-range fetch only: extra attempts for a request that "
        "fails in a retryable way (timeout, HTTP 408/425/429/5xx, short or "
        "corrupt body) before the file is tried on the next mirror. Raise it for "
        "cycles only the aws mirror holds: it can answer HTTP 503 (SlowDown) for "
        "minutes at a time.",
    )
    fetch_backoff: float = Field(
        default=1.0,
        gt=0,
        description="Byte-range fetch only: seconds before the first retry of a "
        "request, doubling for each later one up to fetch_max_backoff.",
    )
    fetch_max_backoff: float = Field(
        default=60.0,
        gt=0,
        description="Byte-range fetch only: longest wait in seconds between two "
        "attempts of a request.",
    )
    destination_bucket: Optional[str] = Field(
        default=None,
        description="Destination GCS bucket for downloaded files (if None, downloads to local)",
    )
    destination_prefix: Optional[str] = Field(
        default=None, description="Optional prefix for destination paths"
    )
    local_download_dir: Path = Field(
        default=Path("/tmp/nwp-data"),
        description="Local directory to download files to (if destination_bucket is None)",
    )
    overwrite: bool = Field(default=False, description="Overwrite existing files")
    clean_destination: bool = Field(
        default=True,
        description="Remove existing GRIB files from destination before downloading. "
        "Useful for forcing a fresh download of all files.",
    )
    validate_before_download: bool = Field(
        default=True,
        description="Validate all files are available before starting download. "
        "Raises exception if files are missing (fail fast for retry logic).",
    )

    @model_validator(mode="after")
    def set_default_source_bucket(self) -> "DownloadConfig":
        """Set default source bucket based on product and source_type if not specified."""
        if self.source_bucket is not None:
            return self

        # Default buckets for each product
        if self.product == "gfs":
            self.source_bucket = "global-forecast-system"
        elif self.product in ["ecmwf-hres", "ecmwf-ens", "ecmwf-wave"]:
            if self.source_type == "aws":
                self.source_bucket = "ecmwf-forecasts"
            else:  # gcs (default)
                self.source_bucket = "ecmwf-open-data"
        else:
            raise ValueError(
                f"Unknown product: {self.product}, cannot determine default source bucket"
            )

        return self

    @model_validator(mode="after")
    def validate_file_type(self) -> "DownloadConfig":
        """ECMWF 0p1 files are split into -sfc and -pl, other products are not."""
        if self.product == "ecmwf-wave":
            from nwpio.sources import ECMWFWaveSource

            if self.resolution not in ECMWFWaveSource.RESOLUTIONS:
                raise ValueError(
                    f"ecmwf-wave resolution must be one of "
                    f"{list(ECMWFWaveSource.RESOLUTIONS)}, got {self.resolution!r}"
                )
            if self.resolution == "0p1":
                if self.file_type == "pl":
                    raise ValueError("ecmwf-wave 0p1 only has 'sfc' files")
                self.file_type = "sfc"
            elif self.file_type is not None:
                raise ValueError(
                    f"file_type is only valid for ECMWF 0p1, got {self.product} "
                    f"{self.resolution}"
                )
            return self
        split = self.product in ["ecmwf-hres", "ecmwf-ens"] and self.resolution == "0p1"
        if split and self.file_type is None:
            raise ValueError(
                "ECMWF 0p1 data is split into surface and pressure level files, "
                "set file_type to 'sfc' or 'pl'"
            )
        if not split and self.file_type is not None:
            raise ValueError(
                f"file_type is only valid for ECMWF 0p1, got {self.product} {self.resolution}"
            )
        return self

    @model_validator(mode="after")
    def validate_mirrors(self) -> "DownloadConfig":
        """Mirror names must be known for the product."""
        if self.mirrors is not None:
            from nwpio.providers import get_provider

            get_provider(self.product).get_mirrors(self.mirrors)
        return self

    @field_validator("cycle")
    @classmethod
    def validate_cycle(cls, v: datetime, info) -> datetime:
        """Validate cycle hour matches product constraints."""
        product = info.data.get("product")
        cycle_hour = v.hour

        # Validate cycle hour is valid (0, 6, 12, 18)
        if cycle_hour not in [0, 6, 12, 18]:
            raise ValueError(f"Cycle hour must be 0, 6, 12, or 18, got {cycle_hour}")

        # ECMWF only supports 00z and 12z, except the wave product
        if product in ["ecmwf-hres", "ecmwf-ens"]:
            if cycle_hour not in [0, 12]:
                raise ValueError(
                    f"ECMWF only supports 00z and 12z cycles, got {cycle_hour:02d}z"
                )

        return v

    @field_validator("max_lead_time")
    @classmethod
    def validate_lead_time(cls, v: int, info) -> int:
        """Validate lead time is within product limits."""
        product = info.data.get("product")
        if product == "gfs" and v > 384:
            raise ValueError(f"GFS max lead time is 384 hours, got {v}")
        elif product == "ecmwf-hres" and v > 360:
            raise ValueError(f"ECMWF HRES max lead time is 360 hours, got {v}")
        elif product == "ecmwf-ens" and v > 360:
            raise ValueError(f"ECMWF ENS max lead time is 360 hours, got {v}")
        elif product == "ecmwf-wave" and v > 360:
            raise ValueError(f"ECMWF wave max lead time is 360 hours, got {v}")
        return v


class ProcessConfig(BaseModel):
    """Configuration for processing GRIB files to Zarr."""

    grib_path: Optional[str] = Field(
        default=None,
        description="Path to GRIB files (local or GCS). If None, will use downloaded files location.",
    )
    variables: List[str] = Field(
        description="List of variables to extract from GRIB files"
    )
    zarr_path: str = Field(
        description="Output path for Zarr archive (local or GCS). Supports {timestamp}, {date}, {time}, {cycle} placeholders"
    )
    filter_by_keys: Optional[dict] = Field(
        default=None,
        description="Additional GRIB key filters (e.g., {'typeOfLevel': 'surface'})",
    )
    fetch: Literal["file", "range"] = Field(
        default="file",
        description="How GRIB data is fetched when processing from source: 'file' "
        "(default) downloads each whole file, 'range' downloads only the messages "
        "named by select, by byte range. 'range' needs select and filter_by_keys.",
    )
    select: Optional[List[Dict[str, str]]] = Field(
        default=None,
        description="Byte-range fetch: one entry per GRIB message wanted from each "
        "file. An entry maps index fields to values and must match exactly one "
        "message in every file. GFS fields: var, level, step (instant, average, "
        "accumulation, max, min). ECMWF fields: those of the .index file, e.g. "
        "param, levtype, levelist, number. Use 'nwpio inventory' to derive entries "
        "and 'nwpio check-select' to check them.",
    )
    chunks: Optional[dict] = Field(
        default=None,
        description="Chunking specification for Zarr (e.g., {'time': 1, 'latitude': 100})",
    )
    overwrite: bool = Field(default=True, description="Overwrite existing Zarr archive")
    skip_existing: bool = Field(
        default=False,
        description="Skip the task, without fetching anything, when a complete Zarr "
        "archive (one with .zmetadata, which is written last) is already at "
        "zarr_path. Takes precedence over overwrite. For resuming a backfill.",
    )
    timestamp_format: str = Field(
        default="%Y%m%d_%H%M%S",
        description="Format string for {timestamp} placeholder (strftime format)",
    )
    write_local_first: bool = Field(
        default=True,
        description="Write to local temp directory first, then upload to GCS (helps with network issues)",
    )
    local_temp_dir: Optional[str] = Field(
        default=None,
        description="Local temporary directory for write_local_first (default: system temp dir)",
    )
    max_upload_workers: int = Field(
        default=16,
        description="Maximum number of parallel workers for uploading to GCS",
    )
    upload_timeout: int = Field(
        default=600,
        description="Timeout in seconds for individual file uploads to GCS (default: 600s)",
    )
    upload_max_retries: int = Field(
        default=3,
        description="Maximum number of retries for failed uploads (default: 3)",
    )
    verify_upload: bool = Field(
        default=True,
        description="Verify all files were uploaded successfully after upload completes",
    )
    max_grib_workers: int = Field(
        default=4,
        description="Maximum number of parallel workers for loading GRIB files (default: 4)",
    )
    clean_coords: bool = Field(
        default=True,
        description="Clean dataset coordinates before writing (keeps only time, latitude, longitude)",
    )
    rename_vars: Optional[dict] = Field(
        default=None,
        description="Rename variables before writing (e.g., {'u10': 'u', 'v10': 'v'})",
    )
    datamesh_id: Optional[str] = Field(
        default=None,
        description="Datamesh datasource ID to touch after writing, so its updated "
        "attribute changes and tasks listening to it are triggered. Requires the "
        "'datamesh' extra and the DATAMESH_TOKEN environment variable.",
    )

    @field_validator("select", mode="before")
    @classmethod
    def normalise_select(cls, v: Any) -> Any:
        """Index fields are text, so plain YAML numbers are accepted as text."""
        if v is None:
            return v
        if not isinstance(v, list) or not all(isinstance(e, dict) for e in v):
            raise ValueError("select must be a list of mappings")
        out = []
        for entry in v:
            if not entry:
                raise ValueError("select entries cannot be empty")
            for key, value in entry.items():
                # bool is an int subclass: YAML turns 'no' or 'on' into one
                if isinstance(value, bool) or not isinstance(value, (str, int)):
                    raise ValueError(
                        f"select value for {key!r} must be text or an integer, got "
                        f"{value!r}; quote it if YAML is converting it"
                    )
            out.append({str(k): str(val) for k, val in entry.items()})
        if len({tuple(sorted(e.items())) for e in out}) != len(out):
            raise ValueError("select has duplicate entries")
        return out

    @model_validator(mode="after")
    def validate_fetch(self) -> "ProcessConfig":
        """Range fetch needs a selection and a decode filter to check it against."""
        if self.fetch == "range":
            if not self.select:
                raise ValueError("fetch: range requires a non-empty select list")
            if not self.filter_by_keys:
                raise ValueError(
                    "fetch: range requires filter_by_keys, the fetched messages "
                    "are checked against it"
                )
        return self


class WorkflowConfig(BaseModel):
    """Combined configuration for download and process workflow."""

    download: DownloadConfig = Field(description="Download configuration")
    process: Dict[str, ProcessConfig] | None = Field(
        default=None,
        description="Named process configurations to run on downloaded GRIB files. "
        "Keys are task names that can be used with --process-task CLI option. "
        "Optional - can download without processing.",
    )
    cleanup_grib: bool = Field(
        default=False, description="Delete GRIB files after all processing is complete"
    )

    @model_validator(mode="after")
    def validate_select(self) -> "WorkflowConfig":
        """Reject select entries the product's index could never match."""
        from nwpio.providers import get_provider

        provider = get_provider(self.download.product)
        for name, task in (self.process or {}).items():
            if self.download.product == "ecmwf-wave" and task.fetch != "range":
                raise ValueError(
                    f"process task {name!r}: ecmwf-wave is only available with "
                    "fetch: range"
                )
            for selector in task.select or []:
                try:
                    provider.check_selector(selector)
                except ValueError as e:
                    raise ValueError(f"process task {name!r}: {e}") from e
        return self

    def get_default_grib_path(self) -> str:
        """
        Derive the default GRIB path from download configuration.

        Returns the path where downloaded GRIB files will be stored based on
        the download configuration (product, resolution, cycle, etc.).

        Returns:
            Default GRIB path with cycle placeholders
        """
        product = self.download.product
        resolution = self.download.resolution

        # Determine product type for path
        if "ens" in product:
            product_type = "ens"
        else:
            product_type = "hres" if "ecmwf" in product else product

        # Use destination_bucket if set, otherwise local_download_dir
        if self.download.destination_bucket:
            base_path = f"gs://{self.download.destination_bucket}"
            if self.download.destination_prefix:
                base_path = (
                    f"{base_path}/{self.download.destination_prefix.rstrip('/')}"
                )
        else:
            base_path = self.download.local_download_dir

        # Construct path based on product
        if "ecmwf" in product:
            return f"{base_path}/ecmwf/{product_type}/{resolution}/{{cycle:%Y%m%d}}/{{cycle:%H}}/"
        elif "gfs" in product:
            return f"{base_path}/gfs/{resolution}/{{cycle:%Y%m%d}}/{{cycle:%H}}/"
        else:
            # Generic fallback
            return f"{base_path}/{product}/{resolution}/{{cycle:%Y%m%d}}/{{cycle:%H}}/"

    def get_source_grib_path(self) -> str:
        """
        Get the GRIB path pointing directly to the source bucket.

        This allows processing GRIB files directly from the source (e.g., GCS public bucket)
        without first copying them to a destination bucket.

        Returns:
            Source GRIB path with cycle placeholders
        """
        product = self.download.product
        resolution = self.download.resolution
        source_bucket = self.download.source_bucket
        source_type = self.download.source_type or "gcs"

        # Determine protocol
        protocol = "s3" if source_type == "aws" else "gs"

        # Construct path based on product
        if product == "gfs":
            # GFS pattern: gs://global-forecast-system/gfs.YYYYMMDD/HH/atmos/
            return (
                f"{protocol}://{source_bucket}/gfs.{{cycle:%Y%m%d}}/{{cycle:%H}}/atmos/"
            )
        elif "ecmwf" in product:
            # ECMWF pattern: gs://ecmwf-open-data/YYYYMMDD/HHz/ifs/0p25/oper/
            if "ens" in product:
                product_name = "enfo"
            else:
                product_name = "oper"
            return f"{protocol}://{source_bucket}/{{cycle:%Y%m%d}}/{{cycle:%H}}z/ifs/{resolution}/{product_name}/"
        else:
            raise ValueError(f"Unknown product: {product}")

    @classmethod
    def from_yaml(cls, path: Path) -> "WorkflowConfig":
        """Load configuration from YAML file."""
        import yaml

        with open(path, "r") as f:
            data = yaml.safe_load(f)
        return cls(**data)

    def to_yaml(self, path: Path) -> None:
        """Save configuration to YAML file."""
        import yaml

        with open(path, "w") as f:
            yaml.dump(self.model_dump(mode="json"), f, default_flow_style=False)
