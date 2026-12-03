"""芝加哥選擇權交易所（Cboe）官方 VIX 每日歷史檔（VIX_History.csv：DATE,OPEN,HIGH,LOW,CLOSE，日期 MM/DD/YYYY，舊到新）。

網址直接用 cdn-api.cboe.com：cdn.cboe.com 會 307 轉到這裡，資料池的傳輸模組不跟隨跨網域轉址（2026-12-03 實測）。
檔案約 0.5 MB，只取最後幾列。尚未更新到目標日就回 NotYet，由 FinMind 備援或下個時段再試。
"""
from __future__ import annotations
import datetime as dt
from ..util import NotYet, SourceError, num, rnd, iso
from .finmind import _us_asof

URL = "https://cdn-api.cboe.com/api/global/us_indices/daily_prices/VIX_History.csv"


def parse(raw: bytes) -> list:
    """→ [(日期, 收盤)]，舊到新，只留最後 15 列。"""
    lines = raw.decode("utf-8-sig", "ignore").splitlines()
    if not lines:
        raise SourceError("Cboe VIX 檔是空的")
    head = [h.strip().upper() for h in lines[0].split(",")]
    try:
        i_d, i_c = head.index("DATE"), head.index("CLOSE")
    except ValueError:
        raise SourceError("Cboe VIX 檔欄位改變") from None
    out = []
    for ln in lines[1:][-15:]:
        p = ln.split(",")
        if len(p) <= max(i_d, i_c):
            continue
        try:
            d = dt.datetime.strptime(p[i_d].strip(), "%m/%d/%Y").date()
        except ValueError:
            continue
        c = num(p[i_c])
        if c is not None:
            out.append((d, c))
    return sorted(out)


def us_vix(ctx):
    X = ctx.d("us_last")
    rows = [r for r in parse(ctx.cached(("cboe", "vix"), lambda: ctx.http.bytes(URL))) if r[0] <= X]
    if len(rows) < 2:
        raise NotYet("Cboe VIX 資料不足")
    L = _us_asof(ctx, iso(rows[-1][0]))
    return {"close": rnd(rows[-1][1]), "chg": rnd(rows[-1][1] - rows[-2][1])}, L
