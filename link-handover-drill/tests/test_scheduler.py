"""XOR 校验包排程引擎测试。

覆盖：
  1. 可行排程的结构性质（校验槽为空槽、晚于最后数据槽、到达不晚于截止、XOR 正确）；
  2. 引擎自检与独立穷举回放一致；
  3. 各类不可行路径（槽距过近 / 无空槽 / 时限不足 / 槽位冲突 / 包迟到）；
  4. 二分图匹配：多组争槽的成功与失败，并用暴力枚举交叉验证“无解判定不误杀”；
  5. 回放恢复：原包恢复的字节正确性、丢校验包直接收齐、丢两包失败、无丢包；
  6. 输入校验与 Flask API（含 400 路径）；
  7. 随机扫描：可行解的自检恒成立、结果确定性。
"""

import itertools
import random

import pytest

from app.app import app
from app.scheduler import (
    LINKS,
    MAX_BURST_MAX,
    MAX_GROUPS,
    SLOT_COUNT,
    SchedulerValidationError,
    build_schedule,
    decode_lossy,
    run_replay,
    xor_bytes,
)


# --------------------------------------------------------------- 工具
def feasible_input(groups, burst=2, d1=100, d2=150):
    return build_schedule(d1, d2, burst, groups)


def all_segments(burst):
    """两条链路上所有长度 1..burst 的连续丢包段（含无丢包由调用方补）。"""
    for link in LINKS:
        for length in range(1, burst + 1):
            for start in range(0, SLOT_COUNT - length + 1):
                yield link, start, length


def assert_exhaustive_ok(schedule):
    """独立穷举回放：无丢包 + 全部允许丢包段，每组都必须按期收齐。"""
    replay = run_replay(schedule, None, 0, 0)
    assert replay["all_on_time"]
    for link, start, length in all_segments(schedule["config"]["max_burst"]):
        replay = run_replay(schedule, link, start, length)
        assert replay["all_on_time"], (
            f"{link}[{start}..{start + length - 1}] 回放失败")
        for g in replay["groups"]:
            assert g["completed"] and g["on_time"]


def simple_group(deadline=3000, slots=((0, "L1"), (2, "L2"), (4, "L1")),
                 payloads=("AAA", "BBB", "CCC")):
    return {"deadline_ms": deadline, "packets": [
        {"link": link, "slot": slot, "payload": pay}
        for (slot, link), pay in zip(slots, payloads)]}


# --------------------------------------------------------------- 1. 可行排程结构
def test_feasible_schedule_structure():
    res = feasible_input([simple_group()])
    assert res["feasible"] is True
    assert res["reasons"] == []
    g = res["groups"][0]
    p = g["parity"]
    assert p is not None
    # 校验槽晚于本组最后一个数据槽
    assert p["slot"] > g["last_data_slot"] == 4
    # 校验槽是空槽（未被数据包占用）
    data_cells = {(x["link"], x["slot"]) for x in g["packets"]}
    assert (p["link"], p["slot"]) not in data_cells
    # 到达时刻 = 槽号*50 + 链路延时
    delay = {"L1": 100, "L2": 150}
    assert p["arrive_ms"] == p["slot"] * 50 + delay[p["link"]]
    # 四个包都不晚于截止
    for pkt in g["packets"] + [p]:
        assert pkt["arrive_ms"] <= g["deadline_ms"]
    # XOR：P = D0 ⊕ D1 ⊕ D2
    blocks = [bytes.fromhex(x["payload_hex"][2:]) for x in g["packets"]]
    assert bytes.fromhex(p["payload_hex"][2:]) == xor_bytes(blocks)
    # 自检全部通过
    assert all(c["ok"] for c in res["checks"])


def test_parity_may_use_either_link():
    # 三个原包都在 L1、L=4：L1 上 s+1..s+3 被槽距排除，校验包应能走 L2
    res = feasible_input([simple_group(slots=((2, "L1"), (6, "L1"), (10, "L1")))],
                         burst=4)
    assert res["feasible"] is True
    assert res["groups"][0]["parity"]["link"] in LINKS
    assert_exhaustive_ok(res)


def test_worst_complete_semantics():
    res = feasible_input([simple_group()])
    g = res["groups"][0]
    pkts = g["packets"] + [g["parity"]]
    expect = max(
        max(p["arrive_ms"] for j, p in enumerate(pkts) if j != drop)
        for drop in range(4))
    assert g["worst_complete_ms"] == expect
    assert g["worst_complete_ms"] <= g["deadline_ms"]


def test_deterministic():
    inp = [simple_group(), simple_group(deadline=3500,
           slots=((10, "L2"), (12, "L1"), (14, "L2")),
           payloads=("abc", "def", "ghi"))]
    r1 = feasible_input(inp)
    r2 = feasible_input(inp)
    assert r1 == r2


# --------------------------------------------------------------- 2. 穷举一致性
@pytest.mark.parametrize("burst", [1, 2, 3, 4])
def test_self_checks_match_independent_exhaustion(burst):
    groups = [
        simple_group(deadline=4000, slots=((2, "L1"), (4, "L2"), (6, "L1"))),
        simple_group(deadline=4000, slots=((12, "L2"), (15, "L1"), (18, "L2")),
                     payloads=("abc", "def", "ghi")),
    ]
    res = feasible_input(groups, burst=burst)
    assert res["feasible"] is True
    assert all(c["ok"] for c in res["checks"])
    assert_exhaustive_ok(res)


# --------------------------------------------------------------- 3. 不可行路径
def test_infeasible_close_slots_same_link():
    # L1 槽 3、4 相邻，L=3 时一段 3 槽突发可同时带走两个原包
    res = build_schedule(100, 150, 3, [simple_group(
        slots=((3, "L1"), (4, "L1"), (8, "L2")))])
    assert res["feasible"] is False
    assert any("槽距" in r for r in res["reasons"])


def test_infeasible_no_empty_slot_after_last_data():
    # 组 B 最后数据槽 = 78；用 6 个组把两条链路上的槽 79（仅有的后续槽）全部占掉，
    # 组 B 没有任何空槽可发校验包。
    groups = [
        {"deadline_ms": 20000, "packets": [
            {"link": "L1", "slot": 10, "payload": "AA"},
            {"link": "L2", "slot": 12, "payload": "BB"},
            {"link": "L1", "slot": 78, "payload": "CC"}]},
        {"deadline_ms": 20000, "packets": [
            {"link": "L1", "slot": 79, "payload": "DD"},
            {"link": "L2", "slot": 79, "payload": "EE"},
            {"link": "L2", "slot": 30, "payload": "FF"}]},
    ]
    res = build_schedule(100, 150, 1, groups)
    assert res["feasible"] is False
    assert any("校验槽" in r or "匹配" in r for r in res["reasons"])


def test_infeasible_deadline_too_tight():
    # 最后数据槽 10（500ms 发），截止 520ms：任何校验槽最早 550ms 发送 → 必超时
    res = build_schedule(0, 0, 1, [simple_group(
        deadline=520, slots=((2, "L1"), (6, "L2"), (10, "L1")))])
    assert res["feasible"] is False
    assert any("校验槽" in r for r in res["reasons"])


def test_infeasible_data_packet_late():
    res = build_schedule(100, 150, 2, [simple_group(
        deadline=300, slots=((2, "L1"), (4, "L2"), (6, "L1")))])
    assert res["feasible"] is False
    assert any("晚于截止" in r for r in res["reasons"])


def test_infeasible_duplicate_data_slot():
    res = build_schedule(100, 150, 1, [
        {"deadline_ms": 3000, "packets": [
            {"link": "L1", "slot": 5, "payload": "AA"},
            {"link": "L1", "slot": 5, "payload": "BB"},
            {"link": "L2", "slot": 8, "payload": "CC"}]}])
    assert res["feasible"] is False
    assert any("只容一包" in r for r in res["reasons"])


def test_infeasible_cross_group_slot_clash():
    groups = [
        simple_group(slots=((5, "L1"), (7, "L2"), (9, "L1"))),
        simple_group(slots=((5, "L1"), (11, "L2"), (13, "L1")),
                     payloads=("abc", "def", "ghi")),
    ]
    res = feasible_input(groups)
    assert res["feasible"] is False
    assert any("已被第 1 组占用" in r for r in res["reasons"])


def test_infeasible_last_data_slot_79():
    res = build_schedule(0, 0, 1, [simple_group(
        deadline=20000, slots=((70, "L1"), (75, "L2"), (79, "L1")))])
    assert res["feasible"] is False
    assert any("最后数据槽 79" in r for r in res["reasons"])


# --------------------------------------------------------------- 4. 二分图匹配
def test_matching_disputes_resolved():
    # 两组最后数据槽相同、合法校验槽稀缺但可各取一个
    groups = [
        simple_group(deadline=4000, slots=((10, "L1"), (12, "L2"), (14, "L1"))),
        simple_group(deadline=4000, slots=((10, "L2"), (12, "L1"), (14, "L2")),
                     payloads=("abc", "def", "ghi")),
    ]
    res = feasible_input(groups, burst=1)
    assert res["feasible"] is True
    slots = [(g["parity"]["link"], g["parity"]["slot"]) for g in res["groups"]]
    assert len(set(slots)) == 2  # 两组校验槽不撞车
    assert_exhaustive_ok(res)


def _brute_force_parity_assignment(groups_raw, d1, d2, burst):
    """暴力枚举所有校验槽分配，返回是否存在可行分配（交叉验证完备性）。"""
    base = build_schedule(d1, d2, burst, groups_raw)
    if not all(g["feasible"] for g in base["groups"]) and \
            any("槽距" in r or "晚于截止" in r or "只容一包" in r
                for r in base["reasons"]):
        return False
    delays = {"L1": 100, "L2": 150}
    data_occ = {"L1": set(), "L2": set()}
    last_slots = []
    for g in groups_raw:
        last = max(p["slot"] for p in g["packets"])
        last_slots.append(last)
        for p in g["packets"]:
            data_occ[p["link"]].add(p["slot"])
    per_group_cands = []
    for gi, g in enumerate(groups_raw):
        own = {"L1": [p["slot"] for p in g["packets"] if p["link"] == "L1"],
               "L2": [p["slot"] for p in g["packets"] if p["link"] == "L2"]}
        cands = []
        for link in LINKS:
            for slot in range(last_slots[gi] + 1, SLOT_COUNT):
                if slot in data_occ[link]:
                    continue
                if any(slot - s < burst for s in own[link]):
                    continue
                if slot * 50 + delays[link] > g["deadline_ms"]:
                    continue
                cands.append((link, slot))
        per_group_cands.append(cands)
    if any(not c for c in per_group_cands):
        return False
    for combo in itertools.product(*per_group_cands):
        if len(set(combo)) == len(combo):  # 校验槽互不冲突
            return True
    return False


def test_matching_failure_is_real_unsat():
    # 两组最后数据槽都是 78：之后只剩槽 79；再用第三组占掉 L2:79，
    # 于是两组的唯一合法校验槽都是 (L1,79)，二分图匹配必然失败。
    groups = [
        {"deadline_ms": 20000, "packets": [
            {"link": "L1", "slot": 70, "payload": "AA"},
            {"link": "L2", "slot": 71, "payload": "BB"},
            {"link": "L1", "slot": 78, "payload": "CC"}]},
        {"deadline_ms": 20000, "packets": [
            {"link": "L2", "slot": 70, "payload": "DD"},
            {"link": "L1", "slot": 71, "payload": "EE"},
            {"link": "L2", "slot": 78, "payload": "FF"}]},
        {"deadline_ms": 20000, "packets": [
            {"link": "L2", "slot": 79, "payload": "x1"},
            {"link": "L1", "slot": 50, "payload": "x2"},
            {"link": "L2", "slot": 51, "payload": "x3"}]},
    ]
    res = build_schedule(100, 150, 1, groups)
    brute = _brute_force_parity_assignment(groups, 100, 150, 1)
    assert res["feasible"] is False
    assert brute is False
    assert any("匹配" in r for r in res["reasons"])


def test_brute_force_agrees_on_random_small_cases():
    rng = random.Random(20261126)
    for _ in range(40):
        n = rng.randint(1, 3)
        groups = []
        used = {"L1": set(), "L2": set()}
        for gi in range(n):
            pkts = []
            while len(pkts) < 3:
                link = rng.choice(LINKS)
                slot = rng.randint(0, 30)
                if slot in used[link]:
                    continue
                used[link].add(slot)
                pkts.append({"link": link, "slot": slot, "payload": "AB"})
            groups.append({"deadline_ms": rng.choice([1500, 3000, 8000]),
                           "packets": pkts})
        burst = rng.randint(1, 4)
        res = build_schedule(100, 150, burst, groups)
        brute = _brute_force_parity_assignment(groups, 100, 150, burst)
        assert res["feasible"] == brute
        if res["feasible"]:
            assert all(c["ok"] for c in res["checks"])
            assert_exhaustive_ok(res)


# --------------------------------------------------------------- 5. 回放恢复
def test_replay_no_loss_delivers_originals():
    res = feasible_input([simple_group()])
    rp = run_replay(res, None, 0, 0)
    g = rp["groups"][0]
    assert g["completed"] and g["method"] == "original"
    assert g["recovered_index"] is None
    assert [d["payload_text"] for d in g["delivered"]] == ["AAA", "BBB", "CCC"]
    assert all(not d["recovered"] for d in g["delivered"])


def test_replay_recovers_lost_data_packet_byte_exact():
    res = feasible_input([simple_group()])
    target = res["groups"][0]["packets"][1]  # 丢数据包 2（BBB）
    rp = run_replay(res, target["link"], target["slot"], 1)
    g = rp["groups"][0]
    assert g["completed"] and g["method"] == "recovered"
    assert g["recovered_index"] == 1
    assert g["recovered_text"] == "BBB"
    assert g["recovered_hex"] == target["payload_hex"]
    # 收齐时刻 = 幸存三包中最晚到达者
    survived = [p for p in res["groups"][0]["packets"] + [res["groups"][0]["parity"]]
                if not (p["link"] == target["link"] and p["slot"] == target["slot"])]
    assert g["complete_ms"] == max(p["arrive_ms"] for p in survived)
    # 交付内容三个原包齐全，恢复的包字节与原包一致
    delivered = {d["index"]: d for d in g["delivered"]}
    assert delivered[1]["recovered"] is True
    assert bytes.fromhex(delivered[1]["payload_hex"][2:]) == b"BBB"


def test_replay_losing_parity_still_completes():
    res = feasible_input([simple_group()])
    p = res["groups"][0]["parity"]
    rp = run_replay(res, p["link"], p["slot"], 1)
    g = rp["groups"][0]
    assert g["completed"] and g["method"] == "original"
    assert g["lost"][0]["role"] == "parity"


def test_replay_two_lost_same_group_fails():
    # 用 L=1 的排程（同链可相邻），人为让一段 2 槽突发覆盖同组两个同链原包
    groups = [simple_group(slots=((5, "L1"), (6, "L1"), (9, "L2")))]
    res = build_schedule(100, 150, 1, groups)
    assert res["feasible"] is True
    rp = run_replay(res, "L1", 5, 2)  # 同时丢槽 5、6 上的两个原包
    g = rp["groups"][0]
    assert g["completed"] is False and g["method"] == "failed"
    assert g["on_time"] is False and g["complete_ms"] is None
    assert len(g["lost"]) == 2


def test_replay_events_sorted_and_contain_recover():
    res = feasible_input([simple_group()])
    target = res["groups"][0]["packets"][0]
    rp = run_replay(res, target["link"], target["slot"], 1)
    tss = [e["ts"] for e in rp["timeline"]]
    assert tss == sorted(tss)
    kinds = [e["type"] for e in rp["timeline"]]
    assert "recover" in kinds and "complete" in kinds


def test_xor_and_hex_helpers():
    assert xor_bytes([b"\x00\xff", b"\xf0\x0f", b"\x0f\xf0"]) == b"\xff\x00"
    assert decode_lossy(b"abc") == "abc"
    with pytest.raises(ValueError):
        xor_bytes([b"ab", b"abc"])


# --------------------------------------------------------------- 6. 输入校验
def test_validation_unequal_payload_length():
    with pytest.raises(SchedulerValidationError, match="等长"):
        build_schedule(100, 150, 2, [
            {"deadline_ms": 3000, "packets": [
                {"link": "L1", "slot": 1, "payload": "A"},
                {"link": "L2", "slot": 2, "payload": "BB"},
                {"link": "L1", "slot": 3, "payload": "C"}]}])


def test_validation_empty_payload_bad_slot_bad_burst():
    with pytest.raises(SchedulerValidationError, match="不能为空"):
        build_schedule(100, 150, 2, [
            {"deadline_ms": 3000, "packets": [
                {"link": "L1", "slot": 1, "payload": "AA"},
                {"link": "L2", "slot": 2, "payload": "BB"},
                {"link": "L1", "slot": 3, "payload": ""}]}])
    with pytest.raises(SchedulerValidationError, match="槽位"):
        build_schedule(100, 150, 2, [simple_group(slots=((1, "L1"), (2, "L2"), (80, "L1")))])
    with pytest.raises(SchedulerValidationError, match="最长丢包槽数"):
        build_schedule(100, 150, 5, [simple_group()])


def test_validation_group_count_limits():
    with pytest.raises(SchedulerValidationError, match="最多"):
        build_schedule(100, 150, 1, [simple_group() for _ in range(MAX_GROUPS + 1)])
    with pytest.raises(SchedulerValidationError, match="至少"):
        build_schedule(100, 150, 1, [])


def test_validation_delay_range_and_type():
    with pytest.raises(SchedulerValidationError):
        build_schedule(-1, 150, 2, [simple_group()])
    with pytest.raises(SchedulerValidationError):
        build_schedule("x", 150, 2, [simple_group()])


# --------------------------------------------------------------- 7. API
@pytest.fixture()
def client():
    app.testing = True
    return app.test_client()


def test_parity_page_renders(client):
    resp = client.get("/parity")
    assert resp.status_code == 200
    assert "XOR 校验包排程".encode() in resp.data


def test_api_schedule_feasible(client):
    resp = client.post("/api/parity/schedule", json={
        "delay_l1_ms": 100, "delay_l2_ms": 150, "max_burst": 2,
        "groups": [simple_group()]})
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["feasible"] is True
    assert data["groups"][0]["parity"] is not None


def test_api_schedule_infeasible_200(client):
    # 业务无解返回 200 + feasible=false（区别于参数非法的 400）
    resp = client.post("/api/parity/schedule", json={
        "delay_l1_ms": 100, "delay_l2_ms": 150, "max_burst": 3,
        "groups": [simple_group(slots=((3, "L1"), (4, "L1"), (8, "L2")))]})
    assert resp.status_code == 200
    assert resp.get_json()["feasible"] is False


def test_api_schedule_bad_payload_400(client):
    resp = client.post("/api/parity/schedule", json={
        "delay_l1_ms": 100, "delay_l2_ms": 150, "max_burst": 2, "groups": "nope"})
    assert resp.status_code == 400
    assert "error" in resp.get_json()


def test_api_replay_roundtrip(client):
    sched = client.post("/api/parity/schedule", json={
        "delay_l1_ms": 100, "delay_l2_ms": 150, "max_burst": 2,
        "groups": [simple_group()]}).get_json()
    resp = client.post("/api/parity/replay", json={
        "schedule": sched, "loss": {"link": "L1", "start": 2, "length": 1}})
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["all_on_time"] is True
    assert data["groups"][0]["completed"] is True


def test_api_replay_no_loss_and_bad_params(client):
    sched = client.post("/api/parity/schedule", json={
        "delay_l1_ms": 100, "delay_l2_ms": 150, "max_burst": 2,
        "groups": [simple_group()]}).get_json()
    ok = client.post("/api/parity/replay",
                     json={"schedule": sched, "loss": {}}).get_json()
    assert ok["loss"] == {"link": None, "start": 0, "length": 0, "slots": []}
    bad = client.post("/api/parity/replay", json={
        "schedule": sched, "loss": {"link": "L9", "start": 0, "length": 1}})
    assert bad.status_code == 400
    bad2 = client.post("/api/parity/replay", json={"schedule": None})
    assert bad2.status_code == 400


# --------------------------------------------------------------- 8. 随机扫描
def test_random_scan_invariants():
    rng = random.Random(42)
    for _ in range(120):
        n = rng.randint(1, MAX_GROUPS)
        groups = []
        used = {"L1": set(), "L2": set()}
        size = rng.choice([1, 3, 8])
        payloads = ["X" * size, "Y" * size, "Z" * size]
        for _ in range(n):
            pkts = []
            guard = 0
            while len(pkts) < 3 and guard < 200:
                guard += 1
                link = rng.choice(LINKS)
                slot = rng.randint(0, 60)
                if slot in used[link]:
                    continue
                used[link].add(slot)
                pkts.append({"link": link, "slot": slot,
                             "payload": payloads[len(pkts)]})
            if len(pkts) < 3:
                break
            groups.append({"deadline_ms": rng.choice([1500, 3000, 6000, 20000]),
                           "packets": pkts})
        if not groups:
            continue
        burst = rng.randint(1, MAX_BURST_MAX)
        res = build_schedule(rng.choice([0, 50, 100]),
                             rng.choice([0, 100, 300]), burst, groups)
        if res["feasible"]:
            assert all(c["ok"] for c in res["checks"])
            assert_exhaustive_ok(res)
            # 网格与明细一致：每个落位包都能在 occupied_slots 找到
            for g in res["groups"]:
                for pkt in g["packets"] + [g["parity"]]:
                    assert res["occupied_slots"][pkt["link"]][pkt["slot"]] == pkt
        else:
            assert res["reasons"]
