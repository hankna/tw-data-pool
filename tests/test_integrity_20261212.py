"""2026-12-12 GitHub 程式品質評估的修正驗收（P1-01 讀檔失敗、P2-05 日曆撤回）。

每一項都做過破壞測試：把程式改回原本的寫法，對應的測試必須失敗。
"""
import builtins
import datetime as dt
import hashlib

import pytest

from pool import calendar as cal_mod
from pool.run import load_days
from pool.store import Store


def _sha(p):
    return hashlib.sha256(p.read_bytes()).hexdigest()


# ───────────────────────── P1-01：讀檔失敗不得當成空資料 ─────────────────────────

def test_read_error_raises_and_keeps_file_intact(tmp_path, monkeypatch):
    st = Store(tmp_path)
    st.upsert("taiex_long", [{"date": "2026-12-01", "open": 1, "high": 2, "low": 0.5, "close": 1.5},
                             {"date": "2026-12-02", "open": 2, "high": 3, "low": 1.5, "close": 2.5}])
    p = tmp_path / "series" / "taiex_long.csv"
    before = _sha(p)
    real = builtins.open

    def boom(f, *a, **k):
        if str(f) == str(p) and "r" in (k.get("mode") or (a[0] if a else "r")):
            raise OSError(5, "Input/output error")
        return real(f, *a, **k)

    monkeypatch.setattr(builtins, "open", boom)
    with pytest.raises(OSError):
        st.rows("taiex_long")
    with pytest.raises(OSError):                      # 更新也要停下來，不可改寫檔案
        st.upsert("taiex_long", [{"date": "2026-12-03", "open": 3, "high": 4, "low": 2.5, "close": 3.5}])
    monkeypatch.undo()
    assert _sha(p) == before                          # 原檔逐位不變
    st.upsert("taiex_long", [{"date": "2026-12-03", "open": 3, "high": 4, "low": 2.5, "close": 3.5}])
    assert [r["date"] for r in st.rows("taiex_long")] == ["2026-12-01", "2026-12-02", "2026-12-03"]


def test_missing_file_still_starts_from_empty(tmp_path):
    st = Store(tmp_path)
    assert st.rows("taiex_long") == []                # 檔案還沒建立：照舊從空表開始
    st.upsert("taiex_long", [{"date": "2026-12-01", "open": 1, "high": 2, "low": 0.5, "close": 1.5}])
    assert len(st.rows("taiex_long")) == 1


# ───────────────────────── P2-05：來源撤回的交易日要跟著消失 ─────────────────────────

class _Cal:
    """只回傳指定日期清單的 http 替身。"""

    def __init__(self, days):
        self.days = days

    def finmind(self, dataset, *a, **k):
        assert dataset == "TaiwanStockTradingDate"
        return [{"date": d} for d in self.days]


def _span(today, drop=()):
    """今天往前 130 天、往後 90 天的所有週一至週五，扣掉 drop。"""
    lo, hi = cal_mod.window(today)
    out = [lo + dt.timedelta(days=i) for i in range((hi - lo).days + 1)]
    return [cal_mod.iso(d) for d in out if d.weekday() < 5 and cal_mod.iso(d) not in drop]


def test_withdrawn_day_is_removed_now_and_after_restart(tmp_path):
    today = dt.date(2026, 12, 12)
    st = Store(tmp_path)
    days1 = load_days(_Cal(_span(today)), st, today, refresh=True)
    assert dt.date(2026, 12, 10) in days1
    # 來源撤回 12/10 的開市紀錄
    days2 = load_days(_Cal(_span(today, drop={"2026-12-10"})), st, today, refresh=True)
    assert dt.date(2026, 12, 10) not in days2                       # 當次就不見
    reread = sorted(cal_mod.parse_date(r["date"]) for r in Store(tmp_path).rows("tw_calendar"))
    assert dt.date(2026, 12, 10) not in reread                      # 重啟後再讀也不見
    assert dt.date(2026, 12, 11) in reread and dt.date(2026, 12, 9) in reread


def test_history_outside_the_fetched_span_is_kept(tmp_path):
    """來源只回近期一段時，不得刪掉更早的本機歷史。"""
    today = dt.date(2026, 12, 12)
    st = Store(tmp_path)
    st.upsert("tw_calendar", [{"date": "2005-01-03"}, {"date": "2020-06-01"}])
    load_days(_Cal(_span(today)), st, today, refresh=True)
    have = {r["date"] for r in st.rows("tw_calendar")}
    assert {"2005-01-03", "2020-06-01"} <= have


@pytest.mark.parametrize("days", [[], ["2026-12-10", "2026-12-11"]])
def test_incomplete_download_keeps_previous_version_and_notes_it(tmp_path, days):
    today = dt.date(2026, 12, 12)
    st = Store(tmp_path)
    load_days(_Cal(_span(today)), st, today, refresh=True)
    before = {r["date"] for r in st.rows("tw_calendar")}
    notes: list = []
    load_days(_Cal(days), st, today, refresh=True, notes=notes)
    assert {r["date"] for r in st.rows("tw_calendar")} == before    # 前版原樣保留
    assert any("待確認" in n for n in notes)


def test_fetch_failure_keeps_previous_version_and_notes_it(tmp_path):
    today = dt.date(2026, 12, 12)
    st = Store(tmp_path)
    load_days(_Cal(_span(today)), st, today, refresh=True)
    before = {r["date"] for r in st.rows("tw_calendar")}

    class _Down:
        def finmind(self, *a, **k):
            raise OSError("來源不通")

    notes: list = []
    days = load_days(_Down(), st, today, refresh=True, notes=notes)
    assert {r["date"] for r in st.rows("tw_calendar")} == before
    assert days and any("待確認" in n for n in notes)


# ───────── 第二次稽核（01）：寫入失敗要在摘要與健康檢查裡看得到 ─────────

def test_series_write_failure_is_reported_in_health(tmp_path, monkeypatch):
    """只讓夜盤序列寫入失敗：原本只往錯誤輸出印一行，最新摘要照常更新、健康檢查沒有警示。"""
    from pool import run as pr
    st = Store(tmp_path)
    st.upsert("tx_night_close", [{"date": "2026-12-08", "trading_date": "2026-12-09", "contract": "202612",
                                  "day_close": 39069.0, "px": 39100.0, "ref": "close",
                                  "first_ok_at": "2026-12-09T06:00:00"}])
    st.upsert("tw_calendar", [{"date": d} for d in ("2026-12-09", "2026-12-10", "2026-12-11")])
    items = {"tx_night": {"status": "ok", "asof": "2026-12-10",
                          "v": {"trading_date": "2026-12-10", "contract": "202612", "close": 39695.0, "chg": 1050.0}},
             "tx_day": {"status": "ok", "asof": "2026-12-09", "v": {"contract": "202612", "close": 38633.0}}}
    real = Store.upsert

    def boom(self, name, rows):
        if name == "tx_night_close":
            raise OSError(5, "Input/output error")
        return real(self, name, rows)

    monkeypatch.setattr(Store, "upsert", boom)
    errs = pr.update_series(st, items, {}, "2026-12-10T06:00:00", "2026-12-10T06:00:00")
    assert [e["series"] for e in errs] == ["tx_night_close"]
    assert errs[0]["last_ok"] == "2026-12-08" and "OSError" in errs[0]["error"]


def test_no_errors_means_no_alert(tmp_path):
    from pool import run as pr
    st = Store(tmp_path)
    st.upsert("tw_calendar", [{"date": d} for d in ("2026-12-09", "2026-12-10", "2026-12-11")])
    items = {"tx_night": {"status": "ok", "asof": "2026-12-10",
                          "v": {"trading_date": "2026-12-10", "contract": "202612", "close": 39695.0, "chg": 1050.0}},
             "tx_day": {"status": "ok", "asof": "2026-12-09", "v": {"contract": "202612", "close": 38633.0}}}
    assert pr.update_series(st, items, {}, "2026-12-10T06:00:00", "2026-12-10T06:00:00") == []


# ───────── 第二次稽核（05）：未來日期大量缺漏不得覆蓋舊日曆 ─────────

def test_future_days_stripped_to_one_is_rejected(tmp_path):
    today = dt.date(2026, 12, 12)
    st = Store(tmp_path)
    load_days(_Cal(_span(today)), st, today, refresh=True)
    before = {r["date"] for r in st.rows("tw_calendar")}
    kept = [d for d in _span(today) if d <= "2026-12-12"] + ["2027-03-12"]
    notes: list = []
    days = load_days(_Cal(kept), st, today, refresh=True, notes=notes)
    assert {r["date"] for r in st.rows("tw_calendar")} == before      # 前版保留
    assert dt.date(2026, 12, 14) in days and any("待確認" in n for n in notes)


def test_long_internal_gap_is_rejected(tmp_path):
    today = dt.date(2026, 12, 12)
    st = Store(tmp_path)
    load_days(_Cal(_span(today)), st, today, refresh=True)
    before = {r["date"] for r in st.rows("tw_calendar")}
    holed = [d for d in _span(today) if not ("2027-01-04" <= d <= "2027-01-29")]
    notes: list = []
    load_days(_Cal(holed), st, today, refresh=True, notes=notes)
    assert {r["date"] for r in st.rows("tw_calendar")} == before and any("待確認" in n for n in notes)


def test_bulk_withdrawal_near_today_is_rejected(tmp_path):
    """一次撤回 12/14 起到年底：下一交易日從 12/14 跳到 2027/01/04。"""
    today = dt.date(2026, 12, 12)
    st = Store(tmp_path)
    load_days(_Cal(_span(today)), st, today, refresh=True)
    before = {r["date"] for r in st.rows("tw_calendar")}
    pulled = [d for d in _span(today) if not ("2026-12-14" <= d <= "2026-12-31")]
    notes: list = []
    load_days(_Cal(pulled), st, today, refresh=True, notes=notes)
    assert {r["date"] for r in st.rows("tw_calendar")} == before and any("待確認" in n for n in notes)


def test_a_long_hole_far_from_today_is_rejected_even_when_coverage_passes(tmp_path):
    """缺口離今天很遠、整段涵蓋率仍達標時，只有長缺口這一條擋得住。"""
    today = dt.date(2026, 12, 12)
    lo = today - dt.timedelta(days=cal_mod.BACK_DAYS)
    allw = [lo + dt.timedelta(days=i) for i in range((dt.date(2027, 12, 31) - lo).days + 1)]
    allw = [cal_mod.iso(d) for d in allw if d.weekday() < 5]
    holed = [d for d in allw if not ("2027-07-01" <= d <= "2027-08-10")]
    assert cal_mod.replaceable([cal_mod.parse_date(d) for d in allw], today)        # 完整的照樣接受
    assert cal_mod.replaceable([cal_mod.parse_date(d) for d in holed], today) is None


def test_lunar_new_year_break_is_not_mistaken_for_a_fault(tmp_path):
    """過年前來源把連假標進日曆時不可被自己擋掉：12 天的休市要照常接受。"""
    today = dt.date(2027, 2, 3)
    st = Store(tmp_path)
    full = _span(today)
    st.upsert("tw_calendar", [{"date": d} for d in full])
    holiday = [d for d in full if not ("2027-02-04" <= d <= "2027-02-15")]
    notes: list = []
    load_days(_Cal(holiday), st, today, refresh=True, notes=notes)
    have = {r["date"] for r in st.rows("tw_calendar")}
    assert "2027-02-05" not in have and "2027-02-16" in have and notes == []


def test_stale_calendar_is_refetched_without_force(tmp_path):
    """首尾日期還夠，但本機檔案很久沒更新時也要主動重抓。"""
    import os
    today = dt.date(2026, 12, 12)
    st = Store(tmp_path)
    load_days(_Cal(_span(today)), st, today, refresh=True)
    pulled = _span(today, drop={"2026-12-15"})
    cal = _Cal(pulled)
    calls = []
    cal.finmind = (lambda *a, **k: calls.append(1) or [{"date": d} for d in pulled])
    load_days(cal, st, today)                                   # 檔案是新的：不重抓
    assert calls == []
    old = dt.datetime(2026, 12, 1).timestamp()
    os.utime(tmp_path / "series" / "tw_calendar.csv", (old, old))
    load_days(cal, st, today)                                   # 超過 7 天沒更新：重抓
    assert calls and dt.date(2026, 12, 15) not in sorted(cal_mod.parse_date(r["date"]) for r in st.rows("tw_calendar"))
