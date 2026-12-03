"""美國財政部每日公債面額殖利率曲線（Daily Treasury Par Yield Curve Rates，官方一手）。

年度 CSV：.../daily-treasury-rate-archives/par-yield-curve-rates-{年}.csv，欄名含 "Date"、"2 Yr"、"10 Yr"，
日期 MM/DD/YYYY、新的在前。財政部以紐約聯邦準備銀行約 15:30（美東）取得的報價計算，當天傍晚公布：
2026-12-02 的數字在台灣時間 12-03 04:56 上線（2026-12-03 實測）。FinMind 的 GovernmentBondsYield 要晚一到兩天。
財政部 2026-11 底改過網址（舊的 pages/xml 與 daily-treasury-rates.csv 都回 404）；再改時這裡會回報來源失敗，
由 FinMind 備援，不影響其他項目。
口徑：這是固定期限殖利率（CMT），和報價網站的指標券成交殖利率通常差幾個基點；漲跌 bp 一律用同一來源的前一筆算。
"""
from __future__ import annotations
import csv
import datetime as dt
import io
from ..util import NotYet, SourceError, num, rnd, iso
from .finmind import _us_asof

URL = ("https://home.treasury.gov/resource-center/data-chart-center/interest-rates/"
       "daily-treasury-rate-archives/par-yield-curve-rates-{y}.csv")


def parse(raw: bytes) -> list:
    """年度 CSV → [(日期, 10 年, 2 年)]，舊到新。欄名找不到就視為格式改變。"""
    rows = list(csv.reader(io.StringIO(raw.decode("utf-8-sig", "ignore"))))
    if not rows:
        raise SourceError("財政部殖利率檔是空的")
    head = [h.strip() for h in rows[0]]
    try:
        i_d, i_2, i_10 = head.index("Date"), head.index("2 Yr"), head.index("10 Yr")
    except ValueError:
        raise SourceError("財政部殖利率檔欄位改變") from None
    out = []
    for r in rows[1:]:
        if len(r) <= max(i_d, i_2, i_10):
            continue
        try:
            d = dt.datetime.strptime(r[i_d].strip(), "%m/%d/%Y").date()
        except ValueError:
            continue
        y10, y2 = num(r[i_10]), num(r[i_2])
        if y10 is not None and y2 is not None:
            out.append((d, y10, y2))
    return sorted(out)


def _year(ctx, y: int) -> list:
    return parse(ctx.cached(("ust", y), lambda: ctx.http.bytes(URL.format(y=y))))


def us_yield(ctx):
    X = ctx.d("us_last")
    rows = [r for r in _year(ctx, X.year) if r[0] <= X]
    if len(rows) < 2:      # 年初第一、二個交易日：前一筆在去年的檔
        rows = [r for r in _year(ctx, X.year - 1) if r[0] <= X] + rows
    if len(rows) < 2:
        raise NotYet("財政部殖利率資料不足")
    L = _us_asof(ctx, iso(rows[-1][0]))
    a, b = rows[-1], rows[-2]
    return {"y10": a[1], "y10_chg_bp": rnd((a[1] - b[1]) * 100, 1),
            "y2": a[2], "y2_chg_bp": rnd((a[2] - b[2]) * 100, 1)}, L
