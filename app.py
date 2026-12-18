"""Curator tools that reshape mikro kinds: promote a feature to a part kind, fold a part kind back.

Both plan first and change nothing unless ``dry_run`` is off; both are resumable (see curation.py).
"""

from arkitekt import App, Task, run
from mikro import Mikro
from mikro.api.schema import EntityKind

import curation

# The version of the app. A release is the commit tagged with it (v1.2.3).
__version__ = "0.1.2"

app = App(
    "mikro-curation",
    __version__,
    description="Reshapes mikro kinds for curators: promote a feature to its own part kind, or fold a part kind back into a feature.",
    author="jhnnsrs",
)


@app.action(
    name="Promote a feature to a part kind",
    description=(
        "Turn a feature of a kind (a Neuron's `ais`) into a kind of its own (AIS): its sub-features "
        "move onto the new kind, each entity gets a part, and the links naming the feature move "
        "onto that part, keeping their ids. Dry run by default: returns the plan."
    ),
    collections=["curation"],
)
def promote_feature(
    mikro: Mikro, task: Task, kind: EntityKind, feature: str, into_kind_key: str, dry_run: bool = True
) -> str:
    """`feature` of `kind` becomes the kind `into_kind_key` (made as a STRUCTURE if missing)."""
    shape = mikro.kind_shape(kind.id)
    plan, work = curation.plan_promote(mikro, shape, feature, into_kind_key)
    if dry_run or plan.blockers or not work:
        return plan.render(applied=False)
    curation.apply_promote(mikro, work, into_kind_key, task.log)
    return plan.render(applied=True)


@app.action(
    name="Fold a part kind into a feature",
    description=(
        "Turn a kind whose entities are all parts of one kind (AIS of Neuron) back into a feature "
        "of that kind: its features become sub-features, its links move onto the wholes, and its "
        "entities are trashed (restorable until purged). Dry run by default: returns the plan."
    ),
    collections=["curation"],
)
def fold_kind(mikro: Mikro, task: Task, kind: EntityKind, into_feature: str, dry_run: bool = True) -> str:
    """`kind` becomes the feature `into_feature` of the kind its entities are parts of."""
    shape = mikro.kind_shape(kind.id)
    plan, work = curation.plan_fold(mikro, shape, into_feature)
    if dry_run or plan.blockers or not work:
        return plan.render(applied=False)
    curation.apply_fold(mikro, work, into_feature, task.log)
    return plan.render(applied=True)


if __name__ == "__main__":
    run(app)
