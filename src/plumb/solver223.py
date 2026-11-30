"""Deferred, finite-domain Z3 planner for S223 connection intentions."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Iterable

import z3

from .core import (
    CPConstraint,
    CPSlot,
    ConnectionHandle,
    ModelingError,
    PortHandle,
    ResolutionIssue,
    ResolutionExplanation,
    ResolutionReport,
    Registry,
)
from .core.enums import _local
from .core.meta import _port_requirements
from .domain223 import concrete_points, point_connection, propagate_medium
from . import terms223 as terms

if TYPE_CHECKING:
    from .core.snapshot import Snapshot
    from .core import Entity, EnumValue, Model
    from .core.points import PointGroupRef


# _Point holds solver candidates; _PointResult holds solved values.
# active controls existence; medium indexes the component's enum table.
# Use identity equality (eq=False): dataclass-generated __eq__ would compare
# Z3 BoolRef/ArithRef fields with ==, which returns a truthy Z3 symbolic
# expression instead of a Python bool, and identity hashing lets us map
# _Point -> integer slot index in O(1).
@dataclass(eq=False)
class _Point:
    owner: Entity
    cls: type[Entity]
    name: str
    active: z3.BoolRef
    medium: z3.IntNumRef | z3.ArithRef
    existing: Entity | None = None
    authored: PortHandle | None = None


@dataclass(frozen=True)
class _PointResult:
    owner: Entity
    cls: type[Entity]
    name: str
    medium: EnumValue
    existing: Entity | None
    authored: PortHandle | None = None


@dataclass(frozen=True)
class _IntentResult:
    handle: ConnectionHandle
    source: _PointResult
    target: _PointResult
    medium: EnumValue
    connection_class: type[Entity]


@dataclass(frozen=True)
class _Plan:
    points: tuple[_PointResult, ...]
    intents: tuple[_IntentResult, ...]


@dataclass
class _ComponentResult:
    report: ResolutionReport
    plan: _Plan | None


@dataclass(frozen=True)
class _ConnectionPlan:
    report: ResolutionReport
    components: tuple[_Plan, ...]

    def apply(self, build: Snapshot) -> None:
        _materialize(build, self.components)


def plan_model(model: Model) -> _ConnectionPlan:
    """Plan connections without owning model cloning, publication, or freezing."""
    results = tuple(
        _solve_cached(model, handles, standalone)
        for handles, standalone in _components(model)
    )
    status = next(
        (
            status
            for status in ("unsatisfiable", "underconstrained")
            if any(result.report.status == status for result in results)
        ),
        "complete",
    )
    report = ResolutionReport(
        status, tuple(issue for result in results for issue in result.report.issues)
    )
    return _ConnectionPlan(
        report, tuple(result.plan for result in results if result.plan is not None)
    )


def _solve_cached(
    model: Model, handles: list[ConnectionHandle], standalone: set[Entity] | None = None
) -> _ComponentResult:
    """Reuse plans for unchanged sparse components across authored edits."""
    standalone = standalone or set()
    key = ("s223", _component_key(handles, standalone))
    return model._cached_plan(
        key, lambda: _solve_component(handles, standalone=standalone)
    )


def _component_key(
    handles: list[ConnectionHandle], standalone: set[Entity] | None = None
) -> tuple[Any, ...]:
    """Fingerprint the authored facts that affect one solver component."""
    # Include all facts used by solving and symmetry grouping. Exclude the model
    # revision so unrelated edits can reuse an unchanged component's plan.
    endpoints = {
        endpoint
        for handle in handles
        for endpoint in (_owner(handle.source), _owner(handle.target))
    }
    endpoints.update(standalone or ())
    endpoint_facts: list[tuple[Any, ...]] = []
    for endpoint in sorted(endpoints, key=lambda entity: entity.name):
        points = []
        for point in concrete_points(endpoint):
            medium = getattr(point, "medium")
            bound = point_connection(point)
            points.append(
                (
                    point.name,
                    type(point),
                    medium.iri if medium is not None else None,
                    bound.name if bound is not None else None,
                    _mapping_name(_mapped(point)),
                    point.label,
                    getattr(getattr(point, "paired_with", None), "name", None),
                    getattr(point, "_from_shape", False),
                    _property_media_key(getattr(point, "has_property", ())),
                )
            )
        for port in endpoint.meta.model._port_intents:
            if port.owner is endpoint:
                points.append(
                    (
                        port.name,
                        f"deferred-{port.direction}",
                        port.medium.iri if port.medium is not None else None,
                        port.paired_with.name if port.paired_with is not None else None,
                        _mapping_name(port.maps_to),
                        port.label,
                        port.symmetry_key,
                        _property_media_key(port._properties),
                    )
                )
        vocabularies = {
            id(value._registry)
            for _spec, value in endpoint._property_values()
            if getattr(value, "_registry", None) is not None
        }
        endpoint_facts.append(
            (
                endpoint.name,
                type(endpoint),
                tuple(sorted(points)),
                tuple(sorted(vocabularies)),
            )
        )
    intent_facts = tuple(
        (
            handle.identifier,
            handle.source.name,
            handle.target.name,
            handle.medium.iri if handle.medium is not None else None,
            handle.connection_class,
            _property_media_key(handle._assignments.get("has_property", ())),
        )
        for handle in sorted(handles, key=lambda item: item.identifier)
    )
    return (intent_facts, tuple(endpoint_facts))


def _components(model: Model) -> list[tuple[list[ConnectionHandle], set[Entity]]]:
    """Partition intentions by shared endpoint for sparse-model scaling."""
    handles = list(model._connection_intents)
    mappings = _mappings(model)
    paired = [
        (port.owner, port.paired_with.owner)
        for port in model._port_intents
        if port.paired_with is not None and port.paired_with.owner is not port.owner
    ]
    port_owners = {port.owner for port in model._port_intents}
    if not handles and not mappings and not paired:
        return [([], {entity}) for entity in model.entities if entity in port_owners]
    # Union-find joins equipment through intentions, deferred mapsTo links,
    # and cross-entity paired ports. Any remaining entity with authored or
    # shape-declared ports in _port_intents gets a standalone component so
    # unconnected ports still resolve instead of being silently dropped.
    parent: dict[Entity, Entity] = {}

    def find(entity: Entity) -> Entity:
        parent.setdefault(entity, entity)
        while parent[entity] is not entity:
            parent[entity] = parent[parent[entity]]
            entity = parent[entity]
        return entity

    def union(left: Entity, right: Entity) -> None:
        a, b = find(left), find(right)
        if a is not b:
            parent[b] = a

    for handle in handles:
        union(_owner(handle.source), _owner(handle.target))
    # A mapped port and its container's point share a medium, so the two
    # pieces of equipment are solved together.
    for source, target in mappings:
        union(_owner(source), _owner(target))
    for left_owner, right_owner in paired:
        union(left_owner, right_owner)
    groups: dict[Entity, tuple[list[ConnectionHandle], set[Entity]]] = {}
    for handle in handles:
        groups.setdefault(find(_owner(handle.source)), ([], set()))[0].append(handle)
    for source, target in mappings:
        for owner in (_owner(source), _owner(target)):
            groups.setdefault(find(owner), ([], set()))[1].add(owner)
    for left_owner, right_owner in paired:
        for owner in (left_owner, right_owner):
            groups.setdefault(find(owner), ([], set()))[1].add(owner)
    result = list(groups.values())
    connected = set(parent)
    result.extend(
        ([], {entity})
        for entity in model.entities
        if entity not in connected and entity in port_owners
    )
    return result


def _mapped(point: Entity | PortHandle) -> Entity | PortHandle | None:
    """The point ``point`` maps to, a port before resolution or a point."""
    if isinstance(point, PortHandle):
        return point.maps_to
    return getattr(point, "maps_to", None)


def _point_sources(entity: Entity) -> list[Entity | PortHandle]:
    """The concrete points and authored ports of ``entity``."""
    sources: list[Entity | PortHandle] = list(concrete_points(entity))
    sources.extend(
        port for port in entity.meta.model._port_intents if port.owner is entity
    )
    return sources


def _mappings(
    model: Model,
) -> list[tuple[Entity | PortHandle, Entity | PortHandle]]:
    """``maps_to`` links with a port on either side, which the solver joins."""
    sources: list[Entity | PortHandle] = list(model._port_intents)
    sources.extend(entity for entity in model.entities if _mapped(entity) is not None)
    result = []
    for source in sources:
        target = _mapped(source)
        if target is None:
            continue
        if isinstance(source, PortHandle) or isinstance(target, PortHandle):
            result.append((source, target))
    return result


def _mapping_name(point: Entity | PortHandle | None) -> str | None:
    if isinstance(point, PortHandle):
        return f"{point.owner.name}.{point.name}"
    return point.name if point is not None else None


def _solve_component(
    handles: list[ConnectionHandle],
    *,
    standalone: set[Entity] | None = None,
) -> _ComponentResult:
    return _ComponentSolver(handles, standalone=standalone).solve()


class _ComponentSolver:
    """Finite-domain Z3 encoder and optimizer for one connected component.

    Each component solves independently in four stages:
    1. Allocate candidate points per equipment and encode SHACL port/layout
       shapes plus medium domains.
    2. Link ``paired_with`` and ``maps_to`` point relationships.
    3. Encode connection-handle endpoint choices, single-use occupancy, and
       attached-property ``ofMedium`` compatibility.
    4. Minimize active points, then medium-affinity mismatches, then block the
       observable outcome tuple to verify uniqueness modulo interchangeable
       points.
    """

    def __init__(
        self,
        handles: list[ConnectionHandle],
        *,
        standalone: set[Entity] | None = None,
    ) -> None:
        self.handles = handles
        self.entities: set[Entity] = {
            _owner(endpoint) for h in handles for endpoint in (h.source, h.target)
        }
        self.entities.update(standalone or ())
        self.media = _relevant_media(self.entities, handles)
        self.registry = Registry.for_entities(self.entities, values=self.media)
        self.enum_ids = {value.iri: index for index, value in enumerate(self.media)}
        self.by_id = {index: value for index, value in enumerate(self.media)}
        self.solver = z3.Solver()
        self.points: list[_Point] = []
        self.labels: dict[str, str] = {}
        self.point_selections: dict[tuple[int, int], z3.BoolRef] = {}
        self.intent_mediums: dict[int, z3.ArithRef] = {}
        # Cache SHACL slot expansion per equipment class for the duration of
        # this solve so medium-domain and affinity loops avoid repeating it.
        self._slots_by_cls: dict[type[Entity], list[CPSlot]] = {}

    def tracked(self, expr: z3.BoolRef, label: str, message: str) -> None:
        token = z3.Bool(f"track_{len(self.labels)}")
        self.labels[token.decl().name()] = f"{label}: {message}"
        self.solver.assert_and_track(expr, token)

    def _entity_slots(self, cls: type[Entity]) -> list[CPSlot]:
        slots = self._slots_by_cls.get(cls)
        if slots is None:
            slots = self._slots_by_cls[cls] = _all_slots(cls) + _constraint_slots(cls)
        return slots

    def _roots_for(self, point: _Point) -> set[str]:
        registry = point.owner.meta.registry
        return {
            root
            for slot in self._entity_slots(type(point.owner))
            if point.cls.meta.is_a(registry.resolve(slot.cp_class))
            for root in _slot_roots(slot)
        }

    def _medium_in_roots(
        self, variable: z3.ArithRef, roots: Iterable[str]
    ) -> z3.BoolRef:
        roots = tuple(roots)
        if not roots:
            return z3.BoolVal(True)
        return z3.Or(
            [
                variable == self.enum_ids[value.iri]
                for value in _matching_media(roots, self.media)
            ]
        )

    def _slot_expr(self, points: list[_Point], slot: CPSlot) -> z3.BoolRef:
        slot_cls = points[0].owner.meta.registry.resolve(slot.cp_class)
        matching = [
            z3.And(
                point.active,
                self._medium_in_roots(point.medium, _slot_roots(slot)),
            )
            for point in points
            if point.cls.meta.is_a(slot_cls)
            and (
                slot.label is None
                or point.authored is not None
                and point.authored.label == slot.label
                or point.existing is not None
                and point.existing.label == slot.label
            )
        ]
        count = (
            z3.Sum([z3.If(item, 1, 0) for item in matching])
            if matching
            else z3.IntVal(0)
        )
        terms_list = [count >= slot.min_count]
        if slot.max_count is not None:
            terms_list.append(count <= slot.max_count)
        return z3.And(terms_list)

    def _constraint_expr(
        self, points: list[_Point], constraint: CPConstraint
    ) -> z3.BoolRef:
        if constraint.operator == "slot":
            assert constraint.slot is not None
            return self._slot_expr(points, constraint.slot)
        children = [
            self._constraint_expr(points, child) for child in constraint.children
        ]
        if constraint.operator == "and":
            return z3.And(children)
        if constraint.operator == "or":
            return z3.Or(children)
        if constraint.operator == "xone":
            return z3.PbEq([(child, 1) for child in children], 1)
        raise ValueError("validation-only connection constraints cannot be solved")

    def solve(self) -> _ComponentResult:
        self._add_entity_constraints()
        self._add_point_relations()
        self._add_connection_intents()

        if self.solver.check() == z3.unsat:
            core = tuple(str(item) for item in self.solver.unsat_core())
            messages = tuple(self.labels.get(item, item) for item in core)
            return _ComponentResult(
                ResolutionReport(
                    "unsatisfiable",
                    (
                        ResolutionIssue(
                            "connection constraints are inconsistent", messages
                        ),
                    ),
                ),
                None,
            )

        # Lexicographic minimization: prefer fewer materialized points first,
        # then fewer medium switches on equipment whose ports share domains.
        # Both optima are locked as hard equalities before the uniqueness probe
        # so the solver compares only equally preferred assignments.
        self._minimize_active()
        self._minimize_expression(self._medium_affinity_penalty())
        assert self.solver.check() == z3.sat
        assignment = self.solver.model()
        ambiguity = self._check_uniqueness(assignment)
        if ambiguity is not None:
            return ambiguity
        return _ComponentResult(
            ResolutionReport("complete"), self._extract_plan(assignment)
        )

    def _add_entity_constraints(self) -> None:
        incident: dict[Entity, dict[str, int]] = {
            entity: {
                "in": sum(_owner(h.target) is entity for h in self.handles),
                "out": sum(_owner(h.source) is entity for h in self.handles),
            }
            for entity in self.entities
        }
        # A container's shapes describe its own points, not the parts' points
        # mapped onto it: an AHU lists only air points, yet its chilled-water
        # inlet stands for a coil's. The part decides a mapped point's medium.
        mapped_targets = {
            _mapped(source)
            for entity in self.entities
            for source in _point_sources(entity)
            if _mapped(source) is not None
        }
        for entity in sorted(self.entities, key=lambda item: item.name):
            entity_points = _make_points(
                entity, incident[entity], self._entity_slots(type(entity))
            )
            self.points.extend(entity_points)
            authored_groups: dict[PortHandle, list[z3.BoolRef]] = {}
            for point in entity_points:
                if point.authored is not None and isinstance(point.active, z3.BoolRef):
                    authored_groups.setdefault(point.authored, []).append(point.active)
            for alternatives in authored_groups.values():
                if len(alternatives) > 1:
                    self.solver.add(z3.PbEq([(alt, 1) for alt in alternatives], 1))
            for point in entity_points:
                self.solver.add(point.medium >= 0, point.medium < len(self.media))
                if point.existing is not None:
                    self.solver.add(point.active)
                stated = _stated_medium(point)
                if stated is not None:
                    # An explicit medium overrides the class's medium domain:
                    # a Fan's shapes mention only air, but a declared power
                    # inlet may carry electricity.
                    if stated.iri in self.enum_ids:
                        self.tracked(
                            point.medium == self.enum_ids[stated.iri],
                            point.name,
                            ("explicit medium " if point.authored else "medium ")
                            + _local(stated.iri),
                        )
                    continue
                if (point.authored or point.existing) in mapped_targets:
                    continue
                roots = self._roots_for(point)
                if roots:
                    self.tracked(
                        z3.Implies(
                            point.active, self._medium_in_roots(point.medium, roots)
                        ),
                        point.name,
                        f"{point.cls.__name__} medium must be one of "
                        + ", ".join(sorted(_local(root) for root in roots)),
                    )
            for slot_index, slot in enumerate(_all_slots(type(entity))):
                self.tracked(
                    self._slot_expr(entity_points, slot),
                    entity.name,
                    f"required connection-point slot {slot_index}",
                )
            maximum_ports = type(entity)._shape_max_ports
            if maximum_ports is not None:
                self.tracked(
                    z3.Sum([z3.If(point.active, 1, 0) for point in entity_points])
                    <= maximum_ports,
                    entity.name,
                    "shape maximum connection-point count",
                )
            for constraint_index, constraint in enumerate(
                _all_constraints(type(entity))
            ):
                if _contains_opaque(constraint):
                    # Unknown branches change or/xone meaning; validate the
                    # whole expression with SHACL instead of asserting a
                    # partial tree.
                    continue
                self.tracked(
                    self._constraint_expr(entity_points, constraint),
                    entity.name,
                    f"boolean connection layout {constraint_index}",
                )

    def _add_point_relations(self) -> None:
        by_authored = {
            point.authored: point for point in self.points if point.authored is not None
        }
        by_existing = {
            point.existing: point for point in self.points if point.existing is not None
        }
        for point in self.points:
            if point.authored is not None:
                paired = point.authored.paired_with
                other = by_authored.get(paired)
            elif point.existing is not None:
                paired = getattr(point.existing, "paired_with", None)
                other = by_existing.get(paired)
            else:
                paired, other = None, None
            if paired is not None and other is not None:
                self.solver.add(point.medium == other.medium)
        # A port and the container's point it maps to carry the same medium and
        # face the same way: an inlet stands for the container's inlet.
        alternatives: dict[Entity | PortHandle, list[_Point]] = {}
        for point in self.points:
            key = point.authored if point.authored is not None else point.existing
            if key is not None:
                alternatives.setdefault(key, []).append(point)
        for source, sides in alternatives.items():
            targets = alternatives.get(_mapped(source))
            if not targets:
                continue
            self.tracked(
                sides[0].medium == targets[0].medium,
                sides[0].name,
                f"maps to {targets[0].name}, so they carry the same medium",
            )
            for side in sides:
                for target in targets:
                    if _direction_of(side.cls) != _direction_of(target.cls):
                        self.tracked(
                            z3.Not(z3.And(side.active, target.active)),
                            side.name,
                            f"maps to {target.name}, so they face the same way",
                        )

    def _add_connection_intents(self) -> None:
        point_index_by_obj = {point: idx for idx, point in enumerate(self.points)}
        uses_by_point: dict[int, list[z3.BoolRef]] = {}
        for handle in self.handles:
            intent_medium = z3.Int(f"intent_{handle.identifier}_medium")
            self.intent_mediums[handle.identifier] = intent_medium
            self.solver.add(intent_medium >= 0, intent_medium < len(self.media))
            if handle.medium is not None:
                self.tracked(
                    intent_medium == self.enum_ids[handle.medium.iri],
                    handle.name,
                    f"explicit medium {_local(handle.medium.iri)}",
                )
            for side, endpoint, direction in (
                ("source", handle.source, "out"),
                ("target", handle.target, "in"),
            ):
                candidates = _eligible(self.points, endpoint, direction)
                choices: list[z3.BoolRef] = []
                for point in candidates:
                    idx = point_index_by_obj[point]
                    selected = z3.Bool(
                        f"intent_{handle.identifier}_{side}_{len(choices)}"
                    )
                    self.point_selections[(handle.identifier, idx)] = selected
                    uses_by_point.setdefault(idx, []).append(selected)
                    choices.append(selected)
                    self.solver.add(z3.Implies(selected, point.active))
                    self.solver.add(z3.Implies(selected, point.medium == intent_medium))
                self.tracked(
                    z3.PbEq([(choice, 1) for choice in choices], 1)
                    if choices
                    else z3.BoolVal(False),
                    handle.name,
                    f"exactly one {side} connection point",
                )

        for index, point in enumerate(self.points):
            uses = uses_by_point.get(index)
            bound = (
                point.existing is not None
                and point_connection(point.existing) is not None
            )
            if uses:
                self.solver.add(z3.PbLe([(use, 1) for use in uses], 0 if bound else 1))

        for host, variable, active, properties in _property_hosts(
            self.points, self.handles, self.intent_mediums
        ):
            for prop in properties:
                stated = _of_medium(prop)
                if stated is None:
                    continue
                compatible = [
                    self.enum_ids[value.iri]
                    for value in self.media
                    if value.compatible_with(stated)
                ]
                self.tracked(
                    z3.Implies(
                        active, z3.Or([variable == item for item in compatible])
                    ),
                    prop.name,
                    f"ofMedium {_local(stated.iri)} must be compatible with the "
                    f"medium of {host}",
                )

    def _possible_medium_ids(self, point: _Point) -> set[int]:
        stated = _stated_medium(point)
        if stated is not None and stated.iri in self.enum_ids:
            return {self.enum_ids[stated.iri]}
        return {
            self.enum_ids[value.iri]
            for value in _matching_media(self._roots_for(point), self.media)
        }

    def _medium_affinity_penalty(self) -> z3.ArithRef:
        """Penalty for differing media on ports with overlapping permissions.

        This is a preference, not a physical preservation rule. Hard
        constraints come from SHACL domains and endpoints; the objective ranks
        otherwise-valid assignments by medium coherence per piece of equipment.
        """
        # Precompute allowed medium sets once per point instead of inside the
        # O(k^2) pairwise loop.
        allowed = {point: self._possible_medium_ids(point) for point in self.points}
        penalties: list[z3.ArithRef] = []
        for entity in self.entities:
            owned = [point for point in self.points if point.owner is entity]
            for index, left in enumerate(owned):
                left_media = allowed[left]
                for right in owned[index + 1 :]:
                    if not (left_media & allowed[right]):
                        continue
                    penalties.append(
                        z3.If(
                            z3.And(
                                left.active, right.active, left.medium != right.medium
                            ),
                            1,
                            0,
                        )
                    )
        return z3.Sum(penalties) if penalties else z3.IntVal(0)

    def _minimize_active(self) -> None:
        candidates = [point.active for point in self.points if point.existing is None]
        if candidates:
            self._minimize_expression(
                z3.Sum([z3.If(active, 1, 0) for active in candidates])
            )

    def _minimize_expression(self, expression: z3.ArithRef) -> None:
        """Constrain an integer objective to its minimum using the core solver.

        Probes strictly tighter bounds under push/pop and commits the optimum
        as an equality so subsequent optimization and uniqueness queries keep it.
        """
        while self.solver.check() == z3.sat:
            evaluated = z3.simplify(
                self.solver.model().eval(expression, model_completion=True)
            )
            value = evaluated.as_long()
            self.solver.push()
            self.solver.add(expression < value)
            if self.solver.check() == z3.unsat:
                self.solver.pop()
                self.solver.add(expression == value)
                return
            self.solver.pop()
            self.solver.add(expression < value)

    def _check_uniqueness(self, assignment: z3.ModelRef) -> _ComponentResult | None:
        observables = _observable_expressions(
            self.entities,
            self.points,
            self.handles,
            self.point_selections,
            self.intent_mediums,
        )
        values = [assignment.eval(expr, model_completion=True) for expr in observables]
        # Block this observable tuple and search for an equally preferred
        # alternative; differences in inactive candidates or interchangeable
        # point identities are intentionally excluded from observables.
        self.solver.push()
        self.solver.add(
            z3.Or([expr != value for expr, value in zip(observables, values)])
        )
        ambiguous = self.solver.check() == z3.sat
        differences: tuple[str, ...] = ()
        if ambiguous:
            alternate = self.solver.model()
            differences = tuple(
                f"{expr}={value}/{alternate.eval(expr, model_completion=True)}"
                for expr, value in zip(observables, values)
                if not z3.is_true(
                    z3.simplify(value == alternate.eval(expr, model_completion=True))
                )
            )
        self.solver.pop()
        if not ambiguous:
            return None
        names = ", ".join(handle.name for handle in self.handles) or ", ".join(
            sorted(entity.name for entity in self.entities)
        )
        return _ComponentResult(
            ResolutionReport(
                "underconstrained",
                (
                    ResolutionIssue(
                        f"connection or named point choices remain ambiguous: {names}; "
                        "fix a point direction or medium, or connect it to equipment "
                        "that determines the choice",
                        differences,
                    ),
                ),
            ),
            None,
        )

    def _extract_plan(self, model: z3.ModelRef) -> _Plan:
        results: dict[int, _PointResult] = {}
        materialized: list[_PointResult] = []
        for index, point in enumerate(self.points):
            if z3.is_true(model.eval(point.active, model_completion=True)):
                result = _PointResult(
                    point.owner,
                    point.cls,
                    point.name,
                    self.by_id[
                        model.eval(point.medium, model_completion=True).as_long()
                    ],
                    point.existing,
                    point.authored,
                )
                results[index] = result
                materialized.append(result)
        intent_results: list[_IntentResult] = []
        for handle in self.handles:
            selected = [
                index
                for index in results
                if z3.is_true(
                    model.eval(
                        self.point_selections.get(
                            (handle.identifier, index), z3.BoolVal(False)
                        ),
                        model_completion=True,
                    )
                )
            ]
            source_owner = _owner(handle.source)
            target_owner = _owner(handle.target)
            source_index = next(
                index for index in selected if self.points[index].owner is source_owner
            )
            target_index = next(
                index for index in selected if self.points[index].owner is target_owner
            )
            medium = self.by_id[
                model.eval(
                    self.intent_mediums[handle.identifier], model_completion=True
                ).as_long()
            ]
            connection_class = handle.connection_class or _connection_class(
                self.registry, medium
            )
            intent_results.append(
                _IntentResult(
                    handle,
                    results[source_index],
                    results[target_index],
                    medium,
                    connection_class,
                )
            )
        return _Plan(tuple(materialized), tuple(intent_results))


def _property_hosts(
    points: list[_Point],
    handles: list[ConnectionHandle],
    intent_mediums: dict[int, z3.ArithRef],
) -> Iterable[tuple[str, z3.ArithRef, z3.BoolRef, Iterable[Entity]]]:
    """Each solved medium with the properties attached to its host.

    223P requires a property's ``ofMedium`` to be compatible with the
    ``hasMedium`` of the entity it describes, so these properties constrain
    the medium the solver chooses.
    """
    for handle in handles:
        yield (
            handle.name,
            intent_mediums[handle.identifier],
            z3.BoolVal(True),
            handle._assignments.get("has_property", ()),
        )
    for point in points:
        if point.authored is not None:
            properties: Iterable[Entity] = point.authored._properties
        elif point.existing is not None:
            properties = getattr(point.existing, "has_property", ())
        else:
            continue
        yield point.name, point.medium, point.active, properties


def _of_medium(prop: Entity) -> EnumValue | None:
    return getattr(prop, "of_medium") if _has_of_medium(prop) else None


def _has_of_medium(prop: Entity) -> bool:
    return any("of_medium" in cls.__dict__ for cls in type(prop).__mro__)


def _property_media_key(properties: Iterable[Entity]) -> tuple[Any, ...]:
    return tuple(
        sorted(
            (prop.name, medium.iri if (medium := _of_medium(prop)) else None)
            for prop in properties
        )
    )


def _relevant_media(
    entities: Iterable[Entity], handles: Iterable[ConnectionHandle]
) -> list[EnumValue]:
    values: dict[str, EnumValue] = {}
    entities = tuple(entities)
    registry = Registry.compose(entity.meta.registry for entity in entities)
    roots: set[str] = set()
    for entity in entities:
        for slot in _all_slots(type(entity)) + _constraint_slots(type(entity)):
            roots.update(_slot_roots(slot))
        for cp in concrete_points(entity):
            medium = getattr(cp, "medium")
            if medium is not None:
                values[medium.iri] = medium
        for port in entity.meta.model._port_intents:
            if port.owner is entity and port.medium is not None:
                values[port.medium.iri] = port.medium
    for handle in handles:
        if handle.medium is not None:
            values[handle.medium.iri] = handle.medium
    for iri in roots:
        if iri in registry.enums_by_iri:
            values[iri] = registry.enums_by_iri[iri]
    if not values:
        root = registry.enums_by_iri.get(terms.SUBSTANCE_MEDIUM.iri)
        if root is not None:
            values[root.iri] = root
    return sorted(values.values(), key=lambda value: value.iri)


def _make_points(
    entity: Entity, incident: dict[str, int], slots: list[CPSlot]
) -> list[_Point]:
    registry = entity.meta.registry
    points: list[_Point] = []
    for cp in concrete_points(entity):
        points.append(
            _Point(
                entity,
                type(cp),
                cp.name,
                z3.BoolVal(True),
                z3.Int(f"existing_{_safe(cp.name)}_medium"),
                cp,
            )
        )
    for port in entity.meta.model._port_intents:
        if port.owner is not entity:
            continue
        directions = (
            (port.direction,) if isinstance(port.direction, str) else port.direction
        )
        for direction_index, direction in enumerate(directions):
            points.append(
                _Point(
                    entity,
                    registry.by_iri[terms.DIRECTIONS[direction].iri],
                    port.name,
                    z3.BoolVal(True)
                    if len(directions) == 1
                    else z3.Bool(
                        f"authored_{_safe(port.name)}_{direction_index}_active"
                    ),
                    z3.Int(f"authored_{_safe(port.name)}_medium"),
                    authored=port,
                )
            )
    classes: dict[type[Entity], int] = {}
    # Slots of one class add up: an inlet for water and another for
    # electricity need two inlets. A slot whose maximum is 0 forbids points.
    for slot in slots:
        if slot.max_count == 0:
            continue
        cls = registry.resolve(slot.cp_class)
        classes[cls] = classes.get(cls, 0) + max(slot.min_count, slot.max_count or 0)
    for cls in classes:
        direction = _direction_of(cls)
        for side in ("in", "out"):
            if direction in {side, "bi"}:
                classes[cls] = max(classes[cls], incident[side])
    # Shape slots are lower bounds, not a closed list: SHACL leaves other
    # connection points open, so a direction no slot covers gets generic
    # points. Shape maximums still bound the total.
    covered = {_direction_of(cls) for cls in classes}
    for direction in ("in", "out"):
        if incident[direction] and not covered & {direction, "bi"}:
            point_class = terms.DIRECTIONS[direction]
            classes[registry.by_iri[point_class.iri]] = incident[direction]
    existing_names = {point.name for point in points}
    for cls, count in sorted(classes.items(), key=lambda item: item[0].__name__):
        existing_count = sum(
            point.existing is not None and point.existing.meta.is_a(cls)
            for point in points
        )
        count = max(count - existing_count, 0)
        direction = _direction_of(cls)
        for offset in range(count):
            base = f"{entity.name}-{direction}"
            name = base if offset == 0 else f"{base}_{offset + 1}"
            while name in existing_names:
                offset += 1
                name = f"{base}_{offset + 1}"
            existing_names.add(name)
            points.append(
                _Point(
                    entity,
                    cls,
                    name,
                    z3.Bool(
                        f"point_{_safe(entity.name)}_{_safe(cls.__name__)}_{offset}"
                    ),
                    z3.Int(
                        f"point_{_safe(entity.name)}_{_safe(cls.__name__)}_{offset}_medium"
                    ),
                )
            )
    return points


def _eligible(
    points: list[_Point], endpoint: Entity | PortHandle | PointGroupRef, direction: str
) -> list[_Point]:
    from .core.points import PointGroupRef

    return [
        point
        for point in points
        if point.owner is _owner(endpoint)
        and (
            not isinstance(endpoint, PointGroupRef)
            or point.authored in {reference._port for reference in endpoint.points}
        )
        and (not isinstance(endpoint, PortHandle) or point.authored is endpoint)
        and (
            isinstance(endpoint, (PortHandle, PointGroupRef))
            or getattr(endpoint, "owner", None) is None
            or point.existing is endpoint
        )
        and _direction_of(point.cls) in {direction, "bi"}
    ]


def _point_roots(point: _Point | _PointResult) -> set[str]:
    registry = point.owner.meta.registry
    return {
        root
        for slot in _all_slots(type(point.owner)) + _constraint_slots(type(point.owner))
        if point.cls.meta.is_a(registry.resolve(slot.cp_class))
        for root in _slot_roots(slot)
    }


def _stated_medium(point: _Point | _PointResult) -> EnumValue | None:
    """The medium the user gave this port or concrete point, if any."""
    if point.authored is not None:
        return point.authored.medium
    if point.existing is not None:
        return getattr(point.existing, "medium")
    return None


def _matching_media(
    roots: Iterable[str], media: Iterable[EnumValue]
) -> tuple[EnumValue, ...]:
    """Select descendants of any root; empty roots impose no restriction."""
    roots = tuple(roots)
    return tuple(
        value for value in media if not roots or any(value.is_a(root) for root in roots)
    )


def _observable_expressions(
    entities: set[Entity],
    points: list[_Point],
    handles: list[ConnectionHandle],
    selections: dict[tuple[int, int], z3.BoolRef],
    intent_mediums: dict[int, z3.ArithRef],
) -> list[z3.ArithRef]:
    # Compare group counts so swapping identical inlet-1/inlet-2 is not ambiguity.
    # _selection_group() preserves distinctions from names, labels, and symmetry keys.
    expressions: list[z3.ArithRef] = list(intent_mediums.values())
    for point in points:
        if point.authored is not None:
            expressions.append(z3.If(point.active, point.medium, -1))
    for entity in sorted(entities, key=lambda item: item.name):
        classes = sorted(
            {point.cls for point in points if point.owner is entity},
            key=lambda cls: cls.__name__,
        )
        for cls in classes:
            expressions.append(
                z3.Sum(
                    [
                        z3.If(point.active, 1, 0)
                        for point in points
                        if point.owner is entity and point.cls is cls
                    ]
                )
            )
    for handle in handles:
        for side_endpoint in (handle.source, handle.target):
            side_owner = _owner(side_endpoint)
            groups: dict[tuple[str, str], list[int]] = {}
            for index, point in enumerate(points):
                if point.owner is not side_owner:
                    continue
                key = _selection_group(point)
                groups.setdefault(key, []).append(index)
            for indexes in groups.values():
                expressions.append(
                    z3.Sum(
                        [
                            z3.If(
                                selections.get(
                                    (handle.identifier, index), z3.BoolVal(False)
                                ),
                                1,
                                0,
                            )
                            for index in indexes
                        ]
                    )
                )
    return expressions


def _selection_group(point: _Point) -> tuple[str, str]:
    """Group truly interchangeable points while preserving named choices."""
    if point.authored is not None:
        key = point.authored.symmetry_key or point.authored.name
        return ("authored", key)
    if point.existing is not None:
        existing = point.existing
        if getattr(existing, "_from_shape", False) and (
            point_connection(existing) is None
        ):
            medium = getattr(existing, "medium")
            label = existing.label if existing.label != existing.name else ""
            return ("shape", f"{type(existing).__name__} {medium.iri} {label}")
        return ("existing", existing.name)
    return ("generated", point.cls.__name__)


def _connection_class(registry: Registry, medium: EnumValue) -> type[Entity]:
    # Walk all enum parents breadth-first so multi-parent enum hierarchies find
    # the nearest configured Connection subclass instead of only primary parent.
    frontier: deque[EnumValue] = deque([medium])
    seen: set[str] = set()
    while frontier:
        node = frontier.popleft()
        if node.iri in seen:
            continue
        seen.add(node.iri)
        name = registry.connection_classes.get(node.iri)
        if name is not None:
            return registry.resolve(name)
        frontier.extend(node.parents)
    return registry.by_iri[terms.CONNECTION.iri]


def _materialize(build: Snapshot, plans: tuple[_Plan, ...]) -> None:
    # Create concrete objects before resolving cross-plan deferred links.
    # Translate authored entity references through the build's identity maps.
    model = build.source
    snapshot, mapping = build.model, build.entities
    point_entities: dict[tuple[int, str], Entity] = {}
    connection_entities = build.connections
    explanations = build.explanations
    authored_points: dict[PortHandle, Entity] = {}
    for plan in plans:
        for point in plan.points:
            key = (id(point.owner), point.name)
            if point.existing is not None:
                point_entities[key] = mapping[point.existing]
                continue
            owner = mapping[point.owner]
            point_entities[key] = point.cls(
                point.name,
                medium=point.medium,
                owner=owner,
                label=(
                    point.authored.label
                    if point.authored and point.authored.label
                    else None
                ),
                model=snapshot,
            )
            if point.authored is not None:
                authored_points[point.authored] = point_entities[key]
        for intent in plan.intents:
            source = point_entities[(id(intent.source.owner), intent.source.name)]
            target = point_entities[(id(intent.target.owner), intent.target.name)]
            connection = intent.connection_class(
                intent.handle.name,
                connects_at=[source, target],
                medium=intent.medium,
                label=intent.handle.label,
                comment=intent.handle.comment,
                model=snapshot,
            )
            for name, value in intent.handle._assignments.items():
                setattr(connection, name, build.copy(value))
            connection_entities[intent.handle.identifier] = connection
            explanations[intent.handle.identifier] = _explain_intent(intent)
    for handle, point in authored_points.items():
        if handle.roles:
            setattr(point, "has_role", handle.roles)
        for prop in handle._properties:
            getattr(point, "has_property").add(mapping[prop])
        for authored_system in handle._boundary_systems:
            system = mapping[authored_system]
            getattr(system, "has_boundary_connection_point").add(point)
        if handle.paired_with is not None and handle.paired_with in authored_points:
            setattr(
                point,
                "paired_with",
                authored_points[handle.paired_with],
            )
        target = handle.maps_to
        if isinstance(target, PortHandle):
            setattr(point, "maps_to", authored_points[target])
        elif target is not None:
            setattr(point, "maps_to", mapping[target])
    for authored_system, authored_members in model._system_intents:
        system = mapping[authored_system]
        members = set(authored_members)
        for plan in plans:
            for intent in plan.intents:
                source_inside = intent.source.owner in members
                target_inside = intent.target.owner in members
                if source_inside == target_inside:
                    continue
                boundary = intent.source if source_inside else intent.target
                point = point_entities[(id(boundary.owner), boundary.name)]
                getattr(system, "has_boundary_connection_point").add(point)
    # Propagate resolved medium to properties attached to newly materialized
    # points and connections (matters for loaded snapshots where finish_snapshot
    # deliberately skips pre-existing loaded entities).
    if snapshot._loaded_triples is not None:
        for host in (*authored_points.values(), *connection_entities.values()):
            propagate_medium(host)
    _place_deferred_links(snapshot, authored_points, connection_entities)


def _explain_intent(intent: _IntentResult) -> ResolutionExplanation:
    """Classify the strongest authored or inferred source of a medium."""
    handle = intent.handle
    evidence = [
        f"selected {intent.source.cls.__name__} {intent.source.name}",
        f"selected {intent.target.cls.__name__} {intent.target.name}",
    ]
    if handle.medium is not None:
        reason = "explicit connection"
        evidence.append(f"{handle.name}.medium = {_local(handle.medium.iri)}")
    else:
        explicit = _point_medium_evidence(intent.source) or _point_medium_evidence(
            intent.target
        )
        paired = _paired_medium_evidence(intent.source) or _paired_medium_evidence(
            intent.target
        )
        if explicit is not None:
            reason = "explicit port"
            evidence.append(explicit)
        elif paired is not None:
            reason = "paired port"
            evidence.append(paired)
        elif _ontology_determines_medium(intent):
            reason = "ontology constraint"
            evidence.append("connection-point SHACL domains admit one medium")
        else:
            reason = "affinity preference"
            evidence.append(
                "the solver minimized medium changes among otherwise valid choices"
            )
    return ResolutionExplanation(
        connection=handle.name,
        medium=intent.medium,
        source_point=intent.source.name,
        target_point=intent.target.name,
        medium_reason=reason,
        evidence=tuple(evidence),
    )


def _point_medium_evidence(point: _PointResult) -> str | None:
    medium = _stated_medium(point)
    if medium is None:
        return None
    origin = point.authored if point.authored is not None else point.existing
    assert origin is not None
    return f"{origin.name}.medium = {_local(medium.iri)}"


def _paired_medium_evidence(point: _PointResult) -> str | None:
    if point.authored is not None and point.authored.paired_with is not None:
        paired = point.authored.paired_with
        if paired.medium is not None:
            return (
                f"{point.authored.name} is paired with {paired.name}, "
                f"whose medium is {_local(paired.medium.iri)}"
            )
    if point.existing is not None:
        paired = getattr(point.existing, "paired_with", None)
        medium = getattr(paired, "medium", None) if paired is not None else None
        if medium is not None:
            assert paired is not None
            return (
                f"{point.existing.name} is paired with {paired.name}, "
                f"whose medium is {_local(medium.iri)}"
            )
    return None


def _ontology_determines_medium(intent: _IntentResult) -> bool:
    source_roots = _point_roots(intent.source)
    target_roots = _point_roots(intent.target)
    roots = source_roots | target_roots
    if not roots:
        return False
    registry = intent.source.owner.meta.registry
    allowed = {
        value.iri for value in _matching_media(roots, registry.enums_by_iri.values())
    }
    return allowed == {intent.medium.iri}


def _owner(endpoint: Entity | PortHandle | PointGroupRef) -> Entity:
    from .core.points import endpoint_owner

    return endpoint_owner(endpoint)


def _place_deferred_links(
    snapshot: Model,
    points: dict[PortHandle, Entity],
    connections: dict[int, Entity],
) -> None:
    """Replace ports and connection handles in links with concrete entities."""

    def concrete(entity: Entity, name: str, value: Any) -> Any:
        if isinstance(value, PortHandle):
            if value not in points:
                raise ModelingError(
                    f"{entity.name}.{name}: port {value.name!r} was not resolved"
                )
            return points[value]
        if isinstance(value, ConnectionHandle):
            if value.identifier not in connections:
                raise ModelingError(
                    f"{entity.name}.{name}: connection {value.name!r} was not resolved"
                )
            return connections[value.identifier]
        return value

    for entity in snapshot.entities:
        specs = type(entity)._effective_specs()
        for name, value in list(entity._data.items()):
            if isinstance(value, list):
                updated = [concrete(entity, name, item) for item in value]
                if any(a is not b for a, b in zip(value, updated)):
                    entity._data[name] = updated
                    if snapshot._loaded_triples is not None and name in specs:
                        snapshot._touch((entity, specs[name].predicate))
            else:
                updated = concrete(entity, name, value)
                if updated is not value:
                    entity._data[name] = updated
                    if snapshot._loaded_triples is not None and name in specs:
                        snapshot._touch((entity, specs[name].predicate))


def _all_slots(cls: type[Entity]) -> list[CPSlot]:
    return list(_port_requirements(cls)[0])


def _all_constraints(cls: type[Entity]) -> list[CPConstraint]:
    return list(_port_requirements(cls)[1])


def _constraint_slots(cls: type[Entity]) -> list[CPSlot]:
    slots: list[CPSlot] = []

    def visit(constraint: CPConstraint) -> None:
        if constraint.slot is not None:
            slots.append(constraint.slot)
        for child in constraint.children:
            visit(child)

    for constraint in _all_constraints(cls):
        if not _contains_opaque(constraint):
            visit(constraint)
    return slots


def _contains_opaque(constraint: CPConstraint) -> bool:
    return constraint.operator == "opaque" or any(
        _contains_opaque(child) for child in constraint.children
    )


def _slot_roots(slot: CPSlot) -> tuple[str, ...]:
    if slot.medium_options:
        return slot.medium_options
    return (slot.medium,) if slot.medium is not None else ()


def _direction_of(cls: type[Entity]) -> str:
    from .domain223 import point_direction

    direction = point_direction(cls)
    if direction is None:
        raise ModelingError(f"{cls.meta.iri}: missing point direction")
    return direction


def _safe(value: str) -> str:
    return "".join(character if character.isalnum() else "_" for character in value)
