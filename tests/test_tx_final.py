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
