"""XOR 校验包排程演练 —— 确定性排程与丢包回放引擎（纯函数，无副作用）。

场景背景
========
备份链路偶发**连续丢包**。每条链路从 0ms 起提供 80 个发送槽，每槽 50ms、
只容一包。值班员为每组三个等长样例数据包，在该组最后一个数据槽之后的
**空槽**里补发一份 XOR 校验包（P = D0 ⊕ D1 ⊕ D2），校验包可走任一链路。

一份合格排程必须同时覆盖：
  1. 无丢包；
  2. 任一链路上、任意起始槽、任意长度 1..L 的一段连续丢包（L 为网页设定的
     “最长丢包槽数”，1..4）；
数据包与校验包都可能被丢。

判定推导（引擎据此建模）
------------------------
* 同链路上两个槽 a<b 会被**某一段长度 L 的连续丢包**同时覆盖，当且仅当
  b-a < L（取丢包段 [b-L+1, b] 即可，越界部分收缩，仍为合法连续段）。
  因此「任何允许的丢包段至多带走同组一个包」等价于：同组任意两个被排在
  **同一链路**上的包，槽距必须 ≥ L。
* 接收端凑齐三个包即交付：三个原包齐 → 直接交付；恰缺一个原包 → 用
  P ⊕ 其余两个原包恢复；缺 ≥2 个（同组共 4 包，丢 ≥2 即只剩 ≤2 包）→ 无法恢复。
* 时限：只要同组 4 个包的到达时刻都 ≤ 截止时刻，则任意丢 1 个包后，
  第 3 个到达包的时刻也 ≤ 截止时刻（无丢包情形被其包含）。
* 各组之间互不影响；校验槽的选择是「组 → 合法空槽」的二分图匹配问题，
  用 Kuhn 增广路算法求解，匹配失败即该组不可行 → 整份排程不可行。

时间模型：槽 s 的发送时刻 = s * 50ms；到达时刻 = 发送时刻 + 该链路单向延时。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

# ---------------------------------------------------------------- 常量

SLOT_MS = 50            # 一个发送槽的时长（毫秒）
SLOT_COUNT = 80         # 每条链路的发送槽总数：槽号 0..79
LINKS = ("L1", "L2")
MAX_BURST_MIN, MAX_BURST_MAX = 1, 4
MAX_GROUPS = 6
DATA_PACKETS_PER_GROUP = 3
PAYLOAD_MAX_BYTES = 256
DELAY_MIN_MS, DELAY_MAX_MS = 0, 10000
DEADLINE_MIN_MS, DEADLINE_MAX_MS = 0, 20000

ROLE_DATA = "data"
ROLE_PARITY = "parity"


class SchedulerValidationError(ValueError):
    """输入参数不合法（API 层映射为 HTTP 400）。"""


# ---------------------------------------------------------------- 数据结构


@dataclass(frozen=True)
class PacketSpec:
    """网页上填写的一个样例数据包。"""

    index: int                       # 组内序号 0/1/2
    link: str                        # L1 / L2
    slot: int                        # 发送槽 0..79
    payload: str                     # 原文（UTF-8 文本）
    payload_hex: str                 # UTF-8 字节的十六进制
    size: int                        # 字节数（同组三个包等长）


@dataclass(frozen=True)
class GroupInput:
    """一组输入：截止时刻 + 三个等长数据包。"""

    index: int
    deadline_ms: int
    packets: tuple[PacketSpec, ...]
    last_data_slot: int


@dataclass(frozen=True)
class PlacedPacket:
    """排程中一个已落位的包（数据或校验）。"""

    group: int
    role: str                        # data / parity
    index: int                       # data: 0/1/2；parity: 3
    link: str
    slot: int
    send_ms: int
    arrive_ms: int
    payload: str = ""                # data 原文；parity 为空
    payload_hex: str = ""            # data 原文 hex；parity 为校验值 hex


# ---------------------------------------------------------------- 工具函数


def xor_bytes(blocks: list[bytes]) -> bytes:
    """等长字节块逐字节异或（XOR 校验值）。"""
    if not blocks:
        raise ValueError("xor_bytes 至少需要一个字节块")
    size = len(blocks[0])
    if any(len(b) != size for b in blocks):
        raise ValueError("异或输入必须等长")
    out = bytearray(size)
    for block in blocks:
        for i, byte in enumerate(block):
            out[i] ^= byte
    return bytes(out)


def to_hex(data: bytes) -> str:
    """字节块 → 0x 开头的小写十六进制。"""
    return "0x" + data.hex()


def decode_lossy(data: bytes) -> str:
    """恢复出的字节按 UTF-8 宽松解码（替换非法字节），用于网页展示。"""
    return data.decode("utf-8", errors="replace")


def send_time_ms(slot: int) -> int:
    return slot * SLOT_MS


# ---------------------------------------------------------------- 输入校验


def validate_input(
    delay_l1_ms: int,
    delay_l2_ms: int,
    max_burst: int,
    groups_raw: Any,
) -> list[GroupInput]:
    """校验并归一化网页/API 输入，返回结构化的 GroupInput 列表。"""

    def as_int(value: Any, name: str) -> int:
        if isinstance(value, bool):
            raise SchedulerValidationError(f"{name}必须是整数")
        try:
            return int(value)
        except (TypeError, ValueError):
            raise SchedulerValidationError(f"{name}必须是整数") from None

    delay_l1 = as_int(delay_l1_ms, "链路 L1 延时")
    delay_l2 = as_int(delay_l2_ms, "链路 L2 延时")
    burst = as_int(max_burst, "最长丢包槽数")
    for name, val in (("链路 L1 延时", delay_l1), ("链路 L2 延时", delay_l2)):
        if not (DELAY_MIN_MS <= val <= DELAY_MAX_MS):
            raise SchedulerValidationError(
                f"{name}需在 {DELAY_MIN_MS}–{DELAY_MAX_MS} ms 之间（当前 {val}）")
    if not (MAX_BURST_MIN <= burst <= MAX_BURST_MAX):
        raise SchedulerValidationError(
            f"最长丢包槽数需在 {MAX_BURST_MIN}–{MAX_BURST_MAX} 之间（当前 {burst}）")

    if not isinstance(groups_raw, list) or not groups_raw:
        raise SchedulerValidationError("至少需要填写 1 组数据（最多 6 组）")
    if len(groups_raw) > MAX_GROUPS:
        raise SchedulerValidationError(f"最多填写 {MAX_GROUPS} 组（当前 {len(groups_raw)} 组）")

    groups: list[GroupInput] = []
    for gi, raw in enumerate(groups_raw):
        tag = f"第 {gi + 1} 组"
        if not isinstance(raw, dict):
            raise SchedulerValidationError(f"{tag}：格式必须是对象")
        deadline = as_int(raw.get("deadline_ms"), f"{tag} 的收齐截止时刻")
        if not (DEADLINE_MIN_MS <= deadline <= DEADLINE_MAX_MS):
            raise SchedulerValidationError(
                f"{tag}：截止时刻需在 {DEADLINE_MIN_MS}–{DEADLINE_MAX_MS} ms 之间")
        pkts_raw = raw.get("packets")
        if not isinstance(pkts_raw, list) or len(pkts_raw) != DATA_PACKETS_PER_GROUP:
            raise SchedulerValidationError(
                f"{tag}：必须包含恰好 {DATA_PACKETS_PER_GROUP} 个样例数据包")

        specs: list[PacketSpec] = []
        sizes: set[int] = set()
        for pi, praw in enumerate(pkts_raw):
            ptag = f"{tag} 数据包 {pi + 1}"
            if not isinstance(praw, dict):
                raise SchedulerValidationError(f"{ptag}：格式必须是对象")
            link = str(praw.get("link", "")).strip().upper()
            if link not in LINKS:
                raise SchedulerValidationError(f"{ptag}：链路只能是 L1 或 L2")
            slot = as_int(praw.get("slot"), f"{ptag} 的槽位")
            if not (0 <= slot < SLOT_COUNT):
                raise SchedulerValidationError(
                    f"{ptag}：槽位需在 0–{SLOT_COUNT - 1} 之间（当前 {slot}）")
            payload = praw.get("payload", "")
            if not isinstance(payload, str) or payload == "":
                raise SchedulerValidationError(f"{ptag}：样例数据不能为空")
            encoded = payload.encode("utf-8")
            if len(encoded) > PAYLOAD_MAX_BYTES:
                raise SchedulerValidationError(
                    f"{ptag}：UTF-8 编码后不得超过 {PAYLOAD_MAX_BYTES} 字节"
                    f"（当前 {len(encoded)} 字节）")
            sizes.add(len(encoded))
            specs.append(PacketSpec(
                index=pi, link=link, slot=slot, payload=payload,
                payload_hex=to_hex(encoded), size=len(encoded)))

        if len(sizes) != 1:
            raise SchedulerValidationError(
                f"{tag}：三个样例数据包必须等长（当前字节数分别为 "
                f"{', '.join(str(s.size) for s in specs)}）")

        # 注：同链同槽冲突属于“排程不可行”而非格式错误，统一在 build_schedule
        # 里给出 feasible=false 的原因（与跨组冲突一致，便于网页集中展示）。
        groups.append(GroupInput(
            index=gi, deadline_ms=deadline, packets=tuple(specs),
            last_data_slot=max(s.slot for s in specs)))
    return groups


# ---------------------------------------------------------------- 排程求解


def build_schedule(
    delay_l1_ms: int,
    delay_l2_ms: int,
    max_burst: int,
    groups_raw: Any,
) -> dict[str, Any]:
    """计算完整排程。无论是否可行都返回结构化结果（不抛业务异常）。

    返回字段
    --------
    feasible            : 是否存在合格排程
    reasons             : 不可行原因（可行时为空）
    groups              : 每组的数据包/校验包落位、到达时刻、最坏情形收齐时刻
    occupied_slots      : 两条链路每个槽位的占用情况（供前端画网格）
    checks              : 排程自检项
    config              : 归一化后的输入参数
    """
    groups = validate_input(delay_l1_ms, delay_l2_ms, max_burst, groups_raw)
    delays = {"L1": delay_l1_ms, "L2": delay_l2_ms}
    burst = max_burst

    def arrive(link: str, slot: int) -> int:
        return send_time_ms(slot) + delays[link]

    # 数据槽占用：组内冲突与跨组冲突都在下方逐组收集为不可行原因
    occupied: dict[str, dict[int, PlacedPacket]] = {"L1": {}, "L2": {}}
    reasons: list[str] = []
    plans: dict[int, dict[str, Any]] = {}
    solvable: dict[int, bool] = {}

    for group in groups:
        gtag = f"第 {group.index + 1} 组"
        group_reasons: list[str] = []
        data_pkts: list[PlacedPacket] = []

        # ---- 组内同链同槽冲突（一槽一包；跨链路同槽允许）
        per_link: dict[str, set[int]] = {"L1": set(), "L2": set()}
        for spec in group.packets:
            if spec.slot in per_link[spec.link]:
                group_reasons.append(
                    f"{gtag}：链路 {spec.link} 上槽位 {spec.slot} 被两个数据包占用"
                    "（每槽只容一包）")
            per_link[spec.link].add(spec.slot)

        # ---- 跨组数据槽冲突
        for spec in group.packets:
            if spec.slot in occupied[spec.link]:
                owner = occupied[spec.link][spec.slot]
                group_reasons.append(
                    f"{gtag} 数据包{spec.index + 1} 的 {spec.link} 槽 {spec.slot} "
                    f"已被第 {owner.group + 1} 组占用（每槽只容一包）")
            pkt = PlacedPacket(
                group=group.index, role=ROLE_DATA, index=spec.index,
                link=spec.link, slot=spec.slot,
                send_ms=send_time_ms(spec.slot),
                arrive_ms=arrive(spec.link, spec.slot),
                payload=spec.payload, payload_hex=spec.payload_hex)
            data_pkts.append(pkt)

        # ---- 同链同组槽距 ≥ L（否则存在长度 L 突发同时丢两个同组包）
        for link in LINKS:
            slots = sorted(p.slot for p in data_pkts if p.link == link)
            for a, b in zip(slots, slots[1:]):
                if b - a < burst:
                    group_reasons.append(
                        f"{gtag} 在 {link} 上的数据包槽 {a}、{b} 槽距 {b - a} "
                        f"< 最长丢包槽数 {burst}：一段 {burst} 槽连续丢包会同时"
                        "带走两个原包，无法恢复")

        # ---- 数据包自身到达时限（校验包再快也救不回迟到的原包）
        for pkt in data_pkts:
            if pkt.arrive_ms > group.deadline_ms:
                group_reasons.append(
                    f"{gtag} 数据包{pkt.index + 1}（{pkt.link} 槽 {pkt.slot}）"
                    f"到达时刻 {pkt.arrive_ms}ms 晚于截止 {group.deadline_ms}ms")

        solvable[group.index] = not group_reasons
        reasons.extend(group_reasons)
        plans[group.index] = {"data": data_pkts, "reasons": group_reasons}

        # 数据槽登记占用（即使该组不可行也登记，保证冲突提示完整）
        for pkt in data_pkts:
            occupied[pkt.link].setdefault(pkt.slot, pkt)

    # ---- 为每个可解组生成校验包候选槽
    candidates: dict[int, list[tuple[str, int]]] = {}
    for group in groups:
        if not solvable[group.index]:
            continue
        cands: list[tuple[str, int]] = []
        data_by_link = {link: [p for p in plans[group.index]["data"] if p.link == link]
                        for link in LINKS}
        for link in LINKS:
            own_slots = sorted(p.slot for p in data_by_link[link])
            for slot in range(group.last_data_slot + 1, SLOT_COUNT):
                if slot in occupied[link]:
                    continue  # 空槽才允许发校验包
                # 与同链同组数据包的槽距约束（校验包也是恢复成员之一）
                if any(slot - s < burst for s in own_slots):
                    continue
                if arrive(link, slot) > group.deadline_ms:
                    continue  # 校验包必须在截止前/当刻到达
                cands.append((link, slot))
        candidates[group.index] = cands
        if not cands:
            solvable[group.index] = False
            reasons.append(
                f"第 {group.index + 1} 组：最后数据槽 {group.last_data_slot} "
                "之后不存在同时满足空槽、槽距与截止时刻要求的校验槽")

    # ---- 二分图匹配：组 → 校验槽（Kuhn 增广路，按组号/槽号确定性遍历）
    assignment: dict[int, tuple[str, int]] = {}
    slot_owner: dict[tuple[str, int], int] = {}

    def augment(gid: int, seen: set[tuple[str, int]]) -> bool:
        for cand in candidates[gid]:
            if cand in seen:
                continue
            seen.add(cand)
            owner = slot_owner.get(cand)
            if owner is None or augment(owner, seen):
                slot_owner[cand] = gid
                assignment[gid] = cand
                return True
        return False

    for group in groups:
        if not solvable[group.index]:
            continue
        if not augment(group.index, set()):
            solvable[group.index] = False
            reasons.append(
                f"第 {group.index + 1} 组：合法校验槽均被其他组占用且无法腾挪，"
                "二分图匹配失败（无空槽可发校验包）")

    feasible = all(solvable.values())

    # ---- 落位校验包 + 计算 XOR
    group_payloads: dict[int, list[bytes]] = {}
    for group in groups:
        blocks = [bytes.fromhex(p.payload_hex[2:])
                  for p in plans[group.index]["data"]]
        group_payloads[group.index] = blocks
        if solvable[group.index]:
            link, slot = assignment[group.index]
            parity_bytes = xor_bytes(blocks)
            parity = PlacedPacket(
                group=group.index, role=ROLE_PARITY, index=DATA_PACKETS_PER_GROUP,
                link=link, slot=slot, send_ms=send_time_ms(slot),
                arrive_ms=arrive(link, slot), payload="",
                payload_hex=to_hex(parity_bytes))
            plans[group.index]["parity"] = parity
            occupied[link][slot] = parity
        else:
            plans[group.index]["parity"] = None

    # ---- 组装每组对外结构
    group_out: list[dict[str, Any]] = []
    for group in groups:
        plan = plans[group.index]
        data_out = [_packet_dict(p) for p in plan["data"]]
        parity_pkt = plan["parity"]
        all_pkts = list(plan["data"]) + ([parity_pkt] if parity_pkt else [])
        # 最坏情形收齐时刻：丢任意一个包后，剩余包中最晚到达者
        worst_complete = None
        if parity_pkt:
            # 最坏情形：丢任意一个包后，剩余 3 包中最晚到达者
            worst_complete = max(
                max(p.arrive_ms for j, p in enumerate(all_pkts) if j != dropped)
                for dropped in range(len(all_pkts)))
        group_out.append({
            "index": group.index,
            "deadline_ms": group.deadline_ms,
            "last_data_slot": group.last_data_slot,
            "payload_size": group.packets[0].size,
            "packets": data_out,
            "parity": _packet_dict(parity_pkt) if parity_pkt else None,
            "worst_complete_ms": worst_complete,
            "feasible": solvable[group.index],
            "reasons": plan["reasons"],
        })

    result: dict[str, Any] = {
        "feasible": feasible,
        "reasons": reasons,
        "config": {
            "delay_l1_ms": delay_l1_ms,
            "delay_l2_ms": delay_l2_ms,
            "max_burst": burst,
            "slot_ms": SLOT_MS,
            "slot_count": SLOT_COUNT,
            "group_count": len(groups),
        },
        "groups": group_out,
        "occupied_slots": _occupied_grid(occupied),
        "checks": [],
    }
    if feasible:
        result["checks"] = _verify_schedule(result, delays, burst)
    return result


def _packet_dict(pkt: PlacedPacket) -> dict[str, Any]:
    return {
        "group": pkt.group,
        "role": pkt.role,
        "index": pkt.index,
        "link": pkt.link,
        "slot": pkt.slot,
        "send_ms": pkt.send_ms,
        "arrive_ms": pkt.arrive_ms,
        "payload": pkt.payload,
        "payload_hex": pkt.payload_hex,
    }


def _occupied_grid(occupied: dict[str, dict[int, PlacedPacket]]
                   ) -> dict[str, list[dict[str, Any] | None]]:
    grid: dict[str, list[dict[str, Any] | None]] = {}
    for link in LINKS:
        row: list[dict[str, Any] | None] = []
        for slot in range(SLOT_COUNT):
            pkt = occupied[link].get(slot)
            row.append(_packet_dict(pkt) if pkt else None)
        grid[link] = row
    return grid


def _verify_schedule(result: dict[str, Any], delays: dict[str, int],
                     burst: int) -> list[dict[str, Any]]:
    """排程自检：穷举两条链路上所有长度 1..burst 的连续丢包段回放核对。"""
    checks: list[dict[str, Any]] = []

    def check(name: str, ok: bool, detail: str) -> None:
        checks.append({"name": name, "ok": bool(ok), "detail": detail})

    # 1) 一槽一包
    clash = False
    clash_detail: list[str] = []
    for link in LINKS:
        seen: dict[int, str] = {}
        for g in result["groups"]:
            for pkt in g["packets"] + ([g["parity"]] if g["parity"] else []):
                if pkt["link"] != link:
                    continue
                if pkt["slot"] in seen:
                    clash = True
                    clash_detail.append(
                        f"{link} 槽 {pkt['slot']}：{seen[pkt['slot']]} 与 "
                        f"组{pkt['group'] + 1}冲突")
                seen[pkt["slot"]] = f"组{pkt['group'] + 1}"
    check("每条链路每个槽至多一包", not clash,
          "；".join(clash_detail) if clash_detail else "全部 160 个槽位无冲突")

    # 2) 校验槽在该组最后数据槽之后
    bad_order = [g["index"] for g in result["groups"]
                 if g["parity"] and g["parity"]["slot"] <= g["last_data_slot"]]
    check("校验包晚于本组最后一个数据槽", not bad_order,
          "违规组：" + ",".join(str(i + 1) for i in bad_order) if bad_order
          else "各组校验槽均位于最后数据槽之后的空槽")

    # 3) XOR 正确性：P ⊕ D0 ⊕ D1 ⊕ D2 == 0
    xor_bad: list[int] = []
    for g in result["groups"]:
        blocks = [bytes.fromhex(p["payload_hex"][2:]) for p in g["packets"]]
        parity = bytes.fromhex(g["parity"]["payload_hex"][2:])
        if xor_bytes(blocks + [parity]) != bytes(len(parity)):
            xor_bad.append(g["index"] + 1)
    check("XOR 校验值正确（P = D0⊕D1⊕D2）", not xor_bad,
          "错误组：" + ",".join(map(str, xor_bad)) if xor_bad
          else "逐字节异或核对全部通过")

    # 4) 同链同组槽距 ≥ L
    spacing_bad: list[str] = []
    for g in result["groups"]:
        all_pkts = g["packets"] + [g["parity"]]
        for link in LINKS:
            slots = sorted(p["slot"] for p in all_pkts if p["link"] == link)
            for a, b in zip(slots, slots[1:]):
                if b - a < burst:
                    spacing_bad.append(f"组{g['index'] + 1}/{link}:{a}-{b}")
    check(f"同链同组包槽距 ≥ {burst}（任意长度 {burst} 突发至多丢一包）",
          not spacing_bad, "；".join(spacing_bad) if spacing_bad
          else "所有同链同组包对满足槽距约束")

    # 5) 全部到达时刻 ≤ 截止
    late = [f"组{g['index'] + 1}" for g in result["groups"]
            for p in g["packets"] + [g["parity"]]
            if p["arrive_ms"] > g["deadline_ms"]]
    check("四个包均在截止时刻前/当刻到达", not late,
          "超时：" + ",".join(late) if late else "各组数据包与校验包均满足时限")

    # 6) 穷举回放：无丢包 + 两条链路上所有长度 1..L 连续段
    failures: list[str] = []
    total_cases = 1
    replay = run_replay(result, loss_link=None, loss_start=0, loss_len=0)
    for g in replay["groups"]:
        if not g["completed"] or g["complete_ms"] > g["deadline_ms"]:
            failures.append("无丢包/" + f"组{g['index'] + 1}")
    for link in LINKS:
        for length in range(1, burst + 1):
            for start in range(0, SLOT_COUNT - length + 1):
                total_cases += 1
                replay = run_replay(result, loss_link=link,
                                    loss_start=start, loss_len=length)
                for g in replay["groups"]:
                    if not g["completed"] or g["complete_ms"] > g["deadline_ms"]:
                        failures.append(
                            f"{link}[{start}..{start + length - 1}]/组{g['index'] + 1}")
    check(f"穷举 {total_cases} 种丢包情形（含无丢包）全部按期收齐",
          not failures, "失败：" + "；".join(failures[:5]) if failures
          else f"{total_cases} 种情形下各组均可恢复且不晚于截止时刻")

    return checks


# ---------------------------------------------------------------- 丢包回放


def run_replay(schedule: dict[str, Any], loss_link: str | None,
               loss_start: int, loss_len: int) -> dict[str, Any]:
    """按给定丢包段回放一份排程，返回每组收齐/恢复结果与确定性事件时间线。

    loss_link=None 或 loss_len=0 表示无丢包。
    丢包段为槽位闭区间 [loss_start, loss_start + loss_len)，落在该链路上的
    包（数据/校验一视同仁）全部丢失。
    """
    if loss_link is not None and loss_link not in LINKS:
        raise SchedulerValidationError("丢包链路只能是 L1 或 L2")
    if loss_link is not None:
        if not (1 <= loss_len <= MAX_BURST_MAX):
            raise SchedulerValidationError("丢包长度需在 1–4 之间")
        if not (0 <= loss_start < SLOT_COUNT) or \
                loss_start + loss_len > SLOT_COUNT:
            raise SchedulerValidationError(
                f"丢包段超出 0–{SLOT_COUNT - 1} 槽范围")

    lost_slots = set(range(loss_start, loss_start + loss_len)) if loss_link else set()
    groups_out: list[dict[str, Any]] = []
    timeline: list[dict[str, Any]] = []

    for g in schedule["groups"]:
        all_pkts = list(g["packets"])
        if g.get("parity"):
            all_pkts.append(g["parity"])
        lost: list[dict[str, Any]] = []
        survived: list[dict[str, Any]] = []
        for pkt in all_pkts:
            if loss_link and pkt["link"] == loss_link and pkt["slot"] in lost_slots:
                lost.append(pkt)
            else:
                survived.append(pkt)

        for pkt in sorted(survived, key=lambda p: (p["arrive_ms"], p["role"], p["index"])):
            timeline.append({
                "ts": pkt["arrive_ms"], "type": "arrive",
                "group": g["index"], "role": pkt["role"], "index": pkt["index"],
                "link": pkt["link"], "slot": pkt["slot"],
                "payload_hex": pkt["payload_hex"],
            })

        data_survived = [p for p in survived if p["role"] == ROLE_DATA]
        parity_survived = next((p for p in survived if p["role"] == ROLE_PARITY), None)
        recovered_index: int | None = None
        recovered_hex: str | None = None
        recovered_text: str | None = None

        if len(data_survived) == DATA_PACKETS_PER_GROUP:
            completed = True
            complete_ms = max(p["arrive_ms"] for p in data_survived)
            method = "original"
        elif len(data_survived) == DATA_PACKETS_PER_GROUP - 1 and parity_survived:
            # 缺一个原包：P ⊕ 两个到达原包 = 缺失原包
            missing = next(p["index"] for p in g["packets"]
                           if p["index"] not in {p2["index"] for p2 in data_survived})
            blocks = [bytes.fromhex(parity_survived["payload_hex"][2:])]
            blocks += [bytes.fromhex(p["payload_hex"][2:]) for p in data_survived]
            recovered = xor_bytes(blocks)
            recovered_index = missing
            recovered_hex = to_hex(recovered)
            recovered_text = decode_lossy(recovered)
            completed = True
            complete_ms = max(p["arrive_ms"] for p in survived)
            method = "recovered"
            timeline.append({
                "ts": complete_ms, "type": "recover", "group": g["index"],
                "role": ROLE_DATA, "index": missing,
                "payload_hex": recovered_hex,
            })
        else:
            completed = False
            complete_ms = None
            method = "failed"
            # 无法恢复也写一条收尾事件（时间取最后一个到达包时刻），时间线可完整呈现失败
            fail_ts = max((p["arrive_ms"] for p in survived), default=0)
            timeline.append({
                "ts": fail_ts, "type": "complete", "group": g["index"],
                "method": method, "deadline_ms": g["deadline_ms"],
                "on_time": False,
            })

        if completed:
            timeline.append({
                "ts": complete_ms, "type": "complete", "group": g["index"],
                "method": method, "deadline_ms": g["deadline_ms"],
                "on_time": complete_ms <= g["deadline_ms"],
            })

        # 交付内容：三个原包（恢复的包标注来源）
        delivered: list[dict[str, Any]] = []
        for spec in g["packets"]:
            if spec["index"] == recovered_index:
                delivered.append({
                    "index": spec["index"], "recovered": True,
                    "payload_hex": recovered_hex, "payload_text": recovered_text,
                    "arrive_ms": complete_ms,
                })
            else:
                delivered.append({
                    "index": spec["index"], "recovered": False,
                    "payload_hex": spec["payload_hex"],
                    "payload_text": spec["payload"],
                    "arrive_ms": next(p["arrive_ms"] for p in data_survived
                                      if p["index"] == spec["index"])
                    if any(p["index"] == spec["index"] for p in data_survived) else None,
                })

        groups_out.append({
            "index": g["index"],
            "deadline_ms": g["deadline_ms"],
            "completed": completed,
            "on_time": completed and complete_ms <= g["deadline_ms"],
            "complete_ms": complete_ms,
            "method": method,
            "recovered_index": recovered_index,
            "recovered_hex": recovered_hex,
            "recovered_text": recovered_text,
            "lost": [{"role": p["role"], "index": p["index"],
                      "link": p["link"], "slot": p["slot"]} for p in lost],
            "delivered": delivered,
        })

    timeline.sort(key=lambda e: (e["ts"], 0 if e["type"] == "arrive" else 1,
                                 e["group"], e.get("index", 0)))
    return {
        "loss": {"link": loss_link, "start": loss_start, "length": loss_len,
                 "slots": sorted(lost_slots)},
        "groups": groups_out,
        "timeline": timeline,
        "all_on_time": all(g["on_time"] for g in groups_out),
        "max_ts": max((e["ts"] for e in timeline), default=0),
    }
