"""Stdlib-only bridge to the LCEDA Pro command-line/extension interface."""

from __future__ import annotations

from contextlib import contextmanager
import base64
import csv
from dataclasses import dataclass
import hashlib
import io
import json
from pathlib import Path
import re
import subprocess
import tempfile
import time
from typing import Any, Iterator

from circuitguard.contracts import ExportedBoardSnapshot, PhysicalBomRow, PhysicalNetlistRow
from circuitguard.ir import (
    CircuitIR, ComponentIR, Layer, NetIR, NetNode, PinDefinition, PinDirection,
)

from .watchdog import ApiWatchdog, WatchdogTimeoutError
from .workspace import IsolatedWorkspace


DEFAULT_LCEDA_EXE = Path(r"D:\lceda-pro\lceda-pro.exe")


class EdaBridgeError(RuntimeError):
    """The EDA executable or its extension bridge failed."""


@dataclass
class EdaCommandResult:
    cmd: list[str]
    returncode: int
    elapsed_ms: float
    parsed: Any
    stdout: str
    stderr: str


def _read_text(path: Path) -> str:
    data = path.read_bytes()
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16")
    return data.decode("utf-8-sig")


def _header_key(value: str) -> str:
    return re.sub(r"[^a-z0-9]", "", value.lower())


def parse_protel2_netlist(netlist_text: str) -> list[PhysicalNetlistRow]:
    """Extract REF-PAD records from Protel NET and LCEDA net blocks."""
    rows: list[PhysicalNetlistRow] = []
    in_net = False
    net_name_pending = False
    net = ""
    for raw_line in netlist_text.lstrip("\ufeff").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        marker = re.match(r"^NET(?:\s+(.*))?$", line, re.IGNORECASE)
        if marker:
            net = (marker.group(1) or "").strip()
            if not net:
                raise ValueError("Protel NET block has no net name")
            in_net = True
            net_name_pending = False
            continue
        if not in_net:
            if line == "(":
                in_net = True
                net_name_pending = True
            continue
        if line.startswith((")", "]", "*")):
            in_net = False
            net_name_pending = False
            continue
        if line.startswith(("(", "[")):
            continue
        if net_name_pending:
            net = line
            net_name_pending = False
            continue
        match = re.match(r"^(\S+?)-(\S+)(?:\s|$)", line)
        if match:
            rows.append(PhysicalNetlistRow(match.group(1), match.group(2), net))
    unique = {(row.refdes, row.pad_number, row.net): row for row in rows}
    return [unique[key] for key in sorted(unique)]


_BOM_ALIASES = {
    "designator": "designators", "designators": "designators", "refdes": "designators",
    "reference": "designators", "references": "designators", "footprint": "footprint",
    "supplierfootprint": "footprint", "value": "value", "comment": "value",
    "manufacturerpart": "mpn", "mpn": "mpn", "manufacturerpartnumber": "mpn",
    "supplierpart": "lcsc_part", "lcscpart": "lcsc_part", "lcscpartnumber": "lcsc_part",
    "package": "package", "layer": "layer", "rotation": "rotation",
    "rotationdeg": "rotation", "pin1quadrant": "pin_1_quadrant", "chirality": "chirality",
}


def parse_bom_csv(bom_text: str) -> list[PhysicalBomRow]:
    """Parse comma or tab separated BOMs and expand grouped designators."""
    if not bom_text.strip():
        return []
    try:
        dialect = csv.Sniffer().sniff(bom_text[:8192], delimiters=",\t;")
    except csv.Error:
        dialect = csv.excel_tab if "\t" in bom_text.splitlines()[0] else csv.excel
    reader = csv.reader(io.StringIO(bom_text.lstrip("\ufeff")), dialect)
    try:
        header = next(reader)
    except StopIteration:
        return []
    columns: dict[int, str] = {}
    for index, name in enumerate(header):
        key = _header_key(name)
        if key in _BOM_ALIASES:
            columns.setdefault(index, _BOM_ALIASES[key])
    if "designators" not in columns.values():
        raise ValueError("BOM has no Designator column")
    rows: dict[str, PhysicalBomRow] = {}
    for values in reader:
        if not any(value.strip() for value in values):
            continue
        fields: dict[str, str] = {}
        for index, name in columns.items():
            fields[name] = values[index].strip() if index < len(values) else ""
        refdeses = [item.strip() for item in re.split(r"[,;\s]+", fields["designators"]) if item.strip()]
        mpn = fields.get("mpn", "") or fields.get("value", "") or fields.get("footprint", "") or fields.get("lcsc_part", "")
        if not refdeses or not mpn:
            continue
        layer = fields.get("layer", "TOP").upper()
        if layer in ("T", "TOP", "FRONT", "1"):
            layer = "TOP"
        elif layer in ("B", "BOTTOM", "BACK", "2"):
            layer = "BOTTOM"
        try:
            rotation = float(fields.get("rotation", "") or 0)
        except ValueError as exc:
            raise ValueError(f"invalid BOM rotation: {fields['rotation']!r}") from exc
        for refdes in refdeses:
            rows[refdes] = PhysicalBomRow(
                refdes=refdes,
                mpn=mpn,
                lcsc_part=fields.get("lcsc_part") or None,
                package=fields.get("package", ""),
                footprint=fields.get("footprint", ""),
                value=fields.get("value") or None,
                layer=layer,
                rotation_deg=rotation,
                pin_1_quadrant=fields.get("pin_1_quadrant", "Q2"),
                chirality=fields.get("chirality", "CCW"),
            )
    return [rows[key] for key in sorted(rows)]


def _project_path(path: str | Path) -> Path:
    project = Path(path).resolve()
    if project.is_file():
        if project.suffix.lower() != ".eprj3":
            raise ValueError(f"expected an .eprj3 project: {project}")
    elif not project.is_dir():
        raise FileNotFoundError(f"project not found: {project}")
    return project


def _result_value(result: EdaCommandResult) -> Any:
    parsed = result.parsed
    if result.returncode != 0:
        raise EdaBridgeError(f"EDA command failed ({result.returncode}): {result.stderr or result.stdout}")
    if isinstance(parsed, dict) and parsed.get("ok") is False:
        raise EdaBridgeError(str(parsed.get("error") or parsed.get("message") or parsed))
    return parsed.get("value", parsed) if isinstance(parsed, dict) else parsed


def _rows_digest(rows: list[dict[str, Any]]) -> str:
    encoded = json.dumps(rows, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _parse_protel_components(text: str) -> list[PhysicalBomRow]:
    rows: list[PhysicalBomRow] = []
    for block in re.findall(r"\[\s*(.*?)\s*\*\s*\]", text, re.DOTALL):
        fields: dict[str, str] = {}
        lines = block.splitlines()
        for index, line in enumerate(lines):
            if not line.strip() or index + 1 >= len(lines):
                continue
            key, value = line.strip(), lines[index + 1].strip()
            if value:
                fields.setdefault(key.lower(), value)
        refdes = fields.get("designator", "")
        mpn = fields.get("manufacturer part") or fields.get("parttype") or fields.get("name")
        if not refdes or not mpn:
            continue
        rows.append(PhysicalBomRow(
            refdes=refdes,
            mpn=mpn,
            lcsc_part=fields.get("supplier part") or None,
            footprint=fields.get("footprint", ""),
            value=fields.get("value") or None,
        ))
    return rows


def _disk_netlist_and_bom(project: Path) -> tuple[list[PhysicalNetlistRow], list[PhysicalBomRow], dict[str, Any]]:
    net_files = sorted(project.rglob("*.net"))
    netlist_text = "\n".join(_read_text(path) for path in net_files)
    netlist = parse_protel2_netlist(netlist_text)
    bom_candidates = sorted(
        path for path in project.rglob("*")
        if path.is_file() and path.suffix.lower() in (".csv", ".tsv")
        and ("bom" in path.stem.lower() or path.parent.name.lower() == "outputs")
        and "cpl" not in path.stem.lower()
    )
    bom: dict[str, PhysicalBomRow] = {}
    for path in bom_candidates:
        for row in parse_bom_csv(_read_text(path)):
            bom[row.refdes] = row
    for row in _parse_protel_components(netlist_text):
        bom.setdefault(row.refdes, row)

    for path in sorted(project.rglob("*")):
        if path.suffix.lower() not in (".csv", ".tsv") or "cpl" not in path.stem.lower():
            continue
        reader = csv.DictReader(io.StringIO(_read_text(path)))
        if not reader.fieldnames:
            continue
        names = {_header_key(name): name for name in reader.fieldnames}
        designator = names.get("designator")
        if not designator:
            continue
        for placement in reader:
            refdes = placement.get(designator, "").strip()
            if refdes not in bom:
                continue
            row = bom[refdes]
            layer = placement.get(names.get("layer", ""), "T").upper()
            rotation = placement.get(names.get("rotation", ""), "0")
            bom[refdes] = PhysicalBomRow(
                refdes=row.refdes, mpn=row.mpn, lcsc_part=row.lcsc_part,
                package=row.package, footprint=row.footprint, value=row.value,
                layer="BOTTOM" if layer.startswith("B") else "TOP",
                rotation_deg=float(rotation or 0),
                pin_1_quadrant=row.pin_1_quadrant, chirality=row.chirality,
            )

    transcript: dict[str, Any] = {}
    for path in sorted(project.rglob("build_transcript.json")):
        try:
            data = json.loads(_read_text(path))
        except (ValueError, OSError):
            continue
        if isinstance(data, dict):
            transcript = data
            break
    return netlist, [bom[key] for key in sorted(bom)], transcript


def _inspection_payload(
    manifest: dict[str, Any],
    project_name: str,
    netlist: list[PhysicalNetlistRow],
    bom: list[PhysicalBomRow],
    sch_drc: Any,
    pcb_drc: Any,
    *,
    live: bool,
) -> dict[str, Any]:
    profile = manifest.get("profile") if isinstance(manifest.get("profile"), dict) else {}
    boards = profile.get("boards") if isinstance(profile.get("boards"), dict) else {}
    board_name = next(
        (str(board.get("title")) for board in boards.values()
         if isinstance(board, dict) and board.get("title")),
        project_name,
    )
    project_id = str(manifest.get("uuid") or manifest.get("project_id") or project_name)
    components: dict[str, ComponentIR] = {}
    for row in bom:
        components[row.refdes] = ComponentIR(
            refdes=row.refdes, mpn=row.mpn, lcsc_part=row.lcsc_part,
            footprint=row.footprint, package=row.package, value=row.value,
            layer=Layer(row.layer), rotation_deg=row.rotation_deg,
            pin_1_quadrant=row.pin_1_quadrant, chirality=row.chirality,
        )
    grouped: dict[str, list[PhysicalNetlistRow]] = {}
    for row in netlist:
        grouped.setdefault(row.net, []).append(row)
        component = components.get(row.refdes)
        if component is None:
            component = components[row.refdes] = ComponentIR(row.refdes, row.refdes)
        component.pins.setdefault(row.pad_number, PinDefinition(row.pad_number, row.pad_number))
    nets: dict[str, NetIR] = {}
    for name in sorted(grouped):
        nodes = [NetNode(row.refdes, row.pad_number, row.pad_number)
                 for row in sorted(grouped[name], key=lambda item: (item.refdes, item.pad_number))]
        nets[name] = NetIR(name=name, nodes=nodes)
        for node in nodes:
            pin = components[node.refdes].pins[node.pad_number]
            components[node.refdes].pins[node.pad_number] = PinDefinition(
                pin.pin_number, pin.pin_name, PinDirection.PASSIVE, name,
                pin.voltage_max_v, pin.required,
            )
    locked_nets = [str(name) for name in manifest.get("locked_nets", [])]
    ir = CircuitIR(
        project_id=project_id, board_name=board_name,
        revision=str(manifest.get("revision", "1.0")), source_path=str(project_name),
        components=components, nets=nets, locked_nets=locked_nets,
    )
    return {
        "project_id": ir.project_id,
        "board_name": ir.board_name,
        "revision": ir.revision,
        "components": {name: component.to_dict() for name, component in ir.components.items()},
        "nets": {name: net.to_dict() for name, net in ir.nets.items()},
        "netlist_rows": [row.to_dict() for row in netlist],
        "bom_rows": [row.to_dict() for row in bom],
        "sch_drc": sch_drc,
        "pcb_drc": pcb_drc,
        "locked_nets": ir.locked_nets,
        "digest": ir.compute_digest(),
        "live": live,
    }


class LCEDAProBridge:
    def __init__(self, exe_path: str | Path | None = None, watchdog: ApiWatchdog | None = None) -> None:
        self.exe_path = Path(exe_path) if exe_path is not None else DEFAULT_LCEDA_EXE
        self.watchdog = watchdog if watchdog is not None else ApiWatchdog()

    def is_available(self) -> bool:
        if not self.exe_path.is_file():
            return False
        try:
            self.doctor()
        except EdaBridgeError:
            return False
        return True

    def run_cli(self, args: list[str], *, timeout_s: float = 60.0) -> EdaCommandResult:
        if timeout_s <= 0:
            raise ValueError("timeout_s must be positive")
        command = [str(self.exe_path), *args]
        started = time.monotonic()
        try:
            completed = subprocess.run(
                command, capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=timeout_s, check=False,
            )
        except subprocess.TimeoutExpired as exc:
            self.watchdog.record("cli", (time.monotonic() - started) * 1000, True, False, False, args)
            raise WatchdogTimeoutError(f"EDA command timed out after {timeout_s:g}s: {args}") from exc
        except OSError as exc:
            raise EdaBridgeError(f"cannot execute {self.exe_path}: {exc}") from exc
        elapsed_ms = (time.monotonic() - started) * 1000
        parsed: Any = None
        stdout = completed.stdout.strip()
        if stdout:
            try:
                parsed = json.loads(stdout)
            except ValueError:
                for line in reversed(stdout.splitlines()):
                    try:
                        parsed = json.loads(line)
                        break
                    except ValueError:
                        continue
        result = EdaCommandResult(
            cmd=command, returncode=completed.returncode, elapsed_ms=elapsed_ms,
            parsed=parsed, stdout=completed.stdout, stderr=completed.stderr,
        )
        self.watchdog.record(
            "cli", elapsed_ms, False, False,
            completed.returncode == 0 and not (isinstance(parsed, dict) and parsed.get("ok") is False),
            args,
        )
        return result

    def doctor(self) -> dict[str, Any]:
        value = _result_value(self.run_cli(["doctor"], timeout_s=self.watchdog.default_timeout_s))
        return value if isinstance(value, dict) else {"ok": False, "detail": value}

    def mode_query(self) -> str:
        value = _result_value(self.run_cli(["mode", "query"]))
        if isinstance(value, dict):
            value = value.get("mode")
        if not isinstance(value, str) or not value:
            raise EdaBridgeError(f"unexpected mode response: {value!r}")
        return value

    def mode_switch(self, target: str) -> dict[str, Any]:
        target_norm = target.lower()
        if target_norm not in ("offline", "half_offline"):
            raise ValueError("target must be offline or half_offline")
        value = _result_value(self.run_cli(["mode", "switch", "--target", target_norm]))
        return value if isinstance(value, dict) else {"value": value}

    def open_session(
        self,
        project_path: str | Path | None = None,
        *,
        headless: bool = True,
        settle_timeout_s: float = 45.0,
    ) -> str:
        args = ["open"]
        if project_path is not None:
            args.extend(["--path", str(_project_path(project_path))])
        if headless:
            args.extend(["--headless", "true"])
        value = _result_value(self.run_cli(args, timeout_s=self.watchdog.default_timeout_s))
        session_id = value.get("sessionId") or value.get("session_id") if isinstance(value, dict) else None
        if not isinstance(session_id, str) or not session_id:
            raise EdaBridgeError(f"open returned no session ID: {value!r}")
        if project_path is not None:
            deadline = time.monotonic() + settle_timeout_s
            while True:
                try:
                    ready = self.invoke(
                        session_id,
                        """
const st = await eda.dmt_Project.getReadyState();
const info = st === 'ready' ? await eda.dmt_Project.getCurrentProjectInfo() : null;
return { state: st, ready: st === 'ready' && !!(info && info.data && info.data[0] && info.data[0].schematic && info.data[0].schematic.page && info.data[0].schematic.page[0]) };
""",
                        timeout_ms=max(1, int(self.watchdog.default_timeout_s * 1000)),
                    )
                except EdaBridgeError:
                    ready = None
                state = ready.get("state", ready.get("readyState")) if isinstance(ready, dict) else ready
                if state == "ready" or (isinstance(ready, dict) and ready.get("ready") is True):
                    break
                if time.monotonic() >= deadline:
                    try:
                        self.close_session(session_id)
                    except EdaBridgeError:
                        pass
                    raise WatchdogTimeoutError(f"project did not become ready within {settle_timeout_s:g}s")
                time.sleep(0.3)
        return session_id

    def close_session(self, session_id: str, *, destroy: bool = True) -> dict[str, Any]:
        args = ["session", "close", "--session", session_id]
        if destroy:
            args.append("--destroy")
        value = _result_value(self.run_cli(args))
        return value if isinstance(value, dict) else {"value": value}

    def list_sessions(self) -> list[dict[str, Any]]:
        value = _result_value(self.run_cli(["session", "list"]))
        if isinstance(value, dict):
            value = value.get("sessions", value.get("items", []))
        return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []

    def format_validate(self, file_path: str | Path, *, lenient: bool = False) -> dict[str, Any]:
        path = _project_path(file_path) if Path(file_path).suffix.lower() == ".eprj3" else Path(file_path)
        if not path.exists():
            raise FileNotFoundError(path)
        args = ["format", "validate", "--file", str(path)]
        if lenient:
            args.append("--lenient")
        value = _result_value(self.run_cli(args))
        return value if isinstance(value, dict) else {"value": value}

    def invoke(
        self,
        session_id: str,
        js_code: str,
        *,
        args: dict[str, Any] | None = None,
        timeout_ms: int = 60000,
    ) -> Any:
        self.watchdog.guard_js_source(js_code)
        if timeout_ms <= 0:
            raise ValueError("timeout_ms must be positive")
        encoded_args = json.dumps(args, ensure_ascii=False) if args is not None else None
        source = js_code
        if encoded_args is not None and len(encoded_args) > 4000:
            safe_args = json.dumps(args, ensure_ascii=True)
            source = f"const __CG_ARGS__ = {safe_args};\n" + re.sub(
                r"\b__CLI__\.args\b", "__CG_ARGS__", source,
            )
        with tempfile.TemporaryDirectory(prefix="circuitguard-js-") as temporary:
            code_file = Path(temporary) / "invoke.js"
            code_file.write_text(source, encoding="utf-8")
            command = [
                "invoke", "--session", session_id,
                "--code-file", str(code_file).replace("\\", "/"),
                "--timeout", str(timeout_ms),
            ]
            if encoded_args is not None and len(encoded_args) <= 4000:
                command.extend(["--args", encoded_args])
            started = time.monotonic()
            result = self.run_cli(
                command,
                timeout_s=max(1.0, timeout_ms / 1000.0 + 15.0),
            )
            value = _result_value(result)
            self.watchdog.record(
                "invoke", (time.monotonic() - started) * 1000, False, False, True, session_id,
            )
            return value

    @contextmanager
    def session(self, project_path: str | Path | None = None, *, headless: bool = True) -> Iterator[str]:
        session_id = self.open_session(project_path, headless=headless)
        try:
            yield session_id
        finally:
            self.close_session(session_id)

    def inspect_project(self, project_path: str | Path, *, headless: bool = True) -> dict[str, Any]:
        project = _project_path(project_path)
        project_file = project if project.is_file() else next(iter(sorted(project.glob("*.eprj3"))), None)
        if project_file is None:
            raise FileNotFoundError(f"no .eprj3 file in {project}")
        manifest = json.loads(_read_text(project_file))
        netlist, bom, transcript = _disk_netlist_and_bom(project_file.parent)
        payload = _inspection_payload(
            manifest, project_file.stem, netlist, bom,
            transcript.get("sch"), transcript.get("pcb"), live=False,
        )
        if not self.is_available():
            return payload
        script = """
return (async () => {
  await eda.dmt_Project.waitForReady();
  const result = {};
  result.project = await eda.dmt_Project.getCurrentProjectInfo();
  const tab = await eda.dmt_EditorControl.openDocument(result.project.data[0].schematic.page[0].uuid);
  await eda.dmt_EditorControl.waitForDocumentReady(tab);
  await eda.sch_Document.waitForAllDocsConsistent({timeoutMs: 60000});
  result.netlist = await (await eda.sch_ManufactureData.getNetlistFile('inspect', 'Protel2')).text();
  result.bom = await (await eda.sch_ManufactureData.getBomFile('inspect', 'csv')).text();
  result.schDrc = await eda.sch_Drc.check(true, false, true);
  if (result.project.data[0].pcb?.uuid) {
    const pcbTab = await eda.dmt_EditorControl.openDocument(result.project.data[0].pcb.uuid);
    await eda.dmt_EditorControl.waitForDocumentReady(pcbTab);
    result.pcbDrc = await eda.pcb_Drc.check(true, false, false);
  }
  return result;
})();
"""
        try:
            with self.session(project_file, headless=headless) as session_id:
                value = self.invoke(session_id, script, timeout_ms=int(self.watchdog.default_timeout_s * 1000))
            if not isinstance(value, dict) or not value.get("netlist"):
                return payload
            live_netlist = parse_protel2_netlist(value["netlist"]) if isinstance(value["netlist"], str) else value["netlist"]
            if isinstance(value.get("bom"), str):
                live_bom = parse_bom_csv(value["bom"])
            elif isinstance(value.get("bom"), list):
                live_bom = [PhysicalBomRow.from_dict(row) if isinstance(row, dict) else row for row in value["bom"]]
            else:
                live_bom = bom
        except (EdaBridgeError, WatchdogTimeoutError, ValueError) as exc:
            payload["live_error"] = str(exc)
            return payload
        live_manifest = value.get("project") if isinstance(value.get("project"), dict) else {}
        live_manifest = {**manifest, **live_manifest}
        payload = _inspection_payload(
            live_manifest, project_file.stem, live_netlist, live_bom,
            value.get("schDrc", payload["sch_drc"]), value.get("pcbDrc", payload["pcb_drc"]),
            live=True,
        )
        return payload

    def export_manufacturing_bundle(
        self, project_path: str | Path, output_dir: str | Path, *, headless: bool = True,
    ) -> dict[str, Path]:
        project = _project_path(project_path)
        project_file = project if project.is_file() else next(iter(sorted(project.glob("*.eprj3"))), None)
        if project_file is None:
            raise FileNotFoundError(f"no .eprj3 file in {project}")
        output = Path(output_dir).resolve()
        output.mkdir(parents=True, exist_ok=True)
        if not self.is_available():
            raise EdaBridgeError("LCEDA Pro is unavailable; cannot export manufacturing data")
        script = """
const toBase64 = (blob) => new Promise((resolve, reject) => {
  const reader = new FileReader();
  reader.onload = () => resolve(String(reader.result).split(',')[1]);
  reader.onerror = () => reject(reader.error);
  reader.readAsDataURL(blob);
});
return (async () => {
  const project = (await eda.dmt_Project.getCurrentProjectInfo()).data[0];
  const pcbTab = await eda.dmt_EditorControl.openDocument(project.pcb.uuid);
  await eda.dmt_EditorControl.waitForDocumentReady(pcbTab);
  const gerber = await toBase64(await eda.pcb_ManufactureData.getGerberFile('export_gerber'));
  const bom = await toBase64(await eda.pcb_ManufactureData.getBomFile('export_bom', 'csv'));
  const pickAndPlace = await toBase64(await eda.pcb_ManufactureData.getPickAndPlaceFile('export_cpl', 'csv'));
  const schTab = await eda.dmt_EditorControl.openDocument(project.schematic.page[0].uuid);
  await eda.dmt_EditorControl.waitForDocumentReady(schTab);
  const netlist = await toBase64(await eda.sch_ManufactureData.getNetlistFile('export_net', 'Protel2'));
  return {gerber, bom, pickAndPlace, netlist};
})();
"""
        with self.session(project_file, headless=headless) as session_id:
            value = self.invoke(
                session_id, script, timeout_ms=int(self.watchdog.autoroute_timeout_s * 1000),
            )
        if not isinstance(value, dict):
            raise EdaBridgeError("EDA export returned no manufacturing data")
        artifacts = {
            "gerber": ("gerber.zip", "gerber"),
            "bom": ("bom.csv", "bom"),
            "pick_and_place": ("pick_and_place.csv", "pickAndPlace"),
            "netlist": ("netlist.net", "netlist"),
        }
        paths: dict[str, Path] = {}
        for name, (filename, key) in artifacts.items():
            encoded = value.get(key)
            if not isinstance(encoded, str):
                raise EdaBridgeError(f"EDA export returned no {name} data")
            try:
                data = base64.b64decode(encoded, validate=True)
            except (ValueError, TypeError) as exc:
                raise EdaBridgeError(f"EDA export returned invalid {name} data") from exc
            path = output / filename
            path.write_bytes(data)
            paths[name] = path
        return paths

    def cold_reopen_verify(
        self, project_path: str | Path, *, runs: int = 10, headless: bool = True,
    ) -> dict[str, Any]:
        if runs < 1:
            raise ValueError("runs must be at least one")
        if not self.is_available():
            raise EdaBridgeError("LCEDA Pro is unavailable; cannot perform cold reopen verification")
        project = _project_path(project_path)
        net_hashes: set[str] = set()
        bom_hashes: set[str] = set()
        first: dict[str, Any] | None = None
        for _ in range(runs):
            inspection = self.inspect_project(project, headless=headless)
            if not inspection.get("live"):
                time.sleep(0.5)
                inspection = self.inspect_project(project, headless=headless)
                if not inspection.get("live"):
                    raise EdaBridgeError(
                        f"cold reopen requires live inspection, not disk fallback: {inspection.get('live_error')}"
                    )
            net_hashes.add(_rows_digest(inspection["netlist_rows"]))
            bom_hashes.add(_rows_digest(inspection["bom_rows"]))
            if first is None:
                first = inspection
        assert first is not None
        snapshot = ExportedBoardSnapshot(
            project_id=first["project_id"],
            board_digest=IsolatedWorkspace().compute_project_digest(project),
            netlist=[PhysicalNetlistRow.from_dict(row) for row in first["netlist_rows"]],
            bom=[PhysicalBomRow.from_dict(row) for row in first["bom_rows"]],
            locked_nets=first.get("locked_nets", []),
            reopen_count=runs,
        )
        return {
            "runs": runs,
            "unique_net_hashes": sorted(net_hashes),
            "unique_bom_hashes": sorted(bom_hashes),
            "deterministic": len(net_hashes) == 1 and len(bom_hashes) == 1,
            "snapshot": snapshot,
        }


__all__ = [
    "DEFAULT_LCEDA_EXE", "EdaBridgeError", "EdaCommandResult", "LCEDAProBridge",
    "parse_bom_csv", "parse_protel2_netlist",
]
