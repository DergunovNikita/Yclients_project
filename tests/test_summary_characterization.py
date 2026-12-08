"""`fetch_summary` keeps the keys of its answer, and their order, whatever way its code is organised.

The Overview reads the answer by key and money redaction removes keys by explicit lists, so a key that moved,
vanished or appeared (a money field, above all) is a behaviour change even when every number is right. The values
are pinned elsewhere (hundreds of direct calls); this pins the shape: the key tree of the answer, order included,
for the scopes the Overview asks about, over the world of `plan_fact_world`.

Regenerate the files only for an intended change of the answer's shape:
`PLAN_FACT_SNAPSHOT_UPDATE=1 pytest tests/test_summary_characterization.py`.
"""
from typing import Any

import pytest

from plan_fact_world import SUMMARY_SCENARIOS, differences_from_snapshot, run_summary, seed_world


def key_tree(value: Any) -> Any:
    """The keys of every nested dictionary in order; lists are one entry per element, scalars are `None`."""
    if isinstance(value, dict):
        return {key: key_tree(item) for key, item in value.items()}
    if isinstance(value, list):
        return [key_tree(item) for item in value]
    return None


@pytest.mark.asyncio
@pytest.mark.parametrize('name', sorted(SUMMARY_SCENARIOS))
async def test_the_summary_keeps_its_keys_and_their_order(async_session, name):
    """Catches a summary key that was added, dropped or renamed, or a block whose keys changed order."""
    await seed_world(async_session)
    actual = key_tree(await run_summary(async_session, name))

    assert differences_from_snapshot(f'summary_keys_{name}.json', actual) == []
