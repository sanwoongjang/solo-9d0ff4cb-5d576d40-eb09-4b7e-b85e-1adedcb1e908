"""Test helper: load the shipped 10,000-step sample scenario."""

from __future__ import annotations

import json
import os

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SAMPLE = os.path.join(ROOT, "samples", "scenario_10000.json")


def build_long_scenario() -> dict:
    with open(SAMPLE, encoding="utf-8") as handle:
        return json.load(handle)
