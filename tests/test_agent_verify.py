import os

import pytest
from agent_case import FILES, REFERENCE, project

from driftpilot.agent.sandbox import Result, Sandbox, Snapshot
from driftpilot.agent.verify import verify
from driftpilot.agent.workspace import Workspace

ORACLE = """import unittest
from unittest.mock import patch
from warehouse.schedule import load

class Business(unittest.TestCase):
    def test_legacy(self):
        with patch("warehouse.schedule.pickup",return_value=[{"mass_kg":7}]):
            self.assertEqual(load(),7)

    def test_mixed(self):
        rows = [{"mass":{"amount": 615,"unit":"g"}},{"mass":{"amount":3,"unit":"kg"}}]
        with patch("warehouse.schedule.pickup",return_value=rows):
            self.assertEqual(load(),3.615)

    def test_empty(self):
        with patch("warehouse.schedule.pickup",return_value=[]):
            self.assertEqual(load(),0)
"""


class Runner:
    def __init__(self, *results):
        self.results = iter(results)

    def test(self, files, *args):
        return Result(next(self.results), "", 3)


def test_missing_proof_is_not_verified(tmp_path):
    cfg = project(tmp_path)
    w = Workspace(Snapshot.read(tmp_path), cfg, Runner("passed"))
    w.files.update(REFERENCE)
    assert not verify(w, Result("failed", "", 3), None).ok
    w.box = Runner("passed", "passed", "passed")
    assert not verify(w, Result("passed", "", 3), ORACLE).ok
    (tmp_path / "freight/client.py").write_text("other edit")
    assert not verify(w, Result("failed", "", 3), ORACLE).ok


@pytest.mark.skipif(os.getenv("DRIFTPILOT_SANDBOX_TEST") != "1", reason="requires Bubblewrap")
def test_independent_assertions(tmp_path):
    cfg = project(tmp_path)
    w = Workspace(Snapshot.read(tmp_path), cfg, Sandbox())
    before = w.box.test(FILES)
    w.files.update(REFERENCE)
    assert verify(w, before, ORACLE).ok
    w.files["freight/mapper.py"] = "def unload(rows): return [1.25]"
    assert w.box.test(w.files).status == "passed"
    assert not verify(w, before, ORACLE).ok
