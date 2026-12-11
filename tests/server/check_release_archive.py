"""Verify that the built archive contains the runtime and matches its checksum."""

import hashlib
from pathlib import Path
import subprocess
import sys
import zipfile

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from mlogent_ops import __version__


def main():
    release = ROOT / "dist" / ("v" + __version__)
    archive = release / f"mlogent-ops-{__version__}.zip"
    sums = release / "SHA256SUMS.txt"
    expected = (
        "mlogent_ops/server_commands.py",
        "mlogent_ops/server_runtime.py",
        "deploy/mlogent-server-runtime.service",
        "deploy/mlogent-server-runtime-cgroup-v1.conf",
        "deploy/mlogent-ops-cgroup-v1-memsw.py",
        "deploy/server-runtime.example.json",
        "docs/server-runtime.md",
    )
    if not archive.is_file() or not sums.is_file():
        raise SystemExit(f"missing release archive or checksum in {release}")
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    if sums.read_text(encoding="utf-8").split()[0] != digest:
        raise SystemExit("release archive SHA256 does not match SHA256SUMS.txt")
    with zipfile.ZipFile(archive) as package:
        if package.testzip() is not None:
            raise SystemExit("release archive integrity check failed")
        absent = sorted(set(expected) - set(package.namelist()))
        if absent:
            raise SystemExit("release archive is missing: " + ", ".join(absent))
        reviewed = (
            "deploy/mlogent-server-runtime-cgroup-v1.conf",
            "deploy/mlogent-ops-cgroup-v1-memsw.py",
        )
        mismatched = []
        for name in reviewed:
            source = subprocess.check_output(["git", "show", f"HEAD:{name}"], cwd=ROOT)
            if package.read(name) != source:
                mismatched.append(name)
    if mismatched:
        raise SystemExit("release archive bytes differ from reviewed HEAD: " + ", ".join(mismatched))
    print(f"Verified {archive.name} for version {__version__}")


if __name__ == "__main__":
    main()
