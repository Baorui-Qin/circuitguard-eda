# SPIKE 4.1 Report

## Scope and evidence

Source: `C:\Users\qbr\.gemini\antigravity\brain\c80b7048-645b-427f-8e8d-752c82b990c4\scratch\spike_results.json`.

All six probe entries have `"passed": true`. Values, timings, identifiers, snippets, and hashes below are transcribed from that file. The JSON does **not** contain fields for the CLI invocation results, asynchronous loading-state transitions, wire-group behavior, pad-crossing primitive-ID changes, modal visibility, or the `force=true` argument. Those requested operational caveats are recorded separately in [Required integration caveats](#required-integration-caveats-not-json-result-fields) and are not presented as JSON-derived measurements.

## 1. Installation verification

| Check | Observed result | Timing |
| --- | --- | --- |
| Executable | `D:\lceda-pro\lceda-pro.exe` | — |
| Doctor | `ok: true`; endpoint `JLCEDAPro73960088`; `connected: true`; `bridgeVersion: "4.1.126.e878aa07"`; `versionMatch: true`; `resultChannel: null`; `logs: []` | `3` ms |
| Mode query | `ok: true`; `mode: "HALF_OFFLINE"`; `logs: []` | `0` ms |
| Environment invocation | `ok: true`; `isClient: true`; `isHalfOfflineMode: true`; `version: "4.1.126"` | `362` ms |
| Headless open | `ok: true`; `sessionId: "0f00b8f0-58a1-44b1-8f86-ae8e92a5ca0f"`; `renderId: 86`; `path: ""`; `headless: true`; `logs: []` | `400` ms |
| Session list | `ok: true`; prior entries are `closed`; the final entry is session `0f00b8f0-58a1-44b1-8f86-ae8e92a5ca0f`, `renderId: 86`, `status: "alive"`, `headless: true`, `origin: "cli"`, `path: null`, `title: "JLCEDA Pro"`; `logs: []` | `0` ms |
| Close/destroy | `ok: true`; session `0f00b8f0-58a1-44b1-8f86-ae8e92a5ca0f`; `status: "closed"`; `headless: true`; `logs: []` | `3` ms |

Doctor JSON snippet:

```json
{
  "ok": true,
  "value": {
    "endpoint": "JLCEDAPro73960088",
    "connected": true,
    "bridgeVersion": "4.1.126.e878aa07",
    "versionMatch": true,
    "resultChannel": null
  },
  "logs": [],
  "durationMs": 3
}
```

Environment JSON snippet:

```json
{
  "ok": true,
  "value": {
    "isClient": true,
    "isHalfOfflineMode": true,
    "version": "4.1.126",
    "projectPaths": [
      "C:\\Users\\qbr\\Documents\\LCEDA-Pro\\projects",
      "C:\\Users\\qbr\\Documents\\LCEDA-Pro\\example-projects"
    ]
  },
  "logs": [],
  "durationMs": 362
}
```

**CLI version caveat:** the installation is verified as bridge build `4.1.126.e878aa07` through `doctor`, and as `4.1.126` through `sys_Environment.getEditorCurrentVersion`. The CLI `--version` result is not present in the JSON; do not substitute CLI `--version` output for these bridge/environment checks. CLI `--help` is the relevant CLI surface for the requested caveat, but its output is likewise not recorded in the JSON.

## 2. Spike Matrix

| # | Probe | Result | Recorded timing(s) |
| --- | --- | --- | --- |
| 1 | `probe1_headless_open_close_version` | `passed: true`; doctor connected and version-matched; `HALF_OFFLINE`; headless open, list, environment query, and close all `ok: true` | doctor `3` ms; mode `0` ms; open `400` ms; session list `0` ms; environment `362` ms; close `3` ms |
| 2 | `probe2_sch_source_write_and_netlist` | `passed: true`; project create/setup and schematic source write succeeded; netlist produced; `sch_drc_count: 0` | create `427` ms; setup `6` ms; write/netlist `2894` ms; nested persist `waitedMs: 738` |
| 3 | `probe3_pcb_primitive_and_locked_copper` | `passed: true`; import and re-import succeeded; `component_count: 3`; locked-copper invariant preserved | operation `9500` ms; footprint-source watchdog `493` ms; import-changes watchdog `2621` ms |
| 4 | `probe4_drc_seeded_defect_detection` | `passed: true`; schematic seeded DRC `1` → clean `0`; PCB seeded pass flag `false`, with `Safe Spacing` in the recorded violation excerpt | operation `8203` ms |
| 5 | `probe5_release_token_fail_closed` | `passed: true`; four invalid cases rejected; valid pass token authorized | no timing field |
| 6 | `probe6_cold_reopen_10_of_10` | `passed: true`; all ten runs have `comp_count: 4`, `drc: true`, one unique netlist hash, and one unique BOM hash | per-run open/read timings below |

## 3. Probe details

### Probe 1 — headless open, close, and version

The complete headless-open result was:

```json
{
  "ok": true,
  "value": {
    "sessionId": "0f00b8f0-58a1-44b1-8f86-ae8e92a5ca0f",
    "renderId": 86,
    "path": "",
    "headless": true
  },
  "logs": [],
  "durationMs": 400
}
```

The close/destroy result was:

```json
{
  "ok": true,
  "value": {
    "sessionId": "0f00b8f0-58a1-44b1-8f86-ae8e92a5ca0f",
    "status": "closed",
    "headless": true
  },
  "logs": [],
  "durationMs": 3
}
```

The session list contains `headless: true`, `origin: "cli"` entries with `status: "closed"`, including paths under `spike_probe_1796703461`, `spike_probe_1796703572`, `spike_probe_1796703734`, `spike_probe_1796703728`, `spike_probe_1796703934`, `spike_probe_1796704142`, and `drc0_1796704330`, plus entries with `path: null`. Its final entry is the still-alive session shown in the installation table.

### Probe 2 — schematic source write and netlist

Project creation returned UUID `99c3d025a3bd192477435a8c3debd79fc0ae458d509f1390eb559f78db85de40` and `opened: true` in `427` ms. Setup returned:

```json
{
  "ok": true,
  "value": {
    "uuid": "99c3d025a3bd192477435a8c3debd79fc0ae458d509f1390eb559f78db85de40",
    "schUuid": "03008b545ec1edc8",
    "pageUuid": "42d466f066b9c287",
    "pcbUuid": "ee252018d1b2abd3",
    "boardName": "Board1",
    "schematicName": "Schematic1",
    "pageName": "P1"
  },
  "logs": [],
  "durationMs": 6
}
```

The write/netlist operation returned `ok: true` in `2894` ms. Its source-library and component results were:

```json
{
  "sysLib": "0819f05c4eef4c71ace90d822a990e87",
  "r1k_footprint": {
    "name": "",
    "uuid": "50b4943912284dab97752312e589e9e2",
    "libraryUuid": "0819f05c4eef4c71ace90d822a990e87"
  },
  "r1_add": {
    "ok": true,
    "value": {
      "primitiveId": "a84557dfd99c4fab",
      "designator": "R1"
    }
  },
  "r2_add": {
    "ok": true,
    "value": {
      "primitiveId": "530e4f08d96252a0",
      "designator": "R2"
    }
  },
  "replace_result": {
    "ok": true,
    "value": {
      "primitiveId": "a84557dfd99c4fab",
      "designator": "R1"
    }
  },
  "persist": {
    "ok": true,
    "value": {
      "waitedMs": 738,
      "pendingDocs": []
    }
  },
  "sch_drc_count": 0,
  "sch_drc_violations": []
}
```

The subsequent `r1_get` returned `ok: true` with `primitiveId: "a84557dfd99c4fab"`, `designator: "R1"`, `x: 400`, `y: 610`, `rotation: 90`, `mirror: false`, and `subPartName: "0603WAF1002T5E.1"`. Its recorded properties include `"Supplier Part": "C25804"`, `"Manufacturer": "UNI-ROYAL(厚声)"`, `"Manufacturer Part": "0603WAF1002T5E"`, `"Supplier Footprint": "0603"`, `"JLCPCB Part Class": "Basic Part"`, `"Supplier": "LCSC"`, `"Add into BOM": "yes"`, `"Convert to PCB": "yes"`, `"Value": "10kΩ"`, `"Tolerance": "±1%"`, and `"Power(Watts)": "100mW"`. The two returned pins were:

```json
[
  {
    "pinId": "a84557dfd99c4fab-e3",
    "pinNumber": "2",
    "pinName": "2",
    "x": 400,
    "y": 630
  },
  {
    "pinId": "a84557dfd99c4fab-e7",
    "pinNumber": "1",
    "pinName": "1",
    "x": 400,
    "y": 590
  }
]
```

The recorded `netlist_excerpt` begins with the part metadata, including `Supplier Part`, `C25804`, `Manufacturer Part`, `0603WAF1002T5E`, `Supplier Footprint`, `0603`, and the datasheet URL `https://item.szlcsc.com/datasheet/0603WAF1002T5E/26547.html`. Its net sections, exactly as recorded, are:

```text
(
VCC 
R1-2 0603WAF1002T5E-2 Input   
R3-2 0603WAF1002T5E-2 Input   
)
(
$1N2 
R1-1 0603WAF1002T5E-1 Input   
R2-2 0603WAF1002T5E-2 Input   
)
(
GND 
R2-1 0603WAF1002T5E-1 Input   
R3-1 0603WAF1002T5E-1 Input   
)
```

Although R1 and R2 were written by this probe, the netlist excerpt also contains R3 pin entries. The JSON does not include R3 creation details, so the excerpt alone does not establish how R3 was introduced.

### Probe 3 — PCB primitive and locked copper

The operation returned `ok: true` in `9500` ms with this complete value:

```json
{
  "watchdog_lib_footprint_ms": 493,
  "watchdog_lib_footprint_has_source": true,
  "watchdog_import_changes_ms": 2621,
  "imported": true,
  "reImported": true,
  "component_count": 3,
  "locked_before": {
    "id": "9bec3c119d581c28",
    "lock": true,
    "net": "VCC",
    "layer": 1,
    "sx": 200,
    "sy": 250,
    "ex": 450,
    "ey": 250,
    "w": 12
  },
  "locked_after": {
    "id": "9bec3c119d581c28",
    "lock": true,
    "net": "VCC",
    "layer": 1,
    "sx": 200,
    "sy": 250,
    "ex": 450,
    "ey": 250,
    "w": 12
  },
  "locked_invariant_preserved": true
}
```

`locked_before` and `locked_after` are identical: the VCC copper primitive on layer `1`, from `(200, 250)` to `(450, 250)` with width `12`, remains locked across import/re-import. `watchdog_lib_footprint_has_source` is `true`.

### Probe 4 — seeded DRC defect detection

The operation returned `ok: true` in `8203` ms.

**Schematic:** `sch_seeded_violations` was `1`, and the seeded sample was a `warn` with rule `CHECKFLOATPIN` on R99 pins `2` and `1`, sheet `42d466f066b9c287`:

```json
{
  "type": "warn",
  "rule": "CHECKFLOATPIN",
  "primitives": [
    {
      "primitiveId": "3e5c516f0766333c-e3",
      "sheet": "42d466f066b9c287",
      "designator": "R99",
      "name": "2"
    },
    {
      "primitiveId": "3e5c516f0766333c-e7",
      "sheet": "42d466f066b9c287",
      "designator": "R99",
      "name": "1"
    }
  ]
}
```

After cleanup, `sch_clean_violations` was `0`.

**PCB:** `pcb_seeded_passed` was `false`. The detailed result keys were exactly:

```json
[
  "state",
  "totalCount",
  "failedItems",
  "violations",
  "checkedAt",
  "groups"
]
```

The `pcb_seeded_detailed_count` string in the source is truncated. Its recorded beginning is:

```text
{"state":"failed","totalCount":10,"failedItems":0,"violations":[{"ruleName":"copperThickness1oz","errorType":"Safe Spacing","layerIds":[1],"position":{"x":313.7845,"y":500},"obj1":"c2a630cfb54b8d46","obj1Type":"Track","obj2":"719e3e494c68ed31e7","obj2Type":"SMD Pad","explanation":"copperThickness1oz"
```

Thus the available excerpt records state `failed`, `totalCount: 10`, `failedItems: 0`, and a `Safe Spacing` violation between track `c2a630cfb54b8d46` and SMD pad `719e3e494c68ed31e7` on layer `1` at `(313.7845, 500)`, with rule/explanation `copperThickness1oz`. The source ends that string after the shown newline and closing quote; the remaining violations and the `checkedAt`/`groups` values are not available. The probe's `passed: true` should therefore not be read as `pcb_seeded_passed: true`.

### Probe 5 — release token fail-closed gate

All checks returned the following exact `[allowed, reason]` pairs:

| Check | Result |
| --- | --- |
| `missing_token` | `[false, "MISSING_RELEASE_TOKEN"]` |
| `unknown_verdict` | `[false, "NON_PASS_VERDICT:UNKNOWN"]` |
| `tampered_digest` | `[false, "DIGEST_MISMATCH"]` |
| `tampered_sig` | `[false, "INVALID_SIGNATURE"]` |
| `valid_pass_token` | `[true, "AUTHORIZED"]` |

The fail-closed behavior is explicit: missing tokens, unknown verdicts, digest tampering, and signature tampering are all denied; only the valid pass token is authorized. No operation timing is recorded for this probe.

### Probe 6 — cold reopen determinism, 10/10

Project file:

```text
C:\Users\qbr\Documents\LCEDA-Pro\projects\spike_probe_1796704411\spike_probe_1796704411.eprj3
```

| Run | Open (ms) | Read (ms) | Components | DRC | Netlist SHA256 | BOM SHA256 |
| --- | ---: | ---: | ---: | --- | --- | --- |
| 1 | 1111.4 | 2122.3 | 4 | true | `aa558cac549de75a1e08d4f6eb36b8a062311626f05e5b9aa3baa9f5e6f4e6e4` | `6afd49e01548512d94216ce51bd7c9c744cfcc8cd497cb40690f7a5c437246de` |
| 2 | 1212.7 | 2204.0 | 4 | true | `aa558cac549de75a1e08d4f6eb36b8a062311626f05e5b9aa3baa9f5e6f4e6e4` | `6afd49e01548512d94216ce51bd7c9c744cfcc8cd497cb40690f7a5c437246de` |
| 3 | 1132.7 | 2182.2 | 4 | true | `aa558cac549de75a1e08d4f6eb36b8a062311626f05e5b9aa3baa9f5e6f4e6e4` | `6afd49e01548512d94216ce51bd7c9c744cfcc8cd497cb40690f7a5c437246de` |
| 4 | 1151.9 | 2236.6 | 4 | true | `aa558cac549de75a1e08d4f6eb36b8a062311626f05e5b9aa3baa9f5e6f4e6e4` | `6afd49e01548512d94216ce51bd7c9c744cfcc8cd497cb40690f7a5c437246de` |
| 5 | 1054.6 | 2269.4 | 4 | true | `aa558cac549de75a1e08d4f6eb36b8a062311626f05e5b9aa3baa9f5e6f4e6e4` | `6afd49e01548512d94216ce51bd7c9c744cfcc8cd497cb40690f7a5c437246de` |
| 6 | 1130.8 | 2156.2 | 4 | true | `aa558cac549de75a1e08d4f6eb36b8a062311626f05e5b9aa3baa9f5e6f4e6e4` | `6afd49e01548512d94216ce51bd7c9c744cfcc8cd497cb40690f7a5c437246de` |
| 7 | 1256.5 | 2198.3 | 4 | true | `aa558cac549de75a1e08d4f6eb36b8a062311626f05e5b9aa3baa9f5e6f4e6e4` | `6afd49e01548512d94216ce51bd7c9c744cfcc8cd497cb40690f7a5c437246de` |
| 8 | 1201.3 | 2109.9 | 4 | true | `aa558cac549de75a1e08d4f6eb36b8a062311626f05e5b9aa3baa9f5e6f4e6e4` | `6afd49e01548512d94216ce51bd7c9c744cfcc8cd497cb40690f7a5c437246de` |
| 9 | 1146.7 | 2186.5 | 4 | true | `aa558cac549de75a1e08d4f6eb36b8a062311626f05e5b9aa3baa9f5e6f4e6e4` | `6afd49e01548512d94216ce51bd7c9c744cfcc8cd497cb40690f7a5c437246de` |
| 10 | 1164.7 | 2286.2 | 4 | true | `aa558cac549de75a1e08d4f6eb36b8a062311626f05e5b9aa3baa9f5e6f4e6e4` | `6afd49e01548512d94216ce51bd7c9c744cfcc8cd497cb40690f7a5c437246de` |

The recorded summary is:

```json
{
  "unique_net_sha256_count": 1,
  "unique_bom_sha256_count": 1,
  "passed": true
}
```

All ten cold reopens therefore produced byte-identical netlist and BOM hashes for this project, with four components and `drc: true` on every run. This establishes determinism for the recorded project and hashing procedure, not for arbitrary projects or a differently normalized export pipeline.

## 4. Watchdog results

| Watchdog | Recorded result | Timing | Requested operational caveat |
| --- | --- | ---: | --- |
| `lib_Footprint.getDocumentSource` | `watchdog_lib_footprint_has_source: true` | `493` ms | No UI modal was reported. The JSON records the timing and source-presence flag, but has no modal-observation field. |
| `pcb_Document.importChanges(undefined, true)` | `imported: true`; `reImported: true`; `locked_invariant_preserved: true` | `2621` ms | `force=true` was reported to bypass the modal dialog. The JSON records the timing and outcomes, but does not record the argument list or dialog visibility. |

The enclosing Probe 3 operation took `9500` ms. Neither watchdog timing should be interpreted as the full Probe 3 duration.

## 5. Required integration caveats (not JSON result fields)

The following caveats were specified for this report but are not captured as fields or snippets in `spike_results.json`. They are integration guidance, not additional measurements:

- **Asynchronous open with `--path`:** loading proceeds through `notLoaded` → `loading` → `ready`. A successful invocation is not by itself proof that the project is ready for reads or writes.
- **Bare session creation/opening:** `createProject`/`openProject` may return before the document has settled. Callers must allow settling and retry readiness-dependent operations rather than treating the first response as terminal readiness.
- **Schematic wire groups:** `SCH_SourcePrimitiveWire.add` does not merge wire groups. Use a single orthogonal polyline per net to avoid `SHOWFLOATING` and `SHOWDANDLING` results; separate wire additions cannot be assumed to form one merged net wire.
- **PCB track splitting:** `PCB_PrimitiveLine` can split when a line crosses component pads, and the split creates new `primitiveIds`. Callers must not assume a one-to-one mapping between input lines and persisted primitives or reuse a pre-split ID as the sole identity of the resulting copper.
- **Seeded DRC:** the recorded schematic defect is specifically `CHECKFLOATPIN` detection on R99 (`1` seeded → `0` clean). The PCB excerpt records a `Safe Spacing` violation, while `pcb_seeded_passed` remains `false`; use the detailed violation data rather than the probe-level pass flag to judge board DRC.
- **Release gate:** preserve fail-closed handling for `MISSING_RELEASE_TOKEN`, `NON_PASS_VERDICT:UNKNOWN`, `DIGEST_MISMATCH`, and `INVALID_SIGNATURE`; only a valid pass token yields `AUTHORIZED`.
- **Watchdog/UI behavior:** the reported `493` ms footprint-source watchdog had no UI modal, and the reported `2621` ms `importChanges(undefined, true)` watchdog used `force=true` to bypass the modal dialog. These modal observations and the argument value are not independently evidenced in the JSON.

## 6. Limits of the recorded evidence

- Probe 4's `pcb_seeded_detailed_count` is truncated in the source; only the displayed `Safe Spacing` violation can be cited.
- Probe 6 proves `10/10` hash stability for one `.eprj3` project, one netlist export, and one BOM export.
- Probe 2's excerpt references R3, but the JSON does not contain R3 creation data.
- No CLI stdout/stderr, asynchronous state trace, wire-group trace, split-primitive trace, or modal screenshot is included in the source JSON.
