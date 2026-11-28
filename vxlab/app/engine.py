"""VXLAN EVPN migration replay engine (stdlib only).

Modelling rules (see README.md):
  * A RIB entry is keyed per receiver VTEP by (VNI, normalized MAC).
  * Each entry stores the *best* advertisement still valid on that VTEP.
  * Higher mobility sequence number wins; ties are broken by lower source IP.
  * A withdraw only removes the advertisement coming from that same source
    VTEP (originator).  Advertisements from other origins are untouched; if
    the withdrawn route was the preferred one, the best surviving alternative
    becomes active immediately.
  * A RIB entry survives as long as at least one source still advertises it.
  * Two VNIs may legitimately carry the same MAC; VNI is part of every key.

Long-record support
-------------------
Materialising every intermediate state (attachment dict + RIB + cumulative
attachment log) for a ten-thousand-step record is quadratic in memory.
``ReplayStore`` instead keeps a bounded set of checkpoints:

  * at most ``RESIDENT_STATE_LIMIT`` (64) full attachment+RIB states are
    resident: at most 62 persistent checkpoints plus the one replay
    workspace built for the query in flight;
  * the cumulative attachment log exists exactly once, in the store;
  * each step/probe query replays at most ``MAX_REPLAY_STEPS`` (200) steps
    from the closest checkpoint at or before the requested step.

Checkpoints snapshot the *per-origin* RIB (not just the collapsed best route)
so that withdrawing a preferred advertisement can immediately promote the
best still-valid alternative.
"""

from __future__ import annotations

from bisect import bisect_right
from dataclasses import dataclass
from itertools import islice
import sys
from typing import Any


# ---------------------------------------------------------------------------
# public limits
# ---------------------------------------------------------------------------

RESIDENT_STATE_LIMIT = 64
"""Maximum number of full attachment-table + RIB states held at once."""

MAX_REPLAY_STEPS = 200
"""Maximum number of steps replayed for one step/probe query."""

# 64 resident states: at most 62 persistent checkpoints, one replay workspace,
# one spare so the invariant holds even while a response is being serialized.
_PERSISTENT_CHECKPOINT_LIMIT = RESIDENT_STATE_LIMIT - 2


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

@dataclass(frozen=True)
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
    attachment_log: Any
    # vtep -> key -> best Route currently valid on that VTEP
    ribs: dict[str, dict[tuple[int, str], Route]]
    # vtep -> list of human-readable EVPN events received at this step
    events: dict[str, list[dict[str, Any]]]
    # every advertisement/withdraw event, with per-receiver effect flags
    control_events: list[dict[str, Any]]


class LogView:
    """Read-only prefix view of the store's single cumulative attachment log.

    Holds no entries of its own: just the master list and a cut length, so
    serializing a step never duplicates the cumulative log inside the store.
    """

    __slots__ = ("_entries", "_count")

    def __init__(self, entries: list[dict[str, Any]], count: int):
        self._entries = entries
        self._count = count

    def __len__(self) -> int:
        return self._count

    def __iter__(self):
        # itertools.islice iterates the master list without copying a prefix.
        return islice(self._entries, self._count)

    def __getitem__(self, item):
        if isinstance(item, slice):
            return self._entries[: self._count][item]
        if item < 0:
            item += self._count
        if not 0 <= item < self._count:
            raise IndexError(item)
        return self._entries[item]

    def to_list(self) -> list[dict[str, Any]]:
        """Materialise the prefix once for one API response."""
        return self._entries[: self._count]


# Internal RIB shape: vtep -> key -> origin -> Route
SourceRib = dict[str, dict[tuple[int, str], dict[str, Route]]]
RibBest = dict[str, dict[tuple[int, str], Route]]
AttachmentLog = list[dict[str, Any]]


def best_route(sources: dict[str, Route]) -> Route:
    """Pick the preferred advertisement: highest seq, then lowest origin."""
    return min(sources.values(), key=lambda r: (-r.seq, r.origin))


def collapse_rib(sources: SourceRib, vtep_ids: list[str]) -> RibBest:
    """Collapse a per-origin RIB to the single best route per key."""
    best: RibBest = {vtep_id: {} for vtep_id in vtep_ids}
    for vtep_id in vtep_ids:
        for key, routes in sources[vtep_id].items():
            if routes:
                best[vtep_id][key] = best_route(routes)
    return best


def clone_sources(sources: SourceRib) -> SourceRib:
    """Deep-enough copy of the per-origin RIB (Route values are immutable)."""
    return {
        vtep_id: {key: dict(routes) for key, routes in table.items()}
        for vtep_id, table in sources.items()
    }


# ---------------------------------------------------------------------------
# validation / compilation
# ---------------------------------------------------------------------------

def _check_vtep(vtep: str, known: set[str]) -> None:
    if vtep not in known:
        raise ValueError(f"unknown VTEP: {vtep}")


def compile_events(scenario: dict[str, Any]) -> list[list[dict[str, Any]]]:
    """Validate and normalize every step's events once, up front."""
    vtep_ids = [v["id"] for v in scenario["vteps"]]
    vtep_set = set(vtep_ids)
    compiled: list[list[dict[str, Any]]] = []
    for step in scenario["steps"]:
        out: list[dict[str, Any]] = []
        for ev in step.get("events", []):
            kind = ev["type"]
            entry: dict[str, Any] = {"type": kind}
            if kind in ("attach", "detach"):
                entry["vni"] = normalize_vni(ev["vni"])
                entry["mac"] = normalize_mac(ev["mac"])
                entry["vtep"] = ev["vtep"]
                _check_vtep(entry["vtep"], vtep_set)
            elif kind in ("advertise", "withdraw"):
                entry["vni"] = normalize_vni(ev["vni"])
                entry["mac"] = normalize_mac(ev["mac"])
                entry["origin"] = ev["origin"]
                _check_vtep(entry["origin"], vtep_set)
                entry["seq"] = int(ev.get("seq", 0))
                receivers = ev.get("receivers", vtep_ids)
                for receiver in receivers:
                    _check_vtep(receiver, vtep_set)
                entry["receivers"] = list(receivers)
            else:
                raise ValueError(f"unknown event type: {kind}")
            out.append(entry)
        compiled.append(out)
    return compiled


# ---------------------------------------------------------------------------
# step application
# ---------------------------------------------------------------------------

def apply_step(
    idx: int,
    events: list[dict[str, Any]],
    attachment: dict[tuple[int, str], str],
    sources: SourceRib,
    vtep_ids: list[str],
    attachment_log: AttachmentLog | None = None,
) -> tuple[dict[str, list[dict[str, Any]]], list[dict[str, Any]]]:
    """Apply one compiled step in place.

    Returns ``(per_vtep_events, control_events)``.  Pass the store's single
    cumulative ``attachment_log`` to append to it, or ``None`` when replaying
    a checkpoint to answer a query (the store already owns the full log).
    """
    per_events: dict[str, list[dict[str, Any]]] = {v: [] for v in vtep_ids}
    control_events: list[dict[str, Any]] = []

    for ev in events:
        kind = ev["type"]

        if kind in ("attach", "detach"):
            vni, mac, vtep = ev["vni"], ev["mac"], ev["vtep"]
            key = (vni, mac)
            before = attachment.get(key)
            if kind == "attach":
                attachment[key] = vtep
                action = "attached"
            else:
                attachment.pop(key, None)
                action = "detached"
            if attachment_log is not None:
                attachment_log.append(
                    {
                        "step": idx,
                        "action": action,
                        "vni": vni,
                        "mac": mac,
                        "vtep": vtep,
                        "before": before,
                        "after": attachment.get(key),
                    }
                )
            continue

        vni, mac = ev["vni"], ev["mac"]
        origin, seq = ev["origin"], ev["seq"]
        key = (vni, mac)
        per_receiver: list[dict[str, Any]] = []

        for receiver in ev["receivers"]:
            table = sources[receiver].setdefault(key, {})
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
                        sources[receiver].pop(key, None)
                else:
                    effect = "no_match"
            per_events[receiver].append(
                {
                    "kind": kind,
                    "vni": vni,
                    "mac": mac,
                    "origin": origin,
                    "seq": seq,
                    "effect": effect,
                }
            )
            per_receiver.append({"vtep": receiver, "effect": effect})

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

    return per_events, control_events


# ---------------------------------------------------------------------------
# bounded-memory replay store
# ---------------------------------------------------------------------------

class ReplayStore:
    """Replay a (possibly very long) scenario with bounded resident state.

    One full pass at construction time validates the record, builds the single
    cumulative attachment log and snapshots the attachment table + per-origin
    RIB every ``checkpoint_interval`` steps.  Queries then re-derive the
    requested step from the nearest preceding checkpoint.
    """

    def __init__(self, scenario: dict[str, Any]):
        self.scenario_id = scenario["id"]
        self.title = scenario["title"]
        self.vteps = scenario["vteps"]
        self.vtep_ids = [v["id"] for v in self.vteps]
        self.senders = list(scenario.get("senders", []))
        self.vms = scenario.get("vms", [])
        self.titles = [s["title"] for s in scenario["steps"]]
        self.narratives = [s.get("narrative", "") for s in scenario["steps"]]
        self.step_count = len(scenario["steps"])

        self._compiled = compile_events(scenario)
        # Single copy of the cumulative data-plane attachment log.
        self._attachment_log: AttachmentLog = []
        self._log_cuts: list[int] = [0] * (self.step_count + 1)
        self._checkpoints: dict[
            int,
            tuple[
                dict[tuple[int, str], str],
                SourceRib,
                dict[str, list[dict[str, Any]]],
                list[dict[str, Any]],
            ],
        ] = {}
        self._checkpoint_steps: list[int] = []

        self._interval = 1
        self._build()
        self._stats = {
            "step_queries": 0,
            "probe_queries": 0,
            "max_step_replay": 0,
            "max_probe_replay": 0,
            "replay_steps_total": 0,
        }
        # Persistent checkpoints plus the transient query workspace (rebuilt
        # attachment + per-origin RIB) and the collapsed RIB handed back.
        self._resident_peak = (
            len(self._checkpoints) + 2 if self._checkpoints else 0
        )

    # -- construction -----------------------------------------------------

    def _build(self) -> None:
        n = self.step_count
        if n == 0:
            return
        # Spread the persistent checkpoints evenly so that the resident-state
        # cap is always honoured.  ceil(n / 62) steps is then the worst-case
        # replay distance; for records up to 62 * MAX_REPLAY_STEPS (12,400)
        # steps that distance also stays within MAX_REPLAY_STEPS.
        interval = max(1, -(-n // _PERSISTENT_CHECKPOINT_LIMIT))
        self._interval = interval
        if interval > MAX_REPLAY_STEPS:
            # With at most 62 checkpoints resident, a record longer than
            # 62 * MAX_REPLAY_STEPS steps cannot honour the replay cap.
            print(
                f"warning: {n} steps needs a {interval}-step checkpoint interval; "
                f"the {MAX_REPLAY_STEPS}-step replay cap cannot be honoured "
                f"(supported up to {_PERSISTENT_CHECKPOINT_LIMIT * MAX_REPLAY_STEPS} steps)",
                file=sys.stderr,
            )
        checkpoint_steps = set(range(0, n, interval))
        self._checkpoint_steps = sorted(checkpoint_steps)

        attachment: dict[tuple[int, str], str] = {}
        sources: SourceRib = {v: {} for v in self.vtep_ids}

        for idx in range(n):
            per_events, control_events = apply_step(
                idx,
                self._compiled[idx],
                attachment,
                sources,
                self.vtep_ids,
                self._attachment_log,
            )
            self._log_cuts[idx + 1] = len(self._attachment_log)
            if idx in checkpoint_steps:
                # Snapshot *after* this step.  Replaying from it starts at
                # idx + 1, so every query replays at most interval - 1 steps.
                self._checkpoints[idx] = (
                    dict(attachment),
                    clone_sources(sources),
                    per_events,
                    control_events,
                )

    # -- introspection ----------------------------------------------------

    @property
    def checkpoint_interval(self) -> int:
        return self._interval

    @property
    def resident_states(self) -> int:
        """Peak count of full attachment+RIB states held at once.

        Includes the persistent checkpoints plus the query workspace and the
        collapsed RIB returned to one query.
        """
        return self._resident_peak

    @property
    def attachment_log_size(self) -> int:
        return len(self._attachment_log)

    @property
    def attachment_log_copies(self) -> int:
        """The cumulative log is stored once; queries only return slices."""
        return 1

    def step_meta(self) -> list[dict[str, Any]]:
        return [
            {
                "index": idx,
                "title": self.titles[idx],
                "narrative": self.narratives[idx],
            }
            for idx in range(self.step_count)
        ]

    def stats(self) -> dict[str, Any]:
        return {
            **self._stats,
            "resident_state_limit": RESIDENT_STATE_LIMIT,
            "persistent_checkpoints": len(self._checkpoints),
            "resident_states": self.resident_states,
            "checkpoint_interval": self._interval,
            "attachment_log_entries": len(self._attachment_log),
            "attachment_log_copies": 1,
            "max_replay_steps": MAX_REPLAY_STEPS,
        }

    # -- queries ----------------------------------------------------------

    def _require(self, idx: int) -> None:
        if not 0 <= idx < self.step_count:
            raise IndexError(f"step out of range: {idx}")

    def _replay_workspace(self, idx: int):
        """Return (attachment, per-origin RIB, events, control_events, replayed)."""
        self._require(idx)
        cp = self._checkpoint_steps[bisect_right(self._checkpoint_steps, idx) - 1]
        cp_attachment, cp_sources, cp_events, cp_control = self._checkpoints[cp]

        attachment = dict(cp_attachment)
        sources = clone_sources(cp_sources)
        per_events, control_events = cp_events, cp_control
        replayed = 0
        for step_idx in range(cp + 1, idx + 1):
            per_events, control_events = apply_step(
                step_idx,
                self._compiled[step_idx],
                attachment,
                sources,
                self.vtep_ids,
                None,
            )
            replayed += 1
        if replayed > MAX_REPLAY_STEPS:  # pragma: no cover - invariant guard
            raise RuntimeError(
                f"replayed {replayed} steps (limit {MAX_REPLAY_STEPS})"
            )
        return attachment, sources, per_events, control_events, replayed

    def _record(self, kind: str, replayed: int) -> None:
        if kind == "probe":
            self._stats["probe_queries"] += 1
            self._stats["max_probe_replay"] = max(
                self._stats["max_probe_replay"], replayed
            )
        else:
            self._stats["step_queries"] += 1
            self._stats["max_step_replay"] = max(
                self._stats["max_step_replay"], replayed
            )
        self._stats["replay_steps_total"] += replayed

    def state_at(self, idx: int, kind: str = "step") -> StepState:
        """Rebuild the state after step ``idx`` from the nearest checkpoint."""
        attachment, sources, events, control_events, replayed = (
            self._replay_workspace(idx)
        )
        self._record(kind, replayed)
        return StepState(
            index=idx,
            title=self.titles[idx],
            narrative=self.narratives[idx],
            attachment=attachment,
            # Zero-copy prefix view; the cumulative log itself is stored once.
            attachment_log=LogView(self._attachment_log, self._log_cuts[idx + 1]),
            ribs=collapse_rib(sources, self.vtep_ids),
            events=events,
            control_events=control_events,
        )

    def probe_state_at(self, idx: int) -> StepState:
        """Lightweight state for a probe (RIB + attachment only)."""
        attachment, sources, _events, _control, replayed = (
            self._replay_workspace(idx)
        )
        self._record("probe", replayed)
        return StepState(
            index=idx,
            title=self.titles[idx],
            narrative=self.narratives[idx],
            attachment=attachment,
            attachment_log=(),
            ribs=collapse_rib(sources, self.vtep_ids),
            events={},
            control_events=[],
        )


# ---------------------------------------------------------------------------
# compatibility helper: materialise every state (only for short records)
# ---------------------------------------------------------------------------

def replay(scenario: dict[str, Any]) -> list[StepState]:
    """Replay the whole scenario and return the state after every step."""
    vtep_ids = [v["id"] for v in scenario["vteps"]]
    compiled = compile_events(scenario)
    attachment: dict[tuple[int, str], str] = {}
    attachment_log: AttachmentLog = []
    sources: SourceRib = {v: {} for v in vtep_ids}
    states: list[StepState] = []

    for idx, step in enumerate(scenario["steps"]):
        per_events, control_events = apply_step(
            idx, compiled[idx], attachment, sources, vtep_ids, attachment_log
        )
        states.append(
            StepState(
                index=idx,
                title=step["title"],
                narrative=step.get("narrative", ""),
                attachment=dict(attachment),
                attachment_log=tuple(attachment_log),  # type: ignore[arg-type]
                ribs=collapse_rib(sources, vtep_ids),
                events=per_events,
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

    # Delivery is judged against the attachment table of the queried step.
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
        "attachment_log": state.attachment_log.to_list()
        if isinstance(state.attachment_log, LogView)
        else list(state.attachment_log),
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
