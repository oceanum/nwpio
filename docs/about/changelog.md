# Changelog

## Unreleased

- Byte-range fetch (`fetch: range` with a `select` list on a process task):
  download only the GRIB messages a task needs, verified per message, with
  retries and fallback across mirrors. See [Byte-range Fetch](../guide/byte-range-fetch.md).
- New commands `nwpio inventory` and `nwpio check-select` to derive and check
  `select` blocks.
- The CLI is now built with Typer. Commands, options and environment variables
  are unchanged.
- Fix: a missing source file in the whole-file path was reported as
  `[Errno 2] No such file or directory` instead of the not-found error.
