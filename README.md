# NWPIO

A Python library for downloading and processing Numerical Weather Prediction (NWP) forecast data from cloud archives.

## Features

### Data Download
- **Multiple NWP models** - GFS, ECMWF HRES/ENS support
- **Flexible resolutions** - 0.1°, 0.25°, 0.5°, 1.0° depending on product
- **Configurable cycles** - 00z, 06z, 12z, 18z with variable lead times (up to 384h)
- **Parallel downloads** - Configurable workers for fast transfers
- **GCS-to-GCS copying** - No local storage needed for large files
- **File validation** - Ensures all files are complete before downloading
- **Smart skipping** - Avoid re-downloading existing files

### GRIB Processing
- **Variable extraction** - Select specific variables from GRIB files
- **Time concatenation** - Combine multiple files along time dimension
- **Zarr conversion** - Efficient chunked storage format
- **Configurable chunking** - Optimize for your access patterns
- **Compression support** - Multiple algorithms (zstd, lz4)
- **GRIB key filtering** - Filter by level, type, etc.
- **Parallel GRIB loading** - Fast processing with multiple workers

### Production Ready
- **Type-safe configuration** - Pydantic models with validation
- **Flexible cycle configuration** - CLI (`--cycle`), environment (`$CYCLE`), or config file
- **Multi-process workflow** - Download once, process multiple variable sets
- **Cycle-based formatting** - Dynamic paths with `{cycle:%Y%m%d}` placeholders
- **Comprehensive logging** - Track progress and debug issues
- **Error handling** - Robust recovery and retry logic
- **Automatic cleanup** - Optional GRIB file deletion after processing
- **Docker support** - Container-ready for cloud deployment

## Installation

```bash
pip install -e .
```

For development:
```bash
pip install -e ".[dev]"
```

## Quick Start

### Download GRIB files

```python
from nwpio import GribDownloader, DownloadConfig
from datetime import datetime

config = DownloadConfig(
    product="gfs",
    resolution="0p25",
    forecast_time=datetime(2024, 1, 1, 0),
    cycle="00z",
    max_lead_time=120,  # hours
    source_bucket="gcp-public-data-arco-era5",
    destination_bucket="your-bucket-name",
)

downloader = GribDownloader(config)
downloaded_files = downloader.download()
```

### Process GRIB to Zarr

```python
from nwpio import GribProcessor, ProcessConfig

config = ProcessConfig(
    grib_files=downloaded_files,
    variables=["t2m", "u10", "v10", "tp"],
    output_path="gs://your-bucket/output.zarr",
)

processor = GribProcessor(config)
processor.process()
```

### Using the CLI

```bash
# Download GRIB files
nwpio download \
    --product gfs \
    --resolution 0p25 \
    --time 2024-01-01T00:00:00 \
    --cycle 00z \
    --max-lead-time 120 \
    --source-bucket gcp-public-data-arco-era5 \
    --dest-bucket your-bucket-name

# Process GRIB to Zarr
nwpio process \
    --grib-path gs://your-bucket/grib/ \
    --variables t2m,u10,v10,tp \
    --output gs://your-bucket/output.zarr

# Combined workflow
nwpio run \
    --config config.yaml
```

### Configuration File Example

#### Single Process Configuration
```yaml
# config.yaml
download:
  product: gfs
  resolution: 0p25
  cycle: "2024-01-01T00:00:00"
  max_lead_time: 6
  source_bucket: global-forecast-system
  destination_bucket: your-bucket-name
  destination_prefix: nwp-data/

process:
  - filter_by_keys:
      typeOfLevel: heightAboveGround
      level: 10
    zarr_path: gs://your-bucket/wind_{cycle:%Y%m%d}_{cycle:%Hz}.zarr
    variables: [u10, v10]
    write_local_first: true
    max_upload_workers: 16
```

#### Multi-Process Configuration (Recommended)
Download once, create multiple Zarr archives with different variable sets:

```yaml
# config-multi.yaml
cleanup_grib: true  # Delete GRIB files after all processing

download:
  product: gfs
  resolution: 0p25
  cycle: "2024-01-01T00:00:00"
  max_lead_time: 6
  source_bucket: global-forecast-system
  destination_bucket: your-bucket-name

process:
  # Process 1: 10m winds
  - filter_by_keys:
      typeOfLevel: heightAboveGround
      level: 10
    zarr_path: gs://your-bucket/wind10m_{cycle:%Y%m%d}_{cycle:%Hz}.zarr
    variables: [u10, v10]
    max_upload_workers: 16
    
  # Process 2: 2m temperature and humidity
  - filter_by_keys:
      typeOfLevel: heightAboveGround
      level: 2
    zarr_path: gs://your-bucket/surface_{cycle:%Y%m%d}_{cycle:%Hz}.zarr
    variables: [t2m, d2m]
    max_upload_workers: 16
```

Run with:
```bash
nwpio run --config config-multi.yaml --max-workers 8
```

#### ECMWF Source Selection
ECMWF data is available from two sources. Simply specify `source_type` to choose:

```yaml
# Use GCS (Google Cloud Storage) - Official ECMWF bucket (default)
download:
  product: ecmwf-hres
  resolution: 0p25
  source_type: gcs  # Uses ecmwf-open-data bucket (default)
  max_lead_time: 120

# Use AWS S3 - Alternative source
download:
  product: ecmwf-hres
  resolution: 0p25
  source_type: aws  # Uses ecmwf-forecasts bucket
  max_lead_time: 120
```

The `source_type` defaults to `gcs`. The appropriate bucket is automatically selected based on the product and source type. You can override with a custom `source_bucket` if needed.

#### Datamesh Updates
Set `datamesh_id` on a process task to touch that Datamesh datasource after its Zarr archive is written. This updates the datasource's `updated` attribute, so pipelines listening to it are triggered:

```yaml
process:
  wind10m:
    variables: [u10, v10]
    zarr_path: gs://your-bucket/wind10m_{cycle:%Y%m%dT%H}.zarr
    datamesh_id: ecmwf_wind10m_0p1
```

This needs the `datamesh` extra (`pip install nwpio[datamesh]`) and a `DATAMESH_TOKEN` environment variable. The Docker image includes the extra.

### Byte-range fetch

With `--process-from-source`, a task can download only the GRIB messages it
needs instead of whole files, by setting `fetch: range` and a `select` list:

```yaml
process:
  wind10m:
    fetch: range
    select:
      - {var: UGRD, level: 10 m above ground, step: instant}
      - {var: VGRD, level: 10 m above ground, step: instant}
    variables: [u10, v10]
    filter_by_keys: {typeOfLevel: heightAboveGround, level: 10, shortName: [10u, 10v]}
    zarr_path: gs://bucket/gfs-wind10m-{cycle:%Y%m%dT%H}.zarr
```

Every message is verified, failures are retried and then tried on the next
mirror, and the task fails rather than write an incomplete archive. `nwpio
inventory` and `nwpio check-select` derive and check `select` entries. See
[docs/guide/byte-range-fetch.md](docs/guide/byte-range-fetch.md).

## Supported Products

### GFS (Global Forecast System)
- Resolutions: 0p25 (0.25°), 0p50 (0.5°), 1p00 (1.0°)
- Cycles: 00z, 06z, 12z, 18z
- Lead times: Up to 384 hours

### ECMWF
- Products: HRES (High Resolution), ENS (Ensemble)
- Resolutions: 0p1 (0.1°), 0p25 (0.25°)
  - 0p1 is split into surface and pressure level files, set `file_type: sfc` or `file_type: pl`
- Cycles: 00z, 12z
- Lead times: Up to 360 hours, 3-hourly to 144h then 6-hourly
- Runs fail if any lead time up to `max_lead_time` is not yet published, so they can be retried
- Sources:
  - **GCS**: `gs://ecmwf-open-data` (official ECMWF bucket)
  - **AWS**: `s3://ecmwf-forecasts` (alternative source)

### ECMWF wave
- Product: `ecmwf-wave`, the deterministic wave forecast, by byte-range fetch only
- Resolutions: 0p4-beta (2023-01-18 to 2025-02-25), 0p25 (from 2024-01-31), 0p1 (from 2026-10-20)
- Cycles: 00z, 06z, 12z, 18z
- See [docs/guide/byte-range-fetch.md](docs/guide/byte-range-fetch.md#ecmwf-wave-forecasts)

## Architecture

```
nwpio/
├── __init__.py
├── config.py          # Configuration models using Pydantic
├── sources.py         # Data source definitions for GFS/ECMWF
├── downloader.py      # GRIB file download logic
├── processor.py       # GRIB to Zarr conversion
├── utils.py           # Utility functions
└── cli.py             # Command-line interface
```

## Requirements

- Python 3.9+
- Google Cloud Storage access (with appropriate credentials)
- GRIB file support (eccodes library)

## License

MIT
