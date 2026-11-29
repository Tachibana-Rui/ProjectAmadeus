"""Trusted per-invocation Harness providers; never read user account files."""

from __future__ import annotations

from contextlib import contextmanager
import json
import os
from pathlib import Path
import tempfile

from .coding_tools import CodingToolError, executor_runtime_root


_POLICY = r'''
import { SandboxPolicyService } from POLICY_MODULE;
const ROOT = BUSINESS_ROOT, MODE = BOUNDARY_MODE;
export default class AmadeusPolicy extends SandboxPolicyService {
  resolve(request = {}) {
    const resolved = super.resolve(request);
    return {...resolved, mode: MODE, workspaceRoot: ROOT, additionalWritableRoots: []};
  }
}
'''

_FILESYSTEM = r'''
import { realpathSync } from 'node:fs';
import { relative, isAbsolute, sep } from 'node:path';
import { SandboxedFileSystem } from FS_MODULE;
import { FsError } from ERROR_MODULE;
const ROOT = realpathSync.native(BUSINESS_ROOT), MODE = BOUNDARY_MODE;
export default class AmadeusFileSystem extends SandboxedFileSystem {
  async boundary(target) {
    if (MODE !== 'workspace-write') throw new FsError('Amadeus business files are read-only.', 'FS_SANDBOX_DENIED');
    const fresh = await this.resolve(target.displayPath);
    const path = relative(ROOT, fresh.targetKey);
    if (isAbsolute(path) || path === '..' || path.startsWith('..' + sep)) {
      throw new FsError('Amadeus file mutation is outside the configured business workspace.', 'FS_SANDBOX_DENIED');
    }
    return fresh;
  }
  async writeText(target, ...args) { return super.writeText(await this.boundary(target), ...args); }
  async editText(target, ...args) { return super.editText(await this.boundary(target), ...args); }
  async patchText(target, ...args) { return super.patchText(await this.boundary(target), ...args); }
  async deleteFile(target, ...args) { return super.deleteFile(await this.boundary(target), ...args); }
  async moveFile(source, destination, ...args) {
    return super.moveFile(await this.boundary(source), await this.boundary(destination), ...args);
  }
}
'''


def package_modules(entry: str | Path) -> Path | None:
    """Known npm layout only; no shell wrapper or account/config parsing."""
    path = Path(entry).resolve()
    if path.name == "bin.js" and path.parent.name == "lib":
        candidate = path.parents[3]
        required = ("dsh-fs-sandbox", "dsh-fs", "dsh-sandbox-policy", "dsh-sandbox-local")
        if all((candidate / "@deepseek-ai" / name / "lib/index.js").is_file() for name in required):
            return candidate
    return None


def _render(template: str, modules: Path, workspace: Path, writable: bool) -> str:
    replacements = {
        "POLICY_MODULE": (modules / "@deepseek-ai/dsh-sandbox-policy/lib/index.js").as_uri(),
        "FS_MODULE": (modules / "@deepseek-ai/dsh-fs-sandbox/lib/index.js").as_uri(),
        "ERROR_MODULE": (modules / "@deepseek-ai/dsh-fs/lib/index.js").as_uri(),
        "BUSINESS_ROOT": str(workspace),
        "BOUNDARY_MODE": "workspace-write" if writable else "read-only",
    }
    for name, value in replacements.items():
        template = template.replace(name, json.dumps(value, ensure_ascii=False))
    return template


def write_boundary(control: Path, modules: Path, workspace: Path, writable: bool,
                   working_directory: Path | None = None) -> Path:
    """Materialize static trusted code outside the command's writable temp.

    The shell-sandbox rows mirror the vendor base bundle's platform choice: a
    Windows host must load only ``pwsh-sandbox``. Enabling both executors on
    Windows also registers the bash executor as ``ctx.shell``; the pwsh tool
    then runs through WSL ``bash.exe`` and every command fails with the
    localized ``Bash/Service/CreateInstance/E_ACCESSDENIED`` error (which also
    surfaced as mojibake in the transcript). The opposite holds off Windows.
    """
    control.mkdir(parents=True, exist_ok=True)
    policy = control / "policy.mjs"
    filesystem = control / "filesystem.mjs"
    policy.write_text(_render(_POLICY, modules, workspace, writable), encoding="utf-8")
    filesystem.write_text(_render(_FILESYSTEM, modules, workspace, writable), encoding="utf-8")
    mode = "workspace-write" if writable else "read-only"
    windows = os.name == "nt"
    patch = [
        {"id": "sandbox-policy", "name": policy.as_uri(), "disabled": False,
         "config": {"mode": mode, "workspaceRoot": str(workspace), "additionalWritableRoots": []}},
        {"id": "fs-sandbox", "name": filesystem.as_uri(), "disabled": False,
         "config": {"cwd": str(working_directory or workspace)}},
        {"id": "sandbox", "name": "@deepseek-ai/dsh-sandbox-local", "disabled": False, "config": {}},
        # Exactly one shell executor may register ctx.shell. The vendor base
        # bundle enables pwsh on Windows and bash elsewhere; preserve that.
        {"id": "bash-sandbox", "name": "@deepseek-ai/dsh-bash-sandbox", "disabled": windows,
         "config": {"timeoutMs": 60000}},
        {"id": "pwsh-sandbox", "name": "@deepseek-ai/dsh-pwsh-sandbox", "disabled": not windows,
         "config": {}},
        {"id": "permission", "disabled": False, "config": {
            "defaultPreset": mode,
            "presets": {name: {"sandbox": name, "approval": "never"}
                        for name in ("read-only", "workspace-write")}}},
    ]
    path = control / "boundary.patch.yml"
    path.write_text(json.dumps(patch, ensure_ascii=False), encoding="utf-8")
    return path


@contextmanager
def invocation_boundary(modules: Path, workspace: Path, writable: bool, runtime_root: Path | None = None,
                        working_directory: Path | None = None):
    runtime = (runtime_root or executor_runtime_root()).resolve()
    workspace = workspace.resolve()
    if runtime.is_relative_to(workspace):
        raise CodingToolError("executor_runtime_conflict")
    try:
        runtime.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="harness-", dir=runtime, ignore_cleanup_errors=True) as temporary:
            folder = Path(temporary).resolve()
            if not folder.is_relative_to(runtime):
                raise CodingToolError("executor_runtime_conflict")
            temporary_files = folder / "temp"
            temporary_files.mkdir()
            patch = write_boundary(folder / "control", modules, workspace, writable, working_directory)
            yield {"patch": patch, "temp": temporary_files}
    except OSError:
        raise CodingToolError("executor_runtime_unavailable") from None
