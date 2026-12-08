"""Safe, flock-protected Ascend 910B3 NUMA leases.

The remote worker is the only code that reads or writes the lease registry.  It
runs while holding Linux ``fcntl.flock`` on the registry lock, so inspection and
lease changes form one atomic critical section.  ``local_state_dir`` executes
the same worker in-process for tests without SSH or real NPU hardware.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator, Sequence

NUMA_CPU_RANGES = {0: "0-47", 1: "48-95", 2: "96-143", 3: "144-191"}
NPU_TO_NUMA = {0: 3, 1: 3, 2: 2, 3: 2, 4: 0, 5: 0, 6: 1, 7: 1}
NUMA_TO_NPUS = {0: [4, 5], 1: [6, 7], 2: [2, 3], 3: [0, 1]}
DEFAULT_LEASE_PATH = "/data1/xiaotanhuang/.resource_leases/leases.json"
DEFAULT_LOCK_PATH = "/data1/xiaotanhuang/.resource_leases/leases.lock"
PROTECTED_WORKSPACES = (
    "s10_bounty2_ws",
    "s10_bounty3_ws",
    "seismic_time_power_gain_ws",
    "forgekernel-910b3",
    "cann-bench-910b3-baseline",
)


class LeaseError(RuntimeError):
    """A lease operation could not be completed safely."""


class LeaseUnavailableError(LeaseError):
    """The requested resources are busy, incomplete, or unavailable."""


@dataclass(frozen=True)
class NpuProcess:
    npu_id: int
    chip: int
    pid: int
    name: str
    memory_mb: float


@dataclass(frozen=True)
class NpuStatus:
    npu_id: int
    health: str
    power_w: float | None
    temp_c: float | None
    aicore_pct: float | None
    hbm_used_mb: float | None
    hbm_total_mb: float | None

    @property
    def busy(self) -> bool:
        """Missing telemetry is busy: never lease a card we cannot verify."""
        return (
            self.health.upper() != "OK"
            or self.aicore_pct is None
            or self.hbm_used_mb is None
            or self.aicore_pct > 5.0
            or self.hbm_used_mb > 8192
        )


@dataclass(frozen=True)
class PsProcess:
    pid: int
    psr: int
    pcpu: float
    pmem: float
    args: str
    numa_node: int
    high_cpu: bool


@dataclass
class LeaseRecord:
    lease_id: str
    owner: str
    host: str
    npus: list[int]
    numa_nodes: list[int]
    cpu_list: str
    ascend_rt_visible_devices: str
    created_at: str
    expires_at: str
    purpose: str

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> LeaseRecord:
        try:
            return cls(
                lease_id=str(value["lease_id"]),
                owner=str(value["owner"]),
                host=str(value["host"]),
                npus=[int(npu) for npu in value["npus"]],
                numa_nodes=[int(node) for node in value["numa_nodes"]],
                cpu_list=str(value["cpu_list"]),
                ascend_rt_visible_devices=str(value["ascend_rt_visible_devices"]),
                created_at=str(value["created_at"]),
                expires_at=str(value["expires_at"]),
                purpose=str(value.get("purpose", "")),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise LeaseError(f"Invalid lease record in registry: {exc}") from exc


def parse_npu_smi(text: str) -> tuple[list[NpuStatus], list[NpuProcess]]:
    """Parse card telemetry and the bottom process table from ``npu-smi info``.

    Both bordered tables and plain whitespace tables are accepted.  Rows with
    missing numeric telemetry are retained with ``None`` values and fail closed.
    """
    lines = text.splitlines()
    process_start = len(lines)
    for index, line in enumerate(lines):
        lowered = line.lower()
        if "process id" in lowered and "process memory" in lowered:
            process_start = index
            break

    number = r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)"
    card_head = re.compile(
        rf"^\s*(\d+)\s+(\S+)\s+({number})\s+({number})(.*)$"
    )
    card_tail = re.compile(rf"({number})\s+({number})\s+({number})\s*$")

    def cells(raw_line: str) -> list[str]:
        return [cell.strip() for cell in raw_line.strip().strip("|").split("|")]

    def number_or_none(value: str) -> float | None:
        return float(value) if re.fullmatch(number, value) else None

    statuses: list[NpuStatus] = []
    index = 0
    while index < process_start:
        raw_line = lines[index]
        index += 1
        if raw_line.strip().startswith("|"):
            row = cells(raw_line)
            next_row = cells(lines[index]) if index < process_start else []
            npu_fields = row[0].split() if row else []
            if (
                len(row) == 3
                and len(next_row) == 3
                and len(npu_fields) == 2
                and npu_fields[0].isdigit()
                and re.fullmatch(
                    r"[0-9a-fA-F]{4}:[0-9a-fA-F]{2}:[0-9a-fA-F]{2}\.[0-7]",
                    next_row[1],
                )
            ):
                head = row[2].replace("/", " / ").split()
                chip = next_row[2].replace("/", " / ").split()
                if (
                    len(head) == 5
                    and head[3] == "/"
                    and len(chip) == 7
                    and chip[2] == "/"
                    and chip[5] == "/"
                ):
                    statuses.append(
                        NpuStatus(
                            npu_id=int(npu_fields[0]),
                            health=row[1],
                            power_w=number_or_none(head[0]),
                            temp_c=number_or_none(head[1]),
                            aicore_pct=number_or_none(chip[0]),
                            hbm_used_mb=number_or_none(chip[4]),
                            hbm_total_mb=number_or_none(chip[6]),
                        )
                    )
                    index += 1
                    continue
        line = raw_line.replace("|", " ").strip()
        if not re.match(r"^\d+\s+", line):
            continue
        head = card_head.match(line)
        if not head:
            # Preserve a visible card with incomplete telemetry as busy.
            fields = line.split()
            if len(fields) >= 2:
                statuses.append(
                    NpuStatus(int(fields[0]), fields[1], None, None, None, None, None)
                )
            continue
        npu_id, health, power, temp, remainder = head.groups()
        tail = card_tail.search(remainder)
        if tail:
            total, used, aicore = (float(value) for value in tail.groups())
        else:
            total = used = aicore = None
        statuses.append(
            NpuStatus(
                npu_id=int(npu_id),
                health=health,
                power_w=float(power),
                temp_c=float(temp),
                aicore_pct=aicore,
                hbm_used_mb=used,
                hbm_total_mb=total,
            )
        )

    processes: list[NpuProcess] = []
    for raw_line in lines[process_start + 1 :]:
        line = raw_line.replace("|", " ").strip()
        if not line or not re.match(r"^\d+\s+", line):
            continue
        fields = line.split()
        if len(fields) < 5:
            continue
        try:
            processes.append(
                NpuProcess(
                    npu_id=int(fields[0]),
                    chip=int(fields[1]),
                    pid=int(fields[2]),
                    name=" ".join(fields[3:-1]),
                    memory_mb=float(fields[-1]),
                )
            )
        except ValueError:
            continue
    return statuses, processes


def active_numa_nodes(processes: Sequence[PsProcess]) -> list[int]:
    """Return NUMA nodes containing at least one high-CPU process."""
    return sorted({process.numa_node for process in processes if process.high_cpu})


def parse_ps_snapshot(text: str, cpu_threshold: float = 25.0) -> list[PsProcess]:
    """Parse ``ps -eo pid,psr,pcpu,pmem,args --sort=-pcpu`` output."""
    processes: list[PsProcess] = []
    for line in text.splitlines():
        fields = line.split(None, 4)
        if len(fields) != 5 or not fields[0].isdigit():
            continue
        try:
            pid = int(fields[0])
            psr = int(fields[1])
            pcpu = float(fields[2])
            pmem = float(fields[3])
        except ValueError:
            continue
        processes.append(
            PsProcess(
                pid=pid,
                psr=psr,
                pcpu=pcpu,
                pmem=pmem,
                args=fields[4],
                numa_node=psr // 48,
                high_cpu=pcpu >= cpu_threshold,
            )
        )
    return processes


@contextmanager
def flock(path: str | Path, exclusive: bool = True) -> Iterator[None]:
    """Hold an OS file lock, using ``msvcrt`` on Windows and ``fcntl`` on POSIX."""
    lock_path = Path(path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+b") as handle:
        if os.name == "nt":
            import msvcrt

            if os.fstat(handle.fileno()).st_size == 0:
                handle.write(b"\0")
                handle.flush()
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _utc_string(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat()


def _timestamp(value: str) -> float:
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError as exc:
        raise LeaseError(f"Invalid lease timestamp {value!r}") from exc


def _load_leases(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise LeaseError(f"Cannot read lease registry {path}: {exc}") from exc
    if not isinstance(document, dict) or not isinstance(document.get("leases"), list):
        raise LeaseError(f"Invalid lease registry structure in {path}")
    records = document["leases"]
    if not all(isinstance(record, dict) for record in records):
        raise LeaseError(f"Invalid lease record in {path}")
    return records


def _save_leases(path: Path, records: list[dict[str, Any]]) -> None:
    """Atomically replace the registry; callers must hold the registry lock."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_name: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, delete=False
        ) as handle:
            temporary_name = handle.name
            json.dump({"leases": records}, handle, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_name, path)
    finally:
        if temporary_name and os.path.exists(temporary_name):
            os.unlink(temporary_name)


def _prune_leases(path: Path, now: float) -> list[dict[str, Any]]:
    records = _load_leases(path)
    active = [record for record in records if _timestamp(record["expires_at"]) > now]
    if len(active) != len(records):
        _save_leases(path, active)
    return active


def _select_resources(
    owner: str,
    cards: int,
    statuses: Sequence[NpuStatus],
    processes: Sequence[PsProcess],
    leases: Sequence[dict[str, Any]],
    requested_numa: Sequence[int] = (),
) -> tuple[list[int], list[int], str]:
    """Choose idle cards, preferring wholly idle NUMA nodes, then owner-safe ones."""
    status_by_id = {status.npu_id: status for status in statuses}
    leased_npus = {
        int(npu)
        for record in leases
        for npu in LeaseRecord.from_dict(record).npus
    }
    leased_nodes = {
        int(node)
        for record in leases
        for node in LeaseRecord.from_dict(record).numa_nodes
    }
    other_owner_nodes = {
        int(node)
        for record in leases
        if record["owner"] != owner
        for node in LeaseRecord.from_dict(record).numa_nodes
    }
    busy_nodes = set(active_numa_nodes(processes))
    allowed_nodes = sorted(set(requested_numa)) if requested_numa else sorted(NUMA_TO_NPUS)
    if any(node not in NUMA_TO_NPUS for node in allowed_nodes):
        raise LeaseUnavailableError("Requested an unknown NUMA node")

    idle_by_node: dict[int, list[int]] = {}
    for node in allowed_nodes:
        if node in busy_nodes or node in other_owner_nodes:
            continue
        idle_by_node[node] = [
            npu
            for npu in NUMA_TO_NPUS[node]
            if npu not in leased_npus
            and npu in status_by_id
            and not status_by_id[npu].busy
        ]

    idle_nodes = [
        node for node in allowed_nodes if node in idle_by_node and node not in leased_nodes
    ]
    chosen: list[int] = []
    for node in idle_nodes:
        if len(chosen) >= cards:
            break
        chosen.extend(idle_by_node[node][: cards - len(chosen)])
    if len(chosen) < cards:
        # Same-owner NUMA nodes may be shared, but their leased cards never are.
        chosen = []
        for node in allowed_nodes:
            if len(chosen) >= cards:
                break
            chosen.extend(idle_by_node.get(node, [])[: cards - len(chosen)])
    if len(chosen) < cards:
        raise LeaseUnavailableError(
            f"Need {cards} idle Ascend card(s); only {len(chosen)} safely available"
        )

    chosen = sorted(set(chosen))
    numa_nodes = sorted({NPU_TO_NUMA[npu] for npu in chosen})
    cpu_list = ",".join(NUMA_CPU_RANGES[node] for node in numa_nodes)
    return chosen, numa_nodes, cpu_list


def _validate_request(owner: str, cards: int, ttl_s: float) -> None:
    if not owner.strip():
        raise LeaseError("Owner must not be empty")
    if not isinstance(cards, int) or isinstance(cards, bool) or not 0 <= cards <= 8:
        raise LeaseError("cards must be an integer between 0 and 8")
    if ttl_s <= 0:
        raise LeaseError("ttl must be greater than zero")


def _run_command(command: Sequence[str]) -> str:
    try:
        result = subprocess.run(
            list(command), check=True, capture_output=True, text=True, encoding="utf-8"
        )
    except (OSError, subprocess.CalledProcessError) as exc:
        detail = getattr(exc, "stderr", "") or str(exc)
        raise LeaseError(f"Cannot run {shlex.join(command)}: {detail.strip()}") from exc
    return result.stdout


def _worker_main(
    request: dict[str, Any], command_runner: CommandRunner | None = None
) -> dict[str, Any]:
    """Execute one locked registry operation (also used verbatim over SSH)."""
    try:
        execute_command = command_runner or _run_command
        operation = request["operation"]
        lease_path = Path(request["lease_path"])
        lock_path = Path(request["lock_path"])
        host = str(request["host"])
        now = float(request["now"])

        with flock(lock_path):
            if operation == "inspect":
                records = _prune_leases(lease_path, now)
                statuses, npu_processes = parse_npu_smi(execute_command(["npu-smi", "info"]))
                ps_processes = parse_ps_snapshot(
                    execute_command(
                        ["ps", "-eo", "pid,psr,pcpu,pmem,args", "--sort=-pcpu"]
                    )
                )
                process_npus = {process.npu_id for process in npu_processes}
                return {
                    "ok": True,
                    "result": {
                        "host": host,
                        "now": _utc_string(now),
                        "npus": [
                            {
                                **asdict(status),
                                "busy": status.busy
                                or status.npu_id in process_npus,
                            }
                            for status in statuses
                        ],
                        "npu_processes": [asdict(process) for process in npu_processes],
                        "ps_processes": [
                            asdict(process)
                            for process in ps_processes
                            if (process.pcpu >= 1.0 or process.high_cpu)
                            and (
                                process.high_cpu
                                or not (
                                    process.args.startswith("[")
                                    and process.args.endswith("]")
                                )
                            )
                        ],
                        "active_numa_nodes": active_numa_nodes(ps_processes),
                        "leases": records,
                    },
                }

            if operation == "acquire":
                owner = str(request["owner"])
                cards = int(request["cards"])
                ttl_s = float(request["ttl_s"])
                purpose = str(request.get("purpose", ""))
                requested_numa = [int(node) for node in request.get("numa", [])]
                _validate_request(owner, cards, ttl_s)
                records = _prune_leases(lease_path, now)
                if cards == 0:
                    npus, numa_nodes, cpu_list = [], [], ""
                else:
                    # Never acquire from a partial or stale hardware snapshot.
                    statuses, npu_processes = parse_npu_smi(
                        execute_command(["npu-smi", "info"])
                    )
                    ps_processes = parse_ps_snapshot(
                        execute_command(
                            ["ps", "-eo", "pid,psr,pcpu,pmem,args", "--sort=-pcpu"]
                        )
                    )
                    running_npus = {process.npu_id for process in npu_processes}
                    statuses = [
                        NpuStatus(
                            npu_id=status.npu_id,
                            health=status.health,
                            power_w=status.power_w,
                            temp_c=status.temp_c,
                            aicore_pct=status.aicore_pct,
                            hbm_used_mb=status.hbm_used_mb,
                            hbm_total_mb=status.hbm_total_mb,
                        )
                        for status in statuses
                        if status.npu_id not in running_npus
                    ]
                    npus, numa_nodes, cpu_list = _select_resources(
                        owner,
                        cards,
                        statuses,
                        ps_processes,
                        [record for record in records if record["host"] == host],
                        requested_numa,
                    )
                record = {
                    "lease_id": uuid.uuid4().hex,
                    "owner": owner,
                    "host": host,
                    "npus": npus,
                    "numa_nodes": numa_nodes,
                    "cpu_list": cpu_list,
                    "ascend_rt_visible_devices": ",".join(str(npu) for npu in npus),
                    "created_at": _utc_string(now),
                    "expires_at": _utc_string(now + ttl_s),
                    "purpose": purpose,
                }
                records.append(record)
                _save_leases(lease_path, records)
                return {"ok": True, "result": record}

            if operation == "release":
                records = _load_leases(lease_path)
                lease_id = request.get("lease_id")
                owner = request.get("owner")
                if lease_id:
                    remaining = [
                        record for record in records if record["lease_id"] != lease_id
                    ]
                else:
                    remaining = [
                        record
                        for record in records
                        if not (record["owner"] == owner and record["host"] == host)
                    ]
                changed = len(remaining) != len(records)
                if changed:
                    _save_leases(lease_path, remaining)
                return {"ok": True, "result": {"released": changed}}

            if operation == "heartbeat":
                records = _load_leases(lease_path)
                ttl_s = float(request["ttl_s"])
                if ttl_s <= 0:
                    raise LeaseError("ttl must be greater than zero")
                for record in records:
                    if record["lease_id"] == request["lease_id"]:
                        if _timestamp(record["expires_at"]) <= now:
                            raise LeaseUnavailableError(
                                f"Lease {request['lease_id']!r} has expired"
                            )
                        record["expires_at"] = _utc_string(now + ttl_s)
                        _save_leases(lease_path, records)
                        return {"ok": True, "result": record}
                raise LeaseUnavailableError(f"Unknown lease {request['lease_id']!r}")

            raise LeaseError(f"Unknown worker operation {operation!r}")
    except LeaseUnavailableError as exc:
        return {"ok": False, "error_type": "unavailable", "error": str(exc)}
    except LeaseError as exc:
        return {"ok": False, "error_type": "error", "error": str(exc)}
    except (KeyError, TypeError, ValueError, OSError) as exc:
        return {"ok": False, "error_type": "error", "error": str(exc)}


Runner = Callable[[str, str], str]
CommandRunner = Callable[[Sequence[str]], str]


def _decode_response(output: str) -> dict[str, Any]:
    try:
        response = json.loads(output)
    except json.JSONDecodeError as exc:
        raise LeaseError(f"Invalid response from lease worker: {output[:500]!r}") from exc
    if not isinstance(response, dict) or "ok" not in response:
        raise LeaseError("Invalid response from lease worker")
    if not response["ok"]:
        error_type = response.get("error_type")
        error_class = LeaseUnavailableError if error_type == "unavailable" else LeaseError
        raise error_class(str(response.get("error", "Lease operation failed")))
    return response["result"]


def _ssh_script_runner(host: str, script: str) -> str:
    try:
        result = subprocess.run(
            ["ssh", "-T", host, "python3", "-"],
            input=script,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
    except OSError as exc:
        raise LeaseError(f"Cannot execute SSH lease worker: {exc}") from exc
    if result.returncode != 0:
        raise LeaseError(
            f"Remote lease worker failed ({result.returncode}): "
            f"{result.stderr.strip() or result.stdout.strip()}"
        )
    return result.stdout


class AscendLeaseManager:
    """Coordinate leases locally in tests or atomically on a remote host."""

    def __init__(
        self,
        host: str = "xiaotanhuang",
        *,
        runner: Runner | None = None,
        local_state_dir: str | Path | None = None,
        command_runner: CommandRunner | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.host = host
        self.runner = runner or _ssh_script_runner
        self.command_runner = command_runner or _run_command
        self.clock = clock
        self.local_state_dir = Path(local_state_dir) if local_state_dir else None
        self.lease_path = (
            str(self.local_state_dir / "leases.json")
            if self.local_state_dir
            else DEFAULT_LEASE_PATH
        )
        self.lock_path = (
            str(self.local_state_dir / "leases.lock")
            if self.local_state_dir
            else DEFAULT_LOCK_PATH
        )

    def _request(self, operation: str, **arguments: Any) -> dict[str, Any]:
        request = {
            "operation": operation,
            "lease_path": str(self.lease_path),
            "lock_path": str(self.lock_path),
            "host": self.host,
            "now": self.clock(),
            **arguments,
        }
        if self.local_state_dir:
            response = _worker_main(request, self.command_runner)
            return _decode_response(json.dumps(response))
        source = Path(__file__).read_text(encoding="utf-8")
        # stdin executes the module as __main__; omit the CLI entry point.
        source = source.rsplit('\nif __name__ == "__main__":', 1)[0]
        payload = base64.b64encode(json.dumps(request).encode("utf-8")).decode("ascii")
        script = (
            source
            + "\n\n_REMOTE_REQUEST = json.loads("
            + f"base64.b64decode({payload!r}))\n"
            + "print(json.dumps(_worker_main(_REMOTE_REQUEST)))\n"
        )
        return _decode_response(self.runner(self.host, script))

    def inspect(self) -> dict[str, Any]:
        """Inspect hardware, CPU load, and live leases under the registry lock."""
        return self._request("inspect")

    def acquire(
        self,
        owner: str,
        cards: int = 0,
        ttl_s: float = 1800,
        purpose: str = "",
        numa: Sequence[int] = (),
    ) -> LeaseRecord:
        """Acquire a lease; ``cards=0`` performs no hardware inspection or pinning."""
        _validate_request(owner, cards, ttl_s)
        return LeaseRecord.from_dict(
            self._request(
                "acquire",
                owner=owner,
                cards=cards,
                ttl_s=ttl_s,
                purpose=purpose,
                numa=list(numa),
            )
        )

    def release(self, lease_id: str) -> bool:
        """Release one lease.  Releasing an already absent lease is a no-op."""
        return bool(self._request("release", lease_id=lease_id)["released"])

    def release_owner(self, owner: str) -> bool:
        """Release all leases for an owner on this host."""
        return bool(self._request("release", owner=owner)["released"])

    def heartbeat(self, lease_id: str, ttl_s: float = 1800) -> LeaseRecord:
        """Extend a live lease's expiry from the current time."""
        if ttl_s <= 0:
            raise LeaseError("ttl must be greater than zero")
        return LeaseRecord.from_dict(
            self._request("heartbeat", lease_id=lease_id, ttl_s=ttl_s)
        )

    @contextmanager
    def lease(
        self,
        owner: str,
        cards: int = 0,
        ttl_s: float = 1800,
        purpose: str = "",
        numa: Sequence[int] = (),
    ) -> Iterator[LeaseRecord]:
        """Yield a lease and always attempt to release it on context exit."""
        record = self.acquire(owner, cards, ttl_s, purpose, numa)
        try:
            yield record
        finally:
            self.release(record.lease_id)

    def run(
        self,
        owner: str,
        command: Sequence[str],
        cards: int = 0,
        ttl_s: float = 1800,
        purpose: str = "",
    ) -> int:
        """Run a remote command under the lease and return its exit status.

        CPU-only leases intentionally have no CPU list, so they add no taskset
        binding.  NPU leases receive both taskset and ASCEND_RT_VISIBLE_DEVICES.
        """
        if not command:
            raise LeaseError("command must not be empty")
        with self.lease(owner, cards=cards, ttl_s=ttl_s, purpose=purpose) as record:
            wrapped = shlex.join(list(command))
            if record.npus:
                wrapped = (
                    f"taskset -c {shlex.quote(record.cpu_list)} "
                    f"env ASCEND_RT_VISIBLE_DEVICES="
                    f"{shlex.quote(record.ascend_rt_visible_devices)} {wrapped}"
                )
            result = subprocess.run(
                ["ssh", "-T", self.host, "bash", "-s"],
                input=(wrapped + "\n").replace("\r\n", "\n").encode("utf-8"),
                capture_output=True,
            )
            stdout = result.stdout.decode("utf-8", errors="replace")
            stderr = result.stderr.decode("utf-8", errors="replace")
            if result.returncode != 0:
                raise LeaseError(
                    f"Remote lease command failed ({result.returncode}): "
                    f"{stderr.strip() or stdout.strip()}"
                )
            if stdout:
                sys.stdout.write(stdout)
            if stderr:
                sys.stderr.write(stderr)
            return result.returncode


def _print_json(value: Any) -> None:
    print(json.dumps(value, indent=2, sort_keys=True))


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="operation", required=True)

    inspect_parser = subparsers.add_parser("inspect", help="Inspect remote resources")
    inspect_parser.add_argument("--host", default="xiaotanhuang")
    inspect_parser.add_argument("--json", action="store_true")

    acquire_parser = subparsers.add_parser("acquire", help="Acquire a resource lease")
    acquire_parser.add_argument("--owner", required=True)
    acquire_parser.add_argument("--cards", type=int, default=0)
    acquire_parser.add_argument("--ttl", type=float, default=1800)
    acquire_parser.add_argument(
        "--numa", type=int, choices=sorted(NUMA_TO_NPUS), action="append", default=[]
    )
    acquire_parser.add_argument("--purpose", default="")

    release_parser = subparsers.add_parser("release", help="Release leases")
    release_group = release_parser.add_mutually_exclusive_group(required=True)
    release_group.add_argument("--lease-id")
    release_group.add_argument("--owner")

    heartbeat_parser = subparsers.add_parser("heartbeat", help="Extend a lease")
    heartbeat_parser.add_argument("--lease-id", required=True)
    heartbeat_parser.add_argument("--ttl", type=float, default=1800)

    run_parser = subparsers.add_parser("run", help="Run a command under a lease")
    run_parser.add_argument("--owner", required=True)
    run_parser.add_argument("--cards", type=int, default=0)
    run_parser.add_argument("--ttl", type=float, default=1800)
    run_parser.add_argument("--purpose", default="")
    run_parser.add_argument("command", nargs=argparse.REMAINDER)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        if args.operation == "inspect":
            result = AscendLeaseManager(host=args.host).inspect()
            if args.json:
                _print_json(result)
            else:
                print(f"Host: {result['host']}  Time: {result['now']}")
                print("NPUs:")
                for npu in result["npus"]:
                    print(
                        f"  {npu['npu_id']}: health={npu['health']} "
                        f"aicore={npu['aicore_pct']}% hbm={npu['hbm_used_mb']}MB "
                        f"busy={npu['busy']}"
                    )
                print(f"Active compute NUMA nodes: {result['active_numa_nodes']}")
                print(f"Live leases: {len(result['leases'])}")
            return 0

        manager = AscendLeaseManager()
        if args.operation == "acquire":
            _print_json(
                asdict(
                    manager.acquire(
                        args.owner, args.cards, args.ttl, args.purpose, args.numa
                    )
                )
            )
        elif args.operation == "release":
            released = (
                manager.release(args.lease_id)
                if args.lease_id
                else manager.release_owner(args.owner)
            )
            _print_json({"released": released})
        elif args.operation == "heartbeat":
            _print_json(asdict(manager.heartbeat(args.lease_id, args.ttl)))
        elif args.operation == "run":
            command = list(args.command)
            if command and command[0] == "--":
                command.pop(0)
            return manager.run(
                args.owner, command, cards=args.cards, ttl_s=args.ttl, purpose=args.purpose
            )
        return 0
    except LeaseError as exc:
        print(f"ascend_lease: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("ascend_lease: interrupted", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
