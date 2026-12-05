# Byte-range fetch

When processing straight from the source (`nwpio run --process-from-source`), a
task normally downloads every whole GRIB file of the cycle to decode one or two
messages from each. With `fetch: range` the task downloads only the messages it
needs, by HTTP byte range, using the index file published next to each GRIB.
For GFS 0.25° that is about 1.5% of the bytes.

The whole-file path is the default and is unchanged. Range fetch is opt-in, per
process task.

## Configuration

```yaml
download:
  product: gfs
  resolution: 0p25
  max_lead_time: 240
  # mirrors: [gcs, aws, nomads]   # optional, this is the default order for GFS

process:
  pratesfc:
    fetch: range
    select:
      - {var: PRATE, level: surface, step: instant}
    variables: [prate]
    filter_by_keys: {stepType: instant, typeOfLevel: surface, shortName: prate}
    zarr_path: gs://bucket/gfs-pratesfc-{cycle:%Y%m%dT%H}.zarr
```

`select` has one entry per GRIB message wanted from each file. An entry maps
index fields to values. Matching is exact equality, with no patterns, and each
entry must match **exactly one** message in **every** file of the cycle, so the
number of messages fetched per file is the length of the list. Lead times never
appear in `select`.

| Product | Index | Fields for `select` |
|---|---|---|
| GFS | `<file>.idx` | `var`, `level`, `step` |
| ECMWF HRES, ENS, wave | `<file>.index` in place of `.grib2` | any field of the index except `date`, `time`, `step`: `param`, `levtype`, `levelist`, `number`, `type`, `stream`, ... |

For GFS, `var` and `level` are the idx columns as written (`UGRD`,
`10 m above ground`). `step` is derived from the forecast column:

| idx forecast column | `step` |
|---|---|
| `anl`, `N hour fcst` | `instant` |
| `N-M hour ave fcst` | `average` |
| `N-M hour acc fcst`, `N-M day acc fcst` | `accumulation` |
| `N-M hour max fcst` | `max` |
| `N-M hour min fcst` | `min` |

Any other forecast column makes the index unusable (an error), it is not guessed.
`step` matters: `PRATE:surface` exists both as an instantaneous and as an
averaged field in every GFS file but the analysis.

`select` and `filter_by_keys` are both required and must agree. `select` decides
what is downloaded and `filter_by_keys` what is decoded; every fetched message
must pass the filter and every name in `variables` must come out of the decode,
or the task fails. This is what catches a selector that picks the wrong message.
`select` is never derived from `filter_by_keys` at run time.

A task can carry a `select` list while still on `fetch: file`; it is ignored
until the task is switched.

## Defining a new variable

1. Add the task to the config as usual, with `variables` and `filter_by_keys`,
   and no `select` yet.

2. Derive the `select` entries from one real file:

    ```bash
    nwpio inventory --config config.yaml --cycle 2026-11-17T06:00:00 \
        --lead-time 3 --task pratesfc
    ```

    This downloads the whole file for that lead time, reads the ecCodes keys of
    every message (`shortName`, `typeOfLevel`, `level`, `stepType`, and the
    `cfVarName` that becomes the variable name), joins them to the index entries
    by offset and prints both side by side for the messages the task's filter
    keeps, followed by the block to paste:

    ```
       #    offset     length  var    level    step     date          forecast     |  shortName  typeOfLevel  level  stepType  cfVarName
    *  593  416958011  600916  PRATE  surface  instant  d=2026111706  3 hour fcst  |  prate      surface      0      instant   prate

    select:
      - {var: PRATE, level: surface, step: instant}
    ```

    Without `--task` it lists every message, which is the way to find the right
    `filter_by_keys` in the first place. `--filter-keys '{"shortName": "2t"}'`
    tries a filter without editing the config, and `--grib-file path` keeps the
    downloaded file for reuse. Use a lead time other than 0: the analysis file
    lacks the averaged and accumulated fields. If the filter keeps a message
    that is not one of the task's `variables`, it is left out of the block and
    listed under `NOTES`.

3. Paste the block into the task and check it against a whole cycle:

    ```bash
    nwpio check-select --config config.yaml --cycle 2026-11-17T06:00:00 --task pratesfc
    ```

    This reads only the index files, for every lead time, and reports any entry
    that does not match exactly once in each file, with the lead times where it
    fails. It also shows how the index describes the matched message across
    lead times (for GFS, `anl` at 0 h and `N hour fcst` afterwards). Add
    `--mirror aws --mirror nomads` to check other mirrors: their indexes are
    generated separately and can name a field differently. The command exits
    with status 1 on any failure.

4. Set `fetch: range` and run the task.

## Integrity

Nothing is trusted from the index alone: an index can exist without its GRIB
file, or describe a different version of it. For each message, all of these
must hold before it is accepted:

- the response is HTTP 206 and its `Content-Range` is the range asked for (a
  server that ignores `Range` answers 200 with the whole file);
- the number of bytes received equals the index length, explicit for ECMWF and
  the distance to the next entry for GFS;
- the bytes start with `GRIB`, are edition 2, declare in their header exactly
  the number of bytes received, and end with `7777`.

For the last message of a GFS file the index gives no length, so it is fetched
with an open-ended range and the header length check stands in for it.

For each file:

- every `select` entry matches exactly one index entry. Zero or several matches
  is an error, never a skip;
- an index with sub-message entries (`N.1`), entries out of sequence, duplicate
  offsets or overlapping ranges is rejected;
- all the messages of a file come from one mirror and from one version of the
  object (same size and ETag on every response);
- every fetched message passes `filter_by_keys` and every requested variable is
  decoded.

After that the existing checks run unchanged (one distinct time per file,
requested variables present), and the Zarr archive is written only if every
file of the cycle was fetched. Any failure fails the task before anything is
written.

!!! warning "What is given up"
    The whole-file path verifies the crc32c checksum of each downloaded object.
    A byte range has no checksum to verify against, so range fetch relies on
    the structural checks above. They detect truncated, misplaced and
    mismatched messages. They would not detect a bit flipped inside the packed
    data section of an otherwise well-formed message, beyond what TLS already
    protects in transit.

## Retries and mirrors

A request that fails in a way that may be transient (connection error, timeout,
HTTP 408/425/429/5xx, short or corrupt body) is retried up to 5 times with
exponential backoff, about half a minute in all. A missing object (404, or 403
from a public bucket) is not retried.

The number of retries and the waits are set under `download`:

```yaml
download:
  fetch_retries: 5        # extra attempts per request
  fetch_backoff: 1.0      # seconds before the first retry, doubling each time
  fetch_max_backoff: 60   # longest wait between two attempts
```

The `aws` mirrors can answer HTTP 503 (SlowDown) to most requests for minutes
at a time. A cycle needs every one of its requests to get through, so for
cycles only `aws` holds, raise `fetch_retries` until a single request is close
to certain: `fetch_retries: 40` with `fetch_max_backoff: 30` keeps trying for
about twenty minutes per request.

### Resuming a backfill

Set `skip_existing: true` on a process task to rerun a backfill without
repeating the cycles already done:

```yaml
process:
  wave:
    fetch: range
    skip_existing: true
    zarr_path: gs://bucket/wave-{cycle:%Y%m%dT%H}.zarr
```

When a complete archive is already at `zarr_path` the task logs `SKIPPED` and
ends successfully without a single request to the mirrors. Complete means
`.zmetadata` is present, which is the last object written, so an archive left
by an interrupted run is built again. The option takes precedence over
`overwrite` and is off by default.

If a mirror cannot deliver a complete, verified file, the next mirror is tried
from scratch using its own index. The order is `download.mirrors`, by default:

| Product | Mirrors, in order |
|---|---|
| GFS | `gcs` (global-forecast-system), `aws` (noaa-gfs-bdp-pds), `nomads` |
| ECMWF | `gcs` (ecmwf-open-data), `aws` (ecmwf-forecasts), `ecmwf` (data.ecmwf.int) |

`nomads` and `ecmwf` are the agencies' own servers, which limit heavy clients.
They are tried last and each serves at most 8 files per task: enough to recover
the odd file dropped by the cloud feeds, never a whole cycle. Past that limit
the file fails, and so does the task.

Every fallback is logged as a warning naming the mirror that served the file and
why the earlier ones failed, and the task logs a summary. These lines are from the GFS 2026-11-17 12Z cycle,
where three files were missing from the primary bucket:

```
FALLBACK gfs.20261117/12/atmos/gfs.t12z.pgrb2.0p25.f119: served by mirror nomads after gcs: https://storage.googleapis.com/.../gfs.t12z.pgrb2.0p25.f119 bytes 424732772+957246: not found (HTTP 404); aws: index https://noaa-gfs-bdp-pds.s3.amazonaws.com/.../gfs.t12z.pgrb2.0p25.f119.idx: not found (HTTP 404)
Byte-range fetch: 161 files, 322 messages, 304561782 message bytes + 6803179 index bytes transferred, 0 retries, served by: aws=2, gcs=158, nomads=1
```

Once one file has failed on every mirror the task stops requesting the rest,
since it cannot succeed.

File paths come from the expected lead times of the product, not from a listing
of the primary bucket. For ECMWF this means a lead time missing from the primary
is looked for on the other mirrors before the cycle is declared incomplete, and
the task still fails if any expected lead time cannot be fetched.

`source_type` and `source_bucket` do not apply to range fetch.

## ECMWF wave forecasts

The `ecmwf-wave` product is the deterministic wave forecast of ECMWF open data.
It is served by byte range only: every process task must use `fetch: range`,
and `nwpio download` does not support it.

```yaml
download:
  product: ecmwf-wave
  resolution: 0p25        # 0p4-beta, 0p25 or 0p1
  max_lead_time: 9

process:
  wave:
    fetch: range
    select:
      - {param: swh, levtype: sfc}
      - {param: mwd, levtype: sfc}
      - {param: mwp, levtype: sfc}
      - {param: pp1d, levtype: sfc}
      - {param: mp2, levtype: sfc}
    variables: [swh, mwd, mwp, pp1d, mp2]
    filter_by_keys: {shortName: [swh, mwd, mwp, pp1d, mp2]}
    zarr_path: gs://bucket/ecmwf-wave-0p25-{cycle:%Y%m%dT%H}.zarr
```

Unlike the atmospheric products, all four cycles (00z, 06z, 12z, 18z) are
accepted. Lead times are 3-hourly to 144 h and 6-hourly to 360 h, cut at
`max_lead_time`. How far a cycle goes has changed over the years and is shorter
for 06z and 18z; a lead time the cycle does not have fails the task.

What the buckets hold, as listed in December 2026:

| Resolution | Cycles | Parameters |
|---|---|---|
| `0p4-beta` | 2023-01-18 00z to 2025-02-25 00z | `swh`, `mwd`, `mwp`, `pp1d`, `mp2` |
| `0p25` | 2024-01-31 06z onwards | the same five; from 2026-05-12 06z also `h1012`, `h1214`, `h1417`, `h1721`, `h2125`, `h2530`, `cdww`, `wmb` |
| `0p1` | 2026-10-20 06z onwards | all thirteen |

The directory layout of the buckets changed twice and is resolved from the
cycle date, so one config works for any cycle:

- until 2024-02-28 00z the path is `YYYYMMDD/HHz/<resolution>/...`, from 06z it
  is `YYYYMMDD/HHz/ifs/<resolution>/...`;
- until 2026-05-11 18z the 06z and 18z cycles are in a stream named `scwv`,
  from 2026-05-12 06z every cycle is in `wave`.

`0p1` files carry a `-sfc` suffix; `file_type` defaults to `sfc` for
`ecmwf-wave` and need not be set.

The `gcs` mirror starts on 2023-07-12 and lacks many 06z and 18z cycles of 2024
and early 2025. All of these are on `aws`, which is tried next automatically.
`aws` often answers downloads with HTTP 503 (SlowDown), so cycles only it holds
need more patient retries, see [Retries and mirrors](#retries-and-mirrors), and
few of them should run at once.

From 2026-05-12 06z the fields also cover sea-ice areas, with near-zero wave
heights where they were missing before.

## Running a task in shadow

To compare the new mode against production before switching, add a second task
next to the existing one with its own output path, and run it by name:

```yaml
process:
  wind10m:            # production, whole files
    variables: [u10, v10]
    filter_by_keys: {typeOfLevel: heightAboveGround, level: 10, shortName: [10u, 10v]}
    zarr_path: gs://prod-bucket/gfs-wind10m-{cycle:%Y%m%dT%H}.zarr
  wind10m-range:      # shadow, byte ranges
    fetch: range
    select:
      - {var: UGRD, level: 10 m above ground, step: instant}
      - {var: VGRD, level: 10 m above ground, step: instant}
    variables: [u10, v10]
    filter_by_keys: {typeOfLevel: heightAboveGround, level: 10, shortName: [10u, 10v]}
    zarr_path: gs://shadow-bucket/gfs-wind10m-{cycle:%Y%m%dT%H}.zarr
```

```bash
nwpio run --process-from-source --config config.yaml --process-task wind10m-range
```

Leave `datamesh_id` off the shadow task. The two archives hold the same values;
only the `history` attribute written by cfgrib differs, as it does between any
two runs.

## Adding a provider

Everything above except four things is shared code in `nwpio/rangefetch.py`. A
new provider is a subclass of `Provider` in `nwpio/providers.py` supplying:

- `index_path(grib_path)`: where the index lives relative to the GRIB file;
- `parse_index(text)`: index text to `IndexRecord`s, each with an offset, a
  length if the index states one, the `fields` that `select` entries match, and
  any display-only `info`;
- `mirrors`: the ordered `Mirror`s (name, base URL, optional per-task file cap);
- optionally `check_selector`, `selector_for` and `describe`, to reject
  impossible selectors at config load, to choose which fields `nwpio inventory`
  prints, and to label matches in `nwpio check-select`. `matches` can be
  overridden if exact equality on `fields` is not enough.

It is registered under its product names in `PROVIDERS`. The product also needs
a `DataSource` giving its lead times and relative file paths
(`get_source_keys`), as every product already does.
