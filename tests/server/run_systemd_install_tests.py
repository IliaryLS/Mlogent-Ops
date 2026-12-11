"""Install and exercise the hardened unit on a disposable systemd host."""

import json
import os
from pathlib import Path
import select
import shutil
import stat
import subprocess
import sys
import tempfile
import time


ROOT = Path(__file__).resolve().parents[2]
SYSTEM_UNIT_DIR = Path("/run/systemd/system")
CLIENT = r"""
import json, socket, sys
path = sys.argv[1]
payload = sys.stdin.buffer.readline()
sock = socket.socket(socket.AF_UNIX)
sock.settimeout(3)
sock.connect(path)
sys.stderr.write("CONNECTED")
sock.sendall(payload)
reply = bytearray()
line_ending = bytes((10,))
try:
    while not reply.endswith(line_ending):
        part = sock.recv(65536)
        if not part:
            break
        reply.extend(part)
except ConnectionError:
    pass
sys.stdout.buffer.write(reply)
"""


def run(*args, check=True, **kwargs):
    return subprocess.run(args, check=check, text=True, capture_output=True, **kwargs)


def rpc(path, uid, gid, payload):
    result = run(
        shutil.which("setpriv"), "--reuid", str(uid), "--regid", str(gid),
        "--clear-groups", "/usr/bin/python3", "-c", CLIENT, str(path), check=False,
        input=json.dumps(payload) + "\n",
    )
    if result.returncode:
        raise AssertionError(f"gateway RPC failed: {result.stderr} {result.stdout}")
    return result.stdout


def read_line(pipe, timeout=5):
    ready, _, _ = select.select([pipe], [], [], timeout)
    if not ready:
        raise TimeoutError("timed out waiting for the cgroup fixture")
    line = pipe.readline()
    if not line:
        raise AssertionError("cgroup fixture exited before sending its handshake")
    return line.strip()


def envelope(op, subject="issuer:integration", scope="ops:diagnostics", **fields):
    return {"v": 1, "op": op, "subject": subject, "scope": scope, **fields}


def unavailable(reason, required):
    if required:
        raise RuntimeError("required systemd integration environment unavailable: " + reason)
    print("SKIP systemd install check " + reason)


def main():
    required = os.environ.get("MLOGENT_OPS_REQUIRE_SYSTEMD") == "1"
    if sys.platform != "linux" or os.geteuid() != 0:
        unavailable("requires a Linux root runner", required)
        return
    import grp
    import pwd

    for command in ("systemctl", "systemd-analyze", "setpriv", "groupadd", "useradd", "userdel", "groupdel"):
        if shutil.which(command) is None:
            unavailable(f"needs {command}", required)
            return
    if not SYSTEM_UNIT_DIR.is_dir() or run("systemctl", "show-environment", check=False).returncode:
        unavailable("systemd is not available as the active init system", required)
        return
    if not Path("/sys/fs/cgroup/cgroup.controllers").is_file():
        unavailable("requires a unified cgroup v2 hierarchy", required)
        return

    gateway_uid = int(os.environ.get("SUDO_UID", "-1"))
    if gateway_uid <= 0:
        unavailable("needs the invoking non-root SUDO_UID", required)
        return
    runtime_user = f"mlogent-ops-rt-{os.getpid()}"
    gateway_group = f"mlogent-ops-gw-{os.getpid()}"
    unit_name = f"mlogent-server-runtime-ci-{os.getpid()}"
    runtime_dir = f"mlogent-server-runtime-ci-{os.getpid()}"
    config_path = Path("/etc/mlogent") / f"server-runtime-ci-{os.getpid()}.json"
    unit_path = SYSTEM_UNIT_DIR / f"{unit_name}.service"
    config_directory_created = not config_path.parent.exists()
    user_created = False
    group_created = False
    installed = False
    residual = None
    residual_child_pid = None
    service_cgroup = None
    tmp = tempfile.TemporaryDirectory(prefix="mlogent-ops-runtime-ci-", dir="/opt")
    root = Path(tmp.name)
    os.chmod(root, 0o755)

    try:
        run("groupadd", "--system", gateway_group)
        group_created = True
        gateway_gid = grp.getgrnam(gateway_group).gr_gid
        run("useradd", "--system", "--no-create-home", "--home-dir", "/nonexistent",
            "--shell", "/usr/sbin/nologin", "--gid", gateway_group, runtime_user)
        user_created = True
        runtime_uid = pwd.getpwnam(runtime_user).pw_uid
        if gateway_uid == runtime_uid:
            raise AssertionError("gateway and runtime UIDs must differ")

        package = root / "mlogent_ops"
        shutil.copytree(ROOT / "mlogent_ops", package)
        venv = root / "venv"
        run(sys.executable, "-m", "venv", "--without-pip", str(venv))
        site_packages = next((venv / "lib").glob("python*/site-packages"))
        shutil.copytree(package, site_packages / "mlogent_ops")

        source_unit = (ROOT / "deploy/mlogent-server-runtime.service").read_text(encoding="utf-8")
        if "InaccessiblePaths=-/dev/kmsg -/proc/kmsg " not in source_unit:
            raise AssertionError("Runtime unit must mask both kernel log interfaces")
        source_unit = source_unit.replace(
            "User=mlogent-ops-runtime", f"User={runtime_user}"
        ).replace(
            "Group=mlogent-ops-gateway", f"Group={gateway_group}"
        ).replace(
            "RuntimeDirectory=mlogent-server-runtime", f"RuntimeDirectory={runtime_dir}"
        ).replace(
            "--config /etc/mlogent/server-runtime.json",
            f"--config {config_path}",
        ).replace(
            "--socket /run/mlogent-server-runtime/ops.sock",
            f"--socket /run/{runtime_dir}/ops.sock",
        ).replace(
            "/opt/mlogent-ops-runtime/venv/bin/python", str(venv / "bin/python")
        )
        unit_path.write_text(source_unit, encoding="utf-8")
        run("systemd-analyze", "verify", str(unit_path))

        config_path.parent.mkdir(parents=True, exist_ok=True)
        config = {
            "gateway_uid": gateway_uid,
            "subjects": {"issuer:integration": [
                "uptime", "cpu", "memory", "disk", "processes", "network", "service_status",
            ]},
            "status_units": [f"{unit_name}.service"],
            "log_units": [],
        }
        config_path.write_text(json.dumps(config), encoding="utf-8")
        os.chmod(config_path, 0o640)
        os.chown(config_path, 0, gateway_gid)

        run("systemctl", "daemon-reload")
        run("systemctl", "start", f"{unit_name}.service")
        installed = True
        socket_path = Path("/run") / runtime_dir / "ops.sock"
        for _ in range(300):
            if socket_path.is_socket():
                break
            time.sleep(0.02)
        if not socket_path.is_socket():
            raise AssertionError("runtime did not create its Unix socket")

        socket_stat = socket_path.stat()
        directory_stat = socket_path.parent.stat()
        assert stat.S_IMODE(socket_stat.st_mode) == 0o660
        assert stat.S_IMODE(directory_stat.st_mode) == 0o750
        assert socket_stat.st_gid == gateway_gid
        assert directory_stat.st_gid == gateway_gid
        service_identity = run(
            "systemctl", "show", f"{unit_name}.service", "--property=User", "--property=Group"
        ).stdout
        assert f"User={runtime_user}" in service_identity, service_identity
        assert f"Group={gateway_group}" in service_identity, service_identity
        runtime_pid = int(run(
            "systemctl", "show", f"{unit_name}.service", "--property=MainPID", "--value",
        ).stdout.strip())
        for relative_path in ("dev/kmsg", "proc/kmsg"):
            hidden_path = Path("/proc") / str(runtime_pid) / "root" / relative_path
            try:
                hidden_mode = stat.S_IMODE(hidden_path.stat().st_mode)
            except FileNotFoundError:
                continue
            if hidden_mode != 0:
                raise AssertionError(
                    f"Runtime namespace exposes {relative_path} with mode {hidden_mode:o}"
                )

        for action in ("uptime", "cpu", "memory", "disk", "processes", "network"):
            reply = rpc(socket_path, gateway_uid, gateway_gid, envelope(
                "ops_exec", action=action, args={}, timeout=10, request_id=f"linux-{action}",
            ))
            result = json.loads(reply)["result"]
            assert result["state"] == "exited", (action, result)
            assert result["exit_code"] == 0, (action, result)

        status_reply = rpc(socket_path, gateway_uid, gateway_gid, envelope(
            "ops_exec", action="service_status",
            args={"unit": f"{unit_name}.service"}, timeout=10, request_id="unit-status",
        ))
        status_result = json.loads(status_reply)["result"]
        assert status_result["state"] == "exited", status_result
        assert status_result["exit_code"] == 0, status_result

        denied = json.loads(rpc(socket_path, gateway_uid, gateway_gid, envelope(
            "ops_capabilities", scope="reader",
        )))
        assert denied["error"] == "forbidden", denied

        for payload in (b"malformed\n", b'{"v":1,"v":1}\n', b"x" * 8193 + b"\n"):
            result = run(
                shutil.which("setpriv"), "--reuid", str(gateway_uid), "--regid", str(gateway_gid),
                "--clear-groups", "/usr/bin/python3", "-c", CLIENT, str(socket_path),
                input=payload.decode("utf-8"),
            )
            assert json.loads(result.stdout)["error"] == "invalid_request", result.stdout

        unauthorized = run(
            shutil.which("setpriv"), "--reuid", str(runtime_uid), "--regid", str(gateway_gid),
            "--clear-groups", "/usr/bin/python3", "-c", CLIENT, str(socket_path),
            input=json.dumps(envelope("ops_capabilities")) + "\n",
            check=False,
        )
        assert unauthorized.returncode == 0, unauthorized.stderr
        assert unauthorized.stderr == "CONNECTED", unauthorized.stderr
        assert unauthorized.stdout == "", unauthorized.stdout

        nobody = pwd.getpwnam("nobody")
        outside_group = run(
            shutil.which("setpriv"), "--reuid", str(nobody.pw_uid), "--regid", str(nobody.pw_gid),
            "--clear-groups", "/usr/bin/python3", "-c", CLIENT, str(socket_path),
            input=json.dumps(envelope("ops_capabilities")) + "\n", check=False,
        )
        assert outside_group.returncode != 0, outside_group.stdout

        control_group = run(
            "systemctl", "show", f"{unit_name}.service", "--property=ControlGroup", "--value",
        ).stdout.strip()
        if not control_group.startswith("/"):
            raise AssertionError(f"systemd did not report a service cgroup: {control_group!r}")
        service_cgroup = Path("/sys/fs/cgroup") / control_group.lstrip("/")
        cgroup_procs = service_cgroup / "cgroup.procs"
        if not cgroup_procs.is_file():
            raise AssertionError(f"service cgroup is not visible: {service_cgroup}")

        # Put a disposable fixture into the installed unit's cgroup, then have
        # it spawn a new-session child. Stopping the unit must clean both even
        # though the child is outside the fixture's process group.
        fixture_code = (
            "import subprocess,sys,time; print('ready',flush=True); sys.stdin.readline(); "
            "child=subprocess.Popen(['/usr/bin/sleep','60'],start_new_session=True); "
            "print(child.pid,flush=True); time.sleep(60)"
        )
        residual = subprocess.Popen(
            [sys.executable, "-c", fixture_code], stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        assert read_line(residual.stdout) == "ready"
        cgroup_procs.write_text(f"{residual.pid}\n", encoding="ascii")
        residual.stdin.write("start\n")
        residual.stdin.flush()
        residual_child_pid = int(read_line(residual.stdout))
        for _ in range(100):
            member_pids = set(cgroup_procs.read_text(encoding="ascii").split())
            if {str(residual.pid), str(residual_child_pid)} <= member_pids:
                break
            time.sleep(0.01)
        else:
            raise AssertionError("controlled residual child did not join the service cgroup")

        run("systemctl", "stop", f"{unit_name}.service")
        installed = False
        assert not socket_path.exists(), "RuntimeDirectory must be cleaned when the unit stops"
        residual.wait(timeout=3)
        if service_cgroup.exists() and cgroup_procs.exists():
            assert not cgroup_procs.read_text(encoding="ascii").strip(), (
                "service cgroup still has processes after stop"
            )
    finally:
        if installed:
            run("systemctl", "stop", f"{unit_name}.service", check=False)
        if residual is not None:
            if residual.poll() is None:
                residual.kill()
            residual.wait(timeout=3)
        if (residual_child_pid is not None and service_cgroup is not None
                and service_cgroup.exists()):
            cgroup_procs = service_cgroup / "cgroup.procs"
            if cgroup_procs.is_file() and str(residual_child_pid) in cgroup_procs.read_text().split():
                try:
                    os.kill(residual_child_pid, 9)
                except ProcessLookupError:
                    pass
        unit_path.unlink(missing_ok=True)
        config_path.unlink(missing_ok=True)
        run("systemctl", "daemon-reload", check=False)
        run("systemctl", "reset-failed", f"{unit_name}.service", check=False)
        tmp.cleanup()
        if user_created:
            run("userdel", runtime_user, check=False)
        if group_created:
            run("groupdel", gateway_group, check=False)
        if config_directory_created:
            try:
                config_path.parent.rmdir()
            except OSError:
                pass
    assert not unit_path.exists()
    assert not config_path.exists()
    try:
        pwd.getpwnam(runtime_user)
    except KeyError:
        pass
    else:
        raise AssertionError("runtime service identity was not removed")
    try:
        grp.getgrnam(gateway_group)
    except KeyError:
        pass
    else:
        raise AssertionError("gateway group was not removed")
    print("systemd install, hardening, UID authorization, diagnostics, stop and uninstall checks passed")


if __name__ == "__main__":
    main()
