"""Flask entrypoint: offline VXLAN/EVPN migration troubleshooting page."""

from __future__ import annotations

import os
import sys

from flask import Flask, jsonify, render_template, request

from engine import (
    RESIDENT_STATE_LIMIT,
    MAX_REPLAY_STEPS,
    ReplayStore,
    normalize_mac,
    normalize_vni,
    probe,
    state_to_dict,
)
from scenario import build_scenario, load_scenario


def resolve_scenario_path() -> str | None:
    """A local JSON scenario may be given by CLI argument or env variable."""
    if len(sys.argv) > 1 and sys.argv[1].strip():
        return sys.argv[1].strip()
    env_path = os.environ.get("VXLAB_SCENARIO", "").strip()
    return env_path or None


def load_active_scenario() -> tuple[dict, str | None]:
    path = resolve_scenario_path()
    if path is None:
        return build_scenario(), None
    return load_scenario(path), path


def create_app(scenario: dict | None = None) -> Flask:
    app = Flask(__name__)

    if scenario is None:
        scenario, source_path = load_active_scenario()
    else:
        source_path = None

    store = ReplayStore(scenario)
    vtep_ids = {v["id"] for v in scenario["vteps"]}
    senders = store.senders
    last = store.step_count - 1

    app.config["VXLAB_STORE"] = store
    app.config["VXLAB_SOURCE"] = source_path

    def step_or_400(raw):
        try:
            idx = int(raw)
        except (TypeError, ValueError):
            return None, (jsonify(error="step 必须是整数"), 400)
        if not 0 <= idx <= last:
            return None, (jsonify(error=f"step 越界，允许 0..{last}"), 400)
        return idx, None

    @app.get("/")
    def index():
        # Only lean metadata goes into the page: a 10,000-step record's full
        # event list (and its 10,000 titles) must never be embedded in HTML.
        scenario_meta = {
            "id": scenario["id"],
            "title": scenario["title"],
            "vteps": scenario["vteps"],
            "senders": senders,
            "step_count": store.step_count,
            "vms": scenario.get("vms", [])[:4],
        }
        select_meta = store.step_meta() if store.step_count <= 500 else []
        return render_template(
            "index.html",
            scenario=scenario,
            scenario_meta=scenario_meta,
            steps_meta=select_meta,
        )

    @app.get("/api/scenario")
    def api_scenario():
        return jsonify(
            {
                "id": scenario["id"],
                "title": scenario["title"],
                "vteps": scenario["vteps"],
                "senders": senders,
                "vms": store.vms,
                "steps": store.step_meta(),
            }
        )

    @app.get("/api/steps/<int:idx>")
    def api_step(idx):
        if not 0 <= idx <= last:
            return jsonify(error=f"step 越界，允许 0..{last}"), 404
        return jsonify(
            state_to_dict(store.state_at(idx), scenario["vteps"], senders)
        )

    @app.get("/api/probe")
    def api_probe():
        idx, err = step_or_400(request.args.get("step"))
        if err is not None:
            return err
        try:
            vni = normalize_vni(request.args.get("vni"))
            mac = normalize_mac(request.args.get("mac", ""))
        except ValueError as exc:
            return jsonify(error=str(exc)), 400

        state = store.probe_state_at(idx)
        results = [
            probe(state, sender, vni, mac, vtep_ids) for sender in senders
        ]
        actual = state.attachment.get((vni, mac))
        return jsonify(
            {
                "step": idx,
                "vni": vni,
                "mac": mac,
                "actual_vtep": actual,
                "senders": senders,
                "results": results,
            }
        )

    @app.get("/api/runtime")
    def api_runtime():
        """Diagnostics: bounded-state and replay-step counters (extra API)."""
        return jsonify(
            {
                "source": source_path or "built-in",
                "steps": store.step_count,
                "resident_state_limit": RESIDENT_STATE_LIMIT,
                "max_replay_steps": MAX_REPLAY_STEPS,
                **store.stats(),
            }
        )

    @app.errorhandler(404)
    def not_found(_):
        return jsonify(error="not found"), 404

    return app


app = create_app()


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8000"))
    app.run(host="0.0.0.0", port=port)
