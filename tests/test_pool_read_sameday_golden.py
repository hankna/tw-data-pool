"""覆核 #36 指正 5：當日執行的完整輸出（items、derived、health、read、結束碼）和 DP-2 之前的讀取程式逐字相同。

標準答案由 c03b311 的 tools/pool_read.py 在 tests/sameday_scenarios.py 的情境產生；涵蓋全部命中（三個 profile）、
讀穿、過期、過期且不讀穿、allow_prev 與健康警示、當天修訂過（digest 帶 prior）。這些情境都沒有資料年齡為負的快照，
也沒有夜盤 no_session；那兩種情形另有各自的測試。"""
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
    assert all("prior" not in e for e in got["out"]["items"].values())       # 修訂前版本不得帶出（覆核 #47 指正 5）
    for e in got["out"]["items"].values():      # 標準答案產生後才加的欄位：讀穿的值帶取得時間，其餘照舊逐字相同
        if e.get("via") == "direct":
            assert e.pop("available_at")
    for k in ("fut_flow", "fut_retail", "large_traders", "opt_struct"):        # 2027-01-01 起多一個 FinMind 備援：兩邊都失敗時錯誤清單多一行，其餘逐字相同
        e = got["out"]["items"].get(k) or {}
        if "notes" in e:
            e["notes"] = [n for n in e["notes"] if not n.startswith("FinMind：")]
    assert got == exp
