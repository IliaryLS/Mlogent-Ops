"""Version 1 local JSON RPC for bounded Linux diagnostics."""

import argparse
import asyncio
from collections import OrderedDict
from dataclasses import dataclass, field
import json
import logging
import os
from pathlib import Path
import signal
import socket
import struct
import sys
import time
import uuid

from .server_commands import IDENTIFIER, MAX_SUBJECTS, Policy, Rejected, redact

FRAME = 8192
OUTPUT = 32768  # per stream
PAGE = 4096
RESULT_RETENTION = 300
REPLAY_RETENTION = 900
MAX_RESULTS = 128
MAX_RESULTS_PER_SUBJECT = 32
MAX_REPLAYS = 256
MAX_REPLAYS_PER_SUBJECT = 64
MAX_RUNNING = 4
MAX_PER_SUBJECT = 2
MAX_CLIENTS = 16
CLEANUP_GRACE = 1.0
SHUTDOWN_GRACE = 5.0
STREAMS = ("stdout", "stderr")
COMMON = {"v", "op", "subject", "scope"}
FIELDS = {
    "ops_exec": {"action", "args", "timeout", "request_id"},
    "ops_start": {"action", "args", "timeout", "request_id"},
    "ops_status": {"task_id"},
    "ops_read": {"task_id", "stream", "cursor", "limit"},
    "ops_cancel": {"task_id"},
    "ops_list": set(),
    "ops_capabilities": set(),
}
ENV = {"PATH": "/usr/bin:/bin", "LANG": "C", "LC_ALL": "C", "HOME": "/nonexistent"}
LOG = logging.getLogger("mlogent-ops")


def integer(value, low, high):
    if type(value) is not int or not low <= value <= high:
        raise Rejected("invalid_arguments")
    return value


def audit(**fields):
    LOG.info("%s", json.dumps(fields, separators=(",", ":")))


@dataclass
class Task:
    id: str
    subject: str
    request_id: str
    action: str
    argv: tuple
    timeout: int
    created: float = field(default_factory=time.time)
    expires: float = float("inf")
    state: str = "running"
    exit_code: int | None = None
    output: dict = field(default_factory=lambda: dict.fromkeys(STREAMS, ""))
    truncated: dict = field(default_factory=lambda: dict.fromkeys(STREAMS, False))
    process: object | None = None
    cancel: asyncio.Event = field(default_factory=asyncio.Event)
    worker: asyncio.Task | None = None

    def snapshot(self):
        return {
            "task_id": self.id, "action": self.action, "state": self.state,
            "created_at": self.created, "exit_code": self.exit_code,
            "truncated": self.truncated.copy(),
        }


@dataclass(frozen=True)
class Replay:
    action: str
    argv: tuple
    timeout: int
    task_id: str
    expires: float


class Runtime:
    def __init__(self, policy):
        self.policy = policy
        self.running = {}
        self.results = OrderedDict()
        self.requests = {}
        self.cleanup_tasks = set()
        self.stopping = False
        self.degraded = False

    def prune(self):
        now = time.monotonic()
        for task_id, task in list(self.results.items()):
            if task.expires <= now:
                self._drop_result(task_id)
        for key, replay in list(self.requests.items()):
            if replay.expires <= now:
                del self.requests[key]

    def _drop_result(self, task_id):
        task = self.results.pop(task_id)
        task.output = dict.fromkeys(STREAMS, "")

    def _retain_result(self, task):
        self.running.pop(task.id, None)
        task.expires = time.monotonic() + RESULT_RETENTION
        self.results[task.id] = task
        while sum(item.subject == task.subject for item in self.results.values()) > MAX_RESULTS_PER_SUBJECT:
            oldest = next(key for key, item in self.results.items() if item.subject == task.subject)
            self._drop_result(oldest)
        while len(self.results) > MAX_RESULTS:
            self._drop_result(next(iter(self.results)))

    async def _finish_cleanup(self, task, proc, done, cancelled):
        kill_failed = False
        collection_failed = False
        if done.done():
            try:
                await done
            except Exception:
                collection_failed = True
            else:
                task.process = None
                cancelled.cancel()
                return True
        try:
            # The process-group ID is the session leader's PID. Once asyncio
            # has reaped that leader, the numeric ID can be reused, so never
            # signal the group after observing that the leader has exited.
            if proc.returncode is not None:
                kill_failed = True
            else:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                except OSError:
                    kill_failed = True
        finally:
            cancelled.cancel()
        if kill_failed:
            for pipe in (1, 2):
                transports = getattr(proc, "_transport", None)
                transport = transports.get_pipe_transport(pipe) if transports else None
                if transport is not None:
                    transport.close()
            if not done.done():
                done.cancel()
                self.cleanup_tasks.add(done)
                done.add_done_callback(self.cleanup_tasks.discard)
            return False
        ready, _ = await asyncio.wait({done}, timeout=CLEANUP_GRACE)
        if done in ready:
            try:
                await done
            except Exception:
                collection_failed = True
            task.process = None
            return not collection_failed
        for pipe in (1, 2):
            transport = proc._transport.get_pipe_transport(pipe)
            if transport is not None:
                transport.close()
        done.cancel()
        self.cleanup_tasks.add(done)
        done.add_done_callback(self.cleanup_tasks.discard)
        return False

    async def execute(self, task):
        state = "launch_failed"
        proc = None
        retained = {name: bytearray() for name in STREAMS}

        async def drain(name):
            reader = getattr(proc, name)
            buffer = retained[name]
            while chunk := await reader.read(8192):
                left = OUTPUT - len(buffer)
                buffer.extend(chunk[:left])
                if len(chunk) > left:
                    task.truncated[name] = True

        async def collect():
            await asyncio.gather(*(drain(name) for name in STREAMS), proc.wait())

        try:
            if task.cancel.is_set():
                state = "cancelled"
                return
            proc = await asyncio.create_subprocess_exec(
                *task.argv, cwd="/", env=ENV, start_new_session=True,
                stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            task.process = proc
            done = asyncio.create_task(collect())
            cancelled = asyncio.create_task(task.cancel.wait())
            try:
                ready, _ = await asyncio.wait(
                    {done, cancelled}, timeout=task.timeout,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if done in ready:
                    try:
                        await done
                        state = "exited"
                        task.process = None
                    except Exception:
                        if proc.returncode is None:
                            await self._finish_cleanup(task, proc, done, cancelled)
                        state = "cleanup_failed"
                elif cancelled in ready:
                    state = "cancelled"
                else:
                    state = "timed_out"
                if state in ("cancelled", "timed_out"):
                    # Only signal a live leader's group. If its leader has already
                    # exited while descendants retain pipes, fail closed and let
                    # the service cgroup remain the administrator's cleanup boundary.
                    try:
                        cleaned = await self._finish_cleanup(task, proc, done, cancelled)
                    except asyncio.CancelledError:
                        state = "cleanup_failed"
                        raise
                    if not cleaned:
                        state = "cleanup_failed"
                if state == "exited":
                    task.exit_code = proc.returncode
            finally:
                # Consume the event waiter on every lifecycle path. Normal exit
                # skips process cleanup, but must not leave this task pending.
                if not cancelled.done():
                    cancelled.cancel()
                await asyncio.gather(cancelled, return_exceptions=True)
        except OSError:
            state = "launch_failed"
        finally:
            for name, data in retained.items():
                clean = redact(bytes(data)).decode("utf-8", "replace")
                task.truncated[name] |= len(clean) > OUTPUT
                task.output[name] = clean[:OUTPUT]
            task.state = state
            if state == "cleanup_failed":
                self.degraded = True
            self._retain_result(task)
            audit(event="finished", subject=task.subject, action=task.action,
                  task_id=task.id, state=state, exit_code=task.exit_code)
            task.worker = None

    def start(self, subject, request):
        if self.degraded:
            raise Rejected("degraded")
        action = request["action"]
        argv = self.policy.argv(subject, action, request["args"])
        timeout = integer(request["timeout"], 1, 30)
        request_id = request["request_id"]
        if not isinstance(request_id, str) or not IDENTIFIER.fullmatch(request_id):
            raise Rejected("invalid_arguments")
        key = (subject, request_id)
        if previous := self.requests.get(key):
            if (previous.action, previous.argv, previous.timeout) != (action, argv, timeout):
                raise Rejected("request_conflict")
            previous_task = self.running.get(previous.task_id) or self.results.get(previous.task_id)
            if previous_task is None:
                raise Rejected("result_expired")
            return previous_task
        running = list(self.running.values())
        subject_replays = sum(owner == subject for owner, _ in self.requests)
        subject_replay_limit = min(
            MAX_REPLAYS_PER_SUBJECT,
            MAX_REPLAYS // len(self.policy.subjects),
        )
        if (len(running) >= MAX_RUNNING
                or sum(task.subject == subject for task in running) >= MAX_PER_SUBJECT
                or len(self.requests) >= MAX_REPLAYS
                or subject_replays >= subject_replay_limit):
            raise Rejected("capacity")
        task = Task(uuid.uuid4().hex, subject, request_id, action, argv, timeout)
        self.running[task.id] = task
        self.requests[key] = Replay(action, argv, timeout, task.id,
                                    time.monotonic() + REPLAY_RETENTION)
        task.worker = asyncio.create_task(self.execute(task))
        audit(event="started", subject=subject, action=action, task_id=task.id)
        return task

    async def dispatch(self, request):
        if self.stopping:
            raise Rejected("unavailable")
        if not isinstance(request, dict) or type(request.get("v")) is not int or request["v"] != 1:
            raise Rejected("unsupported_version")
        op, subject = request.get("op"), request.get("subject")
        if (request.get("scope") != "ops:diagnostics"
                or not isinstance(subject, str) or subject not in self.policy.subjects):
            raise Rejected("forbidden")
        if not isinstance(op, str) or op not in FIELDS or set(request) != COMMON | FIELDS[op]:
            raise Rejected("invalid_arguments")
        self.prune()
        if op == "ops_capabilities":
            return {"actions": self.policy.capabilities(subject), "max_timeout": 30,
                    "result_retention_seconds": RESULT_RETENTION,
                    "request_deduplication_seconds": REPLAY_RETENTION,
                    "degraded": self.degraded, "accepting_tasks": not self.degraded}
        if op == "ops_list":
            tasks = [task for task in (*self.running.values(), *self.results.values())
                     if task.subject == subject]
            return {"tasks": [task.snapshot() for task in tasks]}
        if op in ("ops_exec", "ops_start"):
            task = self.start(subject, request)
            if op == "ops_exec" and task.worker is not None:
                await asyncio.shield(task.worker)
            return task.snapshot()
        task_id = request["task_id"]
        task = (self.running.get(task_id) or self.results.get(task_id)) if isinstance(task_id, str) else None
        if task is None or task.subject != subject:
            raise Rejected("task_not_found")
        if op == "ops_cancel":
            if task.state == "running":
                task.cancel.set()
                if task.worker is not None:
                    await asyncio.shield(task.worker)
        if op == "ops_read":
            stream = request["stream"]
            if stream not in STREAMS:
                raise Rejected("invalid_arguments")
            cursor = integer(request["cursor"], 0, OUTPUT)
            limit = integer(request["limit"], 1, PAGE)
            value = task.output[stream]
            if cursor > len(value):
                raise Rejected("invalid_cursor")
            page = value[cursor:cursor + limit]
            next_cursor = cursor + len(page)
            return {"data": page, "next_cursor": next_cursor, "untrusted": True,
                    "eof": task.state != "running" and next_cursor == len(value),
                    "truncated": task.truncated[stream]}
        return task.snapshot()

    async def stop(self):
        self.stopping = True
        tasks = list(self.running.values())
        for task in tasks:
            task.cancel.set()
        workers = {task.worker for task in tasks if task.worker is not None}
        if workers:
            _, pending = await asyncio.wait(workers, timeout=SHUTDOWN_GRACE)
            for task in tasks:
                if task.worker in pending:
                    task.state = "cleanup_failed"
                    self.degraded = True
                    audit(event="shutdown_cleanup_deadline", subject=task.subject,
                          action=task.action, task_id=task.id)


def unique_object(pairs):
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError("duplicate JSON key")
    return value


async def serve(policy, path):
    runtime = Runtime(policy)
    clients = set()
    stopped = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stopped.set)

    async def client(reader, writer):
        connection = asyncio.current_task()
        request = None
        decision = "invalid_request"
        response = None
        admitted = False
        try:
            peer = writer.get_extra_info("socket")
            _, uid, _ = struct.unpack("3i", peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
            if uid != policy.gateway_uid:
                raise Rejected("forbidden")
            if len(clients) >= MAX_CLIENTS:
                raise Rejected("capacity")
            clients.add(connection)
            admitted = True
            try:
                line = await asyncio.wait_for(reader.readuntil(b"\n"), 2)
                if len(line) > FRAME:
                    raise ValueError("frame too large")
                request = json.loads(line.decode("utf-8"), object_pairs_hook=unique_object)
            except (ValueError, RecursionError, TimeoutError, asyncio.TimeoutError,
                    asyncio.IncompleteReadError, asyncio.LimitOverrunError):
                raise Rejected("invalid_request") from None
            result = await runtime.dispatch(request)
            response = {"v": 1, "ok": True, "result": result}
            decision = "allowed"
        except Rejected as exc:
            decision = str(exc)
            response = {"v": 1, "ok": False, "error": decision}
        finally:
            # Log only configured subjects, known operations and generated IDs.
            fields = request if isinstance(request, dict) else {}
            subject = fields.get("subject")
            op = fields.get("op")
            audit(event="request", decision=decision,
                  subject=subject if isinstance(subject, str) and subject in policy.subjects else None,
                  op=op if isinstance(op, str) and op in FIELDS else None)
            try:
                if admitted and response is not None:
                    writer.write(json.dumps(response).encode("ascii") + b"\n")
                    await asyncio.wait_for(writer.drain(), 2)
            except (ConnectionError, asyncio.TimeoutError):
                pass
            finally:
                writer.close()
                clients.discard(connection)

    # The systemd-created directory is writable only by the service identity.
    # A previous socket is removed by systemd with RuntimeDirectory cleanup.
    server = await asyncio.start_unix_server(client, path=path, limit=FRAME, backlog=MAX_CLIENTS,
                                             start_serving=False)
    try:
        os.chmod(path, 0o660)
        await server.start_serving()
        while not stopped.is_set():
            try:
                await asyncio.wait_for(stopped.wait(), 30)
            except asyncio.TimeoutError:
                runtime.prune()
    finally:
        server.close()
        await server.wait_closed()
        await runtime.stop()
        if clients:
            connections = list(clients)
            for connection in connections:
                connection.cancel()
            await asyncio.wait(connections, timeout=1.0)
        path.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--socket", required=True, type=Path)
    args = parser.parse_args()
    if sys.platform != "linux" or os.getuid() == 0 or os.geteuid() == 0:
        parser.error("requires a non-root Linux service identity")
    policy = Policy(json.loads(args.config.read_text(encoding="utf-8"), object_pairs_hook=unique_object))
    if policy.gateway_uid == os.getuid():
        parser.error("gateway and runtime require distinct identities")
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    asyncio.run(serve(policy, args.socket))


if __name__ == "__main__":
    main()
