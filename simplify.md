# Plumb simplification plan

Make Plumb smaller, easier to get right, and easier to extend. Start with the
topology bug, consolidate the authoring methods, then prototype solver-owned
implicit points. The first two changes can ship independently. The third tests
whether a change to the authoring API earns a larger deletion.

For each change, answer three questions in the diff description.

1. **What disappeared?** Count the net change in handwritten production lines.
   Report generated output, tests, and documentation separately.
2. **What does the next maintainer need to know?** Give one example of a future
   change and list the places someone would have to edit before and after.
3. **What can an author observe?** Name the behavior to preserve, the tests that
   demonstrate it, and any compatibility or performance cost we choose to accept.

The reviewed working tree at `9fb0112` included an uncommitted rollback
experiment. It had 15,510 handwritten and 101,524 generated Python lines under
`src/plumb`, counting physical lines, and passed 468 tests. The generated
count includes `brick/`, `s223/`, `watr/`, and the two QUDT vocabulary
modules. Use the start of each change as its baseline so the existing rollback
diff is accounted for separately.

## 1. Share connection topology between traversal and flow sheets

**Complete.** Both consumers now use the cached topology from the resolved
model. The regression checks both orientations of the RDF assertions. A second
test covers a branch junction, an instrument on a connected point, and a system
boundary with both connected and unconnected points. Strict WaTr loading still
requires `hasConnectionPoint` to restore generated named-point references.

**First regression test.** Connect a damper to a fan, export RDF, drop the
`hasConnectionPoint` and `connectsAt` triples, and reload. The graph still
asserts `isConnectionPointOf` and `connectsThrough`. Traversal reaches the
fan, but the flow sheet omits the edge. Assert that both find the connection
with either orientation of the RDF assertions.

Have the renderer obtain point owners, points on a connection, and point
directions from the existing resolved topology. Delete the renderer's duplicate
lookups. Keep drawing decisions such as junction placement and bidirectional
arrow orientation in the renderer. A newly supported ownership predicate should
then take one change. Check existing coverage for branches, instruments, and
system boundaries, where a drawing needs more detail than a list of reachable
equipment. [Topology](src/plumb/topology223.py) ·
[Renderer](src/plumb/flowsheet.py) · [Traversal tests](tests/test_traversal.py) ·
[Flow-sheet tests](tests/test_flowsheet.py)

## 2. Define each attachment method once

**Complete.** The four receivers share one definition each of `sensor()`,
`quantity()`, and `apply_properties()`. All three use the same target lookup
for authored and hydrated named points. Tests resolve each receiver and check
the exact attachment location and the errors for unsupported equipment.

`Entity`, `PortHandle`, `ConnectionHandle`, and `PointRef` expose
`sensor()`, `quantity()`, and `apply_properties()` through 12 definitions
covering 256 lines, including signatures and docstrings. The operations already
delegate to shared code. Give each method one typed definition and handle the
receiver-specific detail in one place, including how a named point selects its
authored port or hydrated entity.

An author should still get completion for `pump.sensor(...)`, a useful error
on an unsupported target, and a sensor attached at the requested location. A
maintainer adding a sensor argument should edit one public signature. Verify
those properties on all four receivers, run the type checker, and record the
actual net deletion. [Entity](src/plumb/core/entity.py) ·
[Handles](src/plumb/core/resolution.py) · [Named points](src/plumb/core/points.py) ·
[Quantity tests](tests/test_qudt.py) · [Property schema tests](tests/test_property_schema.py)

## 3. Prototype creating implicit points only at resolution

**Complete. Keep eager creation.** The prototype removed the constructor hook
and `_from_shape` bookkeeping. It sent standalone equipment with fixed-medium
requirements through the existing solver. This removed 74 net handwritten
production lines in the experiment and changed no generated code. Constructor
rollback still has to restore inverse links and reservations for explicitly
declared named ports. The snapshot already isolates failed materialization.

The prototype produced identical RDF hashes for the four benchmarks. It gave
an isolated fan the same air inlet and outlet and preserved named-port
targeting, snapshot isolation, and the ambiguous pump-to-pump report. The
boiler-to-fan conflict stayed unsatisfiable, but the report replaced
`fan-in: medium Fluid-Air` with a numbered slot. A dual-duct terminal's second
inlet changed from `terminal-in-2` to `terminal-in_2`. With `fan-in` already
occupied, the current implementation uses `fan-in-2`, while the prototype
reports a complete plan and fails during snapshot construction. Authors also
lose the ability to label an implicit point or set its `maps_to` before
resolution. Declaring explicit AHU air ports reproduced the coil mapping in
the prototype. The unchanged suite passed 469 tests on the prototype, with
seven failures tied to pre-resolution point access and one to the diagnostic.

The table shows median milliseconds from 15 fresh models per workload on
Python 3.14.2. Both variants include the same pre-existing rollback experiment.
`--resolve-only` times the first `resolve()` without an earlier `check()`.

```sh
uv run python scripts/benchmark_resolution.py --resolve-only --repeats 15
```

| Workload | Authored entities, current → prototype | Construction, current → prototype (ms) | First resolution, current → prototype (ms) |
| --- | ---: | ---: | ---: |
| 30 damper–fan pairs | 180 → 60 | 25.6 → 3.7 | 89.2 → 124.6 |
| Water | 20 → 20 | 0.72 → 0.68 | 32.1 → 34.4 |
| Reverse osmosis | 48 → 48 | 13.1 → 14.4 | 230.3 → 223.5 |
| 30 isolated fans | 90 → 30 | 7.0 → 0.75 | 0.26 → 61.0 |

Revisit if one implementation can retain stable names and useful diagnostics
and resolve fixed standalone points without paying for a solver run per owner.

Today the equipment constructor interprets shape requirements and creates
fixed-medium points. The solver interprets those requirements again and
recognizes which existing points the constructor created. In the prototype,
explicitly declared points are available immediately, and shape-implied points
become concrete during resolution. Include standalone equipment in the
experiment. An isolated fan must resolve to the same air inlet and outlet even
when there are no connection intentions.

In the review probe, disabling eager creation preserved the resolved RDF for
the air, water, and reverse-osmosis benchmarks. The air model went from 180
authored objects to 60. For 30 isolated fans, median construction went from
54 ms to 1 ms and resolution from 2 ms to 65 ms when each fan was planned.
These measurements are baselines for a prototype. They cover a limited set of
models.

Compare resolved RDF, point names and collisions, named-port targeting,
ambiguity and unsatisfiability reports, and snapshot isolation. Measure both
construction and resolution. Identify the constructor hook, bookkeeping for
automatically created points, and rollback work that can actually be deleted.
Decide whether to adopt the new contract knowing that callers who inspect or edit
an implicit point on a newly constructed fan would need to declare a point
explicitly or inspect the resolved snapshot. [Eager creation](src/plumb/connect223.py) ·
[Solver](src/plumb/solver223.py) · [Benchmarks](scripts/benchmark_resolution.py) ·
[Current authoring contract](docs/book/explanation/connection-resolution.md)

## Follow-up decisions

| Area | Proposed change | Evidence needed to proceed |
| --- | --- | --- |
| Constructor rollback | **Complete.** Retain whole-model backups for live authoring. Discard failed unpublished snapshot builds. | The undo-log experiment speeds up Brick construction but misses writes that today's authoring path restores. [Results](#constructor-rollback) |
| Compiler output | **Complete.** Both front ends assemble shapes, symbols, and the support report in one place. | A regression counts one shape serialization per package and checks its digest against the file bytes. [Package assembly](src/plumb/gen/artifacts.py) · [Regeneration guide](docs/codegen.md) |
| Loaded RDF | **Complete.** `from_graph()` owns the imported triples. Use `model.graph()` or `model.save()` for the edited RDF. | Predicate-level updates preserve unedited terms. Ownership removes RDF-specific rollback against the source graph. [Results](#loaded-rdf) · [Load and save contract](docs/book/how-to/save-and-load.md) |
| Solver cache | **Complete.** Keep component reuse across edits. | Revision-wide recomputation made resolution 13–30 times slower after a connection-label edit. [Results](#solver-cache) · [Reuse tests](tests/test_lifecycle.py) |

### Constructor rollback

Live authoring needs to recover on the original objects. Constructor arguments
can run code that catches an inner failure and keeps working. A failed outer
constructor must then restore inverse links on the same entities and the
model's RDF. At the time of this trial, that RDF lived in the caller's graph.
A `model.system()` block can also edit existing members,
and property attachment and `connect(..., ports="new")` can modify the live model
before a later step fails. Resolution already skips backups while populating
its unpublished snapshot because a failed build can be discarded as a unit.

The undo-log experiment adds 104 net handwritten production lines and keeps
whole-model backups for compound operations and domain hooks. It restored
inverse links and the cached snapshot in the probes. A failed constructor still
left a direct RDF write and a `model.imports` edit made by its relation iterable.
A separate probe left a retained port's `label` and `roles` changed. The current
backup restores those values. Adding another editable port field today relies
on the handle backup. The experiment would also need a tracked setter for it.
Replaying the iterable could repeat any external effects it performed.

Median milliseconds from nine fresh models per workload on Python 3.14.2.
The failed Brick constructor first writes an inverse feed, then fails a range
check on `has_part`. The loaded timings exclude graph creation and hydration.

| Workload | Construction, current → experiment (ms) | Failed construction and recovery, current → experiment (ms) |
| --- | ---: | ---: |
| Add 500 linked Brick entities | 768.6 → 66.2 | 3.15 → 0.096 |
| Add 100 linked Brick entities to a 500-entity loaded graph | 403.5 → 21.4 | 14.66 → 0.188 |
| Construct 60 S223 fans and their eager points | 21.1 → 21.0 | — |

Keep the current live recovery contract. The nested-constructor regression
checks authored and loaded models, including a successful write between a
caught inner failure and the outer failure. [Model transactions](src/plumb/core/model.py) ·
[Lifecycle tests](tests/test_lifecycle.py)

### Loaded RDF

Loaded models keep their own triples grouped by predicate. Editing an attribute
updates the corresponding triples. Export builds a fresh rdflib graph, and
live rollback restores the triple collections with the rest of the model state.
This removes the special rollback that cleared and repopulated the input graph.
The runtime shrank by one handwritten line. Namespace bindings, original IRIs,
language tags, literal datatypes, and unknown RDF are retained in the model.
Callers that retained a supplied graph can retrieve model edits and inference
results with `model.graph()`.

Median milliseconds from 11 loads of a 2,000-entity Brick graph with about
8,000 triples on Python 3.14.2. The last row introduces a new vocabulary term
in a separate graph with 8,000 unrelated triples.

| Operation | Previous → owned RDF (ms) |
| --- | ---: |
| Load from a graph | 204.2 → 182.0 |
| Export to a new graph | 27.7 → 23.8 |
| First resolved snapshot | 87.7 → 58.2 |
| Failed constructor and rollback | 69.4 → 22.0 |
| Edit introducing an ontology import | 0.076 → 0.059 |

### Solver cache

The revision-only prototype retains one plan for the latest model revision.
It removed 101 net handwritten runtime lines, including the component
fingerprints. The current cache requires adding any new solver input to the
solver and its component fingerprint. The prototype requires that edits to
that input advance the model revision. Both variants shared their plan
between `check()` and `resolve()` at the same revision.

Median milliseconds from 15 fresh models per workload on Python 3.14.2. Both
variants produced matching RDF hashes before and after the label edit.

```sh
uv run python scripts/benchmark_resolution.py --resolve-only --edit-label --repeats 15
```

| Workload | First resolution, component → revision (ms) | After a connection-label edit, component → revision (ms) |
| --- | ---: | ---: |
| 30 damper–fan pairs | 77.9 → 80.9 | 2.7 → 80.5 |
| Water | 28.8 → 29.9 | 2.3 → 29.9 |
| Reverse osmosis | 190.2 → 219.6 | 7.1 → 187.6 |

Keep the component cache for interactive edits. The reuse regression verifies
that an edited connection label appears in a new snapshot without a solver run,
and a changed medium constraint re-solves only its component. The comparison
also exposed a deferred port label edit that bypassed revision invalidation.
The setter now invalidates the snapshot. A separate regression checks that
`check()` and `resolve()` agree when a required named-point label changes.

For each implementation, run the focused behavior tests, then
`uv run pytest`, `uv run ruff check src tests examples`, and
`uv run ty check src tests examples`. For compiler changes, also check
regeneration. For changes to planning or recovery, report timings alongside
the handwritten line delta so the tradeoff can be reviewed.
