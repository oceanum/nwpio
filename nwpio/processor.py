"""Process GRIB files and convert to Zarr format."""

import logging
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING, List, Optional

import fsspec
import xarray as xr
import zarr
from tqdm import tqdm

from nwpio.config import ProcessConfig
from nwpio.utils import is_gcs_path, parse_gcs_path

if TYPE_CHECKING:
    from nwpio.rangefetch import RangeFetcher

logger = logging.getLogger(__name__)


class GribProcessor:
    """Process GRIB files and convert to Zarr."""

    def __init__(
        self,
        config: ProcessConfig,
        cycle: Optional[str] = None,
        grib_file_list: Optional[List[str]] = None,
        fetcher: Optional["RangeFetcher"] = None,
    ):
        """
        Initialize processor.

        Args:
            config: Process configuration
            cycle: Optional cycle datetime for path formatting
            grib_file_list: Optional explicit list of GRIB file paths to process.
                           If provided, overrides grib_path discovery.
            fetcher: Byte-range fetcher. If provided, grib_file_list holds paths
                    relative to the fetcher's mirrors and only the messages named
                    by config.select are fetched from each file.
        """
        self.config = config
        self.cycle = cycle
        self.grib_file_list = grib_file_list
        self.fetcher = fetcher
        if fetcher is not None and not (config.select and config.filter_by_keys):
            raise ValueError("Byte-range fetch requires select and filter_by_keys")
        if fetcher is not None and not grib_file_list:
            raise ValueError("Byte-range fetch requires an explicit file list")
        logger.debug(
            f"GribProcessor initialized with cycle: {cycle} (type: {type(cycle)})"
        )
        if grib_file_list:
            logger.debug(f"Using explicit file list with {len(grib_file_list)} files")

    def process(self) -> str:
        """
        Process GRIB files and write to Zarr.

        Returns:
            Path to output Zarr archive
        """
        self.skipped = False
        if self.config.skip_existing:
            existing = self._existing_zarr()
            if existing:
                logger.info(
                    f"SKIPPED: complete Zarr archive already at {existing} "
                    "(skip_existing is set)"
                )
                self.skipped = True
                return existing

        if self.grib_file_list:
            logger.info(
                f"Processing {len(self.grib_file_list)} GRIB files from explicit list"
            )
        else:
            formatted_path = self._format_grib_path()
            logger.info(f"Processing GRIB files from {formatted_path}")
        logger.info(f"Extracting variables: {', '.join(self.config.variables)}")

        # Find all GRIB files
        grib_files = self._find_grib_files()
        logger.info(f"Found {len(grib_files)} GRIB files")

        if not grib_files:
            if self.grib_file_list:
                raise ValueError("Explicit grib_file_list was empty")
            else:
                raise ValueError(f"No GRIB files found at {self._format_grib_path()}")

        # Load and process GRIB files
        if self.config.max_grib_workers > 1:
            # Parallel loading
            logger.info(
                f"Loading GRIB files with {self.config.max_grib_workers} workers..."
            )
            datasets = self._load_grib_files_parallel(grib_files)
        else:
            # Sequential loading
            datasets = []
            for grib_file in tqdm(grib_files, desc="Loading GRIB files"):
                ds = self._load_grib_file(grib_file)
                if ds is None:
                    raise RuntimeError(f"Failed to load GRIB file: {grib_file}")
                datasets.append(ds)

        if not datasets:
            raise ValueError("No datasets could be loaded from GRIB files")

        if self.fetcher is not None:
            logger.info(f"Byte-range fetch: {self.fetcher.summary()}")

        # Combine datasets along time dimension
        logger.info("Combining datasets...")
        # Sort before concat rather than sortby after, and release the per-file
        # datasets, so the data is not held in memory three times over
        datasets.sort(key=lambda ds: ds.time.values[0])
        combined_ds = xr.concat(datasets, dim="time")
        del datasets
        self._check_times(combined_ds, len(grib_files))

        # Filter to requested variables
        available_vars = set(combined_ds.data_vars)
        requested_vars = set(self.config.variables)
        missing_vars = requested_vars - available_vars

        if missing_vars:
            error_msg = (
                f"Variables not found in GRIB files: {missing_vars}\n"
                f"Available variables: {available_vars}\n"
                f"This may be caused by:\n"
                f"  1. Incorrect filter_by_keys (e.g., wrong typeOfLevel or level)\n"
                f"  2. Variables not present in all GRIB files (check lead times)\n"
                f"  3. cfgrib skipping variables due to conflicting metadata (check logs above)"
            )
            raise ValueError(error_msg)

        vars_to_extract = list(requested_vars & available_vars)
        if not vars_to_extract:
            raise ValueError("None of the requested variables found in GRIB files")

        combined_ds = combined_ds[vars_to_extract]

        # Clean coordinates if requested
        if self.config.clean_coords:
            logger.info("Cleaning dataset coordinates...")
            combined_ds = self._clean_dataset(combined_ds)

        # Rename variables if requested
        if self.config.rename_vars:
            logger.info(f"Renaming variables: {self.config.rename_vars}")
            combined_ds = combined_ds.rename(self.config.rename_vars)

        # Apply chunking if specified
        if self.config.chunks:
            logger.info(f"Applying chunking: {self.config.chunks}")
            combined_ds = combined_ds.chunk(self.config.chunks)
        else:
            # Default chunking strategy
            default_chunks = {"time": 1}
            logger.info(f"Applying default chunking: {default_chunks}")
            combined_ds = combined_ds.chunk(default_chunks)

        # Format zarr path with timestamps
        zarr_path = self._format_zarr_path(combined_ds)
        logger.info(f"Writing to Zarr: {zarr_path}")
        self._write_zarr(combined_ds, zarr_path)

        if self.config.datamesh_id:
            self._update_datamesh(self.config.datamesh_id)

        logger.info("Processing complete")
        return zarr_path

    def _existing_zarr(self) -> Optional[str]:
        """
        Return the output path if a complete Zarr archive is already there.

        Complete means .zmetadata is present: it is the last object written, so
        an archive left by an interrupted write or upload does not count. A path
        whose placeholders cannot be filled before the data is read (no cycle
        given) is never treated as existing.
        """
        zarr_path = self._format_zarr_path(xr.Dataset())
        if "{" in zarr_path:
            logger.warning(
                f"skip_existing: cannot resolve {zarr_path} without a cycle, "
                "not skipping"
            )
            return None
        fs, root = fsspec.core.url_to_fs(zarr_path)
        if fs.exists(f"{root.rstrip('/')}/.zmetadata"):
            return zarr_path
        return None

    def _update_datamesh(self, datamesh_id: str) -> None:
        """Touch the datamesh datasource so its updated attribute changes."""
        try:
            from oceanum.datamesh import Connector
        except ImportError as e:
            raise ImportError(
                "datamesh_id requires the oceanum package, install nwpio[datamesh]"
            ) from e

        logger.info(f"Updating datamesh datasource {datamesh_id}")
        # No properties: this only bumps the datasource updated timestamp
        Connector().update_metadata(datasource_id=datamesh_id)

    def _check_times(self, dataset: xr.Dataset, nfiles: int) -> None:
        """Raise unless each GRIB file contributed exactly one distinct time.

        Guards against duplicated or missing steps reaching the Zarr archive,
        e.g. a file holding more or fewer messages than expected.
        """
        times = dataset.indexes["time"]
        if times.has_duplicates:
            dupes = sorted(set(times[times.duplicated()].astype(str)))
            raise ValueError(f"Duplicate times in combined dataset: {dupes[:10]}")
        if times.size != nfiles:
            raise ValueError(
                f"Expected {nfiles} times (one per GRIB file), got {times.size}"
            )

    def _clean_dataset(self, dataset: xr.Dataset) -> xr.Dataset:
        """
        Clean dataset by removing non-dimensional coordinates.

        Keeps only dimensional coordinates (time, latitude, longitude)
        and drops all non-dimensional coordinates (GRIB metadata).

        Args:
            dataset: Input xarray Dataset

        Returns:
            Cleaned xarray Dataset with only dimensional coordinates
        """
        # Reset all non-dimensional coordinates (drops GRIB metadata)
        dataset = dataset.reset_coords(drop=True)

        logger.info(
            f"Cleaned dataset - coords: {list(dataset.coords.keys())}, vars: {list(dataset.data_vars.keys())}"
        )

        return dataset

    def _find_grib_files(self) -> List[str]:
        """
        Find all GRIB files in the specified path.

        If an explicit grib_file_list was provided at initialization,
        returns that list instead of discovering files.

        Returns:
            List of GRIB file paths
        """
        # Use explicit file list if provided
        if self.grib_file_list:
            logger.info(f"Using explicit file list: {len(self.grib_file_list)} files")
            return self.grib_file_list

        grib_path = self._format_grib_path()

        if not grib_path:
            raise ValueError(
                "grib_path is not set. Either provide it in config or run download step first."
            )

        if is_gcs_path(grib_path):
            # Use fsspec to list GCS files
            fs = fsspec.filesystem("gs")
            # Remove gs:// prefix and trailing slash for fsspec
            path = grib_path.replace("gs://", "").rstrip("/")

            # Check if path is a file or directory
            if fs.isfile(path):
                return [grib_path]
            elif fs.isdir(path):
                # Find all GRIB files (both with and without extensions)
                all_files = []
                # Standard GRIB extensions
                all_files.extend(fs.glob(f"{path}/*.grib*"))
                all_files.extend(fs.glob(f"{path}/*.grb*"))
                # GFS/ECMWF files without extension
                all_files.extend(fs.glob(f"{path}/gfs.*"))
                all_files.extend(fs.glob(f"{path}/ecmwf.*"))
                return [f"gs://{f}" for f in sorted(set(all_files))]
            else:
                # Try glob pattern
                files = fs.glob(path)
                return [f"gs://{f}" for f in files]
        else:
            # Local filesystem
            path = Path(grib_path)
            if path.is_file():
                return [str(path)]
            elif path.is_dir():
                # Find all GRIB files (both with and without extensions)
                grib_files = []
                # Standard GRIB extensions
                grib_files.extend(path.glob("*.grib*"))
                grib_files.extend(path.glob("*.grb*"))
                # GFS/ECMWF files without extension
                grib_files.extend(path.glob("gfs.*"))
                grib_files.extend(path.glob("ecmwf.*"))
                return [str(f) for f in sorted(set(grib_files))]
            else:
                # Path doesn't exist
                raise FileNotFoundError(
                    f"GRIB path does not exist: {grib_path}\n"
                    f"Make sure to run the download step first or provide a valid grib_path."
                )

    def _load_grib_files_parallel(self, grib_files: List[str]) -> List[xr.Dataset]:
        """
        Load multiple GRIB files in parallel.

        Args:
            grib_files: List of GRIB file paths

        Returns:
            List of loaded xarray Datasets

        Raises:
            RuntimeError: If any file fails to load
        """
        from concurrent.futures import ThreadPoolExecutor, as_completed

        datasets = []
        failed_files = []

        with ThreadPoolExecutor(max_workers=self.config.max_grib_workers) as executor:
            # Submit all files for loading
            future_to_file = {
                executor.submit(self._load_grib_file, grib_file): grib_file
                for grib_file in grib_files
            }

            # Collect results with progress bar
            with tqdm(total=len(grib_files), desc="Loading GRIB files") as pbar:
                for future in as_completed(future_to_file):
                    pbar.update(1)
                    if future.cancelled():
                        continue
                    grib_file = future_to_file[future]
                    try:
                        ds = future.result()
                        if ds is not None:
                            datasets.append(ds)
                        else:
                            failed_files.append((grib_file, "Returned None"))
                    except Exception as e:
                        failed_files.append((grib_file, str(e)))
                    if failed_files and self.fetcher is not None:
                        # Range fetch has already tried every mirror for this
                        # file, so the task cannot succeed: stop asking for more
                        for pending in future_to_file:
                            pending.cancel()

        # Report any failures
        if failed_files:
            error_summary = "\n".join([f"  - {f}: {err}" for f, err in failed_files])
            raise RuntimeError(
                f"Failed to load {len(failed_files)}/{len(grib_files)} GRIB files:\n{error_summary}"
            )

        return datasets

    def _load_grib_file(self, file_path: str) -> Optional[xr.Dataset]:
        """
        Load a single GRIB file using cfgrib.

        Args:
            file_path: Path to GRIB file

        Returns:
            xarray Dataset or None if file should be skipped (no requested variables found)

        Raises:
            Exception: Any errors during loading will propagate naturally
        """
        # Build backend kwargs
        backend_kwargs = {"indexpath": ""}  # Disable index caching

        if self.config.filter_by_keys:
            backend_kwargs["filter_by_keys"] = self.config.filter_by_keys

        # Load with cfgrib engine
        if self.fetcher is not None:
            # Fetch only the selected messages into a temp GRIB file
            with tempfile.NamedTemporaryFile(delete=False, suffix=".grib") as tmp:
                tmp_path = tmp.name
            try:
                self.fetcher.fetch_file(file_path, self.config.select, tmp_path)
                self._check_select_agrees_with_filter(tmp_path, file_path)
                ds = xr.open_dataset(
                    tmp_path,
                    engine="cfgrib",
                    chunks="auto",
                    backend_kwargs=backend_kwargs,
                )
                # Load into memory so we can delete the temp file
                ds = ds.load()
            finally:
                Path(tmp_path).unlink(missing_ok=True)
        elif is_gcs_path(file_path):
            from nwpio.utils import get_gcs_client

            # Download to temp file since cfgrib doesn't support GCS directly.
            # download_to_filename validates the object checksum, so a truncated
            # or corrupted transfer raises instead of yielding partial GRIB data
            bucket_name, blob_name = parse_gcs_path(file_path)
            blob = get_gcs_client().bucket(bucket_name).blob(blob_name)

            with tempfile.NamedTemporaryFile(delete=False, suffix=".grib") as tmp:
                tmp_path = tmp.name
            try:
                blob.download_to_filename(tmp_path, checksum="crc32c")
                ds = xr.open_dataset(
                    tmp_path,
                    engine="cfgrib",
                    chunks="auto",
                    backend_kwargs=backend_kwargs,
                )
                # Load into memory so we can delete the temp file
                ds = ds.load()
            finally:
                # download_to_filename removes the file itself when the download
                # fails, and a second error here would hide the real one
                Path(tmp_path).unlink(missing_ok=True)
        else:
            ds = xr.open_dataset(
                file_path,
                engine="cfgrib",
                chunks="auto",
                backend_kwargs=backend_kwargs,
            )

        # Ensure time dimension exists and uses valid_time (forecast valid time)
        # GRIB files have both 'time' (reference/cycle time) and 'valid_time' (forecast time)
        # We want valid_time as our time dimension
        if "valid_time" in ds.coords:
            # Drop the reference time coordinate first if it exists as a non-dimension coord
            if "time" in ds.coords and "time" not in ds.dims:
                ds = ds.drop_vars("time")

            # Use valid_time as the time dimension
            if "valid_time" not in ds.dims:
                ds = ds.expand_dims("valid_time")

            # Rename to 'time' for consistency
            ds = ds.rename({"valid_time": "time"})
        elif "time" not in ds.dims:
            # Fallback: if only 'time' exists, expand it as dimension
            if "time" in ds.coords:
                ds = ds.expand_dims("time")

        # Validate that at least one requested variable is present
        if self.config.variables:
            available_vars = set(ds.data_vars)
            requested_vars = set(self.config.variables)
            found_vars = requested_vars & available_vars

            if self.fetcher is not None and found_vars != requested_vars:
                raise ValueError(
                    f"File {file_path}: requested variables "
                    f"{sorted(requested_vars - found_vars)} missing from the fetched "
                    f"messages, decoded: {sorted(available_vars)}. select and "
                    "variables/filter_by_keys do not describe the same messages."
                )

            if not found_vars:
                logger.warning(
                    f"File {file_path}: None of the requested variables {requested_vars} "
                    f"found. Available: {available_vars}. "
                    f"This file will be skipped."
                )
                return None

        return ds

    def _check_select_agrees_with_filter(self, grib_path: str, source: str) -> None:
        """Raise unless every fetched message passes filter_by_keys.

        select chooses what is downloaded and filter_by_keys what is decoded. If
        a selector picks the wrong message (say an averaged field where the
        filter wants the instantaneous one) the filter drops it, and without
        this check the result would silently lack that field. The count uses
        cfgrib's own index, so it applies the filter exactly as decoding does.
        """
        from cfgrib import dataset, messages

        stream = messages.FileStream(grib_path)
        counts = []
        for filter_by_keys in ({}, self.config.filter_by_keys):
            index = dataset.open_fileindex(
                stream, indexpath="", filter_by_keys=filter_by_keys
            )
            counts.append(sum(len(ids) for _, ids in index.field_ids_index))
        fetched, kept, expected = counts[0], counts[1], len(self.config.select)
        if not fetched == kept == expected:
            raise ValueError(
                f"File {source}: select names {expected} messages, {fetched} were "
                f"fetched and {kept} pass filter_by_keys {self.config.filter_by_keys}. "
                "select and filter_by_keys must describe the same messages."
            )

    def _format_grib_path(self) -> str:
        """
        Format grib_path with cycle information if provided.

        Supports {cycle:...} format strings:
        - {cycle:%Y%m%d} -> 20240101
        - {cycle:%Hz} -> 00z
        - {cycle:%H} -> 00

        Returns:
            Formatted grib path
        """
        grib_path = self.config.grib_path

        # Check if there are any placeholders
        if "{" not in grib_path:
            return grib_path

        # Check if cycle is provided
        if not self.cycle:
            logger.warning(
                f"grib_path contains placeholders but no cycle provided: {grib_path}"
            )
            return grib_path

        import re
        from datetime import datetime

        # Parse cycle if it's a string, otherwise use as datetime
        if isinstance(self.cycle, str):
            dt = datetime.fromisoformat(self.cycle)
        elif isinstance(self.cycle, datetime):
            dt = self.cycle
        else:
            logger.warning(f"Invalid cycle type: {type(self.cycle)}")
            return grib_path

        # Handle {cycle:...} format strings
        cycle_pattern = r"\{cycle:([^}]+)\}"
        matches = re.finditer(cycle_pattern, grib_path)
        for match in matches:
            format_str = match.group(1)
            formatted_value = dt.strftime(format_str)
            grib_path = grib_path.replace(match.group(0), formatted_value)

        logger.debug(f"Formatted grib_path: {grib_path}")
        return grib_path

    def _format_zarr_path(self, dataset: xr.Dataset) -> str:
        """
        Format zarr path with cycle datetime placeholders.

        Supports Python datetime formatting syntax:
        - {cycle:%Y%m%d} -> 20240101
        - {cycle:%Hz} -> 00z, 06z, etc.
        - {cycle:%Y-%m-%d_%H%M} -> 2024-01-01_0000

        Also supports legacy placeholders for backward compatibility:
        - {date} -> 20240101
        - {time} -> 000000
        - {timestamp} -> custom format from config

        Args:
            dataset: xarray Dataset (used to extract time information if cycle not provided)

        Returns:
            Formatted zarr path
        """
        zarr_path = self.config.zarr_path

        # Check if there are any placeholders
        if "{" not in zarr_path:
            return zarr_path

        import pandas as pd
        import re
        from datetime import datetime

        # Determine which datetime to use for formatting
        if self.cycle:
            # Use the cycle time (forecast initialization time) if provided
            if isinstance(self.cycle, str):
                dt = datetime.fromisoformat(self.cycle)
            elif isinstance(self.cycle, datetime):
                dt = self.cycle
            else:
                logger.warning(
                    f"Invalid cycle type: {type(self.cycle)}, falling back to dataset time"
                )
                dt = None
        else:
            dt = None

        # Fallback to dataset's first time if cycle not provided
        if dt is None and "time" in dataset.coords:
            first_time = dataset.time.values[0]
            dt = pd.Timestamp(first_time).to_pydatetime()

        if dt is not None:
            # Handle {cycle:...} format strings
            # Find all {cycle:format} patterns and replace them
            cycle_pattern = r"\{cycle:([^}]+)\}"
            matches = re.finditer(cycle_pattern, zarr_path)
            for match in matches:
                format_str = match.group(1)
                formatted_value = dt.strftime(format_str)
                zarr_path = zarr_path.replace(match.group(0), formatted_value)

            # Handle legacy placeholders for backward compatibility
            legacy_replacements = {
                "{timestamp}": dt.strftime(self.config.timestamp_format),
                "{date}": dt.strftime("%Y%m%d"),
                "{time}": dt.strftime("%H%M%S"),
                "{cycle}": f"{dt.hour:02d}z",
            }

            for placeholder, value in legacy_replacements.items():
                zarr_path = zarr_path.replace(placeholder, value)

        return zarr_path

    def _write_zarr(self, dataset: xr.Dataset, zarr_path: str) -> None:
        """
        Write dataset to Zarr format.

        Args:
            dataset: xarray Dataset to write
            zarr_path: Output path for Zarr archive
        """
        # Write mode
        mode = "w" if self.config.overwrite else "w-"

        # Determine if we need to write locally first then upload
        if is_gcs_path(zarr_path) and self.config.write_local_first:
            self._write_local_then_upload(dataset, zarr_path, mode)
        elif is_gcs_path(zarr_path):
            # Write directly to GCS
            logger.info("Writing directly to GCS...")
            self._write_zarr_with_consolidation(dataset, zarr_path, mode)
        else:
            # Write to local filesystem
            logger.info(f"Writing to local filesystem: {zarr_path}")
            local_path = Path(zarr_path)
            local_path.parent.mkdir(parents=True, exist_ok=True)
            self._write_zarr_with_consolidation(dataset, str(local_path), mode)

    def _write_zarr_with_consolidation(
        self, dataset: xr.Dataset, zarr_path: str, mode: str
    ) -> None:
        """
        Write dataset to Zarr with manual metadata consolidation.

        Writes the zarr archive with consolidate=False, then consolidates
        metadata separately to ensure .zmetadata is the last file written.
        This allows using .zmetadata presence as a marker that the archive
        has been properly finalised.

        Args:
            dataset: xarray Dataset to write
            zarr_path: Output path for Zarr archive (local or GCS)
            mode: Write mode ('w' or 'w-')
        """
        # Write without consolidation
        dataset.to_zarr(
            zarr_path,
            mode=mode,
            consolidated=False,
        )

        # Consolidate metadata as a separate step (writes .zmetadata last)
        logger.info("Consolidating zarr metadata...")
        zarr.consolidate_metadata(zarr_path)

    def _write_local_then_upload(
        self, dataset: xr.Dataset, gcs_path: str, mode: str
    ) -> None:
        """
        Write Zarr to local temp directory, then upload to GCS.

        Args:
            dataset: xarray Dataset to write
            gcs_path: Final GCS destination path
            mode: Write mode ('w' or 'w-')
        """
        import tempfile
        import shutil
        import fsspec

        # Check if destination exists when mode is 'w-'
        if mode == "w-":
            fs = fsspec.filesystem("gs")
            bucket_name, blob_prefix = parse_gcs_path(gcs_path)
            gcs_check_path = f"{bucket_name}/{blob_prefix}"

            if fs.exists(gcs_check_path):
                raise FileExistsError(
                    f"Zarr archive already exists at {gcs_path}. "
                    "Set overwrite=true to replace it."
                )

        # Determine temp directory
        if self.config.local_temp_dir:
            temp_base = Path(self.config.local_temp_dir)
            temp_base.mkdir(parents=True, exist_ok=True)
            temp_dir = tempfile.mkdtemp(dir=temp_base)
        else:
            temp_dir = tempfile.mkdtemp()

        temp_path = Path(temp_dir)
        zarr_name = Path(gcs_path).name
        local_zarr_path = temp_path / zarr_name

        try:
            # Write to local temp directory
            logger.info(f"Writing to local temp directory: {local_zarr_path}")
            self._write_zarr_with_consolidation(dataset, str(local_zarr_path), "w")

            # Delete existing Zarr if overwrite=true
            if mode == "w":
                fs = fsspec.filesystem("gs")
                bucket_name, blob_prefix = parse_gcs_path(gcs_path)
                gcs_check_path = f"{bucket_name}/{blob_prefix}"

                if fs.exists(gcs_check_path):
                    logger.info(f"Deleting existing Zarr archive: {gcs_path}")
                    fs.rm(gcs_check_path, recursive=True)

            # Upload to GCS
            logger.info(f"Uploading to GCS: {gcs_path}")
            self._upload_zarr_to_gcs(local_zarr_path, gcs_path)

            logger.info("Upload complete successfully")

        finally:
            # Clean up temp directory
            logger.info(f"Cleaning up temp directory: {temp_dir}")
            shutil.rmtree(temp_dir, ignore_errors=True)

    def _upload_zarr_to_gcs(self, local_zarr_path: Path, gcs_path: str) -> None:
        """
        Upload a local Zarr archive to GCS using parallel uploads with retry logic.

        Args:
            local_zarr_path: Local path to Zarr archive
            gcs_path: GCS destination path

        Raises:
            RuntimeError: If any files fail to upload after retries
        """
        from concurrent.futures import ThreadPoolExecutor, as_completed
        from nwpio.utils import get_gcs_client
        import time

        bucket_name, blob_prefix = parse_gcs_path(gcs_path)
        client = get_gcs_client()
        bucket = client.bucket(bucket_name)

        # Get all files to upload, separating .zmetadata to upload last
        all_files = [f for f in local_zarr_path.rglob("*") if f.is_file()]
        zmetadata_file = None
        zarr_files = []
        for f in all_files:
            if f.name == ".zmetadata":
                zmetadata_file = f
            else:
                zarr_files.append(f)

        total_files = len(all_files)
        logger.info(
            f"Uploading {total_files} files (.zmetadata will be uploaded last)..."
        )

        from tqdm import tqdm

        def upload_file_with_retry(local_file: Path) -> tuple[str, bool, str]:
            """
            Upload a single file to GCS with retry logic.

            Returns:
                Tuple of (blob_name, success, error_message)
            """
            relative_path = local_file.relative_to(local_zarr_path)
            blob_name = f"{blob_prefix}/{relative_path}".replace("\\", "/")
            blob = bucket.blob(
                blob_name, chunk_size=5 * 1024 * 1024
            )  # 5MB chunks for resumable upload

            max_retries = self.config.upload_max_retries
            timeout = self.config.upload_timeout

            for attempt in range(max_retries):
                try:
                    blob.upload_from_filename(
                        str(local_file),
                        timeout=timeout,
                        checksum="md5",
                    )
                    return blob_name, True, ""
                except Exception as e:
                    error_msg = str(e)
                    if attempt < max_retries - 1:
                        # Exponential backoff: 2^attempt seconds
                        wait_time = 2**attempt
                        logger.warning(
                            f"Upload failed for {relative_path} (attempt {attempt + 1}/{max_retries}): {error_msg}. "
                            f"Retrying in {wait_time}s..."
                        )
                        time.sleep(wait_time)
                    else:
                        logger.error(
                            f"Upload failed for {relative_path} after {max_retries} attempts: {error_msg}"
                        )
                        return blob_name, False, error_msg

            return blob_name, False, "Max retries exceeded"

        # Upload files in parallel (excluding .zmetadata which is uploaded last)
        max_workers = self.config.max_upload_workers
        logger.info(
            f"Using {max_workers} parallel workers for upload (timeout: {self.config.upload_timeout}s)"
        )

        failed_uploads = []
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = {
                executor.submit(upload_file_with_retry, f): f for f in zarr_files
            }

            with tqdm(total=total_files, desc="Uploading to GCS") as pbar:
                for future in as_completed(futures):
                    blob_name, success, error_msg = future.result()
                    if success:
                        pbar.update(1)
                    else:
                        local_file = futures[future]
                        failed_uploads.append((local_file, error_msg))
                        pbar.update(1)

                # Report failed uploads before attempting .zmetadata
                if failed_uploads:
                    error_summary = "\n".join(
                        [f"  - {f}: {err}" for f, err in failed_uploads]
                    )
                    raise RuntimeError(
                        f"Failed to upload {len(failed_uploads)}/{total_files} files:\n{error_summary}"
                    )

                # Upload .zmetadata last to mark archive as finalised
                if zmetadata_file:
                    logger.info("Uploading .zmetadata (finalising archive)...")
                    blob_name, success, error_msg = upload_file_with_retry(
                        zmetadata_file
                    )
                    if not success:
                        raise RuntimeError(f"Failed to upload .zmetadata: {error_msg}")
                    pbar.update(1)

        # Verify upload if enabled
        if self.config.verify_upload:
            logger.info("Verifying upload...")
            self._verify_zarr_upload(local_zarr_path, gcs_path)

    def _verify_zarr_upload(self, local_zarr_path: Path, gcs_path: str) -> None:
        """
        Verify that all local files were uploaded to GCS.

        Args:
            local_zarr_path: Local path to Zarr archive
            gcs_path: GCS destination path

        Raises:
            RuntimeError: If any files are missing from GCS
        """
        import fsspec

        bucket_name, blob_prefix = parse_gcs_path(gcs_path)
        fs = fsspec.filesystem("gs")

        # Get all local files
        local_files = [f for f in local_zarr_path.rglob("*") if f.is_file()]

        # Check each file exists in GCS
        missing_files = []
        for local_file in local_files:
            relative_path = local_file.relative_to(local_zarr_path)
            gcs_file_path = f"{bucket_name}/{blob_prefix}/{relative_path}".replace(
                "\\", "/"
            )

            if not fs.exists(gcs_file_path):
                missing_files.append(str(relative_path))

        if missing_files:
            error_summary = "\n".join([f"  - {f}" for f in missing_files])
            raise RuntimeError(
                f"Upload verification failed: {len(missing_files)}/{len(local_files)} files missing from GCS:\n{error_summary}"
            )

        logger.info(
            f"Upload verification successful: all {len(local_files)} files present in GCS"
        )

    def inspect_grib_files(self) -> dict:
        """
        Inspect GRIB files and return metadata.

        Returns:
            Dictionary with GRIB file metadata
        """
        grib_files = self._find_grib_files()

        if not grib_files:
            return {"error": "No GRIB files found"}

        # Load first file to get metadata
        first_file = grib_files[0]
        try:
            ds = xr.open_dataset(first_file, engine="cfgrib")

            return {
                "num_files": len(grib_files),
                "variables": list(ds.data_vars),
                "dimensions": dict(ds.dims),
                "coordinates": list(ds.coords),
                "sample_file": first_file,
            }
        except Exception as e:
            return {"error": f"Failed to inspect GRIB files: {e}"}
