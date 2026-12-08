"""Live synthesis-to-LCEDA Pro export using only the public EDA bridge."""

from __future__ import annotations

import base64
from dataclasses import asdict, is_dataclass
import json
import math
from pathlib import Path
import re
import shutil
import tempfile
from typing import Any, Callable
import uuid

from circuitguard.ir import CircuitIR

from .client import EdaBridgeError, LCEDAProBridge


MM_TO_MIL = 39.3700787


def _mapping(value: Any) -> dict[str, Any]:
    if value is None:
        return {}
    if isinstance(value, dict):
        return dict(value)
    if hasattr(value, "to_dict"):
        converted = value.to_dict()
        if isinstance(converted, dict):
            return converted
    if is_dataclass(value):
        return asdict(value)
    raise TypeError(f"expected a mapping or model, got {type(value).__name__}")


def _items(value: Any) -> list[dict[str, Any]]:
    if value is None:
        return []
    if isinstance(value, dict):
        return [_mapping(item) for item in value.values()]
    if isinstance(value, (list, tuple)):
        return [_mapping(item) for item in value]
    raise TypeError("expected a list or mapping of records")


def _number(value: Any, label: str) -> float:
    try:
        result = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label} must be numeric") from exc
    if not math.isfinite(result):
        raise ValueError(f"{label} must be finite")
    return result


def _mil(value: Any, label: str) -> float:
    return round(_number(value, label) * MM_TO_MIL, 6)


def _normalize_components(
    design: dict[str, Any], bom_rows: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    bom_by_ref = {str(row.get("refdes", "")).strip(): row for row in bom_rows}
    components: dict[str, dict[str, Any]] = {}
    for raw in _items(design.get("components")):
        refdes = str(raw.get("refdes") or "").strip()
        if not refdes:
            raise ValueError("every component needs a refdes")
        if refdes in components:
            raise ValueError(f"duplicate component: {refdes}")
        component = {**bom_by_ref.get(refdes, {}), **raw}
        component["refdes"] = refdes
        component["mpn"] = str(component.get("mpn") or component.get("value") or refdes)
        component["lcsc_part"] = str(component.get("lcsc_part") or component.get("lcsc") or "") or None
        component["category"] = str(component.get("category") or component.get("description") or "")
        component["package"] = str(component.get("package") or component.get("footprint") or "")

        pins: dict[str, dict[str, Any]] = {}
        for pin in _items(component.get("pins")):
            pad = str(pin.get("pad_number") or pin.get("pin_number") or pin.get("number") or "").strip()
            if not pad:
                continue
            pins[pad] = {
                **pin,
                "pad_number": pad,
                "pin_name": str(pin.get("pin_name") or pin.get("name") or pad),
            }
        pinout = component.get("pinout") or component.get("pin_map") or {}
        if isinstance(pinout, dict):
            for pad, name in pinout.items():
                pad_number = str(pad)
                pin = pins.setdefault(pad_number, {"pad_number": pad_number})
                pin["pin_name"] = str(name)
        elif isinstance(pinout, list):
            for pin in _items(pinout):
                pad = str(pin.get("pad_number") or pin.get("pin_number") or "").strip()
                if pad:
                    pins.setdefault(pad, {"pad_number": pad})["pin_name"] = str(
                        pin.get("pin_name") or pin.get("name") or pad
                    )
        component["pins"] = pins
        components[refdes] = component

    for refdes in bom_by_ref:
        if refdes and refdes not in components:
            raise ValueError(f"BOM references unknown component: {refdes}")
    return [components[refdes] for refdes in sorted(components)], components


def _normalize_connections(
    design: dict[str, Any], components: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    connections: dict[tuple[str, str], dict[str, Any]] = {}

    def add(refdes: Any, pad: Any, net: Any, pin_name: Any = None) -> None:
        ref = str(refdes or "").strip()
        pad_number = str(pad or "").strip()
        net_name = str(net or "").strip()
        if not ref or not pad_number or not net_name:
            raise ValueError("net connections require refdes, pad_number, and net")
        if ref not in components:
            raise ValueError(f"net connection references unknown component: {ref}")
        known_pin = components[ref]["pins"].get(pad_number, {})
        row = {
            "refdes": ref,
            "pad_number": pad_number,
            "net": net_name,
            "pin_name": str(pin_name or known_pin.get("pin_name") or pad_number),
        }
        key = (ref, pad_number)
        previous = connections.get(key)
        if previous is not None and previous["net"] != net_name:
            raise ValueError(f"conflicting nets for {ref}.{pad_number}")
        connections[key] = row

    for row in _items(design.get("pin_connections")):
        add(row.get("refdes"), row.get("pad_number") or row.get("pad"), row.get("net"), row.get("pin_name"))

    for raw_net in _items(design.get("nets")):
        net_name = raw_net.get("name") or raw_net.get("net")
        for node in _items(raw_net.get("nodes") or raw_net.get("pins")):
            add(node.get("refdes"), node.get("pad_number") or node.get("pad"), net_name, node.get("pin_name"))

    for refdes, component in components.items():
        for pad, pin in component["pins"].items():
            if pin.get("net"):
                add(refdes, pad, pin["net"], pin.get("pin_name"))
    return [connections[key] for key in sorted(connections)]


def _normalize_placements(
    placements: Any, components: dict[str, dict[str, Any]],
) -> tuple[list[dict[str, Any]], float | None, float | None]:
    contract = _mapping(placements) if isinstance(placements, dict) or is_dataclass(placements) else {}
    rows = contract.get("placements") if "placements" in contract else placements
    normalized: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in _items(rows):
        refdes = str(raw.get("refdes") or "").strip()
        if refdes not in components:
            raise ValueError(f"placement references unknown component: {refdes}")
        if refdes in seen:
            raise ValueError(f"duplicate placement: {refdes}")
        seen.add(refdes)
        side = str(raw.get("side") or "top").upper()
        if side in {"T", "TOP", "FRONT", "1"}:
            side = "TOP"
        elif side in {"B", "BOTTOM", "BACK", "2"}:
            side = "BOTTOM"
        else:
            raise ValueError(f"invalid placement side for {refdes}: {side}")
        normalized.append({
            "refdes": refdes,
            "x_mm": _number(raw.get("x_mm", raw.get("x")), f"{refdes}.x_mm"),
            "y_mm": _number(raw.get("y_mm", raw.get("y")), f"{refdes}.y_mm"),
            "x_mil": _mil(raw.get("x_mm", raw.get("x")), f"{refdes}.x_mm"),
            "y_mil": _mil(raw.get("y_mm", raw.get("y")), f"{refdes}.y_mm"),
            "rotation_deg": _number(raw.get("rotation_deg", raw.get("rotation", 0)), f"{refdes}.rotation_deg"),
            "side": side,
            "layer": 1 if side == "TOP" else 2,
        })
    missing = sorted(set(components) - seen)
    if missing:
        raise ValueError(f"missing placements: {', '.join(missing)}")

    width = contract.get("board_width_mm")
    height = contract.get("board_height_mm")
    return (
        sorted(normalized, key=lambda row: row["refdes"]),
        _number(width, "board_width_mm") if width is not None else None,
        _number(height, "board_height_mm") if height is not None else None,
    )


def _normalize_export(
    design_ir: CircuitIR | dict[str, Any],
    bom: list[dict[str, Any]],
    placements: Any,
    board_width_mm: float | None,
    board_height_mm: float | None,
) -> dict[str, Any]:
    design = _mapping(design_ir)
    project_name = str(design.get("project_name") or design.get("board_name") or design.get("project_id") or "").strip()
    if not project_name:
        raise ValueError("design_ir has no project_name")
    if project_name in {".", ".."} or "/" in project_name or "\\" in project_name:
        raise ValueError("project_name must be a single path component")

    bom_rows = [_mapping(row) for row in bom]
    components, components_by_ref = _normalize_components(design, bom_rows)
    connections = _normalize_connections(design, components_by_ref)
    placement_rows, contract_width, contract_height = _normalize_placements(placements, components_by_ref)

    embedded_placement = _mapping(design.get("placement_contract"))
    width = board_width_mm if board_width_mm is not None else contract_width
    height = board_height_mm if board_height_mm is not None else contract_height
    if width is None:
        width = embedded_placement.get("board_width_mm")
    if height is None:
        height = embedded_placement.get("board_height_mm")
    if width is None or height is None:
        raise ValueError("board dimensions are required explicitly or in the placement contract")
    width_mm = _number(width, "board_width_mm")
    height_mm = _number(height, "board_height_mm")
    if width_mm <= 0 or height_mm <= 0:
        raise ValueError("board dimensions must be positive")

    connections_by_ref: dict[str, list[dict[str, Any]]] = {refdes: [] for refdes in components_by_ref}
    for connection in connections:
        connections_by_ref[connection["refdes"]].append(connection)
    for component in components:
        component["connections"] = connections_by_ref[component["refdes"]]
        component["expected_pins"] = [component["pins"][pad] for pad in sorted(component["pins"])]

    return {
        "project_name": project_name,
        "board_width_mm": width_mm,
        "board_height_mm": height_mm,
        "board_width_mil": _mil(width_mm, "board_width_mm"),
        "board_height_mil": _mil(height_mm, "board_height_mm"),
        "locked_nets": [str(name) for name in (design.get("locked_nets") or [])],
        "components": components,
        "placements": placement_rows,
    }


_CREATE_PROJECT_JS = r"""
return (async () => {
  const args = __CLI__.args;
  const uuid = await eda.dmt_Project.createProject(
    args.project_name,
    args.slug,
    undefined,
    undefined,
    'CircuitGuard synthesized export',
    undefined,
    EDMT_ProjectFileFormat.EPRJ3,
  );
  for (let attempt = 0; attempt < 20; attempt++) {
    if (await eda.dmt_Project.openProject(uuid)) break;
    if (attempt < 19) await new Promise(resolve => setTimeout(resolve, 200));
  }
  const deadline = Date.now() + (args.timeout_ms || 60000);
  let info;
  while (Date.now() < deadline) {
    const ready = await eda.dmt_Project.getReadyState();
    if (ready === 'ready') {
      info = await eda.dmt_Project.getCurrentProjectInfo();
      if (info && Array.isArray(info.data) && info.data[0] && info.data[0].schematic) break;
    }
    await new Promise(resolve => setTimeout(resolve, 100));
  }
  const record = info && Array.isArray(info.data) && info.data[0];
  if (!record || !record.schematic) throw new Error('LCEDA Pro project did not become ready');
  let needsWait = false;
  if (!record.schematic.page || record.schematic.page.length === 0) {
    await eda.dmt_Schematic.createSchematicPage(record.schematic.uuid);
    needsWait = true;
  }
  if (!record.pcb) {
    await eda.dmt_Pcb.createPcb(record.name);
    needsWait = true;
  }
  if (needsWait) {
    await eda.dmt_Project.waitForReady(uuid, 20000);
    info = await eda.dmt_Project.getCurrentProjectInfo();
  }
  const readyRecord = info && Array.isArray(info.data) && info.data[0];
  if (!readyRecord || !readyRecord.schematic || !readyRecord.schematic.page || readyRecord.schematic.page.length === 0) {
    throw new Error('LCEDA Pro project has no schematic page');
  }
  const projPaths = await eda.sys_FileSystem.getProjectsPaths();
  const projectsRoot = String(projPaths[0]).replace(/\\/g, '/');
  const projectFolder = projectsRoot + '/' +
    String((info && info.name) || args.project_name).replace(/^\//, '');
  return {
    projectId: (info && info.uuid) || uuid,
    schematicName: readyRecord.schematic.name,
    pageName: readyRecord.schematic.page[0].name,
    pageUuid: readyRecord.schematic.page[0].uuid,
    pcbUuid: readyRecord.pcb && readyRecord.pcb.uuid,
    sysLib: await eda.lib_LibrariesList.getSystemLibraryUuid(),
    projectFolder,
    projectsRoot,
  };
})();
"""


_ADD_COMPONENT_JS = r"""
return (async () => {
  const { ctx, sysLib, component, index } = __CLI__.args;
  const expectedMpn = String(component.mpn || '').trim();
  const lcsc = component.lcsc_part;
  const category = String(component.category || '').toLowerCase();
  const headerLike = /(^|[^a-z])j\d/.test(component.refdes.toLowerCase()) ||
    /header|connector|2\.54|uart_iface/.test(category + ' ' + expectedMpn + ' ' + component.package);
  const placeholderHeaderIds = new Set(['C233101', 'C116011']);
  const normalize = value => String(value || '').toLowerCase().replace(/[^a-z0-9]/g, '');
  const asArray = value => Array.isArray(value) ? value : (value ? [value] : []);
  const partLcsc = part => String(part && (part.lcscPart || part.lcsc_part || part.supplierPart || (part.otherProperty && (part.otherProperty['Supplier Part'] || part.otherProperty.supplierId))) || '').trim();
  const identity = part => normalize(
    part && ((part.otherProperty && part.otherProperty['Manufacturer Part']) || part.mpn || part.manufacturerPartNumber || part.manufacturerPart || part.name || part.partName)
  );
  const partCategory = part => String(
    part && (part.category || part.deviceCategory || part.type || part.categoryName) || ''
  ).toLowerCase();
  const categoryCompatible = part => {
    const actual = partCategory(part);
    if (!actual || !category) return true;
    const groups = [
      ['header', 'connector', 'uart_iface'],
      ['mcu', 'microcontroller', 'ic'],
      ['sensor', 'sensor_i2c'],
      ['crystal', 'oscillator'],
      ['rs485', 'rs485_trx', 'transceiver'],
      ['esd', 'esd_protection', 'tvs'],
      ['ldo', 'regulator', 'power'],
      ['buck', 'regulator', 'power'],
      ['resistor', 'passive'],
      ['capacitor', 'passive'],
    ];
    const expectedWords = category.split(/[^a-z0-9]+/).filter(Boolean);
    const group = groups.find(words => words.some(word => expectedWords.includes(word) || category.includes(word)));
    if (group) return group.some(word => actual.includes(word));
    return expectedWords.some(word => actual.includes(word));
  };
  const compatible = part => {
    if (!part) return false;
    if (headerLike && placeholderHeaderIds.has(partLcsc(part))) {
      return false;
    }
    if (lcsc && !(headerLike && placeholderHeaderIds.has(lcsc)) && partLcsc(part) === lcsc) {
      return categoryCompatible(part);
    }
    const actualMpn = identity(part);
    const expectedNorm = normalize(expectedMpn);
    if (expectedMpn && actualMpn && !(actualMpn === expectedNorm || (expectedNorm && actualMpn.startsWith(expectedNorm)))) {
      return false;
    }
    return categoryCompatible(part);
  };
  const firstCompatible = value => asArray(value).find(compatible) || null;
  const firstMatch = value => asArray(value).find(part =>
    part && (!headerLike || !placeholderHeaderIds.has(partLcsc(part)))
  ) || null;
  let part = null;
  if (lcsc && !(headerLike && placeholderHeaderIds.has(lcsc))) {
    part = firstMatch(await eda.lib_Device.getByLcscIds(lcsc));
  }
  if (!part) part = firstCompatible(await eda.lib_Device.search(expectedMpn));
  if (!part && headerLike) {
    const headerMatch = value => asArray(value).find(part =>
      part && !placeholderHeaderIds.has(partLcsc(part)) && categoryCompatible(part)
    ) || null;
    part = headerMatch(await eda.lib_Device.getByLcscIds('C54620387'));
    if (!part) part = headerMatch(await eda.lib_Device.search('HMT-2.54-1*4PM'));
    if (!part) part = headerMatch(await eda.lib_Device.getByLcscIds('C2718488'));
    if (!part) part = headerMatch(await eda.lib_Device.search('2.54-1*4P母'));
  }
  if (!part) throw new Error(`No compatible library part for ${component.refdes}: ${expectedMpn || lcsc || 'unknown'}`);
  const added = await eda.sch_SourcePrimitiveComponent.add({
    projectId: ctx.projectId,
    schematicName: ctx.schematicName,
    pageName: ctx.pageName,
    libraryUuid: (part && part.libraryUuid) || sysLib,
    name: part.name || part.partName || expectedMpn,
    designator: component.refdes,
    x: 200 + (index % 6) * 260,
    y: 700 - Math.floor(index / 6) * 240,
    rotation: 0,
    mirror: false,
  });
  const primitiveId = added && (added.ok ? (added.value && added.value.primitiveId) :
    (added.primitiveId || added.id));
  if (!primitiveId) throw new Error(`LCEDA Pro did not place ${component.refdes}`);
  const geo = await eda.sch_SourcePin.getGeometry({
    projectId: ctx.projectId,
    schematicName: ctx.schematicName,
    pageName: ctx.pageName,
    primitiveId,
  });
  const pins = geo && geo.ok ? geo.value : (Array.isArray(geo) ? geo : (geo && geo.pins || []));
  return {
    refdes: component.refdes,
    primitiveId,
    resolvedPart: {
      name: part.name || part.partName || expectedMpn,
      mpn: (part.otherProperty && part.otherProperty['Manufacturer Part']) || part.mpn || part.manufacturerPartNumber || part.manufacturerPart || expectedMpn,
      lcscPart: partLcsc(part) || lcsc || null,
      category: partCategory(part) || null,
    },
    pins,
  };
})();
"""


_WIRE_SCHEMATIC_JS = r"""
return (async () => {
  const { ctx, components } = __CLI__.args;
  const norm = value => String(value == null ? '' : value).toUpperCase().replace(/[^A-Z0-9]/g, '');
  const aliases = value => {
    const original = norm(value);
    const result = new Set([original]);
    const merged = original.match(/^([AB])(\d+)([AB])(\d+)$/);
    if (merged) {
      result.add(merged[1] + merged[2]);
      result.add(merged[3] + merged[4]);
    }
    return result;
  };
  const pinNumber = pin => norm(
    pin.padNumber || pin.pad_number || pin.pinNumber || pin.pin_number || pin.number || pin.pad || pin.name
  );
  const pinName = pin => norm(pin.pinName || pin.pin_name || pin.name || pin.role || '');
  const findPin = (component, wanted) => {
    const wantedAliases = aliases(wanted.pad_number);
    let pin = component.pins.find(item => wantedAliases.has(pinNumber(item)));
    if (pin) return pin;
    const wantedName = norm(wanted.pin_name);
    if (wantedName) {
      pin = component.pins.find(item => pinName(item) === wantedName);
      if (pin) return pin;
      pin = component.pins.find(item => {
        const actualName = pinName(item);
        return actualName && (actualName.includes(wantedName) || wantedName.includes(actualName));
      });
    }
    return pin || null;
  };
  let connectedPins = 0;
  let noConnectPins = 0;
  for (const component of components) {
    const connected = new Set();
    for (const connection of component.connections || []) {
      const pin = findPin(component, connection);
      if (!pin) throw new Error(`Pin not found: ${component.refdes}.${connection.pad_number}`);
      const number = pinNumber(pin);
      if (connected.has(number)) continue;
      connected.add(number);
      const x = Number(pin.x);
      const y = Number(pin.y);
      if (!Number.isFinite(x) || !Number.isFinite(y)) {
        throw new Error(`Pin geometry missing: ${component.refdes}.${connection.pad_number}`);
      }
      const side = String(pin.side || '').toLowerCase();
      const wx = side === 'left' ? x - 20 : (side === 'top' || side === 'bottom') ? x : x + 20;
      const wy = side === 'top' ? y + 20 : side === 'bottom' ? y - 20 : y;
      await eda.sch_SourcePrimitiveWire.add({
        ...ctx,
        line: [x, y, wx, wy],
        net: connection.net,
      });
      await eda.sch_SourcePrimitiveAttribute.addNetLabel({
        ...ctx,
        net: connection.net,
        x: wx,
        y: wy,
        rotation: 0,
        mirror: false,
      });
      connectedPins += 1;
    }
    for (const expected of (component.expectedPins || component.expected_pins || [])) {
      const pin = findPin(component, expected);
      if (!pin) throw new Error(`Pin not found: ${component.refdes}.${expected.pad_number}`);
      const number = pinNumber(pin);
      if (connected.has(number)) continue;
      await eda.sch_SourcePin.setNoConnect({
        ...ctx,
        primitiveId: component.primitiveId,
        pinId: pin.pinId,
        noConnect: true,
      });
      connected.add(number);
      noConnectPins += 1;
    }
    for (const pin of component.pins || []) {
      const number = pinNumber(pin);
      if (!number || connected.has(number) || !pin.pinId) continue;
      await eda.sch_SourcePin.setNoConnect({
        ...ctx,
        primitiveId: component.primitiveId,
        pinId: pin.pinId,
        noConnect: true,
      });
      connected.add(number);
      noConnectPins += 1;
    }
  }
  return { connectedPins, noConnectPins };
})();
"""


_SAVE_SCHEMATIC_JS = r"""
return (async () => {
  const projectId = __CLI__.args.projectId;
  await eda.sch_SourceDocument.waitForPersistReady({ projectId, timeoutMs: 60000 });
  if (__CLI__.args.pageUuid) {
    const schTab = await eda.dmt_EditorControl.openDocument(__CLI__.args.pageUuid);
    await eda.dmt_EditorControl.waitForDocumentReady(schTab);
  }
  await eda.sch_Document.save();
  await eda.sch_Document.waitForAllDocsConsistent({ timeoutMs: 60000 });
  const result = await eda.sch_Drc.check(true, false, true);
  return { result };
})();
"""


_PCB_EXPORT_JS = r"""
const toBase64 = blob => new Promise((resolve, reject) => {
  const reader = new FileReader();
  reader.onload = () => resolve(String(reader.result).split(',')[1]);
  reader.onerror = () => reject(reader.error);
  reader.readAsDataURL(blob);
});
const typeOf = item => String(
  item && (item.type || item.severity || item.level || item.ruleType) || ''
).toLowerCase();
const hasErrors = value => {
  if (typeof value === 'boolean') return !value;
  if (Array.isArray(value)) return value.some(item => typeOf(item).includes('error'));
  if (!value || typeof value !== 'object') return false;
  for (const key of ['errorCount', 'errorsCount', 'errorNum', 'errorsTotal']) {
    if (Number(value[key]) > 0) return true;
  }
  if (value.passed === false || value.success === false || value.status === 'failed' || value.status === 'error') {
    return true;
  }
  return Object.entries(value).some(([key, item]) =>
    /^(errors|errorItems|failedItems)$/i.test(key) && Array.isArray(item) && item.length > 0
  );
};
return (async () => {
  const { ctx, board, placements, autoroute } = __CLI__.args;
  const info = await eda.dmt_Project.getCurrentProjectInfo();
  const record = Array.isArray(info && info.data) ? info.data[0] : (info && info.data) || info;
  const pcbUuid = record.pcb && record.pcb.uuid || ctx.pcbUuid;
  if (!pcbUuid) throw new Error('LCEDA Pro did not create a PCB document');
  const pcbTab = await eda.dmt_EditorControl.openDocument(pcbUuid);
  await eda.dmt_EditorControl.waitForDocumentReady(pcbTab);
  const w = board.board_width_mil;
  const h = board.board_height_mil;
  const poly = eda.pcb_MathPolygon.createPolygon([0, 0, 'L', w, 0, w, h, 0, h, 0, 0]);
  await eda.pcb_PrimitivePolyline.create('', 11, poly, 10, false);
  await eda.pcb_Document.importChanges(undefined, true);
  const primitives = await eda.pcb_PrimitiveComponent.getAll();
  for (const placement of placements) {
    const primitive = primitives.find(item =>
      (typeof item.getState_Designator === 'function' ? item.getState_Designator() : item.designator) === placement.refdes
    );
    if (!primitive) throw new Error(`PCB component not found: ${placement.refdes}`);
    await eda.pcb_PrimitiveComponent.modify(primitive.getState_PrimitiveId(), {
      x: placement.x_mil,
      y: placement.y_mil,
      rotation: placement.rotation_deg,
      layer: placement.layer,
    });
  }
  if (autoroute) {
    const { jobId } = await eda.pcb_Document.startAutoRouting({ optimization: 2 });
    const deadline = Date.now() + (Number(__CLI__.args.autoroute_timeout_ms) || 600000);
    let routing;
    while (Date.now() < deadline) {
      routing = await eda.pcb_Document.getAutoJobStatus(jobId);
      if (['completed', 'failed', 'canceled'].includes(routing.state)) break;
      await new Promise(resolve => setTimeout(resolve, 500));
    }
    if (!routing || !['completed', 'failed', 'canceled'].includes(routing.state)) {
      throw new Error('LCEDA Pro autorouting timed out');
    }
    if (routing.state !== 'completed') throw new Error(`LCEDA Pro autorouting ${routing.state}`);
  }
  await eda.pcb_Document.save();
  const pcbDrc = await eda.pcb_Drc.check(true, false, false);
  const pcbDrcPassed = !hasErrors(pcbDrc);
  let pcbDrcDetailed = null;
  try {
    pcbDrcDetailed = await eda.pcb_Drc.checkDetailed(true, false);
  } catch (error) {
    try {
      pcbDrcDetailed = await eda.pcb_Drc.checkDetailed();
    } catch (detailError) {
      pcbDrcDetailed = null;
    }
  }
  const pcbDrcDetail = pcbDrcPassed ? null : pcbDrcDetailed;

  const isCopperLayer = layer => {
    if (typeof layer === 'number') {
      return layer === 1 || layer === 2 || (layer >= 15 && layer <= 44);
    }
    if (typeof layer !== 'string') return false;
    const normalized = layer.trim().toUpperCase();
    if (['TOP', 'TOPLAYER', 'BOTTOM', 'BOTTOMLAYER'].includes(normalized)) return true;
    const inner = normalized.match(/^INNER_?(\d+)$/);
    return inner ? Number(inner[1]) >= 1 && Number(inner[1]) <= 30 : false;
  };
  const state = (item, names) => {
    for (const name of names) {
      let value = item[name];
      if (typeof value === 'function') {
        try {
          value = value.call(item);
        } catch (error) {
          continue;
        }
      }
      if (value !== undefined && value !== null) return value;
    }
    return undefined;
  };
  const finiteNumber = value => {
    if (value === undefined || value === null || value === '') return null;
    const number = Number(value);
    return Number.isFinite(number) ? number : null;
  };
  const copperNets = new Set();
  const addCopperNet = (item, isCopper) => {
    if (!isCopper) return;
    const net = state(item, ['getState_Net', 'net']);
    if (net !== undefined && net !== null && String(net).trim()) copperNets.add(String(net).trim());
  };
  const getAll = async api => {
    if (!api || typeof api.getAll !== 'function') return null;
    try {
      const items = await api.getAll();
      return Array.isArray(items) ? items : [];
    } catch (error) {
      return null;
    }
  };

  const lines = await getAll(eda.pcb_PrimitiveLine);
  const arcs = await getAll(eda.pcb_PrimitiveArc);
  const vias = await getAll(eda.pcb_PrimitiveVia);
  let lineLengthMil = 0;
  let arcLengthMil = 0;
  let lineCount = 0;
  let arcCount = 0;
  for (const line of lines || []) {
    const isCopper = isCopperLayer(state(line, ['getState_Layer', 'layer']));
    addCopperNet(line, isCopper);
    if (!isCopper) continue;
    lineCount += 1;
    const sx = finiteNumber(state(line, ['getState_StartX', 'startX', 'x1']));
    const sy = finiteNumber(state(line, ['getState_StartY', 'startY', 'y1']));
    const ex = finiteNumber(state(line, ['getState_EndX', 'endX', 'x2']));
    const ey = finiteNumber(state(line, ['getState_EndY', 'endY', 'y2']));
    if (sx !== null && sy !== null && ex !== null && ey !== null) {
      lineLengthMil += Math.hypot(ex - sx, ey - sy);
    }
  }
  for (const arc of arcs || []) {
    const isCopper = isCopperLayer(state(arc, ['getState_Layer', 'layer']));
    addCopperNet(arc, isCopper);
    if (!isCopper) continue;
    arcCount += 1;
    const radius = finiteNumber(state(arc, ['getState_Radius', 'radius']));
    const deltaRad = finiteNumber(state(arc, ['getState_DeltaRad', 'deltaRad', 'delta_rad']));
    if (radius !== null && deltaRad !== null) {
      arcLengthMil += Math.abs(radius * deltaRad);
      continue;
    }
    const sx = finiteNumber(state(arc, ['getState_StartX', 'startX', 'x1']));
    const sy = finiteNumber(state(arc, ['getState_StartY', 'startY', 'y1']));
    const ex = finiteNumber(state(arc, ['getState_EndX', 'endX', 'x2']));
    const ey = finiteNumber(state(arc, ['getState_EndY', 'endY', 'y2']));
    const arcAngle = finiteNumber(state(arc, ['getState_ArcAngle', 'arcAngle', 'arc_angle']));
    if (sx === null || sy === null || ex === null || ey === null || arcAngle === null) continue;
    const theta = Math.abs(arcAngle) * Math.PI / 180;
    const chord = Math.hypot(ex - sx, ey - sy);
    const denominator = 2 * Math.sin(theta / 2);
    if (denominator === 0) continue;
    const derivedRadius = chord / denominator;
    const arcLength = derivedRadius * theta;
    if (Number.isFinite(arcLength)) arcLengthMil += Math.abs(arcLength);
  }
  const viaCount = vias ? vias.length : 0;
  for (const via of vias || []) addCopperNet(via, true);
  const pcbMetrics = {
    lineAvailable: lines !== null,
    arcAvailable: arcs !== null,
    viaAvailable: vias !== null,
    lineLengthMil,
    arcLengthMil,
    lineCount,
    arcCount,
    viaCount,
    copperNets: Array.from(copperNets).sort(),
    pcbDrcDetailed,
    minClearanceMm: null,
  };
  const gerber = await toBase64(await eda.pcb_ManufactureData.getGerberFile('export_gerber'));
  const bom = await toBase64(await eda.pcb_ManufactureData.getBomFile('export_bom', 'csv'));
  const pickAndPlace = await toBase64(await eda.pcb_ManufactureData.getPickAndPlaceFile('export_cpl', 'csv'));
  const schTab = await eda.dmt_EditorControl.openDocument(record.schematic.page[0].uuid || ctx.pageUuid);
  await eda.dmt_EditorControl.waitForDocumentReady(schTab);
  const netlist = await toBase64(await eda.sch_ManufactureData.getNetlistFile('export_net', 'Protel2'));
  return {
    pcbDrc,
    pcbDrcPassed,
    pcbDrcDetail,
    pcbDrcDetailed,
    pcbMetrics,
    gerber,
    bom,
    pickAndPlace,
    netlist,
  };
})();
"""


def _timeout_ms(bridge: Any, *, autoroute: bool = False) -> int:
    watchdog = getattr(bridge, "watchdog", None)
    seconds = getattr(watchdog, "autoroute_timeout_s" if autoroute else "default_timeout_s", 120 if autoroute else 60)
    return max(1, int(float(seconds) * 1000))


def _drc_counts(value: Any) -> tuple[int, int, bool]:
    if value is None:
        return 0, 0, False
    if isinstance(value, bool):
        return (0 if value else 1, 0, value)
    errors = 0
    warnings = 0
    explicit_failure = False

    def visit(item: Any) -> None:
        nonlocal errors, warnings, explicit_failure
        if isinstance(item, list):
            for child in item:
                visit(child)
            return
        if not isinstance(item, dict):
            return
        kind = str(item.get("type") or item.get("severity") or item.get("level") or "").lower()
        if "error" in kind:
            errors += 1
        elif "warn" in kind:
            warnings += 1
        if item.get("passed") is False or item.get("success") is False:
            explicit_failure = True
        if str(item.get("status", "")).lower() in {"fail", "failed", "error"}:
            explicit_failure = True
        for key in ("errorCount", "errorsCount", "errorNum", "errorsTotal"):
            if key in item:
                errors += int(_number(item[key], key))
        for key in ("warningCount", "warningsCount", "warningNum", "warningsTotal"):
            if key in item:
                warnings += int(_number(item[key], key))
        for key, child in item.items():
            if key in {"errors", "errorItems", "failedItems"} and isinstance(child, list):
                errors += len(child)
            elif key in {"warnings", "warningItems"} and isinstance(child, list):
                warnings += len(child)
            elif isinstance(child, (dict, list)) and key not in {
                "errorCount", "errorsCount", "errorNum", "errorsTotal",
                "warningCount", "warningsCount", "warningNum", "warningsTotal",
                "errors", "errorItems", "failedItems", "warnings", "warningItems",
            }:
                visit(child)

    visit(value)
    return errors, warnings, errors == 0 and not explicit_failure


def _extract_pcb_metrics(
    manufacturing: dict[str, Any],
    expected_multi_pin_nets: set[str],
    pcb_passed: bool,
) -> dict[str, Any]:
    """Normalize live PCB geometry telemetry without fabricating unavailable values."""
    raw_metrics = manufacturing.get("pcbMetrics")
    metrics = raw_metrics if isinstance(raw_metrics, dict) else {}
    line_available = metrics.get("lineAvailable") is True
    arc_available = metrics.get("arcAvailable") is True
    via_available = metrics.get("viaAvailable") is True

    def finite_metric(name: str, default: float = 0.0) -> float:
        try:
            value = float(metrics.get(name, default))
        except (TypeError, ValueError):
            return default
        return value if math.isfinite(value) else default

    line_mil = finite_metric("lineLengthMil")
    arc_mil = finite_metric("arcLengthMil")
    arc_count = int(finite_metric("arcCount"))
    total_track_length_mm = None
    track_segment_count = None
    if line_available:
        if arc_available or arc_count == 0:
            total_track_length_mm = round((line_mil + arc_mil) * 0.0254, 4)
        track_segment_count = int(finite_metric("lineCount")) + arc_count

    copper_nets = {
        str(net).strip() for net in metrics.get("copperNets", [])
        if str(net).strip()
    }
    missing_nets = {str(net).strip() for net in expected_multi_pin_nets} - copper_nets
    pcb_drc_detailed = manufacturing.get("pcbDrcDetailed", metrics.get("pcbDrcDetailed"))
    unrouted_items: list[dict[str, Any]] = []
    unrouted_nets: set[str] = set()

    def inspect_drc(value: Any) -> None:
        if isinstance(value, list):
            for child in value:
                inspect_drc(child)
            return
        if isinstance(value, str):
            if re.search(r"no connection|unrouted|ratline", value, re.IGNORECASE):
                unrouted_items.append({})
            return
        if not isinstance(value, dict):
            return
        text = " ".join(str(value.get(key) or "") for key in (
            "type", "severity", "level", "rule", "ruleType", "message", "description", "name",
        ))
        if re.search(r"no connection|unrouted|ratline", text, re.IGNORECASE):
            unrouted_items.append(value)
            for key in ("net", "netName", "net_name", "network"):
                net = value.get(key)
                if net is not None and str(net).strip():
                    unrouted_nets.add(str(net).strip())
                    break
            match = re.search(
                r"\bnet(?:\s*name)?\s*(?:[:=]\s*|\s+)([a-z_][\w.+-]*)",
                text,
                re.IGNORECASE,
            )
            if match:
                unrouted_nets.add(match.group(1))
        for child in value.values():
            if isinstance(child, (dict, list)):
                inspect_drc(child)

    inspect_drc(pcb_drc_detailed)
    drc_unrouted_count = len(unrouted_items)
    if pcb_drc_detailed is not None:
        if drc_unrouted_count:
            unrouted_net_count = max(
                drc_unrouted_count,
                len(unrouted_nets | missing_nets) if line_available else drc_unrouted_count,
            )
        elif pcb_passed:
            unrouted_net_count = 0
        elif line_available:
            unrouted_net_count = len(missing_nets)
        else:
            unrouted_net_count = 0
    elif line_available and expected_multi_pin_nets:
        unrouted_net_count = len(missing_nets)
    else:
        unrouted_net_count = None

    clearance_values: dict[str, float] = {}

    def inspect_clearance(value: Any) -> None:
        if isinstance(value, dict):
            for key, child in value.items():
                if key in {"minClearanceMm", "minClearanceMil"} and not isinstance(child, bool):
                    try:
                        number = float(child)
                    except (TypeError, ValueError):
                        continue
                    if math.isfinite(number):
                        clearance_values.setdefault(key, number)
                if isinstance(child, (dict, list)):
                    inspect_clearance(child)
        elif isinstance(value, list):
            for child in value:
                inspect_clearance(child)

    inspect_clearance(manufacturing)
    inspect_clearance(pcb_drc_detailed)
    min_clearance_mm = None
    if "minClearanceMm" in clearance_values:
        min_clearance_mm = float(clearance_values["minClearanceMm"])
    elif "minClearanceMil" in clearance_values:
        min_clearance_mm = round(clearance_values["minClearanceMil"] * 0.0254, 4)

    return {
        "metrics_schema_version": "v0.3",
        "coord_unit_source": "lceda_mil_0.0254mm",
        "layer_filter": "copper_layers: TOP(1), BOTTOM(2), INNER_1..INNER_30(15..44)",
        "total_track_length_mm": total_track_length_mm,
        "track_segment_count": track_segment_count,
        "via_count": int(finite_metric("viaCount")) if via_available else None,
        "unrouted_net_count": unrouted_net_count,
        "min_clearance_mm": min_clearance_mm,
    }


def _write_artifact(path: Path, encoded: Any, label: str) -> None:
    if not isinstance(encoded, str) or not encoded:
        raise EdaBridgeError(f"EDA export returned no {label} data")
    try:
        data = base64.b64decode(encoded, validate=True)
    except (ValueError, TypeError) as exc:
        raise EdaBridgeError(f"EDA export returned invalid {label} data") from exc
    if not data:
        raise EdaBridgeError(f"EDA export returned empty {label} data")
    path.write_bytes(data)


def _project_root(staging: Path, created_path: Any) -> Path:
    candidate: Path | None = None
    if isinstance(created_path, str) and created_path.strip():
        candidate = Path(created_path)
        if not candidate.is_absolute():
            candidate = staging / candidate
    if candidate is not None and candidate.is_file() and candidate.suffix.lower() == ".eprj3":
        return candidate.parent
    if candidate is not None and candidate.is_dir() and list(candidate.rglob("*.eprj3")):
        return candidate
    project_files = list(staging.rglob("*.eprj3"))
    if len(project_files) != 1:
        raise EdaBridgeError("LCEDA Pro did not produce exactly one .eprj3 project")
    return project_files[0].parent


def export_synthesized_design_to_eprj3(
    design_ir: CircuitIR | dict[str, Any],
    bom: list[dict[str, Any]],
    placements: Any,
    output_dir: str | Path,
    *,
    bridge: LCEDAProBridge | None = None,
    cold_reopen_runs: int = 10,
    board_width_mm: float | None = None,
    board_height_mm: float | None = None,
    autoroute: bool = True,
    headless: bool = True,
) -> dict[str, Any]:
    """Create, verify, and export a live LCEDA Pro project from synthesized IR."""
    if cold_reopen_runs < 1:
        raise ValueError("cold_reopen_runs must be at least one")
    active_bridge = bridge or LCEDAProBridge()
    if not active_bridge.is_available():
        raise EdaBridgeError("LCEDA Pro is unavailable for live .eprj3 export")

    normalized = _normalize_export(
        design_ir, bom, placements, board_width_mm, board_height_mm,
    )
    output = Path(output_dir).resolve()
    output.mkdir(parents=True, exist_ok=True)
    project_name = normalized["project_name"]
    project_dir = output / f"{project_name}_eprj3"
    if project_dir.exists():
        raise EdaBridgeError(f"refusing to overwrite existing project directory: {project_dir}")
    run_suffix = uuid.uuid4().hex[:8]
    lceda_project_name = f"{project_name}_{run_suffix}"
    base_slug = re.sub(r"[^a-z0-9]+", "-", project_name.lower()).strip("-") or "circuitguard-export"
    lceda_slug = f"{base_slug}-{run_suffix}"

    with tempfile.TemporaryDirectory(prefix=".circuitguard-export-", dir=output) as temporary:
        staging = Path(temporary)
        temporary_project_dir: Path | None = None
        try:
            with active_bridge.session(None, headless=headless) as session_id:
                context = active_bridge.invoke(
                    session_id,
                    _CREATE_PROJECT_JS,
                    args={
                        "project_name": lceda_project_name,
                        "slug": lceda_slug,
                        "timeout_ms": _timeout_ms(active_bridge),
                        "staging_project_dir": str(staging / project_name),
                    },
                    timeout_ms=_timeout_ms(active_bridge),
                )
                if isinstance(context, dict):
                    projects_root = context.get("projectsRoot")
                    project_folder = context.get("projectFolder")
                    if isinstance(project_folder, str) and project_folder.strip():
                        candidate = Path(project_folder).resolve()
                        inside_projects_root = (
                            isinstance(projects_root, str) and bool(projects_root.strip())
                            and candidate.is_relative_to(Path(projects_root).resolve())
                        )
                        inside_eda_projects = (
                            candidate.parent.name.lower() == "projects"
                            and candidate.parent.parent.name.lower() in {"lceda-pro", "easyeda-pro"}
                        )
                        if (
                            candidate.is_dir()
                            and not candidate.is_relative_to(output)
                            and (inside_projects_root or inside_eda_projects)
                        ):
                            temporary_project_dir = candidate
                if not isinstance(context, dict) or not context.get("projectId"):
                    raise EdaBridgeError("LCEDA Pro returned no project context")

                placed_components: list[dict[str, Any]] = []
                for index, raw_component in enumerate(normalized["components"]):
                    component = dict(raw_component)
                    placed = active_bridge.invoke(
                        session_id,
                        _ADD_COMPONENT_JS,
                        args={
                            "ctx": context,
                            "sysLib": context.get("sysLib"),
                            "component": component,
                            "index": index,
                        },
                        timeout_ms=_timeout_ms(active_bridge),
                    )
                    if not isinstance(placed, dict) or not placed.get("primitiveId"):
                        raise EdaBridgeError(f"LCEDA Pro did not place {component['refdes']}")
                    pins = placed.get("pins")
                    if component["expected_pins"] and not isinstance(pins, list):
                        raise EdaBridgeError(f"LCEDA Pro returned no pin geometry for {component['refdes']}")
                    placed_components.append({
                        **placed,
                        "connections": component["connections"],
                        "expected_pins": component["expected_pins"],
                    })

                for start in range(0, len(placed_components), 4):
                    active_bridge.invoke(
                        session_id,
                        _WIRE_SCHEMATIC_JS,
                        args={"ctx": context, "components": placed_components[start:start + 4]},
                        timeout_ms=_timeout_ms(active_bridge),
                    )
                schematic = active_bridge.invoke(
                    session_id,
                    _SAVE_SCHEMATIC_JS,
                    args={"projectId": context["projectId"], "pageUuid": context.get("pageUuid")},
                    timeout_ms=_timeout_ms(active_bridge),
                )
                manufacturing = active_bridge.invoke(
                    session_id,
                    _PCB_EXPORT_JS,
                    args={
                        "ctx": context,
                        "board": normalized,
                        "placements": normalized["placements"],
                        "autoroute": autoroute,
                        "autoroute_timeout_ms": _timeout_ms(active_bridge, autoroute=True),
                    },
                    timeout_ms=_timeout_ms(active_bridge, autoroute=True),
                )

            if not isinstance(manufacturing, dict):
                raise EdaBridgeError("EDA export returned no manufacturing data")
            sch_result = schematic.get("result") if isinstance(schematic, dict) else schematic
            sch_errors, _sch_warnings, sch_passed = _drc_counts(sch_result)
            pcb_result = manufacturing.get("pcbDrc")
            pcb_errors, _pcb_warnings, pcb_passed = _drc_counts(pcb_result)
            if isinstance(manufacturing.get("pcbDrcPassed"), bool):
                pcb_passed = manufacturing["pcbDrcPassed"] and pcb_errors == 0
            pcb_detail = manufacturing.get("pcbDrcDetail")
            pins_by_net: dict[str, set[tuple[str, str]]] = {}
            for component in normalized["components"]:
                for connection in component["connections"]:
                    pins_by_net.setdefault(connection["net"], set()).add(
                        (component["refdes"], connection["pad_number"])
                    )
            expected_multi_pin_nets = {
                net for net, pins in pins_by_net.items() if len(pins) > 1
            }
            pcb_metrics = _extract_pcb_metrics(
                manufacturing, expected_multi_pin_nets, pcb_passed,
            )

            gerber_path = output / "gerber.zip"
            bom_path = output / "bom_eda.csv"
            cpl_path = output / "cpl_eda.csv"
            netlist_path = output / "netlist.net"
            _write_artifact(gerber_path, manufacturing.get("gerber"), "Gerber")
            _write_artifact(bom_path, manufacturing.get("bom"), "BOM")
            _write_artifact(cpl_path, manufacturing.get("pickAndPlace"), "CPL")
            _write_artifact(netlist_path, manufacturing.get("netlist"), "netlist")

            generated_root = _project_root(staging, context.get("projectFolder") or context.get("createdPath"))
            shutil.copytree(generated_root, project_dir)
            eprj3_files = sorted(project_dir.rglob("*.eprj3"))
            if len(eprj3_files) != 1:
                raise EdaBridgeError("copied LCEDA Pro project does not contain exactly one .eprj3 file")
            eprj3_path = eprj3_files[0]
        finally:
            if temporary_project_dir is not None:
                shutil.rmtree(temporary_project_dir, ignore_errors=True)

    reopen_report = active_bridge.cold_reopen_verify(
        eprj3_path, runs=cold_reopen_runs, headless=headless,
    )
    snapshot = reopen_report.get("snapshot")
    if snapshot is None or not hasattr(snapshot, "to_dict"):
        raise EdaBridgeError("cold reopen verification returned no board snapshot")
    deterministic = bool(reopen_report.get("deterministic"))
    delivered = all(
        path.is_file() and path.stat().st_size > 0
        for path in (gerber_path, bom_path, cpl_path)
    ) and deterministic
    report: dict[str, Any] = {
        "status": "exported",
        "delivered": delivered,
        "project_name": project_name,
        "project_dir": str(project_dir),
        "eprj3_path": str(eprj3_path),
        "gerber_path": str(gerber_path),
        "bom_path": str(bom_path),
        "cpl_path": str(cpl_path),
        "netlist_path": str(netlist_path),
        "report_path": str(output / "live_export_report.json"),
        "sch_drc_passed": sch_passed,
        "sch_drc_errors": sch_errors,
        "pcb_drc_passed": pcb_passed,
        "pcb_drc_detail": pcb_detail,
        "pcb_metrics": pcb_metrics,
        "cold_reopen_runs": cold_reopen_runs,
        "cold_reopen_deterministic": deterministic,
        "unique_net_hashes": list(reopen_report.get("unique_net_hashes", [])),
        "unique_bom_hashes": list(reopen_report.get("unique_bom_hashes", [])),
        "exported_netlist_rows": [row.to_dict() for row in snapshot.netlist],
        "exported_bom_rows": [row.to_dict() for row in snapshot.bom],
        "snapshot": snapshot.to_dict(),
    }
    report_path = Path(report["report_path"])
    report_path.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return report


def build_eda_exporter_callback(
    *,
    bridge: LCEDAProBridge | None = None,
    cold_reopen_runs: int = 10,
    autoroute: bool = True,
    headless: bool = True,
) -> Callable[[Any, Path], dict[str, Path]]:
    """Build the optional live exporter hook accepted by ``export_bundle``."""
    def exporter(design: Any, output_dir: Path) -> dict[str, Path]:
        report = export_synthesized_design_to_eprj3(
            design.circuit_ir,
            design.bom,
            design.placement_contract,
            output_dir,
            bridge=bridge,
            cold_reopen_runs=cold_reopen_runs,
            autoroute=autoroute,
            headless=headless,
        )
        return {
            "eprj3": Path(report["eprj3_path"]),
            "gerber": Path(report["gerber_path"]),
            "bom_eda": Path(report["bom_path"]),
            "cpl_eda": Path(report["cpl_path"]),
            "netlist": Path(report["netlist_path"]),
            "live_export_report": Path(report["report_path"]),
        }

    return exporter


__all__ = [
    "build_eda_exporter_callback",
    "export_synthesized_design_to_eprj3",
    "_extract_pcb_metrics",
]
