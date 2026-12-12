# mikro-curation

Curator tools that reshape mikro kinds. Whether a part (a neuron's AIS) is a **feature** of its
whole or a **kind** of its own is a modelling choice; these actions make it reversible.

- **Promote a feature to a part kind**: `promote_feature(kind, feature, into_kind_key)`. The
  feature's sub-features move to the part kind (`ais.start` → `start`), every entity gets a part,
  and the links naming the feature move onto it, keeping their ids and provenance.
- **Fold a part kind into a feature**: `fold_kind(kind, into_feature)`. The inverse, into the kind
  its entities are parts of; the part entities are then deleted (permanently: mikro entities have
  no trash yet). The kind itself stays.

Both take `dry_run` (default on) and return the plan: what would be made, moved and declared, and
what blocks it. A blocked plan changes nothing.

**Blocked promote:** `general`; the kind's default measures read the feature; a relation names it
(relations cannot be re-pointed); a MANY feature with links that are not MARKS of exactly it
(which part would they go to); MEASURES links onto a kind that is no SPECIMEN; the part kind
already declares one of the keys differently.

**Blocked fold:** the kind has behaviours; an entity is part of nothing, or they are parts of
several kinds; an entity took part in events, has relations, attribute values or parts of its
own; MANY with links on the part's own features; MEASURES links onto a whole that is no SPECIMEN;
the whole already declares one of the keys differently.

**Resumable, not atomic.** Each run recomputes its plan from the server, so a run that stopped
halfway is finished by running it again (parts it made are reused, moved links are not found
again). Needs a mikro curator (`mikro_curator`) and a mikro server with `moveInstanceMention`.

```
uv run arkitekt run dev
```
