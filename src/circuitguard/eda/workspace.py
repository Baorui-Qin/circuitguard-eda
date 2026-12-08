"""Deterministic project fingerprints and isolated working copies."""

from __future__ import annotations

import hashlib
from pathlib import Path
import re
import shutil
import tempfile


_PROJECT_SUFFIXES = frozenset({".eprj3", ".esch2", ".epcb2", ".ecfg", ".evar", ".epan2"})


class IsolatedWorkspace:
    """Clone project folders without ever opening the source for writing."""

    def __init__(self) -> None:
        self._roots: set[Path] = set()

    def compute_project_digest(self, project_dir: str | Path) -> str:
        root = Path(project_dir)
        if root.is_file():
            if root.suffix.lower() != ".eprj3":
                raise ValueError("project_dir must be a folder or an .eprj3 file")
            root = root.parent
        if not root.is_dir():
            raise FileNotFoundError(f"project directory not found: {root}")
        digest = hashlib.sha256()
        files = sorted(
            (path for path in root.rglob("*")
             if path.is_file() and path.suffix.lower() in _PROJECT_SUFFIXES),
            key=lambda path: path.relative_to(root).as_posix(),
        )
        for path in files:
            relative = path.relative_to(root).as_posix()
            digest.update(relative.encode("utf-8"))
            digest.update(b"\0")
            digest.update(path.read_bytes())
            digest.update(b"\0")
        return digest.hexdigest()

    def clone_project(
        self,
        source_dir: str | Path,
        *,
        dest_root: str | Path | None = None,
        label: str = "eco",
    ) -> Path:
        source = Path(source_dir).resolve()
        if source.is_file():
            if source.suffix.lower() != ".eprj3":
                raise ValueError("source_dir must be a project folder or an .eprj3 file")
            source = source.parent
        if not source.is_dir():
            raise FileNotFoundError(f"project directory not found: {source}")
        if not any(source.glob("*.eprj3")):
            raise ValueError(f"no .eprj3 project found in {source}")
        safe_label = re.sub(r"[^A-Za-z0-9_.-]+", "-", label).strip(".-") or "eco"
        root = Path(dest_root).resolve() if dest_root is not None else Path(tempfile.gettempdir()).resolve()
        root.mkdir(parents=True, exist_ok=True)
        workspace = Path(tempfile.mkdtemp(prefix=f"circuitguard-{safe_label}-", dir=root)).resolve()
        try:
            staged = workspace / source.name
            shutil.copytree(source, staged)
        except Exception:
            shutil.rmtree(workspace, ignore_errors=True)
            raise
        self._roots.add(workspace)
        return staged

    def cleanup(self, staged_dir: str | Path) -> None:
        staged = Path(staged_dir).resolve()
        for root in self._roots:
            if staged == root or root in staged.parents:
                shutil.rmtree(root)
                self._roots.discard(root)
                return
        raise ValueError(f"refusing to remove an unmanaged workspace: {staged}")


__all__ = ["IsolatedWorkspace"]
