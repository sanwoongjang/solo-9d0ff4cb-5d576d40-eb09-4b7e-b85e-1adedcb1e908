"""VXLAN EVPN migration replay engine (stdlib only).

Modelling rules (see README.md):
  * A RIB entry is keyed per receiver VTEP by (VNI, normalized MAC).
  * Each entry stores the *best* advertisement still valid on that VTEP.
  * Higher mobility sequence number wins; ties are broken by lower source IP.
  * A withdraw only removes the advertisement coming from that same source
    VTEP (originator).  Advertisements from other origins are untouched.
  * A RIB entry survives as long as at least one source still advertises it.
  * Two VNIs may legitimately carry the same MAC; VNI is part of every key.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def normalize_mac(mac: str) -> str:
    """Normalize a MAC to lower-case colon form ``aa:bb:..``.

    Accepts ``aabb.ccdd.eeff`` (Cisco), ``aa-bb-..`` (dash) and the usual
    colon forms.  Raises ValueError on malformed input.
    """
    if not isinstance(mac, str):
        raise ValueError("MAC must be a string")
    raw = mac.strip().lower()
    if "." in raw and ":" not in raw and "-" not in raw:
        parts = raw.split(".")
        if len(parts) != 3 or any(len(p) != 4 for p in parts):
            raise ValueError(f"invalid dotted MAC: {mac}")
        raw = "".join(parts)
        digits = raw
    else:
        digits = raw.replace(":", "").replace("-", "").replace(".", "")
    if len(digits) != 12:
        raise ValueError(f"invalid MAC: {mac}")
    try:
        int(digits, 16)
    except ValueError as exc:  # pragma: no cover - defensive
        raise ValueError(f"invalid MAC: {mac}") from exc
    return ":".join(digits[i : i + 2] for i in range(0, 12, 2))


def normalize_vni(vni: Any) -> int:
    try:
        value = int(str(vni).strip())
    except (TypeError, ValueError) as exc:
        raise ValueError(f"invalid VNI: {vni}") from exc
    if not 0 < value < (1 << 24):
        raise ValueError(f"VNI out of range: {vni}")
    return value


# ---------------------------------------------------------------------------
# data structures
# ---------------------------------------------------------------------------

@dataclass
class Route:
    """One EVPN type-2 MAC advertisement as held in a receiver's RIB."""

    vni: int
    mac: str
    origin: str          # VTEP that originated the advertisement
    seq: int             # mobility sequence number
    received_step: int   # step index at which this receiver learned it

    def as_dict(self) -> dict[str, Any]:
        return {
            "vni": self.vni,
            "mac": self.mac,
            "origin": self.origin,
            "seq": self.seq,
            "received_step": self.received_step,
        }


@dataclass
class StepState:
    index: int
    title: str
    narrative: str
    # (vni, mac) -> vtep where the VM is actually attached right now
    attachment: dict[tuple[int, str], str]
    attachment_log: list[dict[str, Any]]
    # vtep -> key -> best Route currently valid on that VTEP
    ribs: dict[str, dict[tuple[int, str], Route]]
    # vtep -> list of human-readable EVPN events received at this step
    events: dict[str, list[dict[str, Any]]]
    # every advertisement/withdraw event, with per-receiver effect flags
    control_events: list[dict[str, Any]]


# ---------------------------------------------------------------------------
# replay
# ---------------------------------------------------------------------------

def _check_vtep(vtep: str, known: set[str]) -> None:
    if vtep not in known:
        raise ValueError(f"unknown VTEP: {vtep}")


def replay(scenario: dict[str, Any]) -> list[StepState]:
    """Replay the whole scenario and return the state after every step."""
    vteps: list[dict[str, str]] = scenario["vteps"]
    vtep_ids = {v["id"] for v in vteps}

    attachment: dict[tuple[int, str], str] = {}
    attachment_log: list[dict[str, Any]] = []
    # vtep -> key -> {origin -> Route}
    rib_sources: dict[str, dict[tuple[int, str], dict[str, Route]]] = {
        v["id"]: {} for v in vteps
    }
    states: list[StepState] = []

    for idx, step in enumerate(scenario["steps"]):
        ribs_best: dict[str, dict[tuple[int, str], Route]] = {
            v["id"]: {} for v in vteps
        }
        events: dict[str, list[dict[str, Any]]] = {v["id"]: [] for v in vteps}
        control_events: list[dict[str, Any]] = []

        for ev in step.get("events", []):
            kind = ev["type"]

            if kind in ("attach", "detach"):
                vni = normalize_vni(ev["vni"])
                mac = normalize_mac(ev["mac"])
                vtep = ev["vtep"]
                _check_vtep(vtep, vtep_ids)
                key = (vni, mac)
                before = attachment.get(key)
                if kind == "attach":
                    attachment[key] = vtep
                    action = "attached"
                else:
                    attachment.pop(key, None)
                    action = "detached"
                entry = {
                    "step": idx,
                    "action": action,
                    "vni": vni,
                    "mac": mac,
                    "vtep": vtep,
                    "before": before,
                    "after": attachment.get(key),
                }
                attachment_log.append(entry)
                continue

            if kind not in ("advertise", "withdraw"):
                raise ValueError(f"unknown event type: {kind}")

            vni = normalize_vni(ev["vni"])
            mac = normalize_mac(ev["mac"])
            origin = ev["origin"]
            _check_vtep(origin, vtep_ids)
            seq = int(ev.get("seq", 0))
            receivers = ev.get("receivers", [v["id"] for v in vteps])
            for r in receivers:
                _check_vtep(r, vtep_ids)
            key = (vni, mac)
            per_receiver: list[dict[str, Any]] = []

            for r in receivers:
                table = rib_sources[r].setdefault(key, {})
                if kind == "advertise":
                    old = table.get(origin)
                    if old is not None and old.seq > seq:
                        effect = "ignored_lower_seq"
                    else:
                        table[origin] = Route(vni, mac, origin, seq, idx)
                        effect = "updated" if old is not None else "installed"
                else:  # withdraw: only the same origin's route is removed
                    if origin in table:
                        del table[origin]
                        effect = "withdrawn"
                        if not table:
                            rib_sources[r].pop(key, None)
                    else:
                        effect = "no_match"
                events[r].append(
                    {
                        "kind": kind,
                        "vni": vni,
                        "mac": mac,
                        "origin": origin,
                        "seq": seq,
                        "effect": effect,
                    }
                )
                per_receiver.append({"vtep": r, "effect": effect})

            control_events.append(
                {
                    "step": idx,
                    "kind": kind,
                    "vni": vni,
                    "mac": mac,
                    "origin": origin,
                    "seq": seq,
                    "receivers": per_receiver,
                }
            )

        # collapse per-source routes to the single best route per (vni, mac)
        for vtep_id in vtep_ids:
            for key, sources in rib_sources[vtep_id].items():
                if not sources:
                    continue
                best = min(
                    sources.values(),
                    key=lambda r: (-r.seq, r.origin),
                )
                ribs_best[vtep_id][key] = best

        states.append(
            StepState(
                index=idx,
                title=step["title"],
                narrative=step.get("narrative", ""),
                attachment=dict(attachment),
                attachment_log=list(attachment_log),
                ribs=ribs_best,
                events=events,
                control_events=control_events,
            )
        )

    return states


# ---------------------------------------------------------------------------
# unicast probe
# ---------------------------------------------------------------------------

def probe(
    state: StepState,
    sender: str,
    vni: int,
    mac: str,
    vtep_ids: set[str],
) -> dict[str, Any]:
    """Simulate one sender transmitting a unicast frame to (vni, mac)."""
    if sender not in vtep_ids:
        raise ValueError(f"unknown sender VTEP: {sender}")
    key = (vni, mac)
    rib = state.ribs.get(sender, {})
    best = rib.get(key)

    result: dict[str, Any] = {
        "sender": sender,
        "vni": vni,
        "mac": mac,
        "selected_vtep": None,
        "selected_route": None,
        "delivered": False,
        "drop_stage": None,
        "detail": "",
    }

    if best is None:
        result["drop_stage"] = "ingress_lookup_miss"
        result["detail"] = (
            f"{sender} 的 VNI {vni} RIB 中没有 {mac} 的有效通告，"
            "入向 VTEP 查不到封装目的 VTEP，报文在入端被丢弃（无法泛洪单播）。"
        )
        return result

    result["selected_vtep"] = best.origin
    result["selected_route"] = best.as_dict()

    actual = state.attachment.get(key)
    if actual == best.origin:
        result["delivered"] = True
        result["detail"] = (
            f"{sender} 依据本地 RIB（来源 {best.origin}，移动序号 {best.seq}）"
            f"将 VNI {vni} 报文 VXLAN 封装发往 {best.origin}；"
            f"目的 VM 实际接入 {best.origin} 的同一 VNI {vni}，解封装后投递成功。"
        )
        return result

    # control plane points somewhere the VM is not attached in this VNI
    result["drop_stage"] = "egress_vni_miss"
    if actual is None:
        loc = "该 VNI 下当前没有任何实际接入记录"
    else:
        loc = f"VM 实际接入在 {actual} 的 VNI {vni}"
    result["detail"] = (
        f"{sender} 依据本地 RIB（来源 {best.origin}，移动序号 {best.seq}）"
        f"将报文封装发往 {best.origin}；但 {loc}，"
        f"{best.origin} 解封装后在该 VNI 的接入表中查不到此 MAC，"
        "报文在出端被丢弃——这是控制面与数据面不一致的首个丢包环节。"
    )
    return result


def state_to_dict(
    state: StepState, vteps: list[dict[str, str]], senders: list[str]
) -> dict[str, Any]:
    """Serialize a step state for the JSON API / template."""
    vtep_ids = [v["id"] for v in vteps]
    return {
        "index": state.index,
        "title": state.title,
        "narrative": state.narrative,
        "senders": senders,
        "vteps": vteps,
        "attachment": [
            {"vni": vni, "mac": mac, "vtep": vtep}
            for (vni, mac), vtep in sorted(
                state.attachment.items(), key=lambda x: (x[0][0], x[0][1])
            )
        ],
        "attachment_log": state.attachment_log,
        "ribs": {
            vtep_id: [
                route.as_dict()
                for _, route in sorted(
                    state.ribs[vtep_id].items(), key=lambda x: (x[0][0], x[0][1])
                )
            ]
            for vtep_id in vtep_ids
        },
        "events": state.events,
        "control_events": state.control_events,
    }
