"""櫃買中心 openapi 解析與櫃買漲跌幅檢核。"""
from __future__ import annotations
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from ..util import NotYet, SourceError, num, ymd, iso


def _decimal(x):
    if isinstance(x, bool) or x is None:
        raise SourceError("櫃買指數數值無效")
    try:
        v = Decimal(str(x))
    except (InvalidOperation, ValueError):
        raise SourceError("櫃買指數數值無效") from None
    if not v.is_finite():
        raise SourceError("櫃買指數數值無效")
    return v


def change_pct(close, spread, prev=None):
    """漲跌為零須有前一交易日收盤；有前收就核對非零漲跌。
    以十進位計算；小於 0.005% 的非零變動保留足夠精度，避免被當成平盤。
    """
    c, s = _decimal(close), _decimal(spread)
    if c <= 0:
        raise SourceError("櫃買收盤不是正數")
    if prev is None:
        if s == 0:
            raise NotYet("櫃買漲跌為 0，且沒有前一交易日收盤可核對")
        p = c - s
    else:
        p = _decimal(prev)
        if s != 0 and c - p != s:
            raise SourceError("櫃買漲跌點數與前一交易日收盤不符")
    if p <= 0:
        raise SourceError("櫃買前一交易日收盤不是正數")
    pct = (c - p) / p * 100
    rounded = pct.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    if not rounded and pct:
        rounded = pct.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP) or pct
    return float(rounded) if rounded else 0.0


def tpex(ctx):
    D = ctx.d("tw_last")
    rows = ctx.http.json("https://www.tpex.org.tw/openapi/v1/tpex_index")
    hit = [r for r in rows if r.get("Date") == ymd(D)]
    if not hit:
        raise NotYet(f"櫃買指數尚無 {iso(D)}")
    close, chg = num(hit[0]["Close"]), num(hit[0]["Change"])
    prevday = ctx.cal.get("tw_prev")
    prev = next((num(r["Close"]) for r in rows if prevday and r.get("Date") == prevday.replace("-", "")), None)
    return {"close": close, "chg_pct": change_pct(close, chg, prev)}, D
