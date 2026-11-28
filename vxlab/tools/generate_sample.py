"""Generate a 10,000-step VXLAN/EVPN VM migration record.

Same top-level structure as the built-in 7-step sample:

    {"id", "title", "vteps", "senders", "vms", "steps": [{"title",
     "narrative", "events": [...]}, ...]}

The record walks ``VM_COUNT`` VMs through the four VTEPs one heat-migration
at a time.  Every third step moves the currently migrating VM (detach on the
old leaf, attach on the new leaf); that data-plane move is followed by
control-plane events which are deliberately a few steps behind/ahead, so the
record exercises:

  * stale advertisements (data plane moved, RIB still points at the old VTEP);
  * partial advertisement propagation (only some receivers get the update);
  * same-origin withdraws that must fall back to another origin's still
    valid advertisement;
  * control-plane-ahead-of-data-plane windows (egress VNI miss).

Run:  python3 tools/generate_sample.py [out.json]
"""

from __future__ import annotations

import json
import sys

VTEP_IDS = ["leaf1", "leaf2", "leaf3", "leaf4"]
SENDERS = ["leaf2", "leaf3"]
VNI = 100
MAC_BASE = 0x001A2B3C0000
TOTAL_STEPS = 10_000
VM_COUNT = 40
ALL = list(VTEP_IDS)


def mac_for(vm: int) -> str:
    digits = f"{MAC_BASE + vm:012x}"
    return ":".join(digits[i : i + 2] for i in range(0, 12, 2))


def step(title: str, narrative: str, events: list[dict]) -> dict:
    return {"title": title, "narrative": narrative, "events": events}


def attach(vm: int, vtep: str) -> dict:
    return {"type": "attach", "vni": VNI, "mac": mac_for(vm), "vtep": vtep}


def detach(vm: int, vtep: str) -> dict:
    return {"type": "detach", "vni": VNI, "mac": mac_for(vm), "vtep": vtep}


def adv(vm: int, origin: str, seq: int, receivers: list[str]) -> dict:
    return {
        "type": "advertise",
        "vni": VNI,
        "mac": mac_for(vm),
        "origin": origin,
        "seq": seq,
        "receivers": receivers,
    }


def withdraw(vm: int, origin: str, seq: int, receivers: list[str]) -> dict:
    return {
        "type": "withdraw",
        "vni": VNI,
        "mac": mac_for(vm),
        "origin": origin,
        "seq": seq,
        "receivers": receivers,
    }


def build() -> dict:
    vtep = {vm: VTEP_IDS[vm % len(VTEP_IDS)] for vm in range(VM_COUNT)}
    # Every VM also starts with a second origin advertising the same key at a
    # lower seq, so a withdraw of the preferred route must fall back to it.
    spare = {vm: VTEP_IDS[(vm + 2) % len(VTEP_IDS)] for vm in range(VM_COUNT)}
    seq = {vm: 100 for vm in range(VM_COUNT)}
    # Per-VM migration phase cycle: 0 data-plane move, 1 partial advertisement,
    # 2 withdraw of the old origin, 3 full advertisement / commit.
    phase = {vm: 0 for vm in range(VM_COUNT)}
    pending_new: dict[int, str] = {}

    steps: list[dict] = []
    steps.append(
        step(
            "步骤 0：批量迁移前稳态",
            "所有虚拟机已在各自主机接入，并已由接入端发布全网可达的 EVPN 通告。",
            [attach(vm, vtep[vm]) for vm in range(VM_COUNT)]
            + [adv(vm, spare[vm], 50, ALL) for vm in range(VM_COUNT)]
            + [adv(vm, vtep[vm], seq[vm], ALL) for vm in range(VM_COUNT)],
        )
    )

    cursor = 0
    while len(steps) < TOTAL_STEPS:
        vm = cursor % VM_COUNT
        ph = phase[vm]
        old = vtep[vm]

        if ph == 0:
            new = VTEP_IDS[(VTEP_IDS.index(old) + 1) % len(VTEP_IDS)]
            pending_new[vm] = new
            seq[vm] += 10
            # data plane moves first, control plane still points at old
            steps.append(
                step(
                    f"步骤 {len(steps)}：vm-{vm:02d} 从 {old} 迁移到 {new}（数据面）",
                    f"vm-{vm:02d} 的接入已切换到 {new}，控制面通告尚未更新，"
                    f"各 VTEP 仍按 {old} 的旧通告转发。",
                    [detach(vm, old), attach(vm, new)],
                )
            )
        elif ph == 1:
            new = pending_new[vm]
            # new advertisement reaches only part of the fabric
            receivers = [SENDERS[vm % 2], new]
            steps.append(
                step(
                    f"步骤 {len(steps)}：vm-{vm:02d} 新通告仅部分送达",
                    f"{new} 发布 seq {seq[vm]}，但只有 {', '.join(receivers)} 收到，"
                    "其余 VTEP 仍指向旧位置。",
                    [adv(vm, new, seq[vm], receivers)],
                )
            )
        elif ph == 2:
            # withdraw the old origin's route; receivers that never got the new
            # advertisement must fall back to the spare origin's valid route
            steps.append(
                step(
                    f"步骤 {len(steps)}：{old} 撤回 vm-{vm:02d} 旧通告",
                    f"{old} 撤回自己的旧通告；未收到新通告的 VTEP 回退到来源 "
                    f"{spare[vm]} 的备选通告。",
                    [withdraw(vm, old, seq[vm] - 10, ALL)],
                )
            )
        else:
            new = pending_new[vm]
            steps.append(
                step(
                    f"步骤 {len(steps)}：vm-{vm:02d} 通告补齐全网",
                    f"{new} 的 seq {seq[vm]} 通告补送到其余 VTEP，迁移收敛。",
                    [adv(vm, new, seq[vm], ALL)],
                )
            )
            vtep[vm] = new

        phase[vm] = (ph + 1) % 4
        cursor += 1

    return {
        "id": "vxlan-migration-10000",
        "title": "离线 VXLAN/EVPN 万步批量迁移回放样例",
        "vteps": [
            {"id": "leaf1", "ip": "10.0.0.1", "name": "Leaf-1 VTEP"},
            {"id": "leaf2", "ip": "10.0.0.2", "name": "Leaf-2 VTEP (发端 A)"},
            {"id": "leaf3", "ip": "10.0.0.3", "name": "Leaf-3 VTEP (发端 B)"},
            {"id": "leaf4", "ip": "10.0.0.4", "name": "Leaf-4 VTEP"},
        ],
        "senders": SENDERS,
        "vms": [
            {
                "name": f"vm-{vm:02d}",
                "vni": VNI,
                "mac": mac_for(vm),
                "note": f"批量迁移虚拟机，含备选来源 {spare[vm]}",
            }
            for vm in range(VM_COUNT)
        ],
        "steps": steps[:TOTAL_STEPS],
    }


def main() -> None:
    out = sys.argv[1] if len(sys.argv) > 1 else "samples/scenario_10000.json"
    scenario = build()
    with open(out, "w", encoding="utf-8") as handle:
        json.dump(scenario, handle, ensure_ascii=False, separators=(",", ":"))
    print(f"wrote {out}: {len(scenario['steps'])} steps")


if __name__ == "__main__":
    main()
