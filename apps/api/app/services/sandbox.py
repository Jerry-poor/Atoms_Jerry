from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import time
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.db.models.run_artifact import RunArtifact

_SAFE_SEG = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-/"


def _safe_rel_path(name: str) -> str:
    raw = (name or "").replace("\\", "/").strip().lstrip("/")
    if not raw:
        return "file.txt"
    cleaned = "".join(ch if ch in _SAFE_SEG else "_" for ch in raw)
    cleaned = cleaned.replace("..", ".")
    return cleaned[:240] or "file.txt"


def _clip(text: str, limit: int = 24_000) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n...[truncated {len(text) - limit} chars]"


@dataclass(frozen=True)
class SandboxExecResult:
    ok: bool
    language: str
    command: str
    exit_code: int
    timed_out: bool
    stdout: str
    stderr: str
    duration_ms: int


def _choose_command(language: str, entry_path: Path) -> list[str]:
    lang = (language or "").strip().lower()
    if lang == "python":
        return [sys.executable, str(entry_path)]
    if lang in {"javascript", "js"}:
        node = shutil.which("node")
        if not node:
            raise RuntimeError("Node.js is not available in sandbox host")
        return [node, str(entry_path)]
    if lang in {"bash", "sh"}:
        shell = shutil.which("bash")
        if not shell:
            raise RuntimeError("bash is not available in sandbox host")
        return [shell, str(entry_path)]
    raise RuntimeError(f"Unsupported language: {language}")


def _run_code_sandboxed_workspace(
    *,
    language: str,
    entry_filename: str,
    entry_content: str,
    workspace_files: list[dict[str, Any]],
    stdin_text: str = "",
    timeout_sec: int = 8,
) -> SandboxExecResult:
    timeout = max(1, min(int(timeout_sec or 8), 20))
    with tempfile.TemporaryDirectory(prefix="atoms-sandbox-") as td:
        root = Path(td)

        for item in workspace_files:
            if not isinstance(item, dict):
                continue
            name = _safe_rel_path(str(item.get("path") or ""))
            if not name:
                continue
            p = root / name
            p.parent.mkdir(parents=True, exist_ok=True)
            if item.get("content_text") is not None:
                p.write_text(str(item.get("content_text") or ""), encoding="utf-8")
            elif item.get("content_json") is not None:
                p.write_text(json.dumps(item.get("content_json"), ensure_ascii=False, indent=2), encoding="utf-8")
            else:
                p.write_text("", encoding="utf-8")

        entry_name = _safe_rel_path(entry_filename)
        entry_path = root / entry_name
        entry_path.parent.mkdir(parents=True, exist_ok=True)
        entry_path.write_text(entry_content or "", encoding="utf-8")

        cmd = _choose_command(language, entry_path)
        env = os.environ.copy()
        env["PYTHONUNBUFFERED"] = "1"
        env["NODE_ENV"] = "development"

        timed_out = False
        exit_code = -1
        out = ""
        err = ""
        start = time.monotonic()

        try:
            proc = subprocess.run(
                cmd,
                cwd=str(root),
                input=(stdin_text or ""),
                text=True,
                capture_output=True,
                timeout=timeout,
                env=env,
            )
            exit_code = int(proc.returncode)
            out = proc.stdout or ""
            err = proc.stderr or ""
        except subprocess.TimeoutExpired as ex:
            timed_out = True
            out = (ex.stdout or "") if isinstance(ex.stdout, str) else ""
            err = (ex.stderr or "") if isinstance(ex.stderr, str) else ""
            err = (err + "\n" if err else "") + f"Execution timed out after {timeout}s"
        except Exception as ex:
            err = str(ex)

        duration_ms = int((time.monotonic() - start) * 1000)
        ok = (not timed_out) and exit_code == 0
        return SandboxExecResult(
            ok=ok,
            language=(language or "").strip().lower(),
            command=" ".join(cmd),
            exit_code=exit_code,
            timed_out=timed_out,
            stdout=_clip(out),
            stderr=_clip(err),
            duration_ms=duration_ms,
        )


def run_code_sandboxed(
    *,
    language: str,
    entry_filename: str,
    entry_content: str,
    workspace_artifacts: list[RunArtifact],
    stdin_text: str = "",
    timeout_sec: int = 8,
) -> SandboxExecResult:
    workspace_files = []
    for art in workspace_artifacts:
        workspace_files.append(
            {
                "path": art.name or "",
                "content_text": art.content_text,
                "content_json": art.content_json,
            }
        )
    return _run_code_sandboxed_workspace(
        language=language,
        entry_filename=entry_filename,
        entry_content=entry_content,
        workspace_files=workspace_files,
        stdin_text=stdin_text,
        timeout_sec=timeout_sec,
    )


def run_code_sandboxed_files(
    *,
    language: str,
    entry_filename: str,
    entry_content: str,
    workspace_files: list[dict[str, Any]],
    stdin_text: str = "",
    timeout_sec: int = 8,
) -> SandboxExecResult:
    return _run_code_sandboxed_workspace(
        language=language,
        entry_filename=entry_filename,
        entry_content=entry_content,
        workspace_files=workspace_files,
        stdin_text=stdin_text,
        timeout_sec=timeout_sec,
    )
