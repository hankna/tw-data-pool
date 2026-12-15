"""FinMind 鏡像（2026-12-11）：只用權杖抓、首次整段回補、之後增量、失敗不動舊檔、不記上游訊息。"""
import datetime as dt
import json

from pool import fm_mirror
from pool.store import Store


class _Http:
    """假的 http：依請求回 FinMind 形狀的資料，記下每次呼叫用的標頭與參數。"""

    def __init__(self, token="tok-secret", state="valid", fail=None):
        self.token, self.token_state, self.calls, self.fail = token, state, [], fail

    def json(self, url, params, headers=None):
        self.calls.append((params, headers))
        if self.fail:
            return self.fail
        s, e = dt.date.fromisoformat(params["start_date"]), dt.date.fromisoformat(params["end_date"])
        out, d = [], s
        while d <= e:
            if d.weekday() < 5:
                ds = d.isoformat()
                if params["dataset"] == "TaiwanOptionVix":          # DP-5 核對用鏡像：欄位照原樣
                    assert "data_id" not in params
                    out.append({"date": ds, "VIX": 40.1, "extra_field": "x"})
                elif params["dataset"] == "TaiwanFuturesInstitutionalInvestors":
                    for inv in ("外資", "投信", "自營商"):
                        out.append({"date": ds, "futures_id": "MTX", "institutional_investors": inv,
                                    "long_open_interest_balance_volume": 100, "short_open_interest_balance_volume": 120,
                                    "long_deal_volume": 5})
                else:
                    fid = params["data_id"]
                    for cd, sess in (("202612", "position"), ("202612", "after_market"), ("202612/202701", "position")):
                        out.append({"date": ds, "futures_id": fid, "contract_date": cd, "trading_session": sess,
                                    "open": 28000.0, "close": 28100.0, "open_interest": 5000, "volume": 1})
            d += dt.timedelta(days=1)
        return {"msg": "success", "status": 200, "data": out}


def test_full_backfill_then_incremental(tmp_path):
    st, h = Store(tmp_path), _Http()
    D = dt.date(2026, 12, 10)
    s = fm_mirror.ensure(h, st, D, sleep=0)
    assert all(hd == {"Authorization": "Bearer tok-secret"} for _, hd in h.calls)     # 每一次都帶權杖
    tx = st.rows("fm_tx_daily")
    assert tx[0]["date"] >= (D - dt.timedelta(days=1360)).isoformat() and tx[-1]["date"] == "2026-12-10"
    assert {r["trading_session"] for r in tx} == {"position"} and all("/" not in r["contract_date"] for r in tx)
    assert list(tx[0]) == ["date", "futures_id", "contract_date", "trading_session", "open", "close"]
    inst = st.rows("fm_mtx_inst")
    assert len({r["institutional_investors"] for r in inst}) == 3 and "long_deal_volume" not in inst[0]
    assert s["series"]["fm_mtx_daily"]["last"] == "2026-12-10"
    n_full = len(h.calls)
    assert n_full == 5 + 5 + 8 + 1                                                   # 182 天一段；fm_vix 40 天一段
    vix = st.rows("fm_vix")
    assert list(vix[0]) == ["date", "VIX", "extra_field"] and vix[-1]["date"] == "2026-12-10"
    assert vix[0]["date"] >= (D - dt.timedelta(days=40 + fm_mirror.KEEP_EXTRA)).isoformat()
    # 隔一天：只從最後一天往前 10 天重抓，每組一次請求
    h.calls.clear()
    fm_mirror.ensure(h, st, dt.date(2026, 12, 11), sleep=0)
    assert len(h.calls) == 4 and all(p["start_date"] == "2026-11-30" for p, _ in h.calls)
    tx2 = st.rows("fm_tx_daily")
    assert tx2[-1]["date"] == "2026-12-11" and len(tx2) == len(tx) + 1             # 重抓段落不重複
    assert len({(r["date"], r["contract_date"]) for r in tx2}) == len(tx2)


def test_no_token_or_invalid_token_never_fetches_anonymously(tmp_path):
    for h in (_Http(token=None, state="none"), _Http(state="invalid")):
        st = Store(tmp_path / str(id(h)))
        s = fm_mirror.ensure(h, st, dt.date(2026, 12, 10), sleep=0)
        assert h.calls == []
        assert s["series"]["fm_mtx_inst"]["error"] == "no-token"
        assert st.rows("fm_tx_daily") == []


def test_rejected_keeps_old_files_and_logs_no_upstream_text(tmp_path):
    st = Store(tmp_path)
    fm_mirror.ensure(_Http(), st, dt.date(2026, 12, 10), sleep=0)
    before = st._path("fm_tx_daily").read_text("utf-8")
    bad = _Http(fail={"status": 402, "msg": "upper limit tok-secret"})
    s = fm_mirror.ensure(bad, st, dt.date(2026, 12, 11), sleep=0)
    assert len(bad.calls) == 1                                                        # 第一組失敗就整輪停
    assert st._path("fm_tx_daily").read_text("utf-8") == before
    assert s["series"]["fm_mtx_inst"]["error"] == "status-402"
    assert s["series"]["fm_tx_daily"]["error"].startswith("skipped:")
    log = (tmp_path / "logs" / "fm_mirror.json").read_text("utf-8")
    assert "tok-secret" not in log and "upper limit" not in log
    assert json.loads(log)["series"]["fm_tx_daily"]["last"] == "2026-12-10"
