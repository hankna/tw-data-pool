"""2026-12-09 一個月 Codex 稽核（11/9～12/5）：寫檔原子化、latest 不倒退、清理只認日期目錄、封存合併。"""
import csv
import datetime as dt
import json

from pool import history, maintain
from pool.store import SERIES, Store


def test_backfill_older_day_does_not_rewind_latest(tmp_path):
    s = Store(tmp_path)
    s.write_digest({"d": "12-05"}, "2026-12-05")
    s.write_digest({"d": "12-04"}, "2026-12-04")          # 補舊日
    assert json.loads((tmp_path / "latest/digest.json").read_text("utf-8"))["d"] == "12-05"
    assert json.loads((tmp_path / "daily/2026-12-04/digest.json").read_text("utf-8"))["d"] == "12-04"
    assert not list(tmp_path.rglob("*.tmp"))


def test_cleanup_ignores_non_date_dirs(tmp_path):
    s = Store(tmp_path)
    (tmp_path / "daily/tmp").mkdir(parents=True)
    (tmp_path / "daily/tmp/keep.txt").write_text("x", "utf-8")
    for i in range(1, 9):
        s.write_digest({"i": i}, f"2026-12-{i:02d}")
    left = sorted(d.name for d in (tmp_path / "daily").iterdir())
    assert "tmp" in left and (tmp_path / "daily/tmp/keep.txt").exists()
    assert "2026-12-08" in left and "2026-12-01" not in left


def test_archive_merges_existing(tmp_path):
    s = Store(tmp_path)
    cols = SERIES["vix_daily"]
    arc = tmp_path / "series/archive/2024/vix_daily.csv"
    arc.parent.mkdir(parents=True)
    with open(arc, "w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        w.writerows([{c: ("2024-0%d-02" % m if c == "date" else "1") for c in cols} for m in range(1, 4)])
    s.upsert("vix_daily", [{c: ("2024-12-30" if c == "date" else "2") for c in cols},
                           {c: ("2026-01-05" if c == "date" else "3") for c in cols}])
    maintain.archive_old_years(s, dt.date(2026, 1, 10))
    with open(arc, encoding="utf-8") as f:
        dates = [r["date"] for r in csv.DictReader(f)]
    assert dates == ["2024-01-02", "2024-02-02", "2024-03-02", "2024-12-30"]



def test_cleanup_skips_symlinked_date_dir(tmp_path):
    s = Store(tmp_path)
    other = tmp_path / "elsewhere"
    other.mkdir()
    (other / "precious.txt").write_text("x", "utf-8")
    (tmp_path / "daily").mkdir()
    (tmp_path / "daily/2026-11-01").symlink_to(other, target_is_directory=True)
    for i in range(1, 9):
        s.write_digest({"i": i}, f"2026-12-{i:02d}")
    assert (other / "precious.txt").exists()


def test_empty_newer_dir_does_not_block_latest(tmp_path):
    s = Store(tmp_path)
    (tmp_path / "daily/2026-12-09").mkdir(parents=True)        # 較新日期只建了空目錄就失敗
    s.write_digest({"d": "12-08"}, "2026-12-08")
    assert json.loads((tmp_path / "latest/digest.json").read_text("utf-8"))["d"] == "12-08"


def test_archive_keeps_old_columns(tmp_path):
    s = Store(tmp_path)
    cols = SERIES["vix_daily"]
    arc = tmp_path / "series/archive/2024/vix_daily.csv"
    arc.parent.mkdir(parents=True)
    with open(arc, "w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols + ["legacy"])
        w.writeheader()
        w.writerow({**{c: ("2024-12-30" if c == "date" else "1") for c in cols}, "legacy": "keep"})
    s.upsert("vix_daily", [{c: ("2024-12-30" if c == "date" else "2") for c in cols}])
    maintain.archive_old_years(s, dt.date(2026, 1, 10))
    with open(arc, encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    assert rows[0]["legacy"] == "keep" and rows[0][cols[1]] == "2"


def test_vix_median_even_and_odd():
    n = history.VIX_MIN_N + (history.VIX_MIN_N % 2)              # 偶數筆，值 1～n，中位數 (n+1)/2
    d0 = dt.date(2025, 1, 1)
    rows = [{"date": (d0 + dt.timedelta(days=i)).isoformat(), "close": str(i + 1)} for i in range(n)]
    assert history.vix_rank(rows, rows[-1]["date"])["median"] == (n + 1) / 2
    rows.append({"date": (d0 + dt.timedelta(days=n)).isoformat(), "close": str(n + 1)})
    assert history.vix_rank(rows, rows[-1]["date"])["median"] == (n + 2) / 2


def test_empty_dirs_do_not_take_retention_slots(tmp_path):
    s = Store(tmp_path)
    for i in range(10, 16):
        (tmp_path / f"daily/2026-12-{i}").mkdir(parents=True)     # 六個較新的空目錄
    s.write_digest({"d": "12-08"}, "2026-12-08")
    assert (tmp_path / "daily/2026-12-08/digest.json").exists()


def test_new_file_mode_follows_umask(tmp_path):
    import os
    old = os.umask(0o077)
    try:
        Store(tmp_path).write_digest({"d": 1}, "2026-12-08")
    finally:
        os.umask(old)
    assert (tmp_path / "latest/digest.json").stat().st_mode & 0o077 == 0
