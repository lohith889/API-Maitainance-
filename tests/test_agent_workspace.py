import pytest
from agent_case import FILES, REFERENCE, project

from driftpilot.agent.loop import Action
from driftpilot.agent.sandbox import Sandbox, Snapshot
from driftpilot.agent.workspace import Workspace


def action(tool, path="", target="", value=""):
    return Action(tool=tool, path=path, target=target, value=value)


def test_multi_file_and_discard(tmp_path):
    cfg = project(tmp_path)
    snapshot = Snapshot.read(tmp_path)
    w = Workspace(snapshot, cfg, Sandbox())
    files = ",".join(REFERENCE)
    w(action("plan", files, value="convert units and run tests"))
    for path, source in REFERENCE.items():
        with pytest.raises(ValueError):
            w(action("edit", path, value=source))
        assert "def " in w(action("read", path))
        w(action("edit", path, value=source))
    assert set(w.changes()) == set(REFERENCE)
    assert "warehouse/archive.py" not in w.patch()
    assert snapshot.current()
    w(action("discard"))
    assert not w.changes() and w.files == FILES


@pytest.mark.parametrize(
    "name",
    [
        "tests/test_schedule.py",
        "freight/../outside.py",
        "/freight/bad.py",
        "freight/test_rewrite.py",
        "outside.py",
    ],
)
def test_deny_invalid_plans(name, tmp_path):
    w = Workspace(Snapshot.read(tmp_path), project(tmp_path), Sandbox())
    with pytest.raises(ValueError):
        w(action("plan", name, value="attempt unsafe edit"))


def test_scope_and_syntax(tmp_path):
    cfg = project(tmp_path)
    w = Workspace(Snapshot.read(tmp_path), cfg, Sandbox())
    path = "freight/model.py"
    w(action("read", path))
    with pytest.raises(ValueError):
        w(action("edit", path, value="pass"))
    w(action("plan", path, value="update parser"))
    for body in ["def (", "import unknown_library", ""]:
        with pytest.raises(ValueError):
            w(action("edit", path, value=body))
    assert w.files == FILES


def test_rejected_plan_identifies_the_protected_file(tmp_path):
    cfg = project(tmp_path)
    w = Workspace(Snapshot.read(tmp_path), cfg, Sandbox())
    with pytest.raises(ValueError, match="TEST_order.py"):
        w(action("plan", "freight/model.py,freight/TEST_order.py", value="review"))
    assert not w.plan
