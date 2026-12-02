"""Download raw PurpleAir data for every sensor in a sensor table.

The sensor table (feather or CSV, optionally gzipped) needs a sensor ID column,
named purpleair_sensor_index, sensor_index or sensor_id. These columns are
optional:

    private_key or read_key    read key (blank for public sensors)
    effective_date             date the deployment started
    discontinue_date           date the deployment ended (blank if still active)

Without deployment dates, every sensor in the table is downloaded for the whole
window. Other columns are ignored.

Configuration is read from environment variables, which may be set in a ``.env``
file at the repository root (see ``.env.example``):

    PURPLEAIR_API_KEY    PurpleAir API read key (required)
    PURPLERAIN_DATA_DIR  Directory containing history.feather (or pass --data-dir,
                         or both --history and --output-dir)

Examples:

    python scripts/download_all.py --start 2025-10-01 --end 2025-11-01
    python scripts/download_all.py --history sensors.csv.gz --output-dir data \
        --start 2025-10-01 --end 2025-11-01
    python scripts/download_all.py --history sensors.csv --timezone Asia/Phnom_Penh \
        --start 2026-05-01 --end 2026-12-01

Exits with status 1 if any chunk failed to download.
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from pathlib import Path

import pandas as pd
from dotenv import load_dotenv
from tqdm.contrib.logging import logging_redirect_tqdm

from purplerain import PurpleAirClient, PurpleAirNetworkDownloader

logger = logging.getLogger("download_all")

#: Accepted names for each column of the sensor table, in order of preference.
COLUMN_ALIASES: dict[str, tuple[str, ...]] = {
    "sensor_id": ("purpleair_sensor_index", "sensor_index", "sensor_id"),
    "read_key": ("private_key", "read_key"),
    "start_date": ("effective_date",),
    "end_date": ("discontinue_date",),
}


def timezone_name(value: str) -> str:
    """argparse type for an IANA time zone name such as ``Asia/Phnom_Penh``."""
    try:
        pd.Timestamp(0).tz_localize(value)
    except (KeyError, ValueError) as exc:
        raise argparse.ArgumentTypeError(
            f"unknown time zone {value!r}; use an IANA name such as Asia/Phnom_Penh"
        ) from exc
    return value


def in_timezone(value, timezone: str | None):
    """Read naive times (a Timestamp or Series) as local times in ``timezone``,
    and convert aware ones to it. Without a timezone, values are unchanged and
    naive times mean UTC."""
    if timezone is None:
        return value
    if isinstance(value, pd.Series):
        times = value.dt
        return (
            times.tz_localize(timezone)
            if times.tz is None
            else times.tz_convert(timezone)
        )
    naive = value.tzinfo is None
    return value.tz_localize(timezone) if naive else value.tz_convert(timezone)


def build_parser() -> argparse.ArgumentParser:
    """Command-line interface definition (also used to generate the docs)."""
    parser = argparse.ArgumentParser(
        prog="download_all.py",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    data_dir = os.environ.get("PURPLERAIN_DATA_DIR")
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=Path(data_dir) if data_dir else None,
        help="directory containing history.feather (default: $PURPLERAIN_DATA_DIR)",
    )
    parser.add_argument(
        "--history",
        type=Path,
        help="sensor table, .feather or .csv[.gz] "
        "(default: <data-dir>/history.feather)",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        help="where downloaded data is written (default: --data-dir)",
    )
    parser.add_argument(
        "--timezone",
        type=timezone_name,
        help="IANA time zone of the network, e.g. Asia/Phnom_Penh. Dates in the "
        "options and the sensor table are read as local dates, and month folders "
        "follow local calendar months. Data timestamps stay in UTC. Use the same "
        "time zone for every run into one output directory (default: UTC)",
    )
    parser.add_argument(
        "--installed-after",
        type=pd.Timestamp,
        default="2024-03-01",
        help="only include sensors with an effective_date on or after this date "
        "(ignored if the sensor table has no effective_date column)",
    )
    parser.add_argument(
        "--start",
        type=pd.Timestamp,
        default="2025-10-01",
        help="start of the download window, applied to every sensor",
    )
    parser.add_argument(
        "--end",
        type=pd.Timestamp,
        default="2026-03-31",
        help="end of the download window, exclusive "
        "(earlier if a sensor was discontinued)",
    )
    parser.add_argument(
        "--privacy-date",
        type=pd.Timestamp,
        default="2022-03-10",
        help="windows ending before this date are requested without a read key",
    )
    parser.add_argument(
        "--chunk-days",
        type=int,
        default=30,
        help="maximum days per request; PurpleAir allows at most 30 for raw data",
    )
    return parser


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.data_dir is None and (args.history is None or args.output_dir is None):
        parser.error(
            "set PURPLERAIN_DATA_DIR in .env, pass --data-dir, "
            "or pass both --history and --output-dir"
        )
    args.history = args.history or args.data_dir / "history.feather"
    args.output_dir = args.output_dir or args.data_dir
    args.start = in_timezone(args.start, args.timezone)
    args.end = in_timezone(args.end, args.timezone)
    args.installed_after = in_timezone(args.installed_after, args.timezone)
    return args


def standardize_columns(table: pd.DataFrame) -> pd.DataFrame:
    """Rename the sensor table's columns to ``sensor_id``, ``read_key``,
    ``start_date`` and ``end_date`` (see :data:`COLUMN_ALIASES`) and drop the rest.

    A table without a read key column is treated as all-public sensors. Date
    columns that the table doesn't have are left out.
    """
    renames = {}
    for name, aliases in COLUMN_ALIASES.items():
        found = next((alias for alias in aliases if alias in table.columns), None)
        if found is not None:
            renames[found] = name
    if "sensor_id" not in renames.values():
        raise ValueError(
            "sensor table needs a sensor ID column: "
            + ", ".join(COLUMN_ALIASES["sensor_id"])
        )
    sensors = table[list(renames)].rename(columns=renames)
    if "read_key" not in sensors:
        sensors["read_key"] = None
    return sensors


def read_history(path: Path, timezone: str | None = None) -> pd.DataFrame:
    """Read the sensor table from a feather or (gzipped) CSV file.

    Returns the columns described in :func:`standardize_columns`. Dates are read
    as local dates in ``timezone`` (UTC if None).
    """
    if path.suffix == ".feather":
        table = pd.read_feather(path)
    else:
        table = pd.read_csv(
            path, dtype=dict.fromkeys(COLUMN_ALIASES["read_key"], "string")
        )
    sensors = standardize_columns(table)
    for column in ("start_date", "end_date"):
        if column in sensors:
            sensors[column] = in_timezone(pd.to_datetime(sensors[column]), timezone)
    return sensors


def build_download_table(
    sensors: pd.DataFrame,
    installed_after: pd.Timestamp,
    start: pd.Timestamp,
    end: pd.Timestamp,
) -> pd.DataFrame:
    """Select sensors and per-sensor download windows from the sensor table.

    ``sensors`` has the columns described in :func:`standardize_columns`. With
    deployment dates, this includes sensors installed on or after
    ``installed_after`` whose deployment overlaps ``[start, end)``. Each is
    downloaded from ``start`` until the earlier of its discontinue date and
    ``end``. Without deployment dates, every sensor is downloaded for the whole
    window. Sensors with several rows are merged into one row covering their full
    window.
    """
    sensors = sensors.copy()
    keep = pd.Series(True, index=sensors.index)
    if "start_date" in sensors:
        installed = sensors["start_date"]
        keep &= (installed >= installed_after) & (installed < end)
    if "end_date" in sensors:
        removed = sensors["end_date"]
        keep &= removed.isna() | (removed > start)
        sensors["end_date"] = removed.fillna(end).clip(upper=end)
    else:
        sensors["end_date"] = end
    sensors = sensors[keep].assign(start_date=start)
    return sensors.groupby("sensor_id", as_index=False).agg(
        read_key=("read_key", "first"),
        start_date=("start_date", "min"),
        end_date=("end_date", "max"),
    )


def main(argv: list[str] | None = None) -> int:
    load_dotenv()
    args = parse_args(argv)

    args.output_dir.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=[
            logging.FileHandler(args.output_dir / "download.log"),
            logging.StreamHandler(),
        ],
    )

    history = read_history(args.history, args.timezone)
    sensors = build_download_table(history, args.installed_after, args.start, args.end)
    logger.info(
        "Window %s to %s: %d sensors from %s",
        args.start,
        args.end,
        len(sensors),
        args.history,
    )

    with PurpleAirClient() as client, logging_redirect_tqdm():
        downloader = PurpleAirNetworkDownloader(
            client=client,
            output_dir=args.output_dir,
            chunk_days=args.chunk_days,
        )
        failed = downloader.download_network_data(
            sensors=sensors, privacy_date=args.privacy_date
        )

    if failed:
        logger.warning("%d chunks failed; re-run to retry them", failed)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
