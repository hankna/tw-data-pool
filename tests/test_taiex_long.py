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
