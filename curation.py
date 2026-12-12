"""Reshape a mikro kind: promote a feature to a part kind, or fold a part kind back into a feature.

Each reshape is a plan computed from the server's current state, then applied step by step
through ordinary mutations. Nothing spans calls in one transaction, so every step is written
to be skipped once done: re-running a reshape after a crash finishes it.
"""

from collections import defaultdict
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, TypeVar

from mikro.api.schema import (
    ClassMentionFilter,
    ClassMentionLink,
    CuratedEntity,
    DescriptorConstraintInput,
    EntityFilter,
    EntityKindFilter,
    FeatureCardinality,
    FeatureConditionInput,
    FeatureLinkableInput,
    FeatureWhenInput,
    InstanceMentionFilter,
    KindCategory,
    KindFeature,
    KindFeatureInput,
    KindShape,
    MentionLink,
    MikroApi,
    OffsetPaginationInput,
    PartOfInput,
    RuleMode,
    StrFilterLookup,
)
from rath.scalars import ID

GENERAL = "general"
PAGE = 100
T = TypeVar("T")


def pages(fetch: Callable[[OffsetPaginationInput], Sequence[T]]) -> list[T]:
    """Every row of a paginated list."""
    rows: list[T] = []
    while True:
        page = fetch(OffsetPaginationInput(offset=len(rows), limit=PAGE))
        rows.extend(page)
        if len(page) < PAGE:
            return rows


def under(key: str, root: str) -> bool:
    return key == root or key.startswith(root + ".")


def strip(key: str, root: str) -> str:
    """`ais` → `general`, `ais.start` → `start`."""
    return GENERAL if key == root else key[len(root) + 1 :]


def prefix(key: str, root: str) -> str:
    """`general` → `ais`, `start` → `ais.start`."""
    return root if key == GENERAL else f"{root}.{key}"


def declaration(f: KindFeature, key: str | None = None, cardinality: str | None = None) -> dict[str, Any]:
    """A served feature as a declaration (plain data, comparable), under another key if given."""
    return {
        "key": key or f.key,
        "label": f.label,
        "description": f.description,
        "cardinality": cardinality or str(f.cardinality.value),
        "linkables": [
            {
                "identifier": linkable.identifier,
                "requires": [
                    {"key": r.key, "operator": str(r.operator.value), "value": r.value} for r in linkable.requires
                ],
            }
            for linkable in f.linkables
        ],
        "symbol": f.symbol.source if f.symbol else None,
        "when": when_of(f),
    }


def when_of(f: KindFeature) -> dict[str, Any] | None:
    """A feature's own `when` as plain data: ids, comparable across kinds."""
    if f.when is None:
        return None
    return {
        "mode": str(f.when.mode.value),
        "conditions": [
            {
                "protocol": c.protocol.id if c.protocol else None,
                "kinds": sorted(str(k.id) for k in c.applied_kinds),
            }
            for c in f.when.conditions
        ],
    }


def effective_when(kind: KindShape, key: str) -> dict[str, Any] | None:
    """The `when` that holds for ``key`` on the server: its own, else its nearest parent's (`ais.start` follows `ais`)."""
    by_key = {f.key: f for f in kind.features}
    while key:
        found = by_key.get(key)
        if found is not None and found.when is not None:
            return when_of(found)
        key = key.rpartition(".")[0]
    return None


def as_input(d: dict[str, Any]) -> KindFeatureInput:
    return KindFeatureInput(
        key=d["key"],
        label=d["label"],
        description=d["description"],
        cardinality=FeatureCardinality(d["cardinality"]),
        linkables=tuple(
            FeatureLinkableInput(
                identifier=linkable["identifier"],
                requires=tuple(DescriptorConstraintInput(**r) for r in linkable["requires"]),
            )
            for linkable in d["linkables"]
        ),
        symbol=d["symbol"],
        when=(
            FeatureWhenInput(
                mode=RuleMode(d["when"]["mode"]),
                conditions=tuple(
                    FeatureConditionInput(protocol=c["protocol"], applied_kinds=tuple(c["kinds"]))
                    for c in d["when"]["conditions"]
                ),
            )
            if d.get("when")
            else None
        ),
    )


def merge(
    held: Sequence[dict[str, Any]], ours: Sequence[dict[str, Any]], kind_key: str
) -> tuple[list[dict[str, Any]], list[str]]:
    """``held`` with ``ours`` added; a key held with another declaration is a conflict, an identical one is done."""
    by_key = {d["key"]: d for d in held}
    conflicts = [
        f"{kind_key} already declares `{d['key']}` differently; make them agree first"
        for d in ours
        if d["key"] in by_key and by_key[d["key"]] != d
    ]
    added = [d for d in ours if d["key"] not in by_key]
    # A general narrowing goes first; parts follow their parents in the order given.
    general = [d for d in added if d["key"] == GENERAL]
    rest = [d for d in added if d["key"] != GENERAL]
    return general + list(held) + rest, conflicts


def declared(kind: KindShape) -> list[dict[str, Any]]:
    """What a kind declares, as it would be sent back: `general` only when it narrows something."""
    return [declaration(f) for f in kind.features if f.key != GENERAL or f.linkables or f.symbol or f.when]


@dataclass
class Plan:
    title: str
    blockers: list[str] = field(default_factory=list)
    steps: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def render(self, applied: bool) -> str:
        if self.blockers:
            head, steps = self.title + " — blocked, nothing changed", "Steps, once unblocked:"
        else:
            head = self.title + (" — applied" if applied else " — dry run, nothing changed")
            steps = "Steps:" if self.steps else "Nothing left to do."
        lines = [head]
        if self.blockers:
            lines += ["", "Blocked by:"] + [f"  ✗ {b}" for b in self.blockers]
        if self.steps or not self.blockers:
            lines += ["", steps] + [f"  • {s}" for s in self.steps]
        if self.notes:
            lines += ["", "Notes:"] + [f"  – {n}" for n in self.notes]
        return "\n".join(lines)


def kind_by_key(mikro: MikroApi, key: str) -> KindShape | None:
    found = mikro.kind_shapes(
        filters=EntityKindFilter(key=StrFilterLookup(exact=key)), pagination=OffsetPaginationInput(limit=2)
    )
    return found[0] if found else None


def entities_of(mikro: MikroApi, kind_id: ID) -> list[CuratedEntity]:
    return pages(lambda p: mikro.curated_entities(filters=EntityFilter(kind=kind_id), pagination=p))


def parts_of(mikro: MikroApi, whole_id: ID, kind_id: ID) -> list[CuratedEntity]:
    return list(
        mikro.curated_entities(
            filters=EntityFilter(kind=kind_id, part_of=PartOfInput(entity=whole_id, depth=1)),
            pagination=OffsetPaginationInput(limit=PAGE),
        )
    )


def links(mikro: MikroApi, **filters: Any) -> list[MentionLink]:
    return pages(lambda p: mikro.mention_links(filters=InstanceMentionFilter(**filters), pagination=p))


def class_links(mikro: MikroApi, **filters: Any) -> list[ClassMentionLink]:
    return pages(lambda p: mikro.class_mention_links(filters=ClassMentionFilter(**filters), pagination=p))


# --- promote --------------------------------------------------------------------------------


@dataclass
class PartMove:
    """One part to have, and the links that go to it."""

    whole: CuratedEntity
    part_id: ID | None
    moves: list[tuple[ID, str]]  # (mention id, feature on the part)


def plan_promote(mikro: MikroApi, kind: KindShape, feature: str, into_key: str) -> tuple[Plan, dict[str, Any]]:
    plan = Plan(f"Promote `{feature}` of {kind.key} to the kind {into_key}")
    work: dict[str, Any] = {}
    if feature == GENERAL:
        plan.blockers.append("`general` is the whole thing, not a part")
        return plan, work
    target = kind_by_key(mikro, into_key)
    if target is not None and target.id == kind.id:
        plan.blockers.append("A feature cannot become a part of its own kind")
        return plan, work
    ours = [f for f in kind.features if under(f.key, feature)]
    keys = [f.key for f in ours]
    instance = [m for key in keys for m in links(mikro, kind_key=kind.key, feature=key)]
    klass = [m for key in keys for m in class_links(mikro, kind=kind.id, feature=key)]
    if not ours:
        if not instance and not klass:
            plan.notes.append(
                f"{kind.key} declares no `{feature}` and nothing names it: already promoted, or never there"
            )
        else:
            plan.blockers.append(f"{kind.key} declares no `{feature}`, yet links name it")
        return plan, work
    root = next(f for f in ours if f.key == feature)
    label = root.label or feature
    many = root.cardinality == FeatureCardinality.MANY

    for m in kind.measures:
        if under(m.feature, feature):
            plan.blockers.append(
                f"{kind.key}'s default measure `{m.key}` reads `{m.feature}`: redeclare the measures without it first"
            )

    wholes = {e.id: e for e in entities_of(mikro, kind.id)}
    for e in wholes.values():
        for r in e.relations:
            named = [x for x in (r.source_feature, r.target_feature) if x and under(x, feature)]
            if named:
                plan.blockers.append(
                    f"Relation {r.id} ({r.type.label}) names `{named[0]}` of '{e.name}': relations cannot be re-pointed yet"
                )

    # Declarations on the part kind: sub-features stripped; the feature's own linkables narrow `general`.
    # A `when` a part followed from its parent is written onto it: on the new kind nothing is above it.
    wanted = [{**declaration(f, key=strip(f.key, feature)), "when": effective_when(kind, f.key)} for f in ours]
    if not wanted[0]["linkables"] and not wanted[0]["symbol"] and not wanted[0]["when"]:
        wanted = wanted[1:]
    held = declared(target) if target is not None else []
    p_features, conflicts = merge(held, wanted, into_key)
    plan.blockers += conflicts
    work["target"] = target
    work["p_features"] = p_features if p_features != held else None
    work["label"] = label

    measurable = target is not None and target.category == KindCategory.SPECIMEN
    for m in instance:
        if m.verb.value == "MEASURES" and not measurable:
            plan.blockers.append(
                f"Mention {m.id} MEASURES `{m.feature}` of '{m.entity.name}': only a SPECIMEN kind is measured, and {into_key} would not be one"
            )
    by_whole: dict[ID, list[MentionLink]] = defaultdict(list)
    for m in instance:
        by_whole[m.entity.id].append(m)
    part_moves: list[PartMove] = []
    for whole_id, ms in by_whole.items():
        whole = wholes.get(whole_id)
        if whole is None:
            plan.blockers.append(
                f"Mention {ms[0].id} names `{ms[0].feature}` of entity {whole_id}, which is no {kind.key}"
            )
            continue
        existing = parts_of(mikro, whole_id, target.id) if target is not None else []
        if not many:
            part_id = existing[0].id if existing else None
            part_moves.append(PartMove(whole, part_id, [(m.id, strip(m.feature, feature)) for m in ms]))
            continue
        for m in ms:
            if m.feature != feature or m.verb.value != "MARKS":
                plan.blockers.append(
                    f"Mention {m.id} ({m.verb.value} `{m.feature}` of '{whole.name}'): `{feature}` is MANY, so only links that ARE one (MARKS) say which part they go to"
                )
        empty = [p.id for p in existing if not links(mikro, entity=p.id)]
        for m in ms:
            if m.feature == feature and m.verb.value == "MARKS":
                part_moves.append(PartMove(whole, empty.pop() if empty else None, [(m.id, GENERAL)]))
    plan.blockers += ruling_refusals(mikro, [p.whole for p in part_moves if p.part_id is None], target, into_key)
    work["part_moves"] = part_moves
    work["class_moves"] = [(m.id, strip(m.feature, feature)) for m in klass]
    work["k_features"] = [d for d in declared(kind) if not under(d["key"], feature)]
    work["k_id"] = kind.id

    if target is None:
        plan.steps.append(f'Make the kind {into_key} (STRUCTURE, "{label}")')
    if work["p_features"] is not None:
        plan.steps.append(f"Declare on {into_key}: " + ", ".join(f"`{d['key']}`" for d in wanted))
    made = sum(1 for p in part_moves if p.part_id is None)
    if made:
        plan.steps.append(f"Make {made} {into_key} part(s), each part of its {kind.key} and in its projects")
    reused = len(part_moves) - made
    if reused:
        plan.steps.append(f"Reuse {reused} {into_key} part(s) a previous run made")
    moved = sum(len(p.moves) for p in part_moves)
    if moved:
        plan.steps.append(
            f"Move {moved} link(s) from {kind.key}'s `{feature}`… onto the parts (`{feature}` → general, `{feature}.x` → x)"
        )
    if klass:
        plan.steps.append(f"Move {len(klass)} class link(s) from {kind.key} to {into_key}")
    plan.steps.append(f"Take `{'`, `'.join(keys)}` off {kind.key}")
    return plan, work


def ruling_refusals(
    mikro: MikroApi, wholes: Sequence[CuratedEntity], target: KindShape | None, into_key: str
) -> list[str]:
    """Where a ruling `contains` above a whole (the whole's own kind included) would refuse a new part of ``into_key``."""
    if not wholes:
        return []
    shapes: dict[ID, KindShape] = {}

    def shape(kind_id: ID) -> KindShape:
        if kind_id not in shapes:
            shapes[kind_id] = mikro.kind_shape(kind_id)
        return shapes[kind_id]

    def holds(kind_id: ID) -> set[ID]:
        seen: set[ID] = set()
        frontier = [kind_id]
        while frontier:
            frontier = [c.id for k in frontier for c in shape(k).contains if c.id not in seen]
            seen.update(frontier)
        return seen

    # Every entity on the chains above the wholes: id → (name, kind id, kind key, parent id).
    chain: dict[ID, tuple[str, ID, str, ID | None]] = {}
    for w in wholes:
        chain[w.id] = (w.name, w.kind.id, w.kind.key, w.part_of.id if w.part_of else None)
    missing = {parent for *_, parent in chain.values() if parent and parent not in chain}
    while missing:
        for e in mikro.curated_entities(
            filters=EntityFilter(ids=tuple(missing)), pagination=OffsetPaginationInput(limit=len(missing))
        ):
            chain[e.id] = (e.name, e.kind.id, e.kind.key, e.part_of.id if e.part_of else None)
        missing = {parent for *_, parent in chain.values() if parent and parent not in chain} - missing
    refusals: dict[ID, str] = {}
    for w in wholes:
        at: ID | None = w.id
        while at is not None and at in chain:
            name, kind_id, kind_key, parent = chain[at]
            ruling = shape(kind_id)
            if (
                at not in refusals
                and ruling.contains_mode == RuleMode.RULE
                and (target is None or target.id not in holds(kind_id))
            ):
                refusals[at] = (
                    f"'{name}' ({kind_key}) rules what its things hold, and {into_key} is not among it: "
                    f"a new {into_key} part below it would be refused (add {into_key} to {kind_key}'s contains first)"
                )
            at = parent
    return list(refusals.values())


def apply_promote(mikro: MikroApi, work: dict[str, Any], into_key: str, report: Callable[[str], None]) -> None:
    target: KindShape | None = work["target"]
    if target is None:
        made = mikro.ensure_entity_kind(key=into_key, category=KindCategory.STRUCTURE, label=work["label"])
        report(f"made the kind {into_key}")
        target = mikro.kind_shape(made.id)
    if work["p_features"] is not None:
        mikro.set_kind_features(kind=target.id, features=[as_input(d) for d in work["p_features"]])
        report(f"declared {into_key}'s features")
    for step in work["part_moves"]:
        part_id = step.part_id
        if part_id is None:
            part = mikro.create_curated_entity(
                name=f"{step.whole.name} · {work['label']}", kind=target.id, part_of=step.whole.id
            )
            part_id = part.id
            for project in step.whole.projects:
                mikro.add_to_project(project=project.id, entities=[part_id])
        for mention_id, feature in step.moves:
            mikro.move_instance_mention(id=mention_id, entity=part_id, feature=feature)
        report(f"'{step.whole.name}': {len(step.moves)} link(s) on its {into_key}")
    for mention_id, feature in work["class_moves"]:
        mikro.move_class_mention(id=mention_id, kind=target.id, feature=feature)
    mikro.set_kind_features(kind=work["k_id"], features=[as_input(d) for d in work["k_features"]])
    report("took the feature off the whole")


# --- fold -----------------------------------------------------------------------------------


def plan_fold(mikro: MikroApi, kind: KindShape, feature: str) -> tuple[Plan, dict[str, Any]]:
    plan = Plan(f"Fold the kind {kind.key} into the feature `{feature}`")
    work: dict[str, Any] = {}
    parts = entities_of(mikro, kind.id)
    if not parts:
        plan.notes.append(f"{kind.key} has no entities: nothing to fold (already folded, or never used)")
        return plan, work
    if kind.behaviours:
        plan.blockers.append(
            f"{kind.key} has {len(kind.behaviours)} behaviour(s) (stains, binds, …): a feature cannot carry them"
        )
    orphans = [p for p in parts if p.part_of is None]
    for p in orphans[:10]:
        plan.blockers.append(f"'{p.name}' is part of nothing: it has no whole to fold into")
    if len(orphans) > 10:
        plan.blockers.append(f"… and {len(orphans) - 10} more without a whole")
    whole_kinds = {p.part_of.kind.key: p.part_of.kind.id for p in parts if p.part_of is not None}
    if len(whole_kinds) > 1:
        plan.blockers.append(
            f"Its entities are parts of several kinds ({', '.join(sorted(whole_kinds))}): fold into one"
        )
    for p in parts:
        if p.history:
            plan.blockers.append(f"'{p.name}' took part in {len(p.history)} event(s): a feature cannot")
        if p.relations:
            plan.blockers.append(f"'{p.name}' has {len(p.relations)} relation(s): a feature cannot")
        if p.attributes:
            plan.blockers.append(
                f"'{p.name}' holds attribute values ({', '.join(sorted(p.attributes))}): a feature cannot"
            )
        if mikro.curated_entities(
            filters=EntityFilter(part_of=PartOfInput(entity=p.id, depth=1)), pagination=OffsetPaginationInput(limit=1)
        ):
            plan.blockers.append(f"'{p.name}' has parts of its own")
    if not whole_kinds or len(whole_kinds) > 1:
        return plan, work
    whole = mikro.kind_shape(next(iter(whole_kinds.values())))
    per_whole: dict[str, int] = defaultdict(int)
    for p in parts:
        if p.part_of is not None:
            per_whole[p.part_of.id] += 1
    many = max(per_whole.values()) > 1
    general = next((f for f in kind.features if f.key == GENERAL), None)
    root = {
        "key": feature,
        "label": kind.label,
        "description": None,
        "cardinality": "MANY" if many else "ONE",
        "linkables": declaration(general)["linkables"] if general else [],
        "symbol": kind.symbol.source if kind.symbol else None,
        "when": when_of(general) if general else None,
    }
    wanted = [root] + [declaration(f, key=prefix(f.key, feature)) for f in kind.features if f.key != GENERAL]
    k_features, conflicts = merge(declared(whole), wanted, whole.key)
    plan.blockers += conflicts

    moves: list[tuple[CuratedEntity, list[MentionLink]]] = []
    for p in parts:
        ms = links(mikro, entity=p.id)
        if many and any(m.feature != GENERAL for m in ms):
            plan.blockers.append(
                f"'{p.name}' has links on its own features, and `{feature}` is MANY: which one's `{ms[0].feature}` would it be"
            )
        for m in ms:
            if m.verb.value == "MEASURES" and whole.category != KindCategory.SPECIMEN:
                plan.blockers.append(
                    f"Mention {m.id} MEASURES '{p.name}': {whole.key} is no SPECIMEN, so it cannot be measured"
                )
        moves.append((p, ms))
    klass = class_links(mikro, kind=kind.id)
    work.update(
        whole=whole,
        k_features=k_features if k_features != declared(whole) else None,
        moves=moves,
        class_moves=[(m.id, prefix(m.feature, feature)) for m in klass],
        kind_key=kind.key,
    )
    if work["k_features"] is not None:
        plan.steps.append(
            f"Declare on {whole.key}: "
            + ", ".join(f"`{d['key']}`" for d in wanted)
            + f" (`{feature}` {root['cardinality']})"
        )
    n = sum(len(ms) for _, ms in moves)
    if n:
        plan.steps.append(f"Move {n} link(s) from the {kind.key} entities onto their {whole.key}")
    if klass:
        plan.steps.append(f"Move {len(klass)} class link(s) from {kind.key} to {whole.key}")
    plan.steps.append(f"Delete the {len(parts)} {kind.key} entities: PERMANENT, mikro entities have no trash yet")
    plan.notes.append(f"The kind {kind.key} stays; delete it yourself once nothing uses it")
    for m in kind.measures:
        plan.notes.append(
            f"{kind.key}'s default measure `{m.key}` stays on {kind.key}; declare it on {whole.key} if wanted"
        )
    return plan, work


def apply_fold(mikro: MikroApi, work: dict[str, Any], feature: str, report: Callable[[str], None]) -> None:
    whole: KindShape = work["whole"]
    if work["k_features"] is not None:
        mikro.set_kind_features(kind=whole.id, features=[as_input(d) for d in work["k_features"]])
        report(f"declared `{feature}` on {whole.key}")
    for part, ms in work["moves"]:
        assert part.part_of is not None
        for m in ms:
            mikro.move_instance_mention(id=m.id, entity=part.part_of.id, feature=prefix(m.feature, feature))
    for mention_id, feat in work["class_moves"]:
        mikro.move_class_mention(id=mention_id, kind=whole.id, feature=feat)
    for part, _ in work["moves"]:
        mikro.delete_entity(id=part.id)
        report(f"folded '{part.name}' into '{part.part_of.name if part.part_of else '?'}'")
