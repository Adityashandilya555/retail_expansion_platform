"""The CI shard split (platform/conftest.py): every file in exactly one part, the parts balanced."""

import importlib.util
from pathlib import Path

_spec = importlib.util.spec_from_file_location(
    "zm_shards", Path(__file__).parents[1] / "conftest.py"
)
assert _spec and _spec.loader
shards_module = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(shards_module)


def test_each_file_runs_in_exactly_one_part_and_the_parts_are_balanced() -> None:
    seconds = {"a.py": 200, "b.py": 70, "c.py": 60, "d.py": 50, "e.py": 40, "f.py": 30}
    files = [*seconds, "new.py", "a.py"]  # one entry per test: files repeat; new.py has no time
    parts = shards_module.shards(files, seconds, 3)

    assert sorted(f for part in parts for f in part) == sorted(set(files))
    loads = [sum(seconds.get(f, 55) for f in part) for part in parts]  # 55: the median
    assert max(loads) == 200  # the longest file alone; the rest share the other two parts
    assert shards_module.shards(list(reversed(files)), seconds, 3) == parts  # same split each run
