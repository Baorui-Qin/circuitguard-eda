"""Public LCEDA Pro bridge, watchdog, and isolated-workspace helpers."""

from pathlib import Path
from typing import Any

from .client import (
    DEFAULT_LCEDA_EXE,
    EdaBridgeError,
    EdaCommandResult,
    LCEDAProBridge,
    parse_bom_csv,
    parse_protel2_netlist,
)
from .synthesized_exporter import (
    build_eda_exporter_callback,
    export_synthesized_design_to_eprj3,
)
from .watchdog import (
    ApiWatchdog,
    WatchdogEvent,
    WatchdogPolicyError,
    WatchdogTimeoutError,
)
from .workspace import IsolatedWorkspace


def inspect_project(path: str | Path, *, headless: bool = True) -> dict[str, Any]:
    """Inspect a folder-based project through LCEDA Pro or its disk exports."""
    return LCEDAProBridge().inspect_project(path, headless=headless)


__all__ = [
    "DEFAULT_LCEDA_EXE",
    "ApiWatchdog",
    "EdaBridgeError",
    "EdaCommandResult",
    "IsolatedWorkspace",
    "LCEDAProBridge",
    "WatchdogEvent",
    "WatchdogPolicyError",
    "WatchdogTimeoutError",
    "build_eda_exporter_callback",
    "export_synthesized_design_to_eprj3",
    "inspect_project",
    "parse_bom_csv",
    "parse_protel2_netlist",
]
