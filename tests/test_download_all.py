import importlib.util
from pathlib import Path

import pandas as pd
import pytest

_spec = importlib.util.spec_from_file_location(
    "download_all", Path(__file__).parents[1] / "scripts" / "download_all.py"
)
download_all = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(download_all)


def test_build_download_table_selects_and_clips_windows():
    ts = pd.Timestamp
    history = pd.DataFrame(
        {
            "purpleair_sensor_index": [1, 2, 3, 4, 5, 5],
            "private_key": ["a", "b", "c", "d", "e", "e"],
            "effective_date": [
                ts("2024-05-01"),  # active whole window
                ts("2024-05-01"),  # discontinued mid-window -> clipped
                ts("2023-01-01"),  # installed before cutoff -> excluded
                ts("2025-02-01"),  # installed after window -> excluded
                ts("2024-05-01"),  # two deployment rows -> merged
                ts("2024-12-10"),
            ],
            "discontinue_date": [
                pd.NaT,
                ts("2024-12-15"),
                pd.NaT,
                pd.NaT,
                ts("2024-12-10"),
                ts("2025-06-01"),  # beyond window -> clipped to end
            ],
        }
    )
    out = download_all.build_download_table(
        download_all.standardize_columns(history),
        ts("2024-03-01"),
        ts("2024-12-01"),
        ts("2025-01-01"),
    )

    assert out["sensor_id"].tolist() == [1, 2, 5]
    assert (out["start_date"] == ts("2024-12-01")).all()
    assert out["end_date"].tolist() == [
        ts("2025-01-01"),
        ts("2024-12-15"),
        ts("2025-01-01"),
    ]
    assert out["read_key"].tolist() == ["a", "b", "e"]


def test_read_history_from_gzipped_csv(tmp_path):
    path = tmp_path / "sensors.csv.gz"
    pd.DataFrame(
        {
            "purpleair_sensor_index": [1, 2],
            "private_key": ["KEY1", None],
            "effective_date": ["2024-05-01", "2024-06-01"],
            "discontinue_date": [None, "2024-12-15"],
            "site_name": ["ignored", "ignored"],
        }
    ).to_csv(path, index=False)

    history = download_all.read_history(path)

    assert list(history.columns) == ["sensor_id", "read_key", "start_date", "end_date"]
    assert pd.api.types.is_datetime64_any_dtype(history["start_date"])
    assert pd.api.types.is_datetime64_any_dtype(history["end_date"])
    out = download_all.build_download_table(
        history,
        pd.Timestamp("2024-03-01"),
        pd.Timestamp("2024-12-01"),
        pd.Timestamp("2025-01-01"),
    )
    assert out["end_date"].tolist() == [
        pd.Timestamp("2025-01-01"),
        pd.Timestamp("2024-12-15"),
    ]


def test_history_and_output_dir_replace_data_dir(tmp_path, monkeypatch):
    monkeypatch.delenv("PURPLERAIN_DATA_DIR", raising=False)
    args = download_all.parse_args(
        ["--history", "s.csv.gz", "--output-dir", str(tmp_path)]
    )
    assert args.history == Path("s.csv.gz")
    assert args.output_dir == tmp_path

    with pytest.raises(SystemExit):
        download_all.parse_args(["--history", "s.csv.gz"])


def test_sensor_list_without_dates_downloads_every_sensor(tmp_path):
    path = tmp_path / "sensors.csv"
    pd.DataFrame(
        {
            "location": ["A", "B", "C"],
            "sensor_index": [3, 1, 2],
            "read_key": ["0123", None, "KEY2"],  # leading zero must survive
            "lat": [11.3, 11.4, 10.8],
        }
    ).to_csv(path, index=False)

    history = download_all.read_history(path, "Asia/Phnom_Penh")
    assert list(history.columns) == ["sensor_id", "read_key"]

    args = download_all.parse_args(
        [
            *("--history", str(path), "--output-dir", str(tmp_path)),
            *("--timezone", "Asia/Phnom_Penh"),
            *("--start", "2026-05-01", "--end", "2026-12-01"),
        ]
    )
    # The default --installed-after (2024) is ignored: there is no effective_date.
    out = download_all.build_download_table(
        history, args.installed_after, args.start, args.end
    )

    assert out["sensor_id"].tolist() == [1, 2, 3]
    assert out["read_key"].tolist()[1:] == ["KEY2", "0123"]
    assert pd.isna(out["read_key"].iloc[0])
    start = pd.Timestamp("2026-05-01", tz="Asia/Phnom_Penh")
    assert (out["start_date"] == start).all()
    assert (out["end_date"] == pd.Timestamp("2026-12-01", tz="Asia/Phnom_Penh")).all()
    assert start == pd.Timestamp("2026-04-30 17:00", tz="UTC")


def test_timezone_applies_to_options_and_history_dates(tmp_path):
    path = tmp_path / "history.csv"
    pd.DataFrame(
        {
            "purpleair_sensor_index": [1, 2],
            "private_key": ["a", "b"],
            "effective_date": ["2026-03-01", "2026-03-01"],
            "discontinue_date": [None, "2026-06-15"],
        }
    ).to_csv(path, index=False)
    args = download_all.parse_args(
        [
            *("--history", str(path), "--output-dir", str(tmp_path)),
            *("--timezone", "Asia/Phnom_Penh", "--installed-after", "2026-01-01"),
            *("--start", "2026-05-01", "--end", "2026-12-01"),
        ]
    )
    history = download_all.read_history(path, args.timezone)
    out = download_all.build_download_table(
        history, args.installed_after, args.start, args.end
    )

    local = "Asia/Phnom_Penh"
    assert str(args.installed_after.tz) == local
    assert out["end_date"].tolist() == [
        pd.Timestamp("2026-12-01", tz=local),
        pd.Timestamp("2026-06-15", tz=local),
    ]


def test_default_timezone_leaves_dates_naive(tmp_path):
    args = download_all.parse_args(
        ["--history", "s.csv", "--output-dir", str(tmp_path), "--start", "2025-10-01"]
    )
    assert args.timezone is None
    assert args.start == pd.Timestamp("2025-10-01")
    assert args.start.tzinfo is None


def test_unknown_timezone_is_rejected(tmp_path):
    with pytest.raises(SystemExit):
        download_all.parse_args(
            [
                "--history",
                "s.csv",
                "--output-dir",
                str(tmp_path),
                "--timezone",
                "Phnom Penh",
            ]
        )


def test_sensor_table_without_id_column_is_rejected():
    with pytest.raises(ValueError, match="sensor ID column"):
        download_all.standardize_columns(pd.DataFrame({"read_key": ["a"]}))
