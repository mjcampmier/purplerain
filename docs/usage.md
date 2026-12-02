# Usage

## Command line

`scripts/download_all.py` reads a sensor history table, picks every sensor that was deployed during the requested window, and downloads raw (2-minute) data for each:

```bash
# Uses $PURPLERAIN_DATA_DIR/history.feather and writes into the same folder
python scripts/download_all.py --start 2025-03-01 --end 2025-04-01

# Explicit input and output, e.g. on a CI runner
python scripts/download_all.py --history sensors.csv.gz --output-dir data \
    --start 2025-03-01 --end 2025-04-01
```

`--end` is exclusive. Every option is listed in the {doc}`cli`.

### Sensor table

The script reads a table of sensors from a feather file or a CSV (optionally gzipped). Columns not listed here are ignored.

| Column | Required | Meaning |
| --- | --- | --- |
| `purpleair_sensor_index`, `sensor_index` or `sensor_id` | yes | PurpleAir sensor ID |
| `private_key` or `read_key` | no | Sensor read key (blank for public sensors) |
| `effective_date` | no | Date the deployment started |
| `discontinue_date` | no | Date the deployment ended (blank if still active) |

These options decide which sensors are downloaded:

- **`--installed-after`:** only sensors whose deployment started on or after this date. The default, `2024-03-01`, selects SAMOSA Phase 2; use an earlier date to include Phase 1. This option is ignored if the table has no `effective_date` column.
- **The window:** only sensors whose deployment overlaps `[--start, --end)`.

Each selected sensor is downloaded from `--start` until the earlier of its discontinue date and `--end`. A sensor that appears in several deployment rows is downloaded once. If the table has no deployment dates, every sensor in it is downloaded for the whole window.

### Time zones

By default, all dates are in UTC and month folders follow UTC calendar months. For a network in another time zone, pass `--timezone` with an IANA time zone name:

```bash
python scripts/download_all.py --history sensors.csv --timezone Asia/Phnom_Penh \
    --start 2026-05-01 --end 2026-12-01
```

`--start`, `--end`, `--installed-after` and the table's dates are then read as local dates, and each `YYYY-MM/` folder holds one local calendar month. The `time_stamp` column in the data files stays in UTC.

Use the same `--timezone` for every run into one output directory. The downloader refuses to mix time zones, because the month folders would overlap.

## Library

```python
from dotenv import load_dotenv
import pandas as pd

from purplerain import PurpleAirClient, PurpleAirNetworkDownloader

load_dotenv()  # loads PURPLEAIR_API_KEY from .env

with PurpleAirClient(timezone="Asia/Kolkata") as client:
    # One sensor, one window (at most 30 days of raw data per request)
    df = client.get_sensor_history(
        sensor_id=123456,
        start_timestamp="2025-10-01",
        end_timestamp="2025-10-02",
        read_key="...",  # only for private sensors
    )

    # Many sensors over a long period: resumable, written to disk
    sensors = pd.DataFrame(
        {
            "sensor_id": [123456, 234567],
            "read_key": ["...", None],
            "start_date": pd.Timestamp("2025-01-01"),
            "end_date": pd.Timestamp("2025-07-01"),
        }
    )
    downloader = PurpleAirNetworkDownloader(client, output_dir="data/raw")
    failed = downloader.download_network_data(sensors, privacy_date="2022-03-10")
```

Timestamps can be Unix seconds, strings, `datetime` objects or `pandas.Timestamp`s. Values without a timezone are treated as **UTC**. Returned DataFrames are indexed by a timezone-aware `time_stamp`, in UTC unless you pass `timezone=`.

`privacy_date` is for sensors that became private partway through their history. Requests for windows that end before this date are sent without a read key.

See the {doc}`api` for the full API.

## Output layout

```
output_dir/
├── download_progress.feather
├── download.log                      # written by scripts/download_all.py
└── YYYY-MM/
    └── sensor_<id>_<start YYYYMMDD>_<end YYYYMMDD>.feather
```

- **One file per request.** Each file holds one sensor's data for one request (a "chunk"). It has a UTC `time_stamp` column plus one column per requested field. The end date in the file name is exclusive.
- **Folders match their month.** Requests never cross a calendar-month boundary, so every `YYYY-MM/` folder holds only that month's data. Months are in UTC, or in the time zone set by `--timezone`.
- **31-day months need two files.** PurpleAir allows at most 30 days of raw data per request, so these months are saved as days 1–30 and then day 31.
- **Nothing is overwritten.** If a file is already on disk, that chunk counts as downloaded and the file is left alone. Don't point two downloads at the same `output_dir` at the same time.
- **Empty periods are retried.** A period with no data isn't recorded as done, so the next run checks it again.

To load a month back into one DataFrame:

```python
from pathlib import Path
import pandas as pd

month = pd.concat(
    pd.read_feather(f).assign(sensor_id=int(f.name.split("_")[1]))
    for f in sorted(Path("data/raw/2025-03").glob("sensor_*.feather"))
)
```
