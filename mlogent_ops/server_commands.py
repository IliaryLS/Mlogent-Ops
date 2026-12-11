"""Linux-only, read-only host diagnostics policy."""

import re

# Fixed executables and flags are reviewed in source. Configuration only enables
# these templates and supplies exact unit names.
COMMANDS = {
    "uptime": ("/usr/bin/uptime",),
    "cpu": ("/usr/bin/lscpu",),
    "memory": ("/usr/bin/free", "-b"),
    "disk": ("/usr/bin/df", "-P", "-l"),
    "processes": ("/usr/bin/ps", "-eo", "pid,ppid,stat,pcpu,pmem,comm"),
    "network": ("/usr/bin/ss", "-H", "-lntu"),
    "service_status": (
        "/usr/bin/systemctl", "--no-pager", "show",
        "--property=Id,LoadState,ActiveState,SubState,Result,MainPID", "--",
    ),
    "service_logs": (
        "/usr/bin/journalctl", "--no-pager", "--quiet", "--lines=100",
        "--output=short-iso", "--unit",
    ),
}
UNIT_ACTIONS = {"service_status", "service_logs"}
MAX_SUBJECTS = 64
MAX_UNITS_PER_ACTION = 64
UNIT = re.compile(r"[a-zA-Z0-9_][a-zA-Z0-9_.@-]{0,127}\.service")
IDENTIFIER = re.compile(r"[a-zA-Z0-9_:@.-]{1,128}")
REDACTIONS = (
    re.compile(rb"(?i)(?:bearer\s+|(?:password|passwd|token|secret|api[_-]?key)\s*[:=]\s*)[^\r\n]+"),
    re.compile(rb"(?i)(?:https?://)[^/\s@]+@"),
    re.compile(rb"-----BEGIN [^\r\n]*PRIVATE KEY-----[\s\S]*?(?:-----END [^\r\n]*PRIVATE KEY-----|\Z)"),
)


class Rejected(Exception):
    """A public, fixed protocol error code."""


class Policy:
    def __init__(self, config):
        if set(config) != {"gateway_uid", "subjects", "status_units", "log_units"}:
            raise ValueError("invalid configuration keys")
        self.gateway_uid = config["gateway_uid"]
        if type(self.gateway_uid) is not int or not 0 < self.gateway_uid < 2**32 - 1:
            raise ValueError("gateway_uid must be a non-root Linux UID")
        self.subjects = config["subjects"]
        if not isinstance(self.subjects, dict) or len(self.subjects) > MAX_SUBJECTS:
            raise ValueError("subjects must be an object")
        for subject, actions in self.subjects.items():
            if (not IDENTIFIER.fullmatch(subject) or not isinstance(actions, list)
                    or any(not isinstance(action, str) or action not in COMMANDS for action in actions)):
                raise ValueError("invalid subject or action grant")
        self.units = {"service_status": config["status_units"], "service_logs": config["log_units"]}
        for units in self.units.values():
            if (not isinstance(units, list) or len(units) > MAX_UNITS_PER_ACTION
                    or any(not isinstance(unit, str) or not UNIT.fullmatch(unit) for unit in units)
                    or len(set(units)) != len(units)):
                raise ValueError("invalid configured service unit")

    def capabilities(self, subject):
        return {
            action: {"units": self.units[action]} if action in UNIT_ACTIONS else {}
            for action in self.subjects[subject]
            if action not in UNIT_ACTIONS or self.units[action]
        }

    def argv(self, subject, action, args):
        if not isinstance(action, str) or action not in self.capabilities(subject):
            raise Rejected("action_denied")
        if not isinstance(args, dict):
            raise Rejected("invalid_arguments")
        if action in UNIT_ACTIONS:
            if set(args) != {"unit"} or args["unit"] not in self.units[action]:
                raise Rejected("invalid_arguments")
            return (*COMMANDS[action], args["unit"])
        if args:
            raise Rejected("invalid_arguments")
        return COMMANDS[action]


def redact(data):
    # Apply to the complete retained prefix, before any pagination.
    for pattern in REDACTIONS:
        data = pattern.sub(b"[REDACTED]", data)
    return re.sub(rb"[\x00-\x08\x0b-\x1f\x7f]", b"?", data)
