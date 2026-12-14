"""寫入前檢核：不過就不寫，該來源視為失敗。"""
from __future__ import annotations
import math
from .util import SourceError


def _walk(v, path=""):
    if isinstance(v, dict):
        for k, x in v.items():
            yield from _walk(x, f"{path}.{k}" if path else k)
    elif isinstance(v, (list, tuple)):
        for i, x in enumerate(v):
            yield from _walk(x, f"{path}[{i}]")
    else:
        yield path, v


def _real(x) -> bool:
    """實數且有限：整數直接比較（不呼叫 math.isfinite，超大整數會 OverflowError）；浮點數才檢查 NaN 與無限大；布林不算。"""
    if isinstance(x, bool):
        return False
    if isinstance(x, int):
        return True
    return isinstance(x, float) and math.isfinite(x)


def _check_ohlc(v: dict, hi: float) -> None:
    """加權指數開高低收一致：low ≤ min(open, close)、high ≥ max(open, close)，且 high ≥ low。
    TWSE 備援來源抓不到開高低時是 None，缺的欄位不檢查；有值卻不是正的有限實數就拒收。"""
    got = {}
    for k in ("open", "high", "low"):
        x = v.get(k)
        if x is None:
            continue
        if not (_real(x) and 0 < x <= hi):
            raise SourceError(f"加權 {k} {x!r} 不是合理範圍內的正有限數")
        got[k] = x
    c = v["close"]
    for k in ("open", "close"):
        x = c if k == "close" else got.get("open")
        if x is None:
            continue
        if "low" in got and got["low"] > x:
            raise SourceError(f"加權最低 {got['low']} 高於{'收盤' if k == 'close' else '開盤'} {x}")
        if "high" in got and got["high"] < x:
            raise SourceError(f"加權最高 {got['high']} 低於{'收盤' if k == 'close' else '開盤'} {x}")
    if "high" in got and "low" in got and got["high"] < got["low"]:
        raise SourceError(f"加權最高 {got['high']} 低於最低 {got['low']}")


def check(name: str, v: dict, cfg: dict) -> None:
    if name == "sector_idx" and "tsmc" in v:      # 選填的台積電獨立驗證：三個欄位任一無效，移除整個 tsmc，保留五個必填指數
        t = v["tsmc"]
        v_ok = isinstance(t, dict) and all(_real(t.get(k)) for k in ("close", "chg", "chg_pct")) \
            and 0 < t["close"] < 1e6 and abs(t["chg_pct"]) <= 10.5
        if not v_ok:
            v.pop("tsmc", None)
    for p, x in _walk(v):
        if isinstance(x, float) and (math.isnan(x) or math.isinf(x)):
            raise SourceError(f"{name}.{p} 非有限數")
    rule = cfg.get("valid") or {}
    if name == "taiex":
        lo, hi = rule["close"]
        if not lo <= v["close"] <= hi:
            raise SourceError(f"加權收盤 {v['close']} 超出合理範圍")
        if abs(v["chg_pct"]) > rule["abs_chg_pct_max"]:
            raise SourceError(f"加權漲跌幅 {v['chg_pct']}% 超過 {rule['abs_chg_pct_max']}%")
        if v["turnover_bn"] < rule["turnover_bn_min"]:
            raise SourceError("加權成交金額過小")
        _check_ohlc(v, hi)
    if name == "sector_idx":
        for k, x in v.items():
            if k == "tsmc":
                continue
            if not x["close"] > 0 or abs(x["chg_pct"]) > 10.5:
                raise SourceError(f"類股指數 {k} 數值異常")
    if name == "inst_spot":
        if abs(v["foreign_bn"] + v["trust_bn"] + v["dealer_bn"] - v["total_bn"]) > 0.02:
            raise SourceError("三大法人分項加總不等於合計")
    nonneg = {
        "tx_day": ["oi", "volume"], "tx_night": ["volume"],
        "pc_ratio": ["put_oi", "call_oi"],
        "large_traders": ["market_oi"],
    }.get(name, [])
    for k in nonneg:
        if v.get(k) is not None and v[k] < 0:
            raise SourceError(f"{name}.{k} 為負數")
    if name in ("vix", "us_vix"):            # 必填：收盤要是正的實數（#23 第 3 項：原本 close=None 仍標 ok）
        if not (_real(v.get("close")) and v["close"] > 0):
            raise SourceError(f"{name}.close 缺值或不是正數")
    if name == "pc_ratio":                   # 必填：比率與買賣權未平倉（原本空白仍標 ok）
        for k in ("oi_pct", "put_oi", "call_oi"):
            if not _real(v.get(k)):
                raise SourceError(f"pc_ratio.{k} 缺值")
    if name == "txo_oi":
        s = v["oi_sum_excl_expiring"]
        if s["call"] < 0 or s["put"] < 0 or not v.get("monthly"):
            raise SourceError("選擇權未平倉彙總異常")
    if name == "opt_struct":
        o, m = v["oi"], (v["vol"] or {}).get("month")
        if o["call_oi"] <= 0 or o["put_oi"] <= 0:
            raise SourceError("選擇權未平倉合計異常")
        if not m or not 3 <= m["iv_atm"] <= 400:
            raise SourceError("月選價平隱含波動率缺漏或超出合理範圍")
