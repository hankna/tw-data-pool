"""#422：月結算日 tx_day 另記到期契約的最後結算價。"""
import datetime as dt

from pool.sources import taifex


def row(d, contract, settle, session="一般", vol="100"):
    r = [""] * 19
    r[0], r[1], r[2], r[9], r[10], r[17] = d, "TX", contract, vol, settle, session
    return r


def test_final_row_on_monthly_settlement_day():
    d = dt.date(2026, 12, 16)                       # 第三個週三
    rows = [row("2026/12/16", "202612", "23456"), row("2026/12/16", "202701", "23500"),
            row("2026/12/16", "202612", "23460", session="盤後")]
    f = taifex._final_row(rows, d)
    assert f[2] == "202612" and f[10] == "23456"
    assert taifex._near_row(rows, d, "一般")[2] == "202701"


def test_no_final_row_on_ordinary_day():
    d = dt.date(2026, 12, 15)
    rows = [row("2026/12/15", "202612", "23456"), row("2026/12/15", "202701", "23500")]
    assert taifex._final_row(rows, d) is None


def test_final_row_prefers_day_session_even_if_after_night_row():
    d = dt.date(2026, 12, 16)
    rows = [row("2026/12/16", "202612", "23460", session="盤後"), row("2026/12/16", "202612", "23456")]
    assert taifex._final_row(rows, d)[10] == "23456"
    assert taifex._final_row([row("2026/12/16", "202612", "23460", session="盤後")], d) is None


def test_final_row_holiday_deferred_to_next_trading_day():
    """第三個週三休市：最後結算順延到下一個交易日，當天才出現 final；原週三不算。"""
    days = [dt.date(2026, 12, 15), dt.date(2026, 12, 17)]
    rows = [row("2026/12/17", "202612", "23456"), row("2026/12/17", "202701", "23500")]
    assert taifex._final_row(rows, dt.date(2026, 12, 17), days)[2] == "202612"
    assert taifex._final_row(rows, dt.date(2026, 12, 17)) is None     # 沒給交易日曆就不順延


# ---- tx_day 層級：兩個來源都要同時驗近月欄位不變與 final ----
from pool.sources import Ctx, finmind          # noqa: E402
import pytest                                  # noqa: E402

D16 = dt.date(2026, 12, 16)
DAYS = [dt.date(2026, 12, x) for x in (14, 15, 16, 17, 18)]


def _tf_row(contract, o, h, l, c, chg, vol, settle, oi, session="一般"):
    r = [""] * 19
    r[0], r[1], r[2], r[3], r[4], r[5], r[6], r[7], r[9], r[10], r[11], r[17] = (
        "2026/12/16", "TX", contract, o, h, l, c, chg, vol, settle, oi, session)
    return r


def _taifex_ctx(rows):
    import csv as _csv, io as _io
    buf = _io.StringIO()
    _csv.writer(buf).writerows(rows)
    c = Ctx(http=None, cal={"tw_last": "2026-12-16"}, now=dt.datetime(2026, 12, 16, 18), days=DAYS)
    c._cache[("csv", "futDataDown", "TX", "2026-12-16")] = buf.getvalue().encode("big5")
    c.items["taiex"] = {"v": {"close": 23400.0}}
    return c


def test_taifex_tx_day_final_does_not_touch_near_fields():
    rows = [_tf_row("202612", "23300", "23500", "23200", "23450", "50", "90000", "23456", "0"),
            _tf_row("202701", "23350", "23560", "23250", "23510", "60", "80000", "23520", "120000"),
            _tf_row("202612", "23460", "23470", "23440", "23455", "0", "10", "23460", "0", session="盤後")]
    v, asof = taifex.tx_day(_taifex_ctx(rows))
    assert asof == D16
    assert v["contract"] == "202701" and v["settle"] == 23520.0 and v["close"] == 23510.0 and v["basis"] == 110.0
    assert v["final"] == {"contract": "202612", "settle": 23456.0}


@pytest.mark.parametrize("bad", ["-", "", "0", "abc"])
def test_taifex_tx_day_bad_final_keeps_near(bad):
    rows = [_tf_row("202612", "23300", "23500", "23200", "23450", "50", "90000", bad, "0"),
            _tf_row("202701", "23350", "23560", "23250", "23510", "60", "80000", "23520", "120000")]
    v, _ = taifex.tx_day(_taifex_ctx(rows))
    assert v["contract"] == "202701" and v["settle"] == 23520.0 and "final" not in v


def _fm_row(contract, settle, vol, close, session="position", date="2026-12-16"):
    return {"date": date, "futures_id": "TX", "contract_date": contract, "open": close - 50, "max": close + 50,
            "min": close - 100, "close": close, "spread": 10.0, "spread_per": 0.1, "volume": vol,
            "settlement_price": settle, "open_interest": 1000, "trading_session": session}


def _fm_ctx(rows):
    c = Ctx(http=None, cal={"tw_last": "2026-12-16"}, now=dt.datetime(2026, 12, 16, 18), days=DAYS)
    c._cache[("fm", "TaiwanFuturesDaily", "TX", "2026-12-13", "2026-12-17")] = rows
    c.items["taiex"] = {"v": {"close": 23400.0}}
    return c


def test_finmind_tx_day_final_and_near():
    rows = [_fm_row("202612", 23300.0, 9000, 23300.0, date="2026-12-15"),     # 前一日列放最前，攔日期過濾被移除
            _fm_row("202612", 23460.0, 10, 23455.0, session="after_market"),
            _fm_row("202612", 23456.0, 9000, 23450.0), _fm_row("202701", 23520.0, 8000, 23510.0)]
    v, asof = finmind.tx_day(_fm_ctx(rows))
    assert asof == D16
    assert v["contract"] == "202701" and v["settle"] == 23520.0 and v["basis"] == 110.0
    assert v["final"] == {"contract": "202612", "settle": 23456.0}


@pytest.mark.parametrize("bad", ["-", "", None, 0, "23456x", float("inf"), True])
def test_finmind_tx_day_bad_final_keeps_near(bad):
    rows = [_fm_row("202612", bad, 9000, 23450.0), _fm_row("202701", 23520.0, 8000, 23510.0)]
    v, _ = finmind.tx_day(_fm_ctx(rows))
    assert v["contract"] == "202701" and v["settle"] == 23520.0 and "final" not in v


def test_finmind_final_string_number_parsed():
    rows = [_fm_row("202612", "23,456", 9000, 23450.0), _fm_row("202701", 23520.0, 8000, 23510.0)]
    assert finmind.tx_day(_fm_ctx(rows))[0]["final"] == {"contract": "202612", "settle": 23456.0}


def test_tx_final_series_written_and_backfill_kept(tmp_path):
    from pool.run import update_series
    from pool.store import Store
    st = Store(tmp_path)
    items = {"tx_day": {"status": "ok", "asof": "2026-12-16", "src": "TAIFEX", "v": {"contract": "202701",
                                                                                      "final": {"contract": "202612", "settle": 23456.0}}}}
    # --date 補跑：now 是 12/16 18:00 的視角，取得時間要記實際時鐘（12/17 晚間）
    update_series(st, items, {}, "2026-12-16T18:00:00+08:00", wall_iso="2026-12-17T19:05:00+08:00")
    update_series(st, {"tx_day": {"status": "ok", "asof": "2026-12-17", "v": {"contract": "202701"}}}, {}, "x")
    update_series(st, items, {}, "2026-12-16T18:00:00+08:00", wall_iso="2026-12-18T19:05:00+08:00")   # 同值重寫保留第一次
    assert st.rows("tx_final") == [{"date": "2026-12-16", "contract": "202612", "settle": "23456.0", "src": "TAIFEX",
                                    "first_ok_at": "2026-12-17T19:05:00+08:00"}]


def test_cli_date_backfill_writes_tx_final(monkeypatch, tmp_path):
    """--date 2026-12-16 走真正的 main → run → update_series：只替換交易日曆、來源解析與時鐘，
    確認 tx_final.csv 寫出 date＝12/16、first_ok_at＝實際執行時間（12/17 晚間），且同價重寫（整數 vs 浮點）保留第一次。"""
    import pool.run as pr
    from pool import calendar as cal_mod, digest as dg
    days = [dt.date(2026, 12, x) for x in (14, 15, 16, 17, 18)]
    monkeypatch.setattr(pr, "load_days", lambda http, store, today, refresh=False, notes=None: days)
    monkeypatch.setattr(pr, "Http", lambda: None)
    cat = dg.load_catalog()
    monkeypatch.setattr(dg, "load_catalog", lambda: {**cat, "items": {"tx_day": cat["items"]["tx_day"]}})
    seen = []

    def fake_resolve(name, cfg, ctx, policy):
        seen.append(ctx.cal["tw_last"])
        px = 23456 if len(seen) == 1 else 23456.0
        return {"status": "ok", "asof": ctx.cal["tw_last"], "src": "TAIFEX",
                "v": {"contract": "202701", "close": 23500.0, "final": {"contract": "202612", "settle": px}}}
    monkeypatch.setattr(dg, "resolve", fake_resolve)
    wall = ["2026-12-17T19:05:00+08:00"]
    monkeypatch.setattr(cal_mod, "now_tw", lambda: dt.datetime.fromisoformat(wall[0]))
    pr.main(["--date", "2026-12-16", "--data-dir", str(tmp_path), "--force"])
    wall[0] = "2026-12-18T19:05:00+08:00"
    pr.main(["--date", "2026-12-16", "--data-dir", str(tmp_path), "--force"])
    assert seen == ["2026-12-16", "2026-12-16"]
    from pool.store import Store
    rows = Store(tmp_path).rows("tx_final")
    assert [(r["date"], r["contract"], r["first_ok_at"]) for r in rows] == [("2026-12-16", "202612", "2026-12-17T19:05:00+08:00")]


def test_finmind_missing_settlement_field_keeps_near():
    a = _fm_row("202612", 1.0, 9000, 23450.0)
    del a["settlement_price"]
    v, _ = finmind.tx_day(_fm_ctx([a, _fm_row("202701", 23520.0, 8000, 23510.0)]))
    assert v["contract"] == "202701" and "final" not in v


def test_finmind_holiday_deferred_and_prior_day_only():
    # 12/16 休市：12/17 才是 202612 的最後結算日
    c = Ctx(http=None, cal={"tw_last": "2026-12-17"}, now=dt.datetime(2026, 12, 17, 18),
            days=[dt.date(2026, 12, x) for x in (14, 15, 17, 18)])
    rows = [_fm_row("202612", 23300.0, 9000, 23300.0, date="2026-12-15"),
            _fm_row("202612", 23456.0, 9000, 23450.0, date="2026-12-17"), _fm_row("202701", 23520.0, 8000, 23510.0, date="2026-12-17")]
    c._cache[("fm", "TaiwanFuturesDaily", "TX", "2026-12-14", "2026-12-18")] = rows
    c.items["taiex"] = {"v": {"close": 23400.0}}
    assert finmind.tx_day(c)[0]["final"] == {"contract": "202612", "settle": 23456.0}
    # 只有前一日的到期列（當日缺）：不得拿前一日的結算價當最後結算價
    c2 = _fm_ctx([_fm_row("202612", 23300.0, 9000, 23300.0, date="2026-12-15"), _fm_row("202701", 23520.0, 8000, 23510.0)])
    assert "final" not in finmind.tx_day(c2)[0]
