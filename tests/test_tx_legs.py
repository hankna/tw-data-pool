"""H6 正式資料：大台多空分開口數、已確認的調整結算日。樣本是期交所 2026-12-30 14:16 的真實回應（當日未平倉尚未公布，欄位是 0）。"""
import datetime as dt
from pathlib import Path

import pytest

from pool import tx_legs as T
from pool.store import Store
from pool.util import SourceError

FX = Path(__file__).parent / "fixtures" / "tx_legs"
LEGS = (FX / "taifex_futContractsDateDown_20261228_30.csv").read_bytes()
FSP = (FX / "taifex_futIndxFSP_202401_202612.html").read_bytes()
OI = [("2026-12-28", -98632, 98317, -3340), ("2026-12-29", -101994, 101311, -4364)]
D = dt.date(2026, 12, 29)


class Fake:
    def __init__(self, legs=LEGS, fsp=FSP):
        self.body, self.calls = {T.LEGS_URL: legs, T.SETTLE_URL: fsp}, []

    def bytes(self, url, params=None, post=None, headers=None, body=None):
        self.calls.append((url, post))
        x = self.body[url]
        if isinstance(x, Exception):
            raise x
        return x


def make(tmp_path, oi=OI):
    st = Store(tmp_path)
    st.upsert("fut_oi", [dict(zip(("date", "foreign_net_oi", "trust_net_oi", "dealer_net_oi"), r)) for r in oi])
    return st


def legs(st):
    return {(r["date"], r["identity"]): (r["contract"], int(r["long_oi"]), int(r["short_oi"])) for r in st.rows("tx_inst_oi")}


def test_real_values_and_bounded_refetch(tmp_path):
    st, http = make(tmp_path), Fake()
    assert T.ensure(http, st, D) == []
    got = legs(st)
    assert len(got) == 6
    assert got["2026-12-28", "foreign"] == ("TX", 6590, 105222) and got["2026-12-28", "trust"] == ("TX", 102145, 3828)
    assert got["2026-12-29", "foreign"] == ("TX", 5134, 107128) and got["2026-12-29", "trust"] == ("TX", 104900, 3589)
    n = len(http.calls)
    assert n == 2 and T.ensure(http, st, D) == [] and len(http.calls) == n + 2    # 最近兩筆及結算日各重核一次，才能發現淨額未變的修訂


def test_unpublished_zero_is_never_written(tmp_path):
    """15:00 前當日未平倉是 0。就算 fut_oi 也被寫成 0，仍不收。"""
    st = make(tmp_path, OI + [("2026-12-30", 0, 0, 0)])
    said = T.ensure_legs(Fake(), st, dt.date(2026, 12, 30))
    assert "2026-12-30" in said and {d for d, _ in legs(st)} == {"2026-12-28", "2026-12-29"}


def test_net_mismatch_is_rejected_and_revision_heals(tmp_path):
    st = make(tmp_path, [OI[0], ("2026-12-29", -101993, 101311, -4364)])
    assert "2026-12-29" in T.ensure_legs(Fake(), st, D) and {d for d, _ in legs(st)} == {"2026-12-28"}
    st.upsert("fut_oi", [dict(zip(("date", "foreign_net_oi", "trust_net_oi", "dealer_net_oi"), OI[1]))])
    assert T.ensure_legs(Fake(), st, D) is None and len(legs(st)) == 6


@pytest.mark.parametrize("change", [
    lambda s: s.replace("104900", "-1"), lambda s: s.replace("104900", ""), lambda s: s.replace("104900", "104900.5"),
    lambda s: s.replace("104900", "104901"), lambda s: "\n".join(x for x in s.split("\n") if not x.startswith("2026/12/29,臺股期貨,投信")),
    lambda s: s + "\n" + next(x for x in s.split("\n") if x.startswith("2026/12/29,臺股期貨,投信")),
    lambda s: s.replace("2026/12/29,臺股期貨", "2026/12/29,小型臺指期貨")],
    ids=["negative", "blank", "decimal", "net-off", "missing-identity", "duplicate", "other-contract"])
def test_bad_rows_drop_only_that_day(tmp_path, change):
    st = make(tmp_path)
    body = change(LEGS.decode("big5")).encode("big5")
    assert "2026-12-29" in T.ensure_legs(Fake(legs=body), st, D)
    assert {d for d, _ in legs(st)} == {"2026-12-28"}


def test_source_failure_keeps_old_rows_and_other_item(tmp_path):
    st = make(tmp_path)
    T.ensure(Fake(), st, D)
    before = (tmp_path / "series/tx_inst_oi.csv").read_bytes()
    st.upsert("fut_oi", [{"date": "2026-12-30", "foreign_net_oi": 1, "trust_net_oi": 2, "dealer_net_oi": 3}])
    said = T.ensure(Fake(legs=SourceError("斷線")), st, dt.date(2026, 12, 30))
    assert len(said) == 1 and "斷線" in said[0]
    assert (tmp_path / "series/tx_inst_oi.csv").read_bytes() == before


def test_settlement_days_from_exchange(tmp_path):
    st = make(tmp_path)
    assert T.ensure_settle(Fake(), st, D) is None
    rows = {r["contract"]: r for r in st.rows("tx_settle")}
    assert rows["202612"]["date"] == rows["202612"]["scheduled"] == "2026-12-16" and all(len(c) == 6 for c in rows)
    assert [r for r in rows.values() if r["date"] != r["scheduled"]] == st.rows("tx_settle_adjusted")
    assert (tmp_path / "series/tx_settle_adjusted.csv").read_text().startswith("date,")       # 沒有調整也留欄名


def test_settlement_shift_waits_for_confirmation(tmp_path):
    """順延：第三個星期三當天查不到，照實回報；實際結算那天查到才列為調整。"""
    row = lambda d, c: f"<TR><TD>{d}</TD><TD>{c}</TD><TD>36000</TD></TR>".encode()
    st, wed = make(tmp_path), dt.date(2027, 1, 20)
    assert "202701" in T.ensure_settle(Fake(fsp=row("2026/12/16", "202612")), st, wed)
    assert T.ensure_settle(Fake(fsp=row("2026/12/16", "202612") + row("2027/01/21", "202701")), st, wed) is not None    # 不看未來
    assert st.rows("tx_settle_adjusted") == []
    assert T.ensure_settle(Fake(fsp=row("2026/12/16", "202612") + row("2027/01/21", "202701")), st, dt.date(2027, 1, 21)) is None
    assert [r["date"] for r in st.rows("tx_settle_adjusted")] == ["2027-01-21"]


@pytest.mark.parametrize("rows", ["<tr><td>2026/12/15</td><td>202612</td><td>1</td></tr>", "<tr><td>2027/01/20</td><td>202612</td><td>1</td></tr>",
                                  "<tr><td>2026/12/16</td><td>202612</td><td>1</td></tr><tr><td>2026/12/17</td><td>202612</td><td>1</td></tr>"],
                         ids=["before-schedule", "too-late", "conflict"])
def test_settlement_garbage_is_refused(tmp_path, rows):
    st = make(tmp_path)
    assert T.ensure(Fake(fsp=rows.encode()), st, D) and st.rows("tx_settle") == []


def test_slow_source_cannot_hold_up_the_run(tmp_path, monkeypatch):
    """每輪都重核，期交所逾時的那一輪最多多花約 24 秒，而且不改到共用的連線設定。"""
    from pool import http as H
    clock = [0.0]
    monkeypatch.setattr(H.time, "sleep", lambda s: clock.__setitem__(0, clock[0] + s))

    class Slow:
        def open(self, req, timeout=None):
            clock[0] += timeout
            raise TimeoutError("模擬逾時")
    st, http = make(tmp_path), H.Http(token="")
    http._opener = Slow()
    assert len(T.ensure(http, st, D)) == 2 and clock[0] <= 25
    assert (http.timeout, http.retries) == (40, 2)


@pytest.mark.parametrize("row", ["2026/12/29,臺股期貨", "2026/12/29,臺股期貨,", "2026/12/29,臺股期貨,其他,1,1,1,1,1,1,1,1,1,1,1,1"])
def test_unidentified_row_drops_that_day(row):
    """Codex #55：合法三列之後混進缺身份或身份不明的臺股期貨列，當天整天不收。"""
    got = T.parse_legs(LEGS.decode("big5") + "\n" + row + "\n")
    assert set(got) == {"2026-12-28"}


def test_net_changed_while_fetching_writes_nothing(tmp_path):
    st = make(tmp_path)

    class Late(Fake):
        def bytes(self, url, **k):
            if url == T.LEGS_URL:
                st.upsert("fut_oi", [dict(date="2026-12-29", foreign_net_oi=-101993, trust_net_oi=101311, dealer_net_oi=-4364)])
            return super().bytes(url, **k)
    T.ensure(Late(), st, D)
    assert not legs(st) and receipt(st)["legs_verified_dates"] == []


def receipt(st):
    import json
    return json.loads((st.root / "logs" / "tx_legs.json").read_text("utf-8"))


def test_crash_never_leaves_the_previous_receipt(tmp_path, monkeypatch):
    st = make(tmp_path)
    T.ensure(Fake(), st, D)
    assert receipt(st)["legs_verified_dates"]
    real = T._sha_file

    def gone(store, name):
        if name == T.SETTLE:
            raise FileNotFoundError(name)
        return real(store, name)
    monkeypatch.setattr(T, "_sha_file", gone)
    with pytest.raises(FileNotFoundError):
        T.ensure(Fake(), st, D)
    r = receipt(st)
    assert r["legs_verified_dates"] == r["settle_verified_contracts"] == [] and r["problems"]


def test_file_changed_during_final_check_clears_the_receipt(tmp_path, monkeypatch):
    st, real = make(tmp_path), T._sha_file

    def late(store, name):
        got = real(store, name)
        if name == T.ADJUSTED:                          # 前面的檔案都讀完雜湊了，口數檔才被改寫
            p = store._path(T.LEGS)
            p.write_text(p.read_text("utf-8").replace("5134", "5135"), "utf-8")
        return got
    monkeypatch.setattr(T, "_sha_file", late)
    assert "核對期間檔案變動" in T.ensure(Fake(), st, D)
    assert receipt(st)["legs_verified_dates"] == []


def test_failure_before_fetching_never_leaves_the_previous_receipt(tmp_path, monkeypatch):
    class NoCopy(Fake):
        def __copy__(self):
            raise RuntimeError("初始化失敗")
    st = make(tmp_path)
    T.ensure(Fake(), st, D)
    with pytest.raises(RuntimeError):
        T.ensure(NoCopy(), st, D)
    assert receipt(st)["legs_verified_dates"] == []
    T.ensure(Fake(), st, D)

    def full(*_):
        raise OSError("磁碟已滿")
    monkeypatch.setattr(T, "_receipt", full)
    with pytest.raises(OSError):
        T.ensure(Fake(), st, D)
    assert not (st.root / "logs" / "tx_legs.json").exists()


@pytest.mark.parametrize("error", [OSError, RuntimeError])
def test_directory_failure_removes_the_previous_receipt(tmp_path, monkeypatch, error):
    st = make(tmp_path)
    T.ensure(Fake(), st, D)

    def broken(*_, **__):
        raise error("暫時性錯誤")
    monkeypatch.setattr(Path, "mkdir", broken)
    with pytest.raises(error):
        T.ensure(Fake(), st, D)
    monkeypatch.undo()
    assert not (st.root / "logs" / "tx_legs.json").exists()


# ---- 期交所拒絕時改用 FinMind（2027-01-01 連續 403）----
import json as _json

from pool.http import HttpStatus

FM = _json.loads((Path(__file__).parent / "fixtures/2026-11-20/fm_fut_inst.json").read_text("utf-8"))["data"]   # 真實回應
FM_OI = [("2026-11-19", -99219, 91791, -1455), ("2026-11-20", -97863, 87599, 282)]
FM_D = dt.date(2026, 11, 20)


class Refused(Fake):
    """期交所兩頁都回 403；FinMind 給真實樣本（可改）。"""
    def __init__(self, rows=FM, settle=SourceError("沒有結算資料")):
        super().__init__(HttpStatus(403, "www.taifex.com.tw"), HttpStatus(403, "www.taifex.com.tw"))
        self.rows, self.asked, self.settle = rows, [], settle

    def finmind(self, dataset, data_id, start, end):
        self.asked.append((dataset, data_id, start, end))
        if dataset == T.FM_SETTLE:
            if isinstance(self.settle, Exception):
                raise self.settle
            return [dict(r) for r in self.settle]
        if isinstance(self.rows, Exception):
            raise self.rows
        return [dict(r) for r in self.rows if start <= r["date"] <= end]


def fm(day, who, **kw):
    return [dict(r, **kw) if (r["date"], r["institutional_investors"]) == (day, who) else dict(r) for r in FM]


def test_refused_by_exchange_uses_finmind(tmp_path):
    st, http = make(tmp_path, FM_OI), Refused()
    said = T.ensure(http, st, FM_D)
    r = receipt(st)
    assert legs(st)["2026-11-20", "foreign"] == ("TX", 16303, 114166) and len(legs(st)) == 6
    assert r["legs_verified_dates"] == ["2026-11-19", "2026-11-20"] and len(r["legs_raw_sha256"]) == 64
    assert r["legs_source"].startswith("FinMind:") and "403" in r["notes"][0]
    assert [x[0] for x in http.asked] == [T.FM_LEGS, T.FM_SETTLE] and len(said) == 1 and said[0].startswith("tx_settle") and r["settle_verified_contracts"] == []


def test_exchange_is_preferred_and_finmind_not_asked(tmp_path):
    st = make(tmp_path)
    http = Refused()
    http.body = Fake().body
    assert T.ensure(http, st, D) == [] and http.asked == []
    assert receipt(st)["legs_source"].startswith("TAIFEX:") and "notes" not in receipt(st)


@pytest.mark.parametrize("rows", [
    fm("2026-11-20", "投信", long_open_interest_balance_volume=91619), fm("2026-11-20", "投信", long_open_interest_balance_volume=-1),
    fm("2026-11-20", "投信", long_open_interest_balance_volume="91618"), fm("2026-11-20", "投信", long_open_interest_balance_volume=None),
    fm("2026-11-20", "投信", futures_id="MTX"), fm("2026-11-20", "投信", institutional_investors="其他"),
    FM + [r for r in FM if r["date"] == "2026-11-20"][:1],
    [r for r in FM if (r["date"], r["institutional_investors"]) != ("2026-11-20", "投信")]],
    ids=["net-off", "negative", "text", "blank", "other-contract", "unknown", "duplicate", "missing"])
def test_finmind_bad_day_is_not_verified(tmp_path, rows):
    st = make(tmp_path, FM_OI)
    said = T.ensure(Refused(rows), st, FM_D)
    assert receipt(st)["legs_verified_dates"] == ["2026-11-19"] and "2026-11-20" in said[0]
    assert {d for d, _ in legs(st)} == {"2026-11-19"}


def test_finmind_conflict_with_exchange_rows_is_not_verified(tmp_path):
    """多空同時加 5，淨額不變：期交所的舊列和 FinMind 不同，不算核對過，舊列也不改寫。"""
    st = make(tmp_path, FM_OI)
    T.ensure(Refused(), st, FM_D)
    before = legs(st)
    rows = fm("2026-11-20", "外資", long_open_interest_balance_volume=16308, short_open_interest_balance_volume=114171)
    T.ensure(Refused(rows), st, FM_D)
    assert receipt(st)["legs_verified_dates"] == ["2026-11-19"] and legs(st) == before


def test_both_sources_refuse(tmp_path):
    st = make(tmp_path, FM_OI)
    said = T.ensure(Refused(SourceError("斷線")), st, FM_D)
    assert "403" in said[0] and "FinMind 也失敗" in said[0] and receipt(st)["legs_verified_dates"] == [] and not legs(st)


def fm_settle(st, **edit):
    """照已存的期交所紀錄組成 FinMind 的列；edit 用契約月份改欄位。"""
    return [dict(dict(date=r["date"], contract_month=r["contract"], futures_type="index", futures_id="TX", settlement_price=float(r["settle"])),
                 **edit.get("m" + r["contract"], {})) for r in st.rows("tx_settle")]


def test_settlement_falls_back_to_finmind_when_history_agrees(tmp_path):
    st = make(tmp_path)
    T.ensure(Fake(), st, D)
    before = {n: (tmp_path / f"series/{n}.csv").read_bytes() for n in ("tx_settle", "tx_settle_adjusted")}
    weekly = dict(date="2026-12-23", contract_month="202612W4", futures_type="index", futures_id="TX", settlement_price=1.0)
    assert T.ensure_settle(Refused(settle=fm_settle(st) + [weekly]), st, D, s := {}) is None
    assert {"202611", "202612"} <= set(s["settle_verified_contracts"]) and s["settle_source"].startswith("FinMind:") and "403" in s["notes"][0]
    assert before == {n: (tmp_path / f"series/{n}.csv").read_bytes() for n in before}              # 同值不改寫


@pytest.mark.parametrize("edit", [dict(m202603=dict(settlement_price=1.0)), dict(m202612=dict(date="2026-12-17")), dict(m202612=dict(date="2026-12-15")),
                                  dict(m202612=dict(settlement_price=None)), dict(m202612=dict(settlement_price=float("nan"))), dict(m202612=dict(futures_id="TE")),
                                  dict(m202611=dict(contract_month="202612"))],
                         ids=["old-price", "day", "before-schedule", "blank", "nan", "other-product", "conflict"])
def test_settlement_fallback_refuses_any_disagreement(tmp_path, edit):
    st = make(tmp_path)
    T.ensure(Fake(), st, D)
    T.ensure(Refused(settle=fm_settle(st, **edit)), st, D)
    assert receipt(st)["settle_verified_contracts"] == [] and any("tx_settle" in x for x in receipt(st)["problems"])


def test_settlement_fallback_needs_enough_overlap(tmp_path):
    st = make(tmp_path)
    T.ensure(Fake(), st, D)
    rows = fm_settle(st)
    empty = make(tmp_path / "new")
    with pytest.raises(SourceError, match="重疊不足"):
        T.ensure_settle(Refused(settle=rows), empty, D)
    with pytest.raises(SourceError, match="重疊不足"):
        T.ensure_settle(Refused(settle=rows[-5:]), st, D)


def test_settlement_fallback_adds_the_new_month(tmp_path):
    st = make(tmp_path)
    T.ensure(Fake(), st, D)
    new = dict(date="2027-01-21", contract_month="202701", futures_type="index", futures_id="TX", settlement_price=38000.5)
    day = dt.date(2027, 1, 21)
    assert T.ensure_settle(Refused(settle=fm_settle(st) + [new]), st, day) is None
    assert [r["date"] for r in st.rows("tx_settle_adjusted")][-1] == "2027-01-21" and st.rows("tx_settle")[-1]["settle"] == "38000.5"
