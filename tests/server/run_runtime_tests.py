"""Exercise the protocol and lifecycle using disposable Linux processes."""

import asyncio
import json
import os
from pathlib import Path
import signal
import sys
import tempfile
import unittest
import time
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from mlogent_ops import server_runtime as rt
from mlogent_ops.server_commands import COMMANDS, Policy, Rejected


def request(op, subject="issuer:alice", **fields):
    return dict(v=1, op="ops_" + op, subject=subject, scope="ops:diagnostics", **fields)


def action(op="exec", request_id="first", timeout=3, subject="issuer:alice"):
    return request(op, subject=subject, action="uptime", args={}, timeout=timeout,
                    request_id=request_id)


def policy(uid=1):
    return Policy(dict(gateway_uid=uid, subjects={
        "issuer:alice": ["uptime", "cpu", "memory", "disk", "processes", "network",
                         "service_status"],
        "issuer:bob": ["uptime"],
    }, status_units=["example.service"], log_units=[]))


class PolicyTests(unittest.TestCase):
    def test_parameter_boundaries(self):
        rules = policy()
        for unit in ("../../etc/shadow", "--help", "example.service\n", "other.service"):
            with self.assertRaisesRegex(Rejected, "invalid_arguments"):
                rules.argv("issuer:alice", "service_status", {"unit": unit})
        with self.assertRaisesRegex(Rejected, "action_denied"):
            rules.argv("issuer:alice", "/bin/sh", {})
        with self.assertRaisesRegex(Rejected, "invalid_arguments"):
            rules.argv("issuer:alice", "uptime", {"argv": [";id"]})

    def test_unit_capability_output_is_bounded(self):
        units = [f"{index:02d}" + "x" * 120 + ".service" for index in range(64)]
        rules = Policy(dict(
            gateway_uid=1, subjects={"issuer:alice": ["service_status", "service_logs"]},
            status_units=units, log_units=units,
        ))
        payload = json.dumps(rules.capabilities("issuer:alice")).encode("ascii")
        self.assertLess(len(payload), 20 * 1024)
        for invalid_units in (units + ["overflow.service"], [units[0], units[0]]):
            with self.assertRaisesRegex(ValueError, "invalid configured service unit"):
                Policy(dict(
                    gateway_uid=1, subjects={"issuer:alice": ["service_status"]},
                    status_units=invalid_units, log_units=[],
                ))


@unittest.skipUnless(sys.platform == "linux", "requires real Linux processes")
class LinuxTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.runtime = rt.Runtime(policy())

    async def asyncTearDown(self):
        await self.runtime.stop()

    async def fixture(self, code, **kwargs):
        # Only the in-process test replaces a trusted template. No RPC accepts argv.
        with patch.dict(COMMANDS, uptime=(sys.executable, "-c", code)):
            return await self.runtime.dispatch(action(**kwargs))

    async def test_uptime_and_replay(self):
        result, replay = await asyncio.gather(
            self.runtime.dispatch(action()), self.runtime.dispatch(action())
        )
        self.assertEqual(result, replay)
        self.assertEqual(result["exit_code"], 0)
        task_id = result["task_id"]
        page = await self.runtime.dispatch(request(
            "read", task_id=task_id, stream="stdout", cursor=0, limit=4,
        ))
        self.assertEqual(len(page["data"]), 4)
        self.assertEqual(page["next_cursor"], 4)
        self.assertFalse(page["eof"])
        with self.assertRaisesRegex(Rejected, "request_conflict"):
            await self.runtime.dispatch(action(timeout=2))
        for op, extra in (("status", {}), ("cancel", {}), ("read", {
            "stream": "stdout", "cursor": 0, "limit": 4,
        })):
            with self.assertRaisesRegex(Rejected, "task_not_found"):
                await self.runtime.dispatch(request(op, "issuer:bob", task_id=task_id, **extra))
        self.assertEqual(await self.runtime.dispatch(request("list", "issuer:bob")), {"tasks": []})
        for scope in (None, "reader", "player"):
            with self.assertRaisesRegex(Rejected, "forbidden"):
                await self.runtime.dispatch(request("list") | {"scope": scope})

    async def test_normal_exit_does_not_signal_reaped_process_group(self):
        with patch("mlogent_ops.server_runtime.os.killpg") as killpg:
            result = await self.fixture("print('finished')")
        self.assertEqual(result["state"], "exited")
        killpg.assert_not_called()

    async def test_repeated_normal_exits_consume_cancel_waiters_after_eviction(self):
        waiters = []
        original_create_task = asyncio.create_task

        def track_waiter(coro, *args, **kwargs):
            task = original_create_task(coro, *args, **kwargs)
            if getattr(coro, "__qualname__", "") == "Event.wait":
                waiters.append(task)
            return task

        first_task_id = None
        with patch("mlogent_ops.server_runtime.asyncio.create_task", side_effect=track_waiter):
            for index in range(rt.MAX_RESULTS_PER_SUBJECT + 1):
                result = await self.fixture("print('finished')", request_id=f"repeat-{index}")
                if index == 0:
                    first_task_id = result["task_id"]

        self.assertEqual(len(waiters), rt.MAX_RESULTS_PER_SUBJECT + 1)
        self.assertTrue(all(waiter.done() and waiter.cancelled() for waiter in waiters))
        self.assertNotIn(first_task_id, self.runtime.results)
        with self.assertRaisesRegex(Rejected, "result_expired"):
            await self.runtime.dispatch(action(request_id="repeat-0"))

    async def test_nonzero_output_and_environment(self):
        with patch.dict(os.environ, OPS_TEST_SECRET="inherited-secret"):
            result = await self.fixture(
                "import os,sys; assert 'OPS_TEST_SECRET' not in os.environ; "
                "assert os.getcwd() == '/'; print('token=synthetic', file=sys.stderr); "
                "print('x'*1000000); sys.exit(7)"
            )
        self.assertEqual(result["exit_code"], 7)
        self.assertTrue(result["truncated"]["stdout"])
        task = self.runtime.results[result["task_id"]]
        self.assertEqual(len(task.output["stdout"]), rt.OUTPUT)
        self.assertEqual(task.output["stderr"], "[REDACTED]\n")

    async def test_timeout_cleans_process_group(self):
        result = await self.fixture(
            "import os,time; child=os.fork(); "
            "print(child,flush=True) if child else None; time.sleep(60)",
            timeout=1,
        )
        self.assertEqual(result["state"], "timed_out")
        child = int(self.runtime.results[result["task_id"]].output["stdout"])
        for _ in range(100):
            try:
                state = Path(f"/proc/{child}/stat").read_text().split(") ", 1)[1][0]
            except FileNotFoundError:
                break
            if state == "Z":
                break
            await asyncio.sleep(.01)
        else:
            self.fail("descendant remains live")

    async def test_escaped_descendant_has_bounded_cleanup(self):
        code = (
            "import os,time; child=os.fork(); "
            "(os.setsid(),time.sleep(60)) if child == 0 else "
            "(print(child,flush=True),os._exit(0))"
        )
        active = await self.fixture(
            "import time; time.sleep(60)", op="start", request_id="before-failure",
        )
        await asyncio.sleep(.05)
        started = time.monotonic()
        try:
            result = await self.fixture(code, timeout=1)
            self.assertEqual(result["state"], "cleanup_failed")
            self.assertLess(time.monotonic() - started, 4)
            child = int(self.runtime.results[result["task_id"]].output["stdout"])
            capabilities = await self.runtime.dispatch(request("capabilities"))
            self.assertTrue(capabilities["degraded"])
            self.assertFalse(capabilities["accepting_tasks"])
            status = await self.runtime.dispatch(request("status", task_id=result["task_id"]))
            self.assertEqual(status["state"], "cleanup_failed")
            page = await self.runtime.dispatch(request(
                "read", task_id=result["task_id"], stream="stdout", cursor=0, limit=64,
            ))
            self.assertIn(str(child), page["data"])
            with patch("mlogent_ops.server_runtime.os.killpg") as killpg:
                retry = await self.runtime.dispatch(request("cancel", task_id=result["task_id"]))
                killpg.assert_not_called()
            self.assertEqual(retry["state"], "cleanup_failed")
            listed = await self.runtime.dispatch(request("list"))
            self.assertEqual(
                {task["task_id"] for task in listed["tasks"]},
                {active["task_id"], result["task_id"]},
            )
            active_status = await self.runtime.dispatch(request("status", task_id=active["task_id"]))
            self.assertEqual(active_status["state"], "running")
            with self.assertRaisesRegex(Rejected, "degraded"):
                await self.runtime.dispatch(action("start", "after-cleanup-failure"))
            with self.assertRaisesRegex(Rejected, "degraded"):
                await self.runtime.dispatch(action("exec", "exec-after-cleanup-failure"))
            cancelled = await self.runtime.dispatch(request("cancel", task_id=active["task_id"]))
            self.assertEqual(cancelled["state"], "cancelled")
        finally:
            if "child" in locals():
                try:
                    os.kill(child, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                for _ in range(100):
                    try:
                        state = Path(f"/proc/{child}/stat").read_text().split(") ", 1)[1][0]
                    except FileNotFoundError:
                        break
                    if state == "Z":
                        break
                    await asyncio.sleep(.01)
                else:
                    self.fail("escaped descendant remains live")

    async def test_kill_error_still_cancels_cleanup_waiter(self):
        cancelled = asyncio.create_task(asyncio.Event().wait())
        done = asyncio.create_task(asyncio.Event().wait())
        try:
            with patch("mlogent_ops.server_runtime.os.killpg", side_effect=PermissionError):
                cleaned = await self.runtime._finish_cleanup(
                    SimpleNamespace(process=None),
                    SimpleNamespace(pid=1, returncode=None), done, cancelled,
                )
            await asyncio.sleep(0)
            self.assertFalse(cleaned)
            self.assertTrue(cancelled.cancelled())
        finally:
            done.cancel()
            await asyncio.gather(done, return_exceptions=True)

    async def test_running_capacity_and_cancel(self):
        code = "import time; time.sleep(60)"
        first, second = await asyncio.gather(*(
            self.fixture(code, op="start", request_id=key) for key in ("first", "second")
        ))
        with self.assertRaisesRegex(Rejected, "capacity"):
            await self.runtime.dispatch(action("start", "third"))
        bob_first, bob_second = await asyncio.gather(*(
            self.fixture(code, op="start", request_id=key, subject="issuer:bob")
            for key in ("bob-first", "bob-second")
        ))
        with self.assertRaisesRegex(Rejected, "capacity"):
            await self.runtime.dispatch(action("start", "bob-third", subject="issuer:bob"))
        await asyncio.sleep(.1)
        result = await self.runtime.dispatch(request("cancel", task_id=first["task_id"]))
        self.assertEqual(result["state"], "cancelled")
        await self.runtime.stop()
        self.assertEqual(self.runtime.results[second["task_id"]].state, "cancelled")
        self.assertEqual(self.runtime.results[bob_first["task_id"]].state, "cancelled")
        self.assertEqual(self.runtime.results[bob_second["task_id"]].state, "cancelled")

    async def test_real_diagnostic_templates(self):
        for action_name in ("uptime", "cpu", "memory", "disk", "processes", "network"):
            request_id = "real-" + action_name
            result = await self.runtime.dispatch(request(
                "exec", action=action_name, args={}, timeout=10, request_id=request_id,
            ))
            self.assertEqual(result["state"], "exited", action_name)
            self.assertEqual(result["exit_code"], 0, action_name)
            self.assertTrue(self.runtime.results[result["task_id"]].output["stdout"], action_name)

    async def test_fair_result_retention_and_replay_tombstone(self):
        with patch.object(rt, "MAX_RESULTS", 2), patch.object(rt, "MAX_RESULTS_PER_SUBJECT", 2):
            for index in range(3):
                await self.runtime.dispatch(action(request_id=f"result-{index}"))
            bob = await self.runtime.dispatch(action(request_id="bob-survives", subject="issuer:bob"))
            self.assertEqual(bob["exit_code"], 0)
            self.assertIn(bob["task_id"], self.runtime.results)
            self.assertLessEqual(len(self.runtime.results), 2)
        self.assertLessEqual(
            sum(task.subject == "issuer:alice" for task in self.runtime.results.values()),
            2,
        )
        with self.assertRaisesRegex(Rejected, "result_expired"):
            await self.runtime.dispatch(action(request_id="result-0"))
        with self.assertRaisesRegex(Rejected, "request_conflict"):
            await self.runtime.dispatch(action(request_id="result-0", timeout=2))

    async def test_replay_capacity_is_fair(self):
        with patch.object(rt, "MAX_REPLAYS_PER_SUBJECT", 2):
            await self.runtime.dispatch(action(request_id="a1"))
            await self.runtime.dispatch(action(request_id="a2"))
            with self.assertRaisesRegex(Rejected, "capacity"):
                await self.runtime.dispatch(action(request_id="a3"))
            bob = await self.runtime.dispatch(action(request_id="b1", subject="issuer:bob"))
            self.assertEqual(bob["exit_code"], 0)

    async def test_socket(self):
        if os.getuid() == 0:
            self.skipTest("requires non-root Linux runner")
        for uid in (os.getuid() + 1, os.getuid()):
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "ops.sock"
                server = asyncio.create_task(rt.serve(policy(uid), path))
                try:
                    for _ in range(200):
                        if path.is_socket():
                            break
                        await asyncio.sleep(.01)
                    reader, writer = await asyncio.open_unix_connection(path)
                    try:
                        if uid == os.getuid():
                            writer.write(json.dumps(request("capabilities")).encode() + b"\n")
                            await writer.drain()
                            reply = await asyncio.wait_for(reader.readline(), 3)
                            self.assertIn("uptime", json.loads(reply)["result"]["actions"])
                            writer.close()
                            await writer.wait_closed()
                            for payload in (b"not-json\n", b'{"v":1,"v":1}\n',
                                            b"x" * (rt.FRAME + 1) + b"\n"):
                                malformed_reader, malformed_writer = await asyncio.open_unix_connection(path)
                                malformed_writer.write(payload)
                                await malformed_writer.drain()
                                malformed = await asyncio.wait_for(malformed_reader.readline(), 3)
                                self.assertEqual(json.loads(malformed)["error"], "invalid_request")
                                malformed_writer.close()
                                await malformed_writer.wait_closed()
                        else:
                            self.assertEqual(await asyncio.wait_for(reader.readline(), 3), b"")
                    finally:
                        if not writer.is_closing():
                            writer.close()
                            await writer.wait_closed()
                finally:
                    os.kill(os.getpid(), signal.SIGTERM)
                    await server


if __name__ == "__main__":
    unittest.main(verbosity=2)
