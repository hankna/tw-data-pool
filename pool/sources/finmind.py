"""FinMind 解析。單位陷阱：金額欄位是「元」。"""
from __future__ import annotations
import datetime as dt
import math
import re
import sys
from ..util import NotYet, SourceError, num, rnd, iso, parse_date
from .tpex import change_pct
from ..txo import expiry

_B = 1e8


def _rows(ctx, dataset, data_id, start, end):
    return ctx.cached(("fm", dataset, data_id, iso(start), iso(end)),
                      lambda: ctx.http.finmind(dataset, data_id, iso(start), iso(end)))


def _sorted(rows):
    return sorted(rows, key=lambda r: r["date"])


def _need(rows, d, what):
    hit = [r for r in rows if r["date"] == iso(d)]
    if not hit:
        raise NotYet(f"FinMind {what} 尚無 {iso(d)}")
    return hit


def taiex(ctx):
    D = ctx.d("tw_last")
    rows = _sorted(_rows(ctx, "TaiwanStockPrice", "TAIEX", D - dt.timedelta(days=50), D + dt.timedelta(days=1)))
    r = _need(rows, D, "TAIEX")[0]
    ctx.side["taiex_hist"] = [(x["date"], x["open"], x["max"], x["min"], x["close"], rnd(x["Trading_money"] / _B, 2)) for x in rows]
    close, spread = r["close"], r["spread"]
    return {"open": r["open"], "high": r["max"], "low": r["min"], "close": close, "chg": spread,
            "chg_pct": rnd(spread / (close - spread) * 100), "turnover_bn": rnd(r["Trading_money"] / _B, 2)}, D


def tpex(ctx):
    D = ctx.d("tw_last")
    # 往回抓 20 天：春節連假前後兩個交易日可隔 12 天，漲跌暫填 0 時才拿得到前一交易日收盤
    rows = _sorted(_rows(ctx, "TaiwanStockPrice", "TPEx", D - dt.timedelta(days=20), D + dt.timedelta(days=1)))
    r = _need(rows, D, "TPEx")[0]
    close, spread = r["close"], r["spread"]
    # 零漲跌需要前收；已公布非零漲跌、有前收時也一起核對。
    prev = next((x["close"] for x in rows if x["date"] == ctx.cal.get("tw_prev")), None)
    return {"close": close, "chg_pct": change_pct(close, spread, prev)}, D


def inst_spot(ctx):
    D = ctx.d("tw_last")
    rows = _rows(ctx, "TaiwanStockTotalInstitutionalInvestors", None, D - dt.timedelta(days=5), D + dt.timedelta(days=1))
    day = {r["name"]: (r["buy"] - r["sell"]) / _B for r in _need(rows, D, "三大法人")}
    try:
        f = day["Foreign_Investor"] + day.get("Foreign_Dealer_Self", 0.0)
        ds, dh = day["Dealer_self"], day["Dealer_Hedging"]
        return {"foreign_bn": rnd(f), "trust_bn": rnd(day["Investment_Trust"]), "dealer_bn": rnd(ds + dh),
                "dealer_self_bn": rnd(ds), "dealer_hedge_bn": rnd(dh), "total_bn": rnd(day["total"])}, D
    except KeyError as e:
        raise SourceError(f"FinMind 三大法人缺欄位 {e}") from None


def margin(ctx):
    D = ctx.d("tw_last")
    rows = _rows(ctx, "TaiwanStockTotalMarginPurchaseShortSale", None, D - dt.timedelta(days=5), D + dt.timedelta(days=1))
    by = {r["name"]: r for r in _need(rows, D, "融資融券")}
    m, s = by["MarginPurchaseMoney"], by["ShortSale"]
    return {"balance_bn": rnd(m["TodayBalance"] / _B), "chg_bn": rnd((m["TodayBalance"] - m["YesBalance"]) / _B),
            "short_balance": s["TodayBalance"], "short_chg": s["TodayBalance"] - s["YesBalance"]}, D


_INST = {"外資": "foreign", "投信": "trust", "自營商": "dealer"}


def fut_net_by_date(ctx):
    """{日期: {foreign|trust|dealer: 淨未平倉口數}}（TX）。"""
    D = ctx.d("tw_last")
    rows = _rows(ctx, "TaiwanFuturesInstitutionalInvestors", "TX", D - dt.timedelta(days=10), D + dt.timedelta(days=1))
    out = {}
    for r in rows:
        k = _INST.get(r["institutional_investors"])
        if k:
            out.setdefault(r["date"], {})[k] = r["long_open_interest_balance_volume"] - r["short_open_interest_balance_volume"]
    return out


def fut_inst(ctx):
    D = ctx.d("tw_last")
    by = fut_net_by_date(ctx)
    cur = by.get(iso(D))
    if not cur or len(cur) < 3:
        raise NotYet("FinMind 期貨法人尚無目標日")
    prev = by.get(ctx.cal["tw_prev"], {})
    return {k: {"net_oi": cur[k], "chg": (cur[k] - prev[k]) if k in prev else None} for k in ("foreign", "trust", "dealer")}, D


# ---- 期交所官網與 OpenAPI 都連不上時的備援（2027-01-01）。2026-12-03～12-31 的 20 個交易日逐日核對：
# 外資臺股期貨的成交口數、契約金額、淨未平倉，以及小台、微台的三大法人淨未平倉與全市場未平倉，和期交所全部相同。----
def _lots(r, k):
    x = r.get(k)
    if isinstance(x, bool) or not isinstance(x, (int, float)) or x != x or x < 0 or x != int(x):
        raise SourceError(f"FinMind {k} 不是非負整數")
    return int(x)


def _inst_day(ctx, D, code):
    """目標日三大法人各一列。缺一家當成還沒公布完；重複或身份不明就拒收。"""
    rows = _need(_rows(ctx, "TaiwanFuturesInstitutionalInvestors", code, D - dt.timedelta(days=10), D + dt.timedelta(days=1)), D, f"{code} 法人")
    who = [_INST.get(r["institutional_investors"]) for r in rows]
    if None in who or len(set(who)) != len(who) or any(r.get("futures_id") != code for r in rows):
        raise SourceError(f"FinMind {code} 法人列不合格")
    if len(who) < 3:
        raise NotYet(f"FinMind {code} 法人還沒到齊")
    return dict(zip(who, rows))


def _net(r):
    return _lots(r, "long_open_interest_balance_volume") - _lots(r, "short_open_interest_balance_volume")


def fut_flow(ctx):
    D = ctx.d("tw_last")
    r = _inst_day(ctx, D, "TX")["foreign"]
    out = {"buy_lots": _lots(r, "long_deal_volume"), "buy_k": _lots(r, "long_deal_amount"),
           "sell_lots": _lots(r, "short_deal_volume"), "sell_k": _lots(r, "short_deal_amount"), "net_oi": _net(r)}
    if not all(out[k] for k in ("buy_lots", "buy_k", "sell_lots", "sell_k")):
        raise NotYet("FinMind 外資臺股期貨成交還是 0")
    return out, D


def fut_retail(ctx):
    from .taifex import _RETAIL, retail_calc
    D = ctx.d("tw_last")
    prev = {}
    if ctx.series is not None:
        for r in ctx.series.rows("retail_daily"):
            if r["date"] < iso(D):
                prev = r
    out = {}
    for k, (_, code) in _RETAIL.items():
        net = sum(_net(r) for r in _inst_day(ctx, D, code).values())
        rows = _rows(ctx, "TaiwanFuturesDaily", code, D, D)
        pos = [r for r in rows if r["date"] == iso(D) and r.get("futures_id") == code
               and r["trading_session"] == "position" and "/" not in str(r["contract_date"])]
        if len({r["contract_date"] for r in pos}) != len(pos):
            raise SourceError(f"FinMind {code} 契約重複")
        oi = sum(_lots(r, "open_interest") for r in pos)
        if not oi:
            raise NotYet(f"FinMind {code} 尚無 {iso(D)} 未平倉")
        v = retail_calc(net, oi)
        old = num(prev.get(f"{k}_retail_pct")) if prev else None
        v["chg_pct"] = rnd(v["retail_pct"] - old, 2) if old is not None and v["retail_pct"] is not None else None
        out[k] = v
    return out, D


def large_traders(ctx):
    """大額交易人的 TX 全部月份（contract_type＝all）。要贊助金鑰。2026-11-20、11-25 與 12-24～12-31 共 7 個交易日和期交所全部相同。"""
    D = ctx.d("tw_last")
    rows = _need(_rows(ctx, "TaiwanFuturesOpenInterestLargeTraders", "TX", D - dt.timedelta(days=5), D + dt.timedelta(days=1)), D, "大額交易人")
    hit = [r for r in rows if r.get("futures_id") == "TX" and r.get("contract_type") == "all"]
    if len(hit) != 1:
        raise SourceError("FinMind 大額交易人的 TX 全部月份不是剛好一列")
    r = hit[0]
    f = lambda s: {f"top{n}_{b}": _lots(r, f"{b}_top{n}_{s}_open_interest") for n in (5, 10) for b in ("buy", "sell")}  # noqa: E731
    v = {"scope": "TX+MTX/4 全部月份", "all": f("trader"), "specific": f("specific"), "market_oi": _lots(r, "market_open_interest")}
    if not v["market_oi"]:
        raise NotYet("FinMind 大額交易人未平倉還是 0")
    return v, D


def opt_inst(ctx):
    D = ctx.d("tw_last")
    rows = _rows(ctx, "TaiwanOptionInstitutionalInvestors", "TXO", D - dt.timedelta(days=3), D + dt.timedelta(days=1))
    hit = {r["call_put"]: r for r in _need(rows, D, "選擇權法人") if r["institutional_investors"] == "外資"}
    if set(hit) != {"買權", "賣權"}:
        raise NotYet("FinMind 選擇權外資資料不完整")
    c, p = hit["買權"], hit["賣權"]
    f = lambda r: (r["long_open_interest_balance_volume"] - r["short_open_interest_balance_volume"],
                   r["long_open_interest_balance_amount"] - r["short_open_interest_balance_amount"])
    return {"foreign": {"call_net_oi": f(c)[0], "call_net_oi_amt_k": f(c)[1],
                        "put_net_oi": f(p)[0], "put_net_oi_amt_k": f(p)[1]}}, D


def _near(rows, d=None, days=None):
    """近月：到期月份 6 碼、不含「/」、成交量>0、且非當日結算之中最小者。"""
    from ..txo import expiry
    c = sorted({r["contract_date"] for r in rows if len(r["contract_date"]) == 6 and "/" not in r["contract_date"]
                and r["volume"] > 0 and (d is None or expiry(r["contract_date"], days) != d)})
    if not c:
        raise NotYet("無成交的近月契約")
    return [r for r in rows if r["contract_date"] == c[0]][0]


def _tx(ctx, d, session, with_final=False):
    rows = _rows(ctx, "TaiwanFuturesDaily", "TX", d - dt.timedelta(days=3), d + dt.timedelta(days=1))
    sess = [r for r in _need(rows, d, "TX") if r["trading_session"] == session]
    near = _near(sess, d, ctx.days)
    if not with_final:
        return near
    from ..txo import expiry
    fin = [r for r in sess if len(r["contract_date"]) == 6 and "/" not in r["contract_date"]
           and expiry(r["contract_date"], ctx.days) == d]
    return near, (fin[0] if fin else None)


def _final_price(x):
    """最後結算價只收有限的正數；字串先依數字格式解析，'-'、空白、0、非數字一律回 None（不讓整筆 tx_day 失敗）。"""
    if isinstance(x, bool):
        return None
    z = x if isinstance(x, (int, float)) else num(x)
    return float(z) if z is not None and math.isfinite(z) and z > 0 else None


def tx_day(ctx):
    D = ctx.d("tw_last")
    r, f = _tx(ctx, D, "position", with_final=True)
    tc = ctx.items.get("taiex", {}).get("v", {}).get("close")
    out = {"contract": r["contract_date"], "open": r["open"], "high": r["max"], "low": r["min"], "close": r["close"],
           "settle": r["settlement_price"], "chg": r["spread"], "volume": r["volume"], "oi": r["open_interest"],
           "basis": rnd(r["close"] - tc) if tc is not None else None}
    z = _final_price(f.get("settlement_price") if f is not None else None)
    if z is not None:   # 月結算日另記到期契約的最後結算價（#422）；格式異常就不記，近月欄位照常輸出
        out["final"] = {"contract": f["contract_date"], "settle": z}
    return out, D


def tx_night(ctx):
    """日成交有歸屬日的盤後列就用它；沒有（官方更新時間是 16:30，清晨不保證有）再用期貨快照。
    快照失敗不改變原本的結果：照樣是日成交那邊的尚未公布或錯誤。"""
    N = parse_date(ctx.cal["_night_trade"])
    try:
        r = _tx(ctx, N, "after_market")
        if parse_date(r["date"]) != N:        # 歸屬日以來源列的交易日期為準（DP-4）
            raise NotYet(f"FinMind 盤後列的交易日期 {r['date']} 不是歸屬日 {iso(N)}")
    except (NotYet, SourceError) as first:
        try:
            return _night_snapshot(ctx, N), N
        except Exception as e:  # noqa: BLE001
            why = str(e)[:80] if isinstance(e, (NotYet, SourceError)) else ""
            print(f"[夜盤快照] 不採用：{type(e).__name__} {why}", file=sys.stderr)
        raise first
    return {"trading_date": iso(N), "session": ctx.cal["_night_session"], "contract": r["contract_date"],
            "open": r["open"], "high": r["max"], "low": r["min"], "close": r["close"], "chg": r["spread"],
            "chg_pct": r["spread_per"], "volume": r["volume"]}, N


def _night_snapshot(ctx, N):
    """資料日 D 當晚 15:00 到隔天 05:00 的夜盤收盤，取自 FinMind 期貨快照（贊助會員，約 30 秒更新）。
    2027-01-02 核對：202701 的開高低收、漲跌、漲跌幅、成交量和期交所 futDataDown 七項全部相同，最後成交 05:00:00.023。
    近月最後成交要在 04:30～05:01 之間，而且本批次要在 05:05 之後開跑，才算收盤價。"""
    tw = dt.timezone(dt.timedelta(hours=8))
    D = parse_date(ctx.cal["_night_start"])
    end = dt.datetime.combine(D + dt.timedelta(days=1), dt.time(5))
    now = (ctx.now.astimezone(tw) if ctx.now.tzinfo else ctx.now).replace(tzinfo=None)
    if now < end + dt.timedelta(minutes=5):
        raise NotYet("夜盤還沒收盤")
    rows = []
    for r in ctx.http.finmind_futures_snapshot("TXF"):
        m = re.fullmatch(r"TXF([A-L])(\d)", str(r.get("futures_id")))      # TXFR1、TXFR2 是連續月代號，不收
        if not m:
            continue
        y = N.year - N.year % 10 + int(m.group(2))
        y += 10 if y < N.year else 0
        c = f"{y}{'ABCDEFGHIJKL'.index(m.group(1)) + 1:02d}"
        if expiry(c, ctx.days) >= N:                                     # 前一天剛結算的契約可能還留在快照裡
            rows.append({**r, "contract_date": c, "volume": _lots(r, "total_volume"), "_t": dt.datetime.fromisoformat(str(r["date"]))})
    if len({r["contract_date"] for r in rows}) != len(rows):
        raise SourceError("FinMind 期貨快照契約重複")
    r = _near(rows, N, ctx.days)          # 先認近月再看時間：日盤開盤後近月已有日盤成交，不能因此改拿遠月的夜盤價
    if not end - dt.timedelta(minutes=30) <= r["_t"] <= end + dt.timedelta(minutes=1):
        raise NotYet(f"快照近月最後成交 {r['_t']:%m/%d %H:%M}，不是夜盤收盤")
    o, h, lo, c, chg, pct = (r[k] for k in ("open", "high", "low", "close", "change_price", "change_rate"))
    if any(isinstance(x, bool) or not isinstance(x, (int, float)) or not math.isfinite(x) for x in (o, h, lo, c, chg, pct)) \
            or not 0 < lo <= min(o, c) <= max(o, c) <= h or not c - chg > 0 or abs(100 * chg / (c - chg) - pct) > 0.02:
        raise SourceError("FinMind 期貨快照價格不合理")
    return {"trading_date": iso(N), "session": ctx.cal["_night_session"], "contract": r["contract_date"], "open": o, "high": h,
            "low": lo, "close": c, "chg": chg, "chg_pct": pct, "volume": r["volume"], "_src": "FinMind:taiwan_futures_snapshot"}


def txo_rows(ctx):
    D = ctx.d("tw_last")
    rows = _rows(ctx, "TaiwanOptionDaily", "TXO", D, D)
    pos = [r for r in rows if r["trading_session"] == "position" and r["date"] == iso(D)]
    if not pos:
        raise NotYet("FinMind 選擇權逐履約價尚無目標日")
    return [(r["contract_date"], r["call_put"], r["strike_price"], r["open_interest"]) for r in pos]


def opt_chain(ctx, d):
    """期交所 optDataDown 拿不到時的逐履約價列，欄位同 taifex.opt_chain；到期日由規則加交易日曆推算。"""
    rows = _rows(ctx, "TaiwanOptionDaily", "TXO", d, d)
    out = []
    for r in rows:
        if r["trading_session"] != "position" or r["date"] != iso(d):
            continue
        c, settle = str(r["contract_date"]).strip(), r.get("settlement_price")
        if r.get("option_id") != "TXO" or r["call_put"] not in ("call", "put") or (settle is not None and num(settle) is None):
            raise SourceError("FinMind 選擇權逐履約價列不合格")
        out.append({"contract": c, "cp": r["call_put"], "strike": num(r["strike_price"]), "settle": settle,
                    "oi": _lots(r, "open_interest"), "exp": expiry(c, ctx.days)})
    if len({(x["contract"], x["cp"], x["strike"]) for x in out}) != len(out):
        raise SourceError("FinMind 選擇權逐履約價重複")
    if not any(x["settle"] for x in out):
        raise NotYet(f"FinMind 選擇權尚無 {iso(d)}（或結算價未公布）")
    return out


def opt_inst_range(ctx, d0, d1):
    """三大法人買賣權分計，欄位同 taifex.opt_inst_range。"""
    cp, out = {"買權": "call", "賣權": "put"}, []
    for r in _rows(ctx, "TaiwanOptionInstitutionalInvestors", "TXO", d0, d1):
        if not iso(d0) <= r["date"] <= iso(d1):
            continue
        if r.get("option_id") != "TXO" or r["call_put"] not in cp or r["institutional_investors"] not in _INST:
            raise SourceError("FinMind 選擇權法人列不合格")
        out.append({"date": r["date"], "cp": cp[r["call_put"]], "who": _INST[r["institutional_investors"]],
                    "buy": _lots(r, "long_deal_volume"), "sell": _lots(r, "short_deal_volume"),
                    "long_oi": _lots(r, "long_open_interest_balance_volume"), "short_oi": _lots(r, "short_open_interest_balance_volume")})
    if len({(x["date"], x["cp"], x["who"]) for x in out}) != len(out):
        raise SourceError("FinMind 選擇權法人列重複")
    if not any(x["date"] == iso(d1) for x in out):
        raise NotYet(f"FinMind 選擇權法人尚無 {iso(d1)}")
    return out


def usd_twd(ctx):
    D = ctx.d("tw_last")
    ctx.not_before(D, "16:30", "FinMind 匯率")   # 與臺銀來源同一門檻：讀穿、強制重抓也不收盤中數值
    rows = _rows(ctx, "TaiwanExchangeRate", "USD", D - dt.timedelta(days=5), D + dt.timedelta(days=1))
    r = _need(rows, D, "匯率")[0]
    return {"spot_buy": r["spot_buy"], "spot_sell": r["spot_sell"], "mid": rnd((r["spot_buy"] + r["spot_sell"]) / 2)}, D


def vix(ctx):
    """台指 VIX 的 FinMind 備援（TaiwanOptionVix，要 Sponsor 權杖；#23 第 6 項 DP-5，2026-12-15 註冊）。
    資料是盤中每 15 秒一筆（date、time、vix）；收盤取資料日 13:45:00 那一筆。2026-11-05～12-14 共 28 個交易日
    和期交所官方月檔的收盤逐日核對，全部相同。官方的「收盤前 1 分鐘平均」用 15 秒資料重算不出相同的值（差到 0.1），
    所以 close_1min_avg 留空，不拿近似值充數。13:45:00 那一筆還沒出現就 NotYet。"""
    D = ctx.d("tw_last")
    rows = _rows(ctx, "TaiwanOptionVix", None, D - dt.timedelta(days=14), D + dt.timedelta(days=1))
    close = {}
    for r in rows:
        if str(r.get("time", "")).startswith("13:45:00") and r.get("date"):
            v = num(r.get("vix"))
            if v is not None:
                close[str(r["date"])[:10]] = v
    if iso(D) not in close:
        raise NotYet(f"FinMind 台指 VIX 尚無 {iso(D)} 13:45 收盤")
    # 漲跌只對交易日曆上的前一個交易日；那天沒有 13:45 收盤就留空，不拿更早的日子充數（2026-12-15 覆核 #44 指正 1）
    P = ctx.d("tw_prev") if ctx.cal.get("tw_prev") else max((d for d in ctx.days if d < D), default=None)
    chg = rnd(close[iso(D)] - close[iso(P)]) if P is not None and iso(P) in close else None
    return {"close": close[iso(D)], "close_1min_avg": None, "chg": chg}, D


# ---- 美股 ----
def _us_asof(ctx, latest: str) -> dt.date:
    """最新一筆日期 ≥ 預期日才算到；若已過預期日 05:00 起算 10 小時仍沒有，視為美國休市、採最新一筆。"""
    X, L = ctx.d("us_last"), parse_date(latest)
    if L >= X:
        return L
    from ..calendar import TZ
    deadline = dt.datetime.combine(X + dt.timedelta(days=1), dt.time(15, 0), TZ)
    if ctx.now >= deadline:
        return L
    raise NotYet(f"美股尚無 {iso(X)}")


def _us_series(ctx, sid):
    X = ctx.d("us_last")
    rows = _sorted(_rows(ctx, "USStockPrice", sid, X - dt.timedelta(days=14), X + dt.timedelta(days=2)))
    if len(rows) < 2:
        raise NotYet(f"美股 {sid} 資料不足")
    return rows


def _us_deadline(ctx):
    """美股資料日 X 的等待期限：隔天台灣 15:00（和 _us_asof 的休市判斷同一條線）。"""
    from ..calendar import TZ
    return dt.datetime.combine(ctx.d("us_last") + dt.timedelta(days=1), dt.time(15, 0), TZ)


def _us_pack(ctx, ids):
    """同組美股（四個指數或五檔個股）。同一組走同一份交易所日曆，日期不一致只可能是來源延遲（#23 第 2 項，DP-3）：
    期限前（美股資料日隔天台灣 15:00）只要有代號落後或資料不足，整組 NotYet、等下一個時段；
    過了期限，日期等於整組最新日的代號照出，落後與資料不足的代號拿掉並列 _missing_ids（resolve 移到項目層的 missing_ids）。
    每個代號記自己的日期（date）。原本拿第一個代號的日期當整組資料日，其他代號日期不同也照樣標 ok。"""
    past = ctx.now >= _us_deadline(ctx)
    got, missing = {}, []
    for sid in ids:
        try:
            got[sid] = _us_series(ctx, sid)
        except NotYet:
            if not past:
                raise
            missing.append(sid)
    if not got:
        raise NotYet("美股整組都沒有資料")
    latest = max(parse_date(r[-1]["date"]) for r in got.values())
    asof = _us_asof(ctx, iso(latest))              # 最新日仍早於預期日：期限前 NotYet，期限後視為美國休市
    lag = [sid for sid, r in got.items() if parse_date(r[-1]["date"]) != latest]
    if lag and not past:
        raise NotYet(f"美股同組日期不一致：{'、'.join(lag)} 尚未更新到 {iso(latest)}")
    out = {}
    for sid in ids:
        if sid not in got or sid in lag:
            continue
        a, b = got[sid][-1], got[sid][-2]
        out[sid] = {"close": a["Close"], "chg_pct": rnd((a["Close"] / b["Close"] - 1) * 100), "date": iso(parse_date(a["date"]))}
    miss = [sid for sid in ids if sid in missing or sid in lag]
    if miss:
        out["_missing_ids"] = miss
    return out, asof


def us_index(ctx):
    return _us_pack(ctx, ["^GSPC", "^IXIC", "^DJI", "^SOX"])


def us_stock(ctx):
    return _us_pack(ctx, ["NVDA", "TSM", "AMD", "AVGO", "MU"])


def us_vix(ctx):
    rows = _us_series(ctx, "^VIX")
    L = _us_asof(ctx, rows[-1]["date"])
    return {"close": rows[-1]["Close"], "chg": rnd(rows[-1]["Close"] - rows[-2]["Close"])}, L


def us_yield(ctx):
    X = ctx.d("us_last")
    got = {}
    for key, name in (("y10", "United States 10-Year"), ("y2", "United States 2-Year")):
        rows = _sorted(_rows(ctx, "GovernmentBondsYield", name, X - dt.timedelta(days=14), X + dt.timedelta(days=2)))
        if len(rows) < 2:
            raise NotYet(f"{name} 資料不足")
        got[key] = rows
    L = _us_asof(ctx, got["y10"][-1]["date"])
    out = {}
    for k, rows in got.items():
        if rows[-1]["date"] != got["y10"][-1]["date"]:
            raise NotYet("10 年與 2 年殖利率日期不一致")
        out[k] = rows[-1]["value"]
        out[f"{k}_chg_bp"] = rnd((rows[-1]["value"] - rows[-2]["value"]) * 100, 1)
    return out, L
