"""D1：taiex_long 長期日 K 回補（月檔解析、補月份順序、失敗即停、不重試空月）。"""
import datetime as dt
import tempfile
from pool import history
from pool.store import Store
from pool.util import SourceError


class FakeHttp:
    def __init__(self, months, fail_after=None):
        self.months, self.fail_after, self.calls = months, fail_after, []

    def json(self, url, params=None):
        ym = params["date"][:6]
        self.calls.append(ym)
        if self.fail_after is not None and len(self.calls) > self.fail_after:
            raise SourceError("斷線")
        rows = self.months.get(ym)
        if rows is None:
            return {"stat": "很抱歉，沒有符合條件的資料!"}
        return {"stat": "OK", "date": ym + "01", "data": rows}


def _m(y, m, closes):
    return [[f"{y - 1911}/{m:02d}/{i + 1:02d}", "100.0", "110.0", "90.0", f"{c:,.2f}"] for i, c in enumerate(closes)]


def test_month_parse_and_roc_date():
    h = FakeHttp({"200501": _m(2005, 1, [5890.69, 5900.0])})
    rows = history.taiex_long_month(h, 2005, 1)
    assert rows[0] == {"date": "2005-01-01", "open": 100.0, "high": 110.0, "low": 90.0, "close": 5890.69}
    assert len(rows) == 2


def test_backfill_newest_first_capped_and_resumes(monkeypatch):
    st = Store(tempfile.mkdtemp())
    months = {f"{y}{m:02d}": _m(y, m, [1000 + m]) for y in range(2005, 2007) for m in range(1, 13)}
    today = dt.date(2006, 12, 15)
    h = FakeHttp(months)
    monkeypatch.setattr(history, "TL_MAX_MONTHS", 10)
    done1 = history.ensure_taiex_long(h, st, today, sleep=0)
    assert h.calls[0] == "200612" and len(done1) == 11            # 本月＋10 個更早月份
    history.ensure_taiex_long(h, st, today, sleep=0)
    history.ensure_taiex_long(h, st, today, sleep=0)
    assert {r["date"][:7] for r in st.rows("taiex_long")} == {f"{y}-{m:02d}" for y in (2005, 2006) for m in range(1, 13)}


def test_failure_stops_and_empty_month_not_retried():
    st = Store(tempfile.mkdtemp())
    today = dt.date(2005, 4, 10)
    h = FakeHttp({"200504": _m(2005, 4, [1]), "200503": _m(2005, 3, [1])}, fail_after=2)
    done = history.ensure_taiex_long(h, st, today, sleep=0)
    assert len(done) == 2 and len(h.calls) == 3                    # 第三次呼叫失敗就停手
    h2 = FakeHttp({"200504": _m(2005, 4, [1])})                    # 2005-02 沒有資料
    history.ensure_taiex_long(h2, st, today, sleep=0)
    n = len(h2.calls)
    history.ensure_taiex_long(h2, st, today, sleep=0)
    assert len(h2.calls) == n + 1                                  # 只有本月會再抓


class OddHttp:
    def __init__(self, resp):
        self.resp, self.calls = resp, 0

    def json(self, url, params=None):
        self.calls += 1
        return self.resp


def test_transient_errors_raise_and_are_not_marked_empty():
    for resp in ({"stat": "系統忙碌中，請稍後再試"}, ["not", "dict"], {"stat": "OK", "data": "oops"}):
        st = Store(tempfile.mkdtemp())
        h = OddHttp(resp)
        done = history.ensure_taiex_long(h, st, dt.date(2005, 3, 10), sleep=0)
        assert done == [] and h.calls == 1                         # 異常即停手
        assert history._read_marker(st)["empty"] == set()          # 不得把月份永久標成空
    # 明確的「無資料」才算空月份
    st = Store(tempfile.mkdtemp())
    h = OddHttp({"stat": "很抱歉，沒有符合條件的資料!"})
    history.ensure_taiex_long(h, st, dt.date(2005, 2, 10), sleep=0)
    assert history._read_marker(st)["empty"] == {"2005-01"}


def test_month_with_daily_row_is_not_considered_filled():
    st = Store(tempfile.mkdtemp())
    st.upsert("taiex_long", [{"date": "2005-02-28", "open": 1, "high": 1, "low": 1, "close": 1}])   # 每日追加的單日 K 線
    months = {"200502": _m(2005, 2, [10, 11]), "200503": _m(2005, 3, [12]), "200501": _m(2005, 1, [9])}
    h = FakeHttp(months)
    history.ensure_taiex_long(h, st, dt.date(2005, 3, 10), sleep=0)
    assert "200502" in h.calls                                     # 該月只有一列，仍要補整月
    assert len([r for r in st.rows("taiex_long") if r["date"].startswith("2005-02")]) == 3
    h2 = FakeHttp(months)
    history.ensure_taiex_long(h2, st, dt.date(2005, 3, 10), sleep=0)
    assert h2.calls == ["200503"]                                  # 補完後只重抓本月


def test_missing_stat_or_data_or_all_invalid_rows_raise_not_empty():
    bad_resps = [
        {"data": _m(2005, 1, [1])},                                  # 缺 stat
        {"stat": "OK"},                                              # 缺 data
        {"stat": "OK", "data": None},                                # data 為 null
        {"stat": "OK", "data": []},                                  # 空陣列
        {"stat": "OK", "data": [["bad", "x", "x", "x", "x"]]},       # 資料列全數無效
    ]
    for resp in bad_resps:
        st = Store(tempfile.mkdtemp())
        h = OddHttp(resp)
        assert history.ensure_taiex_long(h, st, dt.date(2005, 2, 10), sleep=0) == []
        assert history._read_marker(st)["empty"] == set()


def test_old_marker_empty_is_cleared_on_migration():
    import json
    st = Store(tempfile.mkdtemp())
    p = st.root / "logs" / "taiex_long.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"empty": ["2005-01", "2005-02"]}), "utf-8")     # 舊版標記：沒有版本欄
    assert history._read_marker(st)["empty"] == set()                       # 遷移：清除，重新驗證
    h = FakeHttp({"200502": _m(2005, 2, [1]), "200501": _m(2005, 1, [2])})
    history.ensure_taiex_long(h, st, dt.date(2005, 2, 10), sleep=0)
    assert h.calls == ["200502", "200501"]                                  # 被舊版誤標空的 2005-01 會重抓
    assert json.loads(p.read_text("utf-8"))["v"] == history.MARKER_V


def test_month_parse_raises_source_error_directly_for_bad_rows():
    # 直接呼叫 taiex_long_month：例外型別必須是 SourceError（回補函式會吞掉所有例外，無法分辨）
    import pytest
    for data in ([123], [{"date": "115/12/01"}], [None], ["x"], [["115/12/01", "1"]], [["bad", "1", "2", "3", "4"]]):
        with pytest.raises(SourceError):
            history.taiex_long_month(OddHttp({"stat": "OK", "data": data}), 2026, 12)
    ok = history.taiex_long_month(OddHttp({"stat": "OK", "data": [123, ["115/12/01", "1", "2", "0.5", "1.5"]]}), 2026, 12)
    assert len(ok) == 1 and ok[0]["date"] == "2026-12-01"          # 壞列略過、好列保留


def test_rows_outside_requested_month_rejected():
    import pytest
    feb = _m(2005, 2, [10, 11])
    with pytest.raises(SourceError):                               # 請求一月，來源回二月
        history.taiex_long_month(OddHttp({"stat": "OK", "data": feb}), 2005, 1)
    mixed = history.taiex_long_month(OddHttp({"stat": "OK", "data": feb + _m(2005, 1, [9])}), 2005, 1)
    assert [r["date"][:7] for r in mixed] == ["2005-01"]           # 只收當月列
    st = Store(tempfile.mkdtemp())
    h = FakeHttp({"200501": feb})                                  # 一月被回成二月資料
    history.ensure_taiex_long(h, st, dt.date(2005, 1, 20), sleep=0)
    assert st.rows("taiex_long") == [] and history._read_marker(st) == {"empty": set(), "done": set()}


def test_roc_year_overflow_is_bad_row_not_crash():
    import pytest
    big = ["2147483648/12/01", "1", "2", "0.5", "1.5"]
    good = ["115/12/01", "1", "2", "0.5", "1.5"]
    with pytest.raises(SourceError):                               # 全是溢位壞列：依約丟 SourceError
        history.taiex_long_month(OddHttp({"stat": "OK", "data": [big]}), 2026, 12)
    ok = history.taiex_long_month(OddHttp({"stat": "OK", "data": [big, good]}), 2026, 12)
    assert [r["date"] for r in ok] == ["2026-12-01"]               # 混有好列：壞列略過


def test_month_with_bad_in_month_row_keeps_valid_rows_but_is_retried():
    good = ["115/12/01", "1", "2", "0.5", "1.5"]
    bad = ["115/12/02", "x", "2", "0.5", "1.5"]                     # 當月日期但數值無效
    footer = ["備註：本資料僅供參考"]                                 # 沒有日期的註腳：不算壞列
    class H:
        calls = 0
        def json(self, url, params=None):
            H.calls += 1
            return {"stat": "OK", "data": [good, bad, footer]}
    st = Store(tempfile.mkdtemp())
    history.ensure_taiex_long(H(), st, dt.date(2026, 12, 3), sleep=0)   # 本月以外的月份才看標記；用 2026-12 之後的執行日驗證
    assert [r["date"] for r in st.rows("taiex_long")] == ["2026-12-01"]  # 有效列保留
    st2 = Store(tempfile.mkdtemp())
    h2 = FakeHttp({"200501": _m(2005, 1, [10, 11])})
    h2.months["200501"].append(["94/01/05", "x", "1", "1", "1"])         # 一月有一列壞列
    history.ensure_taiex_long(h2, st2, dt.date(2005, 2, 10), sleep=0)
    assert "2005-01" not in history._read_marker(st2)["done"]           # 有壞列：不標完成
    assert len(st2.rows("taiex_long")) >= 2                              # 有效列已保留
    ok = FakeHttp({"200501": _m(2005, 1, [10, 11])})
    history.ensure_taiex_long(ok, st2, dt.date(2005, 2, 10), sleep=0)
    assert "2005-01" in history._read_marker(st2)["done"]               # 壞列修好後下次完成


def test_rows_after_data_cutoff_are_not_written():
    class H:
        def json(self, url, params=None):
            return {"stat": "OK", "data": [["115/12/03", "1", "2", "0.5", "1.5"], ["115/12/04", "1", "2", "0.5", "9.9"]]}
    st = Store(tempfile.mkdtemp())
    history.ensure_taiex_long(H(), st, dt.date(2026, 12, 3), sleep=0)       # 資料截止日 12/03，來源已含 12/04
    assert [r["date"] for r in st.rows("taiex_long")] == ["2026-12-03"]
    assert [r["date"] for r in history.taiex_long_month(H(), 2026, 12, dt.date(2026, 12, 3))] == ["2026-12-03"]
    only_future = type("F", (), {"json": lambda self, u, p=None: {"stat": "OK", "data": [["115/12/04", "1", "2", "0.5", "9.9"]]}})()
    assert history.taiex_long_month(only_future, 2026, 12, dt.date(2026, 12, 3)) == []   # 全部晚於截止日：空，不報錯
