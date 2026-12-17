import os

import pytest
from agent_case import FILES, REFERENCE, project

from driftpilot.agent.sandbox import Sandbox, Snapshot


def test_snapshot_rejects_links_and_ignores_env(tmp_path):
    project(tmp_path)
    (tmp_path / ".env").write_text("SECRET=hidden")
    (tmp_path / ".cache").mkdir()
    (tmp_path / ".cache/a.py").touch()
    snapshot = Snapshot.read(tmp_path)
    assert set(snapshot.files) == set(FILES)
    assert snapshot.current()
    (tmp_path / "freight/model.py").write_text("changed")
    assert not snapshot.current()
    link = tmp_path / "alias.py"
    try:
        link.symlink_to(tmp_path / "freight/model.py")
    except OSError:
        return
    with pytest.raises(ValueError):
        Snapshot.read(tmp_path)


def test_invalid_candidate_path():
    with pytest.raises(ValueError):
        Sandbox().test({"../escape.py": ""})


@pytest.mark.skipif(os.getenv("DRIFTPILOT_SANDBOX_TEST") != "1", reason="requires Bubblewrap")
def test_real_isolation(tmp_path):
    project(tmp_path)
    snapshot = Snapshot.read(tmp_path)
    box = Sandbox()
    before = box.test(snapshot.files)
    assert before.status == "failed", before
    assert "mass_kg" in before.output
    after = box.test({**FILES, **REFERENCE})
    assert after.status == "passed", after
    probe = """import unittest,os,socket
from pathlib import Path

class Policy(unittest.TestCase):
    def test_permissions(self):
        self.assertNotEqual(os.getuid(),0)
        self.assertNotIn("HOME", os.environ)
        self.assertNotIn("GROQ_API_KEY", os.environ)
        self.assertFalse(Path("/mnt").exists())
        self.assertEqual(socket.if_nameindex(), [(1,"lo")])
        with self.assertRaises(OSError):
            Path(__file__).write_text("changed")
        with self.assertRaises(OSError):
            Path("/escape").touch()
"""
    isolation = box.test({"tests/test_policy.py": probe})
    assert isolation.status == "passed", isolation
    assert box.test({"tests/test_empty.py": ""}).status != "passed"
    assert Sandbox(seconds=1).test({"tests/test_slow.py": "while True: pass"}).status == "timeout"
    assert snapshot.current()


def test_runner_never_falls_back_to_host(monkeypatch):
    import subprocess

    calls = []

    def unavailable(*args, **kwargs):
        calls.append(args)
        raise FileNotFoundError

    monkeypatch.setattr(subprocess, "run", unavailable)
    assert Sandbox().test(FILES).status == "blocked"
    assert len(calls) == 1


def test_wsl_distro_is_configurable(monkeypatch):
    import subprocess
    import sys

    from driftpilot.agent import sandbox

    assert sandbox.wsl_distro() in ("Ubuntu", sandbox.os.environ.get("DRIFTPILOT_WSL_DISTRO"))
    monkeypatch.setenv("DRIFTPILOT_WSL_DISTRO", "Ubuntu-26.04")
    assert sandbox.wsl_distro() == "Ubuntu-26.04"
    monkeypatch.setenv("DRIFTPILOT_WSL_DISTRO", "--exec rm")
    assert sandbox.wsl_distro() == "Ubuntu"
    monkeypatch.setenv("DRIFTPILOT_WSL_DISTRO", "Ubuntu-26.04")
    seen = []

    def capture(cmd, **kwargs):
        seen.append(cmd)
        raise FileNotFoundError

    monkeypatch.setattr(subprocess, "run", capture)
    monkeypatch.setattr(sys, "platform", "win32")
    assert Sandbox().test(FILES).status == "blocked"
    assert seen[0][:3] == ["wsl.exe", "-d", "Ubuntu-26.04"]
