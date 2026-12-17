from agent_case import project

from driftpilot.agent.index import Index
from driftpilot.agent.sandbox import Snapshot


def test_follow_aliases_and_filter_same_path(tmp_path):
    project(tmp_path)
    graph = Index(Snapshot.read(tmp_path).files)
    assert "freight/model.py" in graph.dependencies["freight/mapper.py"]
    assert "warehouse/schedule.py" in graph.related("freight/model.py")
    assert "tests/test_schedule.py" in graph.related("freight/client.py")
    assert "warehouse/archive.py" not in graph.related("freight/client.py")
    assert graph.targets("https://dispatch.example", "GET", "/packages") == ["freight/client.py"]
    assert graph.targets("https://archive.example", "GET", "/packages") == ["warehouse/archive.py"]
    assert "freight/model.py" in str(graph.search("mass_kg"))
    assert graph.references("Parcel")["freight/mapper.py"]


def test_unknown_async_and_reexports():
    files = {
        "src/a.py": "from .b import lookup as find",
        "src/b.py": 'async def lookup(c): return await c.get("/packages")',
        "src/c.py": "from a import find",
        "src/d.py": "invalid (",
        "src/e.py": "async def f(c, url): return await c.get(url)",
    }
    graph = Index(files)
    assert "src/c.py" in graph.related("src/b.py")
    assert "src/d.py" in graph.unparsed
    assert graph.uncertain == {"src/b.py", "src/e.py"}
    assert graph.targets("https://dispatch.example", "GET", "/packages") == []
