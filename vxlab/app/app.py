"""Flask entrypoint: offline VXLAN/EVPN migration troubleshooting page."""

from __future__ import annotations

import os

from flask import Flask, jsonify, render_template, request

from engine import normalize_mac, normalize_vni, probe, replay, state_to_dict
from scenario import build_scenario


def create_app() -> Flask:
    app = Flask(__name__)

    scenario = build_scenario()
    states = replay(scenario)
    vtep_ids = {v["id"] for v in scenario["vteps"]}
    senders = scenario["senders"]
    last = len(states) - 1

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
        return render_template(
            "index.html",
            scenario=scenario,
            steps_meta=[{"index": s.index, "title": s.title} for s in states],
        )

    @app.get("/api/scenario")
    def api_scenario():
        return jsonify(
            {
                "id": scenario["id"],
                "title": scenario["title"],
                "vteps": scenario["vteps"],
                "senders": senders,
                "vms": scenario["vms"],
                "steps": [
                    {"index": s.index, "title": s.title, "narrative": s.narrative}
                    for s in states
                ],
            }
        )

    @app.get("/api/steps/<int:idx>")
    def api_step(idx):
        if not 0 <= idx <= last:
            return jsonify(error=f"step 越界，允许 0..{last}"), 404
        return jsonify(
            state_to_dict(states[idx], scenario["vteps"], senders)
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

        state = states[idx]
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

    @app.errorhandler(404)
    def not_found(_):
        return jsonify(error="not found"), 404

    return app


app = create_app()


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8000"))
    app.run(host="0.0.0.0", port=port)
