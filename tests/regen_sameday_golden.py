"""重產 tests/golden/pool_read_sameday/（不是測試，手動執行）。

標準答案一律用 DP-2 之前的讀取程式產生，資料池其他程式（來源、目錄）用現行版本，所以比對的只有讀取程式本身：
  git show c03b311:tools/pool_read.py > /tmp/pool_read_old.py
  python3 tests/regen_sameday_golden.py /tmp/pool_read_old.py
來源或目錄改變（例如 2026-12-15 DP-5 註冊台指 VIX 的 FinMind 備援，讀穿失敗的 notes 多一筆）時重產；
讀取程式自己的改變不得靠重產過關。"""
import importlib.util
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def main(old_path: str):
    spec = importlib.util.spec_from_file_location("pool_read_old", old_path)
    old = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(old)
    from pool.sources import twse
    twse.SLEEP = 0
    from tests import sameday_scenarios as sc
    out = ROOT / "tests" / "golden" / "pool_read_sameday"
    out.mkdir(parents=True, exist_ok=True)
    for n in sc.SCENARIOS:
        r = sc.run_one(old, n, strip_prior=True)
        (out / f"{n}.json").write_text(json.dumps(r, ensure_ascii=False, indent=1, sort_keys=True) + "\n", "utf-8")


if __name__ == "__main__":
    main(sys.argv[1])
