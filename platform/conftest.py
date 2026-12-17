"""CI shards: `PYTEST_SHARD=k/n` runs the k-th of n parts of the selected tests (zm-integration).

Whole test files are packed, longest first, onto the part with the least time so far, by their
seconds in `tests/shard-seconds.json` (from the `-v` log of CI run 50010661215); a file not
listed there counts as the median. Every run with the same files and seconds splits them the same
way, so the n parts cover every test once.
"""

import json
import os
import statistics
from pathlib import Path

import pytest

SECONDS = Path(__file__).parent / "tests" / "shard-seconds.json"


def shards(files: list[str], seconds: dict[str, float], n: int) -> list[set[str]]:
    """The files of each of the n parts."""
    unknown = statistics.median(seconds.values()) if seconds else 1.0
    load = [0.0] * n
    parts: list[set[str]] = [set() for _ in range(n)]
    for file in sorted(set(files), key=lambda f: (-seconds.get(f, unknown), f)):
        part = load.index(min(load))
        load[part] += seconds.get(file, unknown)
        parts[part].add(file)
    return parts


@pytest.hookimpl(trylast=True)  # after `-m` has deselected, so only the run's own files are packed
def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    shard = os.environ.get("PYTEST_SHARD")
    if not shard:
        return
    k, n = (int(x) for x in shard.split("/"))
    if not 1 <= k <= n:
        raise pytest.UsageError(f"PYTEST_SHARD={shard}: expected k/n with 1 <= k <= n")
    # ponytail: seconds from one CI run's log; a part drifts slow as files change, refresh them then
    mine = shards(
        [item.nodeid.split("::")[0] for item in items], json.loads(SECONDS.read_text()), n
    )[k - 1]
    config.hook.pytest_deselected(items=[i for i in items if i.nodeid.split("::")[0] not in mine])
    items[:] = [i for i in items if i.nodeid.split("::")[0] in mine]
