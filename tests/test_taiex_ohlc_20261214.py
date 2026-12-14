"""加權指數開高低收一致性檢查（2026-12-14，tw-index-forecast 判定語意表第三節第 2 點的後續）。"""
import pytest

from pool import validate
from pool.util import SourceError

CFG = {"valid": {"close": [5000, 100000], "abs_chg_pct_max": 10.5, "turnover_bn_min": 100}}


def _v(**kw):
    v = {"open": 37000.0, "high": 37500.0, "low": 36800.0, "close": 37200.0,
         "chg": 100.0, "chg_pct": 0.27, "turnover_bn": 4000.0}
    v.update(kw)
    return v


def test_consistent_ok():
    validate.check("taiex", _v(), CFG)


def test_equal_edges_ok():
    """最高等於收盤、最低等於開盤都算一致。"""
    validate.check("taiex", _v(high=37200.0, low=37000.0), CFG)
    validate.check("taiex", _v(open=37200.0, high=37200.0, low=37200.0), CFG)


def test_missing_ohlc_ok():
    """TWSE 備援抓不到開高低時是 None，不擋。"""
    validate.check("taiex", _v(open=None, high=None, low=None), CFG)
    validate.check("taiex", _v(open=None, high=37500.0, low=None), CFG)


@pytest.mark.parametrize("kw", [
    {"low": 37300.0},                       # 最低高於收盤
    {"low": 37100.0, "open": 36900.0},      # 最低高於開盤
    {"high": 37100.0},                      # 最高低於收盤
    {"high": 36950.0, "open": 37000.0, "close": 36900.0, "low": 36800.0},  # 最高低於開盤
    {"high": 36000.0, "low": 36100.0, "close": 36050.0, "open": 36050.0},  # 最高低於最低
])
def test_inconsistent_rejected(kw):
    with pytest.raises(SourceError):
        validate.check("taiex", _v(**kw), CFG)


@pytest.mark.parametrize("bad", [0, -1.0, True, "37500", float("inf"), float("nan"), 10 ** 400])
def test_bad_ohlc_value_rejected(bad):
    for k in ("open", "high", "low"):
        with pytest.raises((SourceError, OverflowError)) as ei:
            validate.check("taiex", _v(**{k: bad}), CFG)
        assert not isinstance(ei.value, OverflowError)


def test_only_taiex_affected():
    """其他項目不受影響。"""
    validate.check("vix", {"close": 18.5, "close_1min_avg": 18.4, "chg": 0.3}, {})
