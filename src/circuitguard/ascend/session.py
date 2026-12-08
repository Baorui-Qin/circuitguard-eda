"""Probe and manage a leased Ascend model server through an SSH tunnel."""

from __future__ import annotations

import json
import os
import random
import shlex
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

from .lease import AscendLeaseManager, LeaseError, LeaseRecord

_REMOTE_WORKSPACE = "/data1/xiaotanhuang/circuitguard_ws"
_CANN_ENV = "/usr/local/Ascend/cann-9.2.0/set_env.sh"


@dataclass
class AscendRuntimeProbe:
    host: str
    cann_version: str | None
    cann_version_path: str
    torch_npu_available: bool
    torch_npu_version: str | None
    vllm_status: str
    mindie_status: str
    docker_status: str
    models: list[str]


_PROBE_SCRIPT = r'''
import importlib.metadata
import importlib.util
import json
from pathlib import Path
import subprocess

version_path = Path("/usr/local/Ascend/cann/version.info")
cann_version = None
if version_path.is_file():
    cann_version = version_path.read_text(encoding="utf-8").strip() or None
cann_path = "/usr/local/Ascend/cann-9.2.0"
if cann_version is None and Path(cann_path).is_dir():
    cann_version = "cann-9.2.0"
    version_path = Path(cann_path)

def package_status(name):
    try:
        spec = importlib.util.find_spec(name)
    except (ImportError, ValueError):
        spec = None
    if spec is None:
        return "not installed"
    try:
        version = importlib.metadata.version(name)
    except importlib.metadata.PackageNotFoundError:
        version = "unknown version"
    return f"installed ({version})"

torch_npu_available = importlib.util.find_spec("torch_npu") is not None
try:
    torch_npu_version = importlib.metadata.version("torch_npu")
except importlib.metadata.PackageNotFoundError:
    torch_npu_version = None

try:
    docker = subprocess.run(
        ["docker", "info"], capture_output=True, text=True, timeout=10
    )
    docker_status = "running" if docker.returncode == 0 else "unavailable: " + docker.stderr.strip()
except (OSError, subprocess.TimeoutExpired) as exc:
    docker_status = f"unavailable: {exc}"

models_path = Path("/data1/xiaotanhuang/circuitguard_ws/models")
models = sorted(path.name for path in models_path.iterdir() if path.is_dir()) if models_path.is_dir() else []
print(json.dumps({
    "cann_version": cann_version,
    "cann_version_path": str(version_path),
    "torch_npu_available": torch_npu_available,
    "torch_npu_version": torch_npu_version,
    "vllm_status": package_status("vllm"),
    "mindie_status": package_status("mindie"),
    "docker_status": docker_status,
    "models": models,
}))
'''


def probe_ascend_runtime(host: str = "xiaotanhuang") -> AscendRuntimeProbe:
    """Inspect CANN, NPU Python support, serving runtimes, and cached models."""
    try:
        result = subprocess.run(
            [
                "ssh",
                "-T",
                host,
                "bash",
                "-s",
            ],
            input=(
                "PY=/data1/xiaotanhuang/circuitguard_ws/.venv/bin/python\n"
                '[ -x "$PY" ] || PY=python3\n'
                "TORCH_DEVICE_BACKEND_AUTOLOAD=0 \"$PY\" - <<'__CIRCUITGUARD_PROBE__'\n"
                f"{_PROBE_SCRIPT}"
                "__CIRCUITGUARD_PROBE__\n"
            ).replace("\r\n", "\n").encode("utf-8"),
            capture_output=True,
            timeout=30,
        )
        result = subprocess.CompletedProcess(
            result.args,
            result.returncode,
            stdout=result.stdout.decode("utf-8", errors="replace"),
            stderr=result.stderr.decode("utf-8", errors="replace"),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise LeaseError(f"Cannot probe Ascend runtime on {host}: {exc}") from exc
    if result.returncode != 0:
        raise LeaseError(
            f"Ascend runtime probe failed on {host} ({result.returncode}): "
            f"{result.stderr.strip() or result.stdout.strip()}"
        )
    try:
        json_line = next(
            (line for line in reversed(result.stdout.splitlines()) if line.startswith("{")),
            "",
        )
        payload = json.loads(json_line)
        return AscendRuntimeProbe(host=host, **payload)
    except (json.JSONDecodeError, TypeError) as exc:
        raise LeaseError(f"Invalid Ascend runtime probe from {host}: {result.stdout[:500]!r}") from exc


@dataclass
class AscendEndpoint:
    base_url: str
    model_id: str
    model_path: str
    lease: LeaseRecord
    remote_pid: int
    local_port: int
    remote_port: int
    startup_ms: float


def _unused_local_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _ssh(host: str, command: str, *, input_text: str | None = None, timeout: float = 30) -> subprocess.CompletedProcess[str]:
    for attempt in range(3):
        result = subprocess.run(
            ["ssh", "-T", host, command],
            input=input_text.replace("\r\n", "\n").encode("utf-8") if input_text is not None else None,
            capture_output=True,
            timeout=timeout,
        )
        if result.returncode != 255:
            break
        if attempt < 2:
            time.sleep(1.0 * (attempt + 1))
    return subprocess.CompletedProcess(
        result.args,
        result.returncode,
        stdout=result.stdout.decode("utf-8", errors="replace"),
        stderr=result.stderr.decode("utf-8", errors="replace"),
    )


class AscendServingSession:
    """Run one leased NPU model server and expose it over a local SSH tunnel."""

    def __init__(
        self,
        model_path: str | Path,
        model_id: str,
        *,
        host: str = "xiaotanhuang",
        cards: int = 1,
        ttl_s: float = 1800,
        startup_timeout_s: float = 300,
        poll_interval_s: float = 1.0,
        owner: str | None = None,
        remote_dir: str = _REMOTE_WORKSPACE,
        cann_env: str = _CANN_ENV,
        server_args: Sequence[str] = (),
    ) -> None:
        if cards < 1:
            raise ValueError("AscendServingSession requires at least one card")
        if startup_timeout_s <= 0 or poll_interval_s <= 0:
            raise ValueError("Startup timeout and poll interval must be positive")
        self.model_path = str(model_path)
        self.model_id = model_id
        self.host = host
        self.cards = cards
        self.ttl_s = ttl_s
        self.startup_timeout_s = startup_timeout_s
        self.poll_interval_s = poll_interval_s
        self.owner = owner or f"circuitguard-{socket.gethostname()}-{os.getpid()}"
        self.remote_dir = remote_dir
        self.cann_env = cann_env
        self.server_args = tuple(server_args)
        self.endpoint: AscendEndpoint | None = None
        self._lease_manager: AscendLeaseManager | None = None
        self._lease: LeaseRecord | None = None
        self._remote_pid: int | None = None
        self._remote_log = ""
        self._tunnel: subprocess.Popen | None = None

    def __enter__(self) -> AscendEndpoint:
        started = time.perf_counter()
        try:
            self._lease_manager = AscendLeaseManager(host=self.host)
            self._lease = self._lease_manager.acquire(
                self.owner,
                cards=self.cards,
                ttl_s=self.ttl_s,
                purpose=f"serve {self.model_id}",
            )
            self._stage_server()
            remote_port = 18000 + self._lease.npus[0] * 10 + random.randint(0, 9)
            local_port = _unused_local_port()
            self._remote_pid = self._launch_server(remote_port)
            self._open_tunnel(local_port, remote_port)
            self._wait_until_ready(local_port, remote_port)
            self.endpoint = AscendEndpoint(
                base_url=f"http://127.0.0.1:{local_port}/v1",
                model_id=self.model_id,
                model_path=self.model_path,
                lease=self._lease,
                remote_pid=self._remote_pid,
                local_port=local_port,
                remote_port=remote_port,
                startup_ms=round((time.perf_counter() - started) * 1000, 3),
            )
            return self.endpoint
        except BaseException:
            self._cleanup()
            raise

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        self._cleanup()

    def _stage_server(self) -> None:
        source = Path(__file__).with_name("remote_server.py").read_text(encoding="utf-8")
        remote_path = f"{self.remote_dir}/remote_server.py"
        result = _ssh(self.host, f"cat > {shlex.quote(remote_path)}", input_text=source)
        if result.returncode != 0:
            raise LeaseError(
                f"Cannot stage remote_server.py on {self.host}: "
                f"{result.stderr.strip() or result.stdout.strip()}"
            )

    def _launch_server(self, remote_port: int) -> int:
        assert self._lease is not None
        self._remote_log = f"{self.remote_dir}/remote_server-{self._lease.lease_id}.log"
        python = f"{self.remote_dir}/.venv/bin/python"
        server = f"{self.remote_dir}/remote_server.py"
        command = "\n".join(
            [
                f"source {shlex.quote(self.cann_env)} || exit $?",
                "nohup taskset -c "
                + shlex.quote(self._lease.cpu_list)
                + " env ASCEND_RT_VISIBLE_DEVICES="
                + shlex.quote(self._lease.ascend_rt_visible_devices)
                + " "
                + shlex.join(
                    [
                        python,
                        server,
                        "--model-path",
                        self.model_path,
                        "--model-id",
                        self.model_id,
                        "--host",
                        "127.0.0.1",
                        "--port",
                        str(remote_port),
                        *self.server_args,
                    ]
                )
                + f" > {shlex.quote(self._remote_log)} 2>&1 < /dev/null &",
                "echo $!",
            ]
        )
        result = _ssh(self.host, "bash -s", input_text=command + "\n", timeout=30)
        if result.returncode != 0:
            detail = result.stderr.strip() or result.stdout.strip()
            self._print_remote_log()
            raise LeaseError(f"Cannot launch Ascend server on {self.host}: {detail}")
        try:
            return int(result.stdout.strip().splitlines()[-1])
        except (IndexError, ValueError) as exc:
            self._print_remote_log()
            raise LeaseError(f"Cannot determine remote server PID: {result.stdout!r}") from exc

    def _open_tunnel(self, local_port: int, remote_port: int) -> None:
        try:
            self._tunnel = subprocess.Popen(
                [
                    "ssh",
                    "-N",
                    "-o",
                    "ExitOnForwardFailure=yes",
                    "-o",
                    "ServerAliveInterval=15",
                    "-o",
                    "ServerAliveCountMax=3",
                    "-L",
                    f"{local_port}:127.0.0.1:{remote_port}",
                    self.host,
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
            )
        except OSError as exc:
            raise LeaseError(f"Cannot open SSH tunnel to {self.host}: {exc}") from exc

    def _wait_until_ready(self, local_port: int, remote_port: int) -> None:
        deadline = time.monotonic() + self.startup_timeout_s
        url = f"http://127.0.0.1:{local_port}/health"
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        last_error = "no response"
        last_pid_check = time.monotonic()
        while time.monotonic() < deadline:
            assert self._tunnel is not None
            if self._tunnel.poll() is not None:
                tunnel_error = self._tunnel.stderr.read().strip() if self._tunnel.stderr else ""
                self._print_remote_log()
                raise LeaseError(f"SSH tunnel exited before readiness: {tunnel_error}")
            if time.monotonic() - last_pid_check >= 15:
                if not self._remote_pid_alive():
                    self._print_remote_log()
                    raise LeaseError(f"Remote Ascend server PID {self._remote_pid} died during startup")
                last_pid_check = time.monotonic()
            try:
                with opener.open(url, timeout=2) as response:
                    payload = json.loads(response.read().decode("utf-8"))
                    if response.status == 200 and payload.get("status") == "ok":
                        return
                    last_error = f"unexpected health response: {payload}"
            except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError) as exc:
                last_error = str(exc)
            time.sleep(self.poll_interval_s)
        self._print_remote_log()
        raise LeaseError(
            f"Ascend server on port {remote_port} was not ready within "
            f"{self.startup_timeout_s}s: {last_error}"
        )

    def _remote_pid_alive(self) -> bool:
        assert self._remote_pid is not None
        try:
            result = _ssh(self.host, f"kill -0 {self._remote_pid} 2>/dev/null", timeout=25)
        except subprocess.TimeoutExpired:
            return True
        if result.returncode == 255:
            return True
        if result.returncode not in (0, 1):
            raise LeaseError(f"Cannot check remote server PID: {result.stderr.strip()}")
        return result.returncode == 0

    def _print_remote_log(self) -> None:
        if not self._remote_log:
            return
        with suppress(OSError, subprocess.TimeoutExpired):
            result = _ssh(self.host, f"tail -n 80 {shlex.quote(self._remote_log)}", timeout=10)
            if result.stdout.strip():
                print(result.stdout.rstrip(), file=sys.stderr)
            elif result.stderr.strip():
                print(result.stderr.rstrip(), file=sys.stderr)

    def _stop_remote_pid(self) -> None:
        if self._remote_pid is None:
            return
        command = (
            f"if kill -0 {self._remote_pid} 2>/dev/null; then "
            f"kill -TERM {self._remote_pid}; "
            "for attempt in 1 2 3 4 5; do "
            f"kill -0 {self._remote_pid} 2>/dev/null || exit 0; "
            "sleep 1; "
            "done; "
            f"kill -KILL {self._remote_pid} 2>/dev/null || true; "
            "fi"
        )
        result = _ssh(self.host, command, timeout=20)
        if result.returncode != 0:
            raise LeaseError(f"Cannot stop remote server PID {self._remote_pid}: {result.stderr.strip()}")

    def _cleanup(self) -> None:
        errors: list[str] = []
        if self._tunnel is not None:
            try:
                if self._tunnel.poll() is None:
                    self._tunnel.terminate()
                    try:
                        self._tunnel.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        self._tunnel.kill()
                        self._tunnel.wait(timeout=5)
            except OSError as exc:
                errors.append(f"SSH tunnel cleanup failed: {exc}")
            finally:
                self._tunnel = None
        try:
            self._stop_remote_pid()
        except (LeaseError, OSError, subprocess.TimeoutExpired) as exc:
            errors.append(str(exc))
        if self._lease_manager is not None and self._lease is not None:
            try:
                self._lease_manager.release(self._lease.lease_id)
            except Exception as exc:
                errors.append(f"Lease release failed: {exc}")
        for error in errors:
            print(f"ascend session cleanup: {error}", file=sys.stderr)


__all__ = [
    "AscendRuntimeProbe",
    "probe_ascend_runtime",
    "AscendEndpoint",
    "AscendServingSession",
]
