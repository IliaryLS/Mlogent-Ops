#!/usr/bin/env python3
"""Set the fixed Ops Runtime cgroup-v1 memory+swap ceiling before startup.

This is a short-lived root ExecStartPre helper. It accepts no arguments and
never writes outside this one service's cgroup. cgroup v2 is validated and
left unchanged; systemd remains responsible for the existing MemoryMax there.
"""

import os
from pathlib import Path
import re
import stat
import sys


SERVICE_CGROUP = "/system.slice/mlogent-server-runtime.service"
MEMORY_V1_ROOT = Path("/sys/fs/cgroup/memory")
CGROUP_V2_ROOT = Path("/sys/fs/cgroup")
EXPECTED_MEMORY_LIMIT = 134217728
EXPECTED_MEMSW_LIMIT = 150994944
SYSTEMD_UNIT = Path("/etc/systemd/system/mlogent-server-runtime.service")
SYSTEMD_V1_DROPIN = Path(
    "/etc/systemd/system/mlogent-server-runtime.service.d/20-cgroup-v1-memsw.conf"
)
RUNTIME_ROOT = Path("/opt/mlogent-ops-runtime/venv")
RUNTIME_PYTHON = RUNTIME_ROOT / "bin" / "python"
RUNTIME_VENV_CONFIG = RUNTIME_ROOT / "pyvenv.cfg"
RUNTIME_CONFIG = Path("/etc/mlogent/server-runtime.json")
HELPER_PATH = Path("/usr/libexec/mlogent-ops-cgroup-v1-memsw.py")


class LimitError(RuntimeError):
    """A fail-closed cgroup validation or limit error."""


def cgroup_mode(proc_cgroup_text):
    """Return 'v1' or 'v2' only for the fixed service cgroup path."""
    memory_paths = []
    unified_paths = []
    for line in proc_cgroup_text.splitlines():
        fields = line.split(":", 2)
        if len(fields) != 3 or not fields[0].isdigit():
            raise LimitError("malformed /proc/self/cgroup entry")
        _, controllers, path = fields
        if controllers == "":
            unified_paths.append(path)
        elif "memory" in controllers.split(","):
            memory_paths.append(path)

    if memory_paths:
        if len(memory_paths) != 1 or memory_paths[0] != SERVICE_CGROUP:
            raise LimitError("memory controller is not the fixed Ops Runtime cgroup")
        return "v1"
    if unified_paths:
        if len(unified_paths) != 1 or unified_paths[0] != SERVICE_CGROUP:
            raise LimitError("unified hierarchy is not the fixed Ops Runtime cgroup")
        return "v2"
    raise LimitError("no memory or unified cgroup membership found")


def _read_int(path):
    try:
        value = path.read_text(encoding="ascii").strip()
        return int(value)
    except (OSError, UnicodeError, ValueError) as exc:
        raise LimitError(f"cannot read numeric cgroup value: {path.name}") from exc


def _require_pid_in_cgroup(cgroup_dir, pid):
    procs = cgroup_dir / "cgroup.procs"
    try:
        members = procs.read_text(encoding="ascii").split()
    except (OSError, UnicodeError) as exc:
        raise LimitError("cannot read target cgroup process list") from exc
    if str(pid) not in members:
        raise LimitError("helper process is not in the target service cgroup")


def apply_v1_memsw_limit(cgroup_dir, pid):
    """Set memsw only after verifying the fixed physical limit and membership."""
    cgroup_dir = Path(cgroup_dir)
    if cgroup_dir.name != "mlogent-server-runtime.service" or cgroup_dir.parent.name != "system.slice":
        raise LimitError("refusing a cgroup path outside the fixed systemd service")
    if not cgroup_dir.is_dir() or cgroup_dir.is_symlink():
        raise LimitError("fixed service cgroup does not exist or is a symlink")
    _require_pid_in_cgroup(cgroup_dir, pid)

    memory_limit = cgroup_dir / "memory.limit_in_bytes"
    memsw_limit = cgroup_dir / "memory.memsw.limit_in_bytes"
    if _read_int(memory_limit) != EXPECTED_MEMORY_LIMIT:
        raise LimitError("systemd did not apply the expected 128 MiB memory limit")
    if not memsw_limit.is_file() or memsw_limit.is_symlink():
        raise LimitError("cgroup-v1 memory+swap controller is unavailable")

    current = _read_int(memsw_limit)
    if current != EXPECTED_MEMSW_LIMIT:
        try:
            memsw_limit.write_text(f"{EXPECTED_MEMSW_LIMIT}\n", encoding="ascii")
        except OSError as exc:
            raise LimitError("cannot set the fixed memory+swap limit") from exc
    if _read_int(memsw_limit) != EXPECTED_MEMSW_LIMIT:
        raise LimitError("memory+swap limit readback did not match")


def validate_v2_memory_limit(cgroup_dir, pid):
    """Leave cgroup v2 untouched after confirming systemd's existing cap."""
    cgroup_dir = Path(cgroup_dir)
    if cgroup_dir.name != "mlogent-server-runtime.service" or cgroup_dir.parent.name != "system.slice":
        raise LimitError("unified cgroup is not the fixed systemd service")
    if not cgroup_dir.is_dir() or cgroup_dir.is_symlink():
        raise LimitError("fixed service cgroup does not exist or is a symlink")
    _require_pid_in_cgroup(cgroup_dir, pid)
    if _read_int(cgroup_dir / "memory.max") != EXPECTED_MEMORY_LIMIT:
        raise LimitError("systemd did not apply the expected 128 MiB memory limit")


def _verify_installed_helper():
    if os.geteuid() != 0:
        raise LimitError("helper must run as root")
    try:
        metadata = os.lstat(__file__)
    except OSError as exc:
        raise LimitError("cannot stat installed helper") from exc
    if not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != 0:
        raise LimitError("helper must be a regular root-owned file")
    if stat.S_IMODE(metadata.st_mode) & 0o022:
        raise LimitError("helper must not be group- or world-writable")


def _verify_root_controlled_path(path):
    """Reject writable or non-root-controlled code/config path components."""
    path = Path(path)
    if not path.is_absolute():
        raise LimitError("trusted installation path must be absolute")
    try:
        resolved = path.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise LimitError("trusted installation path is missing") from exc

    current = path
    while True:
        try:
            metadata = os.lstat(current)
        except OSError as exc:
            raise LimitError("cannot inspect trusted installation path") from exc
        is_link = stat.S_ISLNK(metadata.st_mode)
        if metadata.st_uid != 0:
            raise LimitError("installation path and ancestors must be root-owned")
        if not is_link and stat.S_IMODE(metadata.st_mode) & 0o022:
            raise LimitError("installation path and ancestors must not be group- or world-writable")
        if current == path:
            if not (is_link or stat.S_ISREG(metadata.st_mode) or stat.S_ISDIR(metadata.st_mode)):
                raise LimitError("trusted installation target has an invalid file type")
        elif not (is_link or stat.S_ISDIR(metadata.st_mode)):
            raise LimitError("trusted installation ancestor is not a directory")
        if current == current.parent:
            break
        current = current.parent

    # A root-owned symlink is safe only when its resolved target chain is safe too.
    if resolved != path:
        _verify_root_controlled_path(resolved)


def _verify_trusted_installation(mode):
    """Check all code and systemd paths involved before the root helper writes."""
    try:
        helper_path = Path(__file__).resolve(strict=True)
    except OSError as exc:
        raise LimitError("cannot resolve installed helper path") from exc
    if helper_path != HELPER_PATH:
        raise LimitError("helper is not installed at the fixed root-controlled path")

    paths = [
        HELPER_PATH,
        Path(sys.executable),
        SYSTEMD_UNIT,
        RUNTIME_PYTHON,
        RUNTIME_VENV_CONFIG,
        RUNTIME_CONFIG,
    ]
    if mode == "v1":
        paths.append(SYSTEMD_V1_DROPIN)
    for path in paths:
        _verify_root_controlled_path(path)

    try:
        venv = RUNTIME_VENV_CONFIG.read_text(encoding="utf-8")
        version = re.search(r"(?m)^version\s*=\s*(\d+)\.(\d+)(?:\.|$)", venv)
        if version is None:
            raise LimitError("Runtime venv has no valid Python version")
        runtime_package = (
            RUNTIME_ROOT / "lib" / f"python{version.group(1)}.{version.group(2)}"
            / "site-packages" / "mlogent_ops"
        )
        for path in (runtime_package / "__init__.py",
                     runtime_package / "server_runtime.py",
                     runtime_package / "server_commands.py"):
            _verify_root_controlled_path(path)
        # Isolated mode still imports the helper's standard library from sys.path.
        # Verify every existing import root, including the stdlib zip if present.
        for entry in sys.path:
            if entry:
                import_root = Path(entry)
                if import_root.exists():
                    _verify_root_controlled_path(import_root)
        unit = SYSTEMD_UNIT.read_text(encoding="utf-8")
        if "ExecStart=/opt/mlogent-ops-runtime/venv/bin/python -I -m mlogent_ops.server_runtime" not in unit:
            raise LimitError("Runtime unit does not use the root-controlled Python environment")
        if mode == "v1":
            dropin = SYSTEMD_V1_DROPIN.read_text(encoding="utf-8")
            expected = (
                "ExecStartPre=+/usr/bin/python3 -I "
                "/usr/libexec/mlogent-ops-cgroup-v1-memsw.py"
            )
            if expected not in dropin:
                raise LimitError("cgroup-v1 drop-in does not invoke the fixed helper")
    except OSError as exc:
        raise LimitError("cannot read trusted systemd configuration") from exc


def main(argv=None):
    argv = sys.argv[1:] if argv is None else list(argv)
    if argv:
        print("ERROR: this helper accepts no arguments", file=sys.stderr)
        return 2
    try:
        _verify_installed_helper()
        mode = cgroup_mode(Path("/proc/self/cgroup").read_text(encoding="ascii"))
        _verify_trusted_installation(mode)
        if mode == "v1":
            cgroup_dir = MEMORY_V1_ROOT / "system.slice" / "mlogent-server-runtime.service"
            apply_v1_memsw_limit(cgroup_dir, os.getpid())
        else:
            cgroup_dir = CGROUP_V2_ROOT / "system.slice" / "mlogent-server-runtime.service"
            validate_v2_memory_limit(cgroup_dir, os.getpid())
    except (OSError, LimitError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
