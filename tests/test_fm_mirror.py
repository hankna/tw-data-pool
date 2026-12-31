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
                if params["dataset"] == "TaiwanFuturesInstitutionalInvestors":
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
    old3 = {"TaiwanFuturesInstitutionalInvestors", "TaiwanFuturesDaily"}           # 原本的三組（12/18 另加兩組，另有測試）
    hist_end = fm_mirror.ARCHIVES["fm_tx_daily_hist"][4]
    n_full = len([1 for p, _ in h.calls if p["dataset"] in old3 and p["end_date"] > hist_end])
    assert n_full == 5 + 5 + 8                                                       # 182 天一段
    # 隔一天：只從最後一天往前 10 天重抓，每組一次請求
    h.calls.clear()
    fm_mirror.ensure(h, st, dt.date(2026, 12, 11), sleep=0)
    c3 = [p for p, _ in h.calls if p["dataset"] in old3]
    assert len(c3) == 3 and all(p["start_date"] == "2026-11-30" for p in c3)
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


class _Http2(_Http):
    """融資與選擇權法人的假資料（2026-12-18 新增的兩組鏡像）。"""

    def json(self, url, params, headers=None):
        ds = params["dataset"]
        if ds not in ("TaiwanStockTotalMarginPurchaseShortSale", "TaiwanOptionInstitutionalInvestors"):
            return super().json(url, params, headers)
        self.calls.append((params, headers))
        s, e = dt.date.fromisoformat(params["start_date"]), dt.date.fromisoformat(params["end_date"])
        out, d = [], s
        while d <= e:
            if d.weekday() < 5:
                x = d.isoformat()
                if ds == "TaiwanStockTotalMarginPurchaseShortSale":
                    for nm in ("MarginPurchase", "ShortSale", "MarginPurchaseMoney"):
                        out.append({"date": x, "name": nm, "TodayBalance": 1000, "YesBalance": 990, "buy": 10, "sell": 5, "Return": 1})
                else:
                    for inv in ("外資", "投信", "自營商"):
                        for cp in ("買權", "賣權"):
                            out.append({"date": x, "option_id": "TXO", "call_put": cp, "institutional_investors": inv,
                                        "long_open_interest_balance_volume": 10, "short_open_interest_balance_volume": 8})
                    out.append({"date": x, "option_id": "TEO", "call_put": "買權", "institutional_investors": "外資"})
            d += dt.timedelta(days=1)
        return {"msg": "success", "status": 200, "data": out}


def test_margin_and_txo_mirrors_backfill_long_history(tmp_path):
    st, h = Store(tmp_path), _Http2()
    D = dt.date(2026, 12, 10)
    s = fm_mirror.ensure(h, st, D, sleep=0)
    m, t = s["series"]["fm_margin_total"], s["series"]["fm_txo_inst"]
    assert m["first"] <= (D - dt.timedelta(days=7400)).isoformat()[:7] + "-31" and m["last"] == "2026-12-10"
    assert t["last"] == "2026-12-10" and "error" not in m and "error" not in t
    rows = st.rows("fm_txo_inst")
    assert rows and {r["option_id"] for r in rows} == {"TXO"}                      # 別的選擇權不收
    one = [r for r in rows if r["date"] == "2026-12-10"]
    assert len(one) == 6 and [(r["institutional_investors"], r["call_put"]) for r in one] == sorted(
        [(r["institutional_investors"], r["call_put"]) for r in one])               # 同一天依法人、買賣權排序
    mr = [r for r in st.rows("fm_margin_total") if r["date"] == "2026-12-10"]
    assert sorted(r["name"] for r in mr) == ["MarginPurchase", "MarginPurchaseMoney", "ShortSale"] and mr[0]["TodayBalance"] == "1000"
    n0 = len(h.calls)
    fm_mirror.ensure(h, st, D + dt.timedelta(days=1), sleep=0)                   # 之後只增量
    new = [c for c in h.calls[n0:] if c[0]["dataset"] == "TaiwanStockTotalMarginPurchaseShortSale"]
    assert len(new) == 1 and new[0][0]["start_date"] >= "2026-11-30"
    assert all("tok-secret" not in json.dumps(v) for v in json.load(open(tmp_path / "logs" / "fm_mirror.json"))["series"].values())


def test_tx_history_archive_is_fetched_once_and_never_again(tmp_path, monkeypatch):
    """2026-12-31：2005-01-01～2023-03-21 的台指期日資料一次抓齊，之後每輪都不再請求，也不被修剪。"""
    monkeypatch.setattr(fm_mirror, "MIRRORS", {k: v for k, v in fm_mirror.MIRRORS.items() if v[1]})   # 假連線只認有 data_id 的
    st, h = Store(tmp_path), _Http()
    s = fm_mirror.ensure(h, st, dt.date(2026, 12, 10), sleep=0)
    _, _, cols, a, b = fm_mirror.ARCHIVES["fm_tx_daily_hist"]
    hist = st.rows("fm_tx_daily_hist")
    assert hist[0]["date"] >= a and hist[0]["date"] < "2005-01-10" and hist[-1]["date"] <= b
    assert {r["trading_session"] for r in hist} == {"position"} and all("/" not in r["contract_date"] for r in hist)
    assert list(hist[0]) == cols and s["series"]["fm_tx_daily_hist"]["rows"] == len(hist)
    calls = [p for p, _ in h.calls if p["dataset"] == "TaiwanFuturesDaily" and p["end_date"] <= b]
    assert calls and all(hd == {"Authorization": "Bearer tok-secret"} for _, hd in h.calls)
    h.calls.clear()
    s2 = fm_mirror.ensure(h, st, dt.date(2026, 12, 11), sleep=0)
    assert not [p for p, _ in h.calls if p["dataset"] == "TaiwanFuturesDaily" and p["end_date"] <= b]   # 不再請求
    assert s2["series"]["fm_tx_daily_hist"]["kept"] is True and st.rows("fm_tx_daily_hist") == hist


def test_tx_history_archive_writes_nothing_when_rejected(tmp_path):
    """被拒或沒權杖時不寫半份歷史檔，下一輪再試。"""
    st = Store(tmp_path)
    fm_mirror.ensure(_Http(fail={"status": 402, "msg": "x"}), st, dt.date(2026, 12, 10), sleep=0)
    assert st.rows("fm_tx_daily_hist") == [] and not (tmp_path / "series" / "fm_tx_daily_hist.csv").exists()
    fm_mirror.ensure(_Http(state="none"), st, dt.date(2026, 12, 10), sleep=0)
    assert not (tmp_path / "series" / "fm_tx_daily_hist.csv").exists()
