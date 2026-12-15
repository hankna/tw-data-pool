"""覆核 #36 指正 5：當日執行的完整輸出（items、derived、health、read、結束碼）和 DP-2 之前的讀取程式逐字相同。

標準答案由 c03b311 的 tools/pool_read.py 在 tests/sameday_scenarios.py 的情境產生；涵蓋全部命中、讀穿、過期、
過期且不讀穿、allow_prev 與健康警示。現行程式只多兩個經核准的差異，都不在這些情境裡：資料年齡為負的 latest 拒用、
夜盤 no_session。"""
import json
from pathlib import Path

import pytest

from tests import sameday_scenarios as sc
from tests.test_more import pool_read

GOLD = Path(__file__).parent / "golden" / "pool_read_sameday"


@pytest.mark.parametrize("name", sorted(sc.SCENARIOS))
def test_same_day_output_identical_to_pre_dp2(name):
    exp = json.loads((GOLD / f"{name}.json").read_text("utf-8"))
    got = json.loads(json.dumps(sc.run_one(pool_read, name), ensure_ascii=False, sort_keys=True))
    assert got == exp
