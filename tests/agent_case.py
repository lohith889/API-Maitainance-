"""Only FILES and observed contract evidence are visible to the agent."""

from driftpilot.config import load_config
from driftpilot.contract import Contract, ContractStore
from driftpilot.shape import infer_shape

FILES = {
    "freight/__init__.py": "",
    "warehouse/__init__.py": "",
    "freight/client.py": """def pickup():
    import httpx
    return httpx.get("https://dispatch.example/packages").json()
""",
    "freight/model.py": """from dataclasses import dataclass

@dataclass
class Parcel:
    mass_kg: float

    @classmethod
    def parse(cls, row):
        return cls(row["mass_kg"])
""",
    "freight/mapper.py": """from .model import Parcel as Box

def unload(rows):
    return [Box.parse(row).mass_kg for row in rows]
""",
    "warehouse/schedule.py": """from freight.client import pickup
from freight.mapper import unload

def load():
    return round(sum(unload(pickup())), 3)
""",
    "warehouse/archive.py": """def archived():
    import httpx
    rows = httpx.get("https://archive.example/packages").json()
    return [item["mass_kg"] for item in rows]
""",
    "tests/test_schedule.py": """import unittest
from unittest.mock import patch
from warehouse.schedule import load

class Schedule(unittest.TestCase):
    def test_load(self):
        rows = [{"mass": {"amount": 1250, "unit": "g"}}]
        with patch("warehouse.schedule.pickup", return_value=rows):
            self.assertEqual(load(), 1.25)
""",
}
REFERENCE = {
    "freight/model.py": """from dataclasses import dataclass

@dataclass
class Parcel:
    amount: float
    unit: str

    @classmethod
    def parse(cls, row):
        if "mass" not in row:
            return cls(row["mass_kg"], "kg")
        return cls(row["mass"]["amount"], row["mass"]["unit"])
""",
    "freight/mapper.py": """from .model import Parcel as Box

def unload(rows):
    items = map(Box.parse, rows)
    return [p.amount / 1000 if p.unit == "g" else p.amount for p in items]
""",
}
V1 = [{"mass_kg": 2.75}]
V2 = [{"mass": {"amount": 2750, "unit": "g"}}]


def project(root):
    for name, source in FILES.items():
        path = root / name
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(source.encode())
    path = root / "driftpilot.yaml"
    path.write_text(
        """version: 1
apis:
  freight:
    base_url: https://dispatch.example
    endpoints: [{id: list, path: /packages}]
code:
  paths: [freight, warehouse]
llm:
  provider: groq
""",
        encoding="utf8",
    )
    cfg = load_config(path)
    for kind, sample in [("baseline", V1), ("observed", V2)]:
        ContractStore(cfg.state_dir).save(
            kind,
            Contract(
                api="freight",
                endpoint_id="list",
                path="/packages",
                method="GET",
                status=200,
                shape=infer_shape(sample),
                auth={"placement": "none"},
                pagination={"style": "none"},
                sample_count=1,
                observed_at="2026-01-01T00:00:00Z",
            ),
        )
    return cfg
