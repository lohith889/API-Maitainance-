"""Bounded, read-only Python snapshots and a fail-closed Linux/WSL test runner."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Mapping

_SKIP = {"__pycache__", "build", "dist", "node_modules", "venv", "env"}
_LIMIT = 8_000_000


def wsl_distro() -> str:
    """The WSL distribution that hosts the runner on Windows (default ``Ubuntu``)."""
    name = os.environ.get("DRIFTPILOT_WSL_DISTRO", "").strip() or "Ubuntu"
    return name if re.fullmatch(r"[A-Za-z0-9][\w.-]{0,63}", name) else "Ubuntu"


def safe_name(name: str) -> bool:
    return bool(re.fullmatch(r"(?:[\w-]+/)*[\w-]+\.py", name, re.ASCII))


def _link(path: Path) -> bool:
    info = path.lstat()
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


@dataclass(frozen=True)
class Snapshot:
    root: Path
    files: Mapping[str, str]
    digest: str

    @classmethod
    def read(cls, root: Path) -> Snapshot:
        root = root.resolve(strict=True)
        if not root.is_dir():
            raise ValueError("Missing workspace")
        files = {}
        total = 0
        allowed = None
        if (root / ".git").exists():
            result = subprocess.run(
                [
                    "git",
                    "-c",
                    "core.fsmonitor=false",
                    "ls-files",
                    "--cached",
                    "--others",
                    "--exclude-standard",
                    "-z",
                    "--",
                    "*.py",
                ],
                cwd=root,
                capture_output=True,
                timeout=15,
                check=True,
            )
            allowed = set(result.stdout.decode().split("\0"))

        def visit(folder):
            nonlocal total
            for path in sorted(folder.iterdir()):
                if path.name.startswith(".") or path.name in _SKIP:
                    continue
                if _link(path):
                    raise ValueError("Linked paths are outside agent scope")
                if path.is_dir():
                    if not (path / "pyvenv.cfg").exists():
                        visit(path)
                    continue
                name = path.relative_to(root).as_posix()
                if path.suffix != ".py" or (allowed is not None and name not in allowed):
                    continue
                if not safe_name(name) or not path.is_file() or path.stat().st_nlink != 1:
                    raise ValueError("Unsupported source path")
                total += path.stat().st_size
                if total > _LIMIT or len(files) >= 4000:
                    raise ValueError("Source snapshot exceeds supported size")
                files[name] = path.read_bytes().decode("utf-8")

        visit(root)
        digest = hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()
        return cls(root, MappingProxyType(files), digest)

    def current(self) -> bool:
        return self.digest == Snapshot.read(self.root).digest


@dataclass(frozen=True)
class Result:
    status: str
    output: str
    count: int = 0


# A trusted launcher, run by the system interpreter. Code is passed as JSON data
# over stdin, never interpolated into a command. Only bwrap imports the candidate.
_LAUNCH = r"""
import json,pathlib,re,subprocess,sys,tempfile
files,seconds,pattern=json.load(sys.stdin)
assert re.fullmatch(r'[\w*-]+\.py',pattern)
with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
    for name,source in files.items():
        if not re.fullmatch(r'(?:[\w-]+/)*[\w-]+\.py', name, re.ASCII):
            raise ValueError("invalid snapshot")
        path=pathlib.Path(tmp,name)
        path.parent.mkdir(exist_ok=True,parents=True)
        path.write_bytes(source.encode())
    argv=[
        "/usr/bin/bwrap","--unshare-all","--die-with-parent","--new-session",
        "--clearenv","--cap-drop","ALL","--ro-bind","/usr","/usr",
        "--symlink","usr/lib","/lib","--symlink","usr/lib64","/lib64",
        "--symlink","usr/bin","/bin","--dev","/dev","--proc","/proc",
        "--size","16777216","--tmpfs","/tmp","--ro-bind",tmp,"/app",
        "--chdir","/app","--remount-ro","/",
        "/usr/bin/prlimit","--as=536870912","--nproc=64","--nofile=64",
        "--fsize=131072","--core=0","--cpu="+str(seconds+1),
        "/usr/bin/python3","-IB","-c",
        "import os,sys,unittest; assert os.getuid()!=0; sys.path.insert(0,'/app'); "
        "suite=unittest.defaultTestLoader.discover('tests',sys.argv[1]); "
        "r=unittest.TextTestRunner(verbosity=2).run(suite); "
        "sys.exit(0 if r.wasSuccessful() and r.testsRun and not r.skipped else 1)", pattern]
    with tempfile.TemporaryFile() as log:
        try:
            p=subprocess.run(argv,stdin=subprocess.DEVNULL,stdout=log,stderr=log,timeout=seconds)
        except subprocess.TimeoutExpired:
            print(json.dumps(["timeout","Time limit exceeded",0]))
        else:
            log.seek(0)
            out=log.read(131072).decode(errors="replace")
            count=re.search(r"^Ran (\d+) tests? in ",out,re.M)
            n=int(count[1]) if count else 0
            status="blocked"
            if n and p.returncode==0 and out.strip().endswith("OK"):
                status="passed"
            elif n and p.returncode==1 and "FAILED (" in out and "_FailedTest" not in out:
                status="failed"
            print(json.dumps([status,out[-3000:],n]))
"""


class Sandbox:
    def __init__(self, seconds: int = 30):
        self.seconds = max(1, min(120, seconds))

    def test(self, files: Mapping[str, str], pattern: str = "test*.py") -> Result:
        if not all(safe_name(name) for name in files) or not re.fullmatch(r"[\w*-]+\.py", pattern):
            raise ValueError("Invalid sandbox path")
        cmd = ["/usr/bin/python3", "-I", "-c", _LAUNCH]
        if sys.platform == "win32":
            cmd = ["wsl.exe", "-d", wsl_distro(), "--cd", "/", "--exec", *cmd]
        try:
            proc = subprocess.run(
                cmd,
                cwd=Path(sys.executable).parent,
                input=json.dumps([dict(files), self.seconds, pattern]).encode(),
                capture_output=True,
                timeout=self.seconds + 20,
            )
            if not proc.returncode:
                return Result(*json.loads(proc.stdout))
        except (OSError, ValueError, subprocess.TimeoutExpired):
            pass
        return Result("blocked", "Isolated runner unavailable. Requires Linux Bubblewrap.")
