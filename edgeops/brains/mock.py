"""mock.py — the rules-based baseline brain.

Implements the brain interface the agent loop expects:
    decide(view: dict) -> {"action", "value", "diagnosis", "reason"}

It reads only the device's observable view (telemetry) — never the hidden
fault — and proposes the named action matching the breached metric. It is the
known-good baseline the evaluation harness scores real models against.
"""

from __future__ import annotations

from typing import Any, Dict

from edgeops.fleet import (
    ERROR_RATE_THRESHOLD,
    LATENCY_THRESHOLD_MS,
    TEMP_THRESHOLD_C,
)


class MockBrain:
    """A rules-based stand-in for the future LLM. Reads telemetry from the view
    and proposes the named action that matches the breached metric."""

    def decide(self, view: Dict[str, Any]) -> Dict[str, Any]:
        t = view["telemetry"]

        if t["cpu_temp_c"] > TEMP_THRESHOLD_C:
            return {
                "action": "set_power_mode",
                "value": "eco",
                "diagnosis": "thermal",
                "reason": f"cpu_temp_c {t['cpu_temp_c']} over {TEMP_THRESHOLD_C}",
            }
        if t["inference_latency_ms"] > LATENCY_THRESHOLD_MS:
            return {
                "action": "scale_workers",
                "value": 4,
                "diagnosis": "latency",
                "reason": f"inference_latency_ms {t['inference_latency_ms']} over {LATENCY_THRESHOLD_MS}",
            }
        if t["error_rate"] > ERROR_RATE_THRESHOLD:
            return {
                "action": "restart_worker",
                "value": None,
                "diagnosis": "error",
                "reason": f"error_rate {t['error_rate']} over {ERROR_RATE_THRESHOLD}",
            }

        return {
            "action": "noop",
            "value": None,
            "diagnosis": "healthy",
            "reason": "no metric over threshold",
        }
