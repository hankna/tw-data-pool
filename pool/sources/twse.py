"""證交所（rwd 端點）解析。偶爾回空字串或「沒有符合條件的資料」，重打即成功。"""
from __future__ import annotations
import re
import time
from ..util import NotYet, SourceError, num, rnd, ymd, iso

SLEEP = 2
BASE = "https://www.twse.com.tw/rwd/zh/"


def _get(ctx, path, params, tries=3):
    last = None
    for i in range(tries):
        try:
            j = ctx.http.json(BASE + path, params)
            if isinstance(j, dict) and j.get("stat") not in (None, "OK"):
                raise NotYet(f"證交所 {path}：{j.get('stat')}")
            return j
        except NotYet:
            raise
        except SourceError as e:
            last = e
            time.sleep(SLEEP)
    raise SourceError(f"證交所 {path} 失敗：{last}")


def _day(ctx, path, params, D):
    j = _get(ctx, path, {**params, "response": "json"})
    if str(j.get("date")) != ymd(D):
        raise NotYet(f"證交所 {path} 資料日 {j.get('date')} ≠ {iso(D)}")
    return j


def taiex(ctx):
    D = ctx.d("tw_last")
    j = _day(ctx, "afterTrading/MI_INDEX", {"date": ymd(D), "type": "IND"}, D)
    row = None
    for t in j.get("tables", []):
        for r in t.get("data", []):
            if r and r[0] == "發行量加權股價指數":
                row = r
    if not row:
        raise SourceError("MI_INDEX 找不到加權指數列")
    close, pts, pct = num(row[1]), num(row[3]), num(row[4])
    sign = -1 if "-" in str(row[2]) else 1
    chg, chg_pct = sign * pts, sign * abs(pct)
    # 成交金額：FMTQIK（元）
    f = _get(ctx, "afterTrading/FMTQIK", {"date": ymd(D), "response": "json"})
    roc = f"{D.year - 1911}/{D.month:02d}/{D.day:02d}"
    hit = [r for r in f.get("data", []) if r[0] == roc]
    if not hit:
        raise NotYet("FMTQIK 尚無目標日")
    turnover = rnd(num(hit[0][2]) / 1e8)
    o = h = l = None
    try:   # 開高低：既有程式已在用的 MI_5MINS_HIST（月檔）
        m = _get(ctx, "TAIEX/MI_5MINS_HIST", {"date": f"{D.year}{D.month:02d}01", "response": "json"})
        for r in m.get("data", []):
            if r[0] == roc:
                o, h, l = num(r[1]), num(r[2]), num(r[3])
    except (SourceError, NotYet):
        pass
    return {"open": o, "high": h, "low": l, "close": close, "chg": chg, "chg_pct": chg_pct, "turnover_bn": turnover}, D


def inst_spot(ctx):
    D = ctx.d("tw_last")
    j = _day(ctx, "fund/BFI82U", {"type": "day", "dayDate": ymd(D)}, D)
    d = {r[0]: num(r[3]) / 1e8 for r in j["data"]}
    try:
        foreign = d["外資及陸資(不含外資自營商)"] + d.get("外資自營商", 0.0)
        ds, dh = d["自營商(自行買賣)"], d["自營商(避險)"]
        return {"foreign_bn": rnd(foreign), "trust_bn": rnd(d["投信"]), "dealer_bn": rnd(ds + dh),
                "dealer_self_bn": rnd(ds), "dealer_hedge_bn": rnd(dh), "total_bn": rnd(d["合計"])}, D
    except KeyError as e:
        raise SourceError(f"BFI82U 缺列 {e}") from None


def margin(ctx):
    D = ctx.d("tw_last")
    j = _day(ctx, "marginTrading/MI_MARGN", {"date": ymd(D), "selectType": "MS"}, D)
    rows = {r[0]: r for r in j["tables"][0]["data"]}
    money, short = rows["融資金額(仟元)"], rows["融券(交易單位)"]
    today, prev = num(money[5]), num(money[4])   # 仟元 → ÷1e5 得億元
    return {"balance_bn": rnd(today / 1e5), "chg_bn": rnd((today - prev) / 1e5),
            "short_balance": int(num(short[5])), "short_chg": int(num(short[5]) - num(short[4]))}, D


SECTOR_ROWS = {   # MI_INDEX（type=IND）價格指數表的列名 → 欄位前綴
    "金融保險類指數": "fin", "電子工業類指數": "elec", "未含金融電子指數": "xfe",
    "未含金融指數": "xf", "未含電子指數": "xe",
}


def sector_idx(ctx):
    """類股與排除型指數（金融、電子、未含金融電子、未含金融、未含電子）收盤與漲跌幅。
    與 taiex() 同一份 MI_INDEX 回應，列名完全相符才採用（報酬指數表的列名帶「報酬」，不會誤中）。"""
    D = ctx.d("tw_last")
    j = _day(ctx, "afterTrading/MI_INDEX", {"date": ymd(D), "type": "IND"}, D)
    got = {}
    for t in j.get("tables", []):
        for r in t.get("data", []):
            k = SECTOR_ROWS.get(r[0]) if r else None
            if k and k not in got:
                mark = re.sub(r"<[^>]*>", "", str(r[2])).strip()    # 方向欄是 HTML，只看去掉標籤後的符號，樣式名裡的連字號不算（Codex 稽核 2026-12-09）
                c, chg, pct = num(r[1]), num(r[3]), num(r[4])
                if None in (c, chg, pct) or mark not in ("+", "-", "", "X"):
                    raise SourceError(f"MI_INDEX 「{r[0]}」數值或漲跌符號不合格式（{mark!r}）")
                if mark in ("+", "-"):                               # 有方向符號：數值欄是絕對值，照符號定正負
                    sign = -1 if mark == "-" else 1
                    got[k] = {"close": c, "chg": sign * abs(chg), "chg_pct": sign * abs(pct)}
                else:                                                # 空白或 X（不比價）：數值照來源原樣，不強迫成正（Codex 複核 2026-12-09）
                    got[k] = {"close": c, "chg": chg, "chg_pct": pct}
    miss = [n for n, k in SECTOR_ROWS.items() if k not in got]
    if miss:
        raise SourceError("MI_INDEX 找不到指數列：" + "、".join(miss))
    t = _tsmc(ctx, D)         # 台積電收盤與漲跌：補充項，取不到只是少這一欄，不讓整個項目失敗
    if t:
        got["tsmc"] = t
    return got, D


def _tsmc(ctx, D):
    try:
        j = _get(ctx, "afterTrading/STOCK_DAY", {"date": ymd(D), "stockNo": "2330", "response": "json"})
    except (SourceError, NotYet):
        return None
    roc = f"{D.year - 1911}/{D.month:02d}/{D.day:02d}"
    data = j.get("data") if isinstance(j, dict) else None
    if not isinstance(data, list):          # data: null 或格式改版：只是少這一欄，不連累五個類股指數
        return None
    for r in data:
        if isinstance(r, (list, tuple)) and r and r[0] == roc and len(r) > 7:
            close, chg = num(r[6]), num(str(r[7]).replace("+", "").replace(" ", ""))
            if close and chg is not None and close - chg > 0:
                return {"close": close, "chg": chg, "chg_pct": rnd(chg / (close - chg) * 100)}
    return None
