"""Offline NPU capability diagnostics, deliberately not hardware verification.

Detecting an Execution Provider does not establish actual NPU execution or
operator partitioning. Only device-specific telemetry can substantiate that.
This module never downloads models or starts a provider network request.
"""

from __future__ import annotations

from importlib.util import find_spec
from typing import Callable, Iterable

NPU_HINTS = ("QNN", "VitisAI", "CoreML", "OpenVINO", "WebNN", "NNAPI")


def npu_readiness(*, providers: Iterable[str] | None = None,
                  discover: Callable[[], Iterable[str]] | None = None) -> dict[str, object]:
    """Report provider availability, never the unmeasured execution hardware.

    Inject providers for tests, or supply a discovery callback supplied by a
    trusted operator. In production the optional onnxruntime import is read-
    only; this function does not create a session or make an inference claim.
    """
    installed = providers is not None or discover is not None
    if providers is None:
        if discover is None:
            try:
                installed = find_spec("onnxruntime") is not None
                if installed:
                    import onnxruntime as ort  # optional; no inference or model I/O
                    discover = ort.get_available_providers
            except (ImportError, OSError, ValueError):
                installed = False
                discover = None
        if discover is not None:
            try:
                providers = discover()
            except Exception:
                providers = ()
        else:
            providers = ()
    names = tuple(providers)
    if len(names) > 64 or any(not isinstance(name, str) or not name or len(name) > 128 for name in names):
        raise ValueError("invalid runtime provider enumeration")
    candidates = sorted(set(name for name in names if any(hint.lower() in name.lower() for hint in NPU_HINTS)))
    return {
        "runtime_enumerated": bool(installed),
        "available_providers": list(names),
        "potential_accelerator_providers": candidates,
        "npu_execution_verified": False,
        "evidence_level": "availability_only" if names else "none",
        "next_required_evidence": [
            "approved model and runtime version",
            "provider/device operation-level trace with CPU fallback counts",
            "independent correctness and quantization comparison",
            "measured p50/p95 latency, throughput and power/energy",
        ],
    }
