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
| Constructor rollback | Reassess after the point prototype. The working-tree experiment adds 104 net handwritten production lines and retains both an undo log and whole-model backups. Use discard-and-rebuild for work Plumb owns, as resolution already does. | Establish which operations still require recovery on the same live objects. Existing tests catch inner failures, keep working, and verify inverse links and object identity. Giving up that guarantee would require an explicit fresh-build contract. Retrying user callbacks can repeat external side effects. [Model transactions](src/plumb/core/model.py) · [Lifecycle tests](tests/test_lifecycle.py) |
| Compiler output | Give package assembly one owner for the emitted shapes, their digest, and companion exports. Configuration compilation currently serializes shapes for hashing, and its caller serializes them again for output. | Hash the exact bytes written. Verify deterministic regeneration, symbol exports, and support reports through both compiler front ends. [Compiler entry point](src/plumb/gen/__init__.py) · [Configuration compiler](src/plumb/gen/configurations.py) · [Regeneration guide](docs/codegen.md) |
| Loaded RDF | Consider making `from_graph()` import an owned graph and applying predicate-level edits when exporting. This could remove synchronization and rollback against a caller-owned graph. | Demonstrate a net deletion and exact RDF round trips, including language tags, original IRIs, unknown triples, inverse edits, and imports. Callers retaining the input graph would need `model.graph()` to see edits. [Load and save contract](docs/book/how-to/save-and-load.md) · [Graph edits](src/plumb/core/model.py) |
| Solver cache | Keep component reuse for now. A cache keyed by model revision could remove roughly 80 lines that fingerprint solver inputs. | Revisit if the maintenance cost grows or representative workloads change. After a connection-label edit, revision-wide recomputation increased median resolution from 3 to 79 ms for air and from 7 to 190 ms for reverse osmosis in the review probe. [Cache implementation](src/plumb/solver223.py) · [Reuse tests](tests/test_lifecycle.py) |

For each implementation, run the focused behavior tests, then
`uv run pytest`, `uv run ruff check src tests examples`, and
`uv run ty check src tests examples`. For compiler changes, also check
regeneration. For changes to planning or recovery, report timings alongside
the handwritten line delta so the tradeoff can be reviewed.
