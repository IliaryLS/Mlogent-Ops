"""Offline tests for the fixed cgroup-v1 memory+swap startup helper."""

import importlib.util
from pathlib import Path
import stat
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[2]
HELPER_PATH = ROOT / "deploy" / "mlogent-ops-cgroup-v1-memsw.py"
SPEC = importlib.util.spec_from_file_location("mlogent_ops_cgroup_v1_memsw", HELPER_PATH)
HELPER = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(HELPER)


class CgroupModeTests(unittest.TestCase):
    def test_detects_fixed_cgroup_v1_memory_membership(self):
        self.assertEqual(HELPER.cgroup_mode(
            "2:cpu,cpuacct:/system.slice/mlogent-server-runtime.service\n"
            "5:memory:/system.slice/mlogent-server-runtime.service\n"
        ), "v1")

    def test_detects_fixed_cgroup_v2_membership(self):
        self.assertEqual(HELPER.cgroup_mode(
            "0::/system.slice/mlogent-server-runtime.service\n"
        ), "v2")

    def test_rejects_non_target_cgroup_path(self):
        with self.assertRaisesRegex(HELPER.LimitError, "fixed Ops Runtime cgroup"):
            HELPER.cgroup_mode("5:memory:/system.slice/other.service\n")

    def test_rejects_malformed_and_missing_controller_membership(self):
        for text in ("broken\n", "2:cpu:/system.slice/mlogent-server-runtime.service\n"):
            with self.subTest(text=text), self.assertRaises(HELPER.LimitError):
                HELPER.cgroup_mode(text)


class HelperInstallTrustTests(unittest.TestCase):
    def test_installed_helper_must_be_root_owned_and_not_group_writable(self):
        safe = SimpleNamespace(st_mode=stat.S_IFREG | 0o644, st_uid=0)
        with patch.object(HELPER.os, "geteuid", return_value=0, create=True):
            with patch.object(HELPER.os, "lstat", return_value=safe):
                HELPER._verify_installed_helper()

            writable = SimpleNamespace(st_mode=stat.S_IFREG | 0o664, st_uid=0)
            with patch.object(HELPER.os, "lstat", return_value=writable):
                with self.assertRaisesRegex(HELPER.LimitError, "group- or world-writable"):
                    HELPER._verify_installed_helper()

            wrong_owner = SimpleNamespace(st_mode=stat.S_IFREG | 0o644, st_uid=1000)
            with patch.object(HELPER.os, "lstat", return_value=wrong_owner):
                with self.assertRaisesRegex(HELPER.LimitError, "root-owned"):
                    HELPER._verify_installed_helper()

    def test_runtime_uid_cannot_invoke_root_helper(self):
        with patch.object(HELPER.os, "geteuid", return_value=1000, create=True):
            with self.assertRaisesRegex(HELPER.LimitError, "run as root"):
                HELPER._verify_installed_helper()

    def test_rejects_group_writable_ancestor(self):
        with tempfile.TemporaryDirectory() as temporary:
            target = Path(temporary) / "trusted" / "helper.py"
            target.parent.mkdir()
            target.write_text("trusted", encoding="utf-8")
            real_lstat = HELPER.os.lstat

            def lstat(path):
                path = Path(path)
                if path == target:
                    return SimpleNamespace(st_uid=0, st_mode=stat.S_IFREG | 0o644)
                if path == target.parent:
                    return SimpleNamespace(st_uid=0, st_mode=stat.S_IFDIR | 0o775)
                if path == Path(temporary):
                    return SimpleNamespace(st_uid=0, st_mode=stat.S_IFDIR | 0o755)
                if path == Path(path.anchor):
                    return SimpleNamespace(st_uid=0, st_mode=stat.S_IFDIR | 0o755)
                return real_lstat(path)

            with patch.object(HELPER.os, "lstat", side_effect=lstat):
                with self.assertRaisesRegex(HELPER.LimitError, "ancestors must not be"):
                    HELPER._verify_root_controlled_path(target)

    def test_rejects_non_root_owned_ancestor(self):
        with tempfile.TemporaryDirectory() as temporary:
            target = Path(temporary) / "trusted" / "helper.py"
            target.parent.mkdir()
            target.write_text("trusted", encoding="utf-8")
            real_lstat = HELPER.os.lstat

            def lstat(path):
                path = Path(path)
                if path == target:
                    return SimpleNamespace(st_uid=0, st_mode=stat.S_IFREG | 0o644)
                if path == target.parent:
                    return SimpleNamespace(st_uid=1000, st_mode=stat.S_IFDIR | 0o755)
                if path == Path(temporary):
                    return SimpleNamespace(st_uid=0, st_mode=stat.S_IFDIR | 0o755)
                if path == Path(path.anchor):
                    return SimpleNamespace(st_uid=0, st_mode=stat.S_IFDIR | 0o755)
                return real_lstat(path)

            with patch.object(HELPER.os, "lstat", side_effect=lstat):
                with self.assertRaisesRegex(HELPER.LimitError, "ancestors must be root-owned"):
                    HELPER._verify_root_controlled_path(target)

    def test_v1_trusted_paths_cover_helper_interpreters_unit_dropin_and_runtime_imports(self):
        with patch.object(HELPER, "__file__", str(HELPER.HELPER_PATH)):
            real_resolve = Path.resolve

            def resolve(path, strict=False):
                if path == HELPER.HELPER_PATH:
                    return HELPER.HELPER_PATH
                return real_resolve(path, strict=strict)

            with patch.object(Path, "resolve", autospec=True, side_effect=resolve):
                with patch.object(HELPER, "_verify_root_controlled_path") as verify_path:
                    def read_text(path, *args, **kwargs):
                        if path == HELPER.RUNTIME_VENV_CONFIG:
                            return "version = 3.12.1\n"
                        if path == HELPER.SYSTEMD_UNIT:
                            return (
                                "ExecStart=/opt/mlogent-ops-runtime/venv/bin/python -I "
                                "-m mlogent_ops.server_runtime\n"
                            )
                        if path == HELPER.SYSTEMD_V1_DROPIN:
                            return (
                                "ExecStartPre=+/usr/bin/python3 -I "
                                "/usr/libexec/mlogent-ops-cgroup-v1-memsw.py\n"
                            )
                        return ""

                    with patch.object(Path, "read_text", autospec=True, side_effect=read_text):
                        HELPER._verify_trusted_installation("v1")
        checked = {call.args[0] for call in verify_path.call_args_list}
        self.assertTrue({
            HELPER.HELPER_PATH, Path(__import__("sys").executable),
            HELPER.SYSTEMD_UNIT, HELPER.SYSTEMD_V1_DROPIN,
            HELPER.RUNTIME_PYTHON, HELPER.RUNTIME_VENV_CONFIG,
            HELPER.RUNTIME_ROOT / "lib/python3.12/site-packages/mlogent_ops/__init__.py",
            HELPER.RUNTIME_ROOT / "lib/python3.12/site-packages/mlogent_ops/server_runtime.py",
            HELPER.RUNTIME_ROOT / "lib/python3.12/site-packages/mlogent_ops/server_commands.py",
            HELPER.RUNTIME_CONFIG,
        }.issubset(checked))


class LimitApplicationTests(unittest.TestCase):
    def make_v1_cgroup(self, root, pid=1234, memory_limit=134217728,
                       memsw_limit=9223372036854771712):
        cgroup = Path(root) / "system.slice" / "mlogent-server-runtime.service"
        cgroup.mkdir(parents=True)
        (cgroup / "cgroup.procs").write_text(f"{pid}\n", encoding="ascii")
        (cgroup / "memory.limit_in_bytes").write_text(f"{memory_limit}\n", encoding="ascii")
        (cgroup / "memory.memsw.limit_in_bytes").write_text(f"{memsw_limit}\n", encoding="ascii")
        return cgroup

    def test_sets_exact_memsw_limit_after_systemd_memory_cap(self):
        with tempfile.TemporaryDirectory() as temporary:
            cgroup = self.make_v1_cgroup(temporary)
            HELPER.apply_v1_memsw_limit(cgroup, 1234)
            self.assertEqual(
                (cgroup / "memory.memsw.limit_in_bytes").read_text(encoding="ascii"),
                "150994944\n",
            )

    def test_is_idempotent_when_memsw_limit_already_matches(self):
        with tempfile.TemporaryDirectory() as temporary:
            cgroup = self.make_v1_cgroup(temporary, memsw_limit=150994944)
            HELPER.apply_v1_memsw_limit(cgroup, 1234)
            self.assertEqual(HELPER._read_int(cgroup / "memory.memsw.limit_in_bytes"), 150994944)

    def test_fails_before_memsw_write_if_memory_cap_is_wrong(self):
        with tempfile.TemporaryDirectory() as temporary:
            cgroup = self.make_v1_cgroup(temporary, memory_limit=268435456)
            memsw = cgroup / "memory.memsw.limit_in_bytes"
            before = memsw.read_text(encoding="ascii")
            with self.assertRaisesRegex(HELPER.LimitError, "128 MiB memory limit"):
                HELPER.apply_v1_memsw_limit(cgroup, 1234)
            self.assertEqual(memsw.read_text(encoding="ascii"), before)

    def test_missing_memsw_controller_fails_closed(self):
        with tempfile.TemporaryDirectory() as temporary:
            cgroup = self.make_v1_cgroup(temporary)
            (cgroup / "memory.memsw.limit_in_bytes").unlink()
            with self.assertRaisesRegex(HELPER.LimitError, "controller is unavailable"):
                HELPER.apply_v1_memsw_limit(cgroup, 1234)

    def test_memsw_write_error_fails_closed(self):
        with tempfile.TemporaryDirectory() as temporary:
            cgroup = self.make_v1_cgroup(temporary)
            with patch.object(Path, "write_text", side_effect=OSError("read-only")):
                with self.assertRaisesRegex(HELPER.LimitError, "cannot set the fixed"):
                    HELPER.apply_v1_memsw_limit(cgroup, 1234)

    def test_wrong_memsw_readback_fails_closed(self):
        with tempfile.TemporaryDirectory() as temporary:
            cgroup = self.make_v1_cgroup(temporary)
            with patch.object(HELPER, "_read_int", side_effect=(
                    134217728, 9223372036854771712, 150994943)):
                with self.assertRaisesRegex(HELPER.LimitError, "readback did not match"):
                    HELPER.apply_v1_memsw_limit(cgroup, 1234)

    def test_requires_helper_pid_in_the_fixed_service_cgroup(self):
        with tempfile.TemporaryDirectory() as temporary:
            cgroup = self.make_v1_cgroup(temporary, pid=4321)
            with self.assertRaisesRegex(HELPER.LimitError, "not in the target"):
                HELPER.apply_v1_memsw_limit(cgroup, 1234)

    def test_refuses_non_target_directory(self):
        with tempfile.TemporaryDirectory() as temporary:
            cgroup = Path(temporary) / "system.slice" / "other.service"
            cgroup.mkdir(parents=True)
            with self.assertRaisesRegex(HELPER.LimitError, "outside the fixed"):
                HELPER.apply_v1_memsw_limit(cgroup, 1234)

    def test_v2_validates_memory_cap_and_leaves_swap_file_unchanged(self):
        with tempfile.TemporaryDirectory() as temporary:
            cgroup = Path(temporary) / "system.slice" / "mlogent-server-runtime.service"
            cgroup.mkdir(parents=True)
            (cgroup / "cgroup.procs").write_text("1234\n", encoding="ascii")
            (cgroup / "memory.max").write_text("134217728\n", encoding="ascii")
            swap = cgroup / "memory.swap.max"
            swap.write_text("max\n", encoding="ascii")
            HELPER.validate_v2_memory_limit(cgroup, 1234)
            self.assertEqual(swap.read_text(encoding="ascii"), "max\n")

    def test_v2_wrong_memory_cap_fails_closed(self):
        with tempfile.TemporaryDirectory() as temporary:
            cgroup = Path(temporary) / "system.slice" / "mlogent-server-runtime.service"
            cgroup.mkdir(parents=True)
            (cgroup / "cgroup.procs").write_text("1234\n", encoding="ascii")
            (cgroup / "memory.max").write_text("max\n", encoding="ascii")
            with self.assertRaises(HELPER.LimitError):
                HELPER.validate_v2_memory_limit(cgroup, 1234)


if __name__ == "__main__":
    unittest.main()
