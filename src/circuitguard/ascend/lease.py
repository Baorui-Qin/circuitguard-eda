"""Load the repository's Ascend lease tool without duplicating its implementation."""

from __future__ import annotations

import importlib.util
import sys
from dataclasses import dataclass, field
from pathlib import Path

_TOOL_PATH = Path(__file__).resolve().parents[3] / "tools" / "ascend_lease.py"
_MODULE_NAME = "_circuitguard_ascend_lease"


def _load_lease_module():
    module = sys.modules.get(_MODULE_NAME)
    if module is not None:
        return module
    spec = importlib.util.spec_from_file_location(_MODULE_NAME, _TOOL_PATH)
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load Ascend lease tool from {_TOOL_PATH}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[_MODULE_NAME] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(_MODULE_NAME, None)
        raise
    return module


_lease_module = _load_lease_module()

AscendLeaseManager = _lease_module.AscendLeaseManager
LeaseRecord = _lease_module.LeaseRecord
LeaseError = _lease_module.LeaseError
LeaseUnavailableError = _lease_module.LeaseUnavailableError
NpuStatus = _lease_module.NpuStatus
PsProcess = _lease_module.PsProcess
NPU_TO_NUMA = _lease_module.NPU_TO_NUMA
NUMA_TO_NPUS = _lease_module.NUMA_TO_NPUS
NUMA_CPU_RANGES = _lease_module.NUMA_CPU_RANGES


@dataclass
class HostSnapshot:
    """The host inspection payload returned by ``AscendLeaseManager.inspect``."""

    host: str = ""
    now: str = ""
    npus: list[NpuStatus] = field(default_factory=list)
    npu_processes: list[dict] = field(default_factory=list)
    ps_processes: list[PsProcess] = field(default_factory=list)
    active_numa_nodes: list[int] = field(default_factory=list)
    leases: list[dict] = field(default_factory=list)


__all__ = [
    "AscendLeaseManager",
    "LeaseRecord",
    "HostSnapshot",
    "LeaseError",
    "LeaseUnavailableError",
    "NpuStatus",
    "PsProcess",
    "NPU_TO_NUMA",
    "NUMA_TO_NPUS",
    "NUMA_CPU_RANGES",
]
