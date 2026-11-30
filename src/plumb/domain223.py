"""Internal S223 capabilities shared by S223, WaTr, and their configurations.

All S223 vocabulary interpretation — connection negotiation, eager fixed-medium
points, named-point authoring/restoration, system scopes, properties/sensors/
actuators, and topology walks — lives here behind the single ``S223_DOMAIN``
singleton attached to ``Registry._domain``.

Keeping these operations on the domain singleton instead of hanging a separate
``_CONNECTOR`` object on ``Connectable`` or stashing S223 helpers inside
``plumb.qudt`` means:
- ``plumb.core`` stays free of S223/QUDT imports,
- ``plumb.qudt`` stays a pure QUDT vocabulary package,
- extension registries (like WaTr) merge ``connection_classes`` and
  ``sensor_classes`` via ``Registry.include()`` without forcing nominal view
  subclasses just to swap connector policy, and
- native planning (``solver223`` / Z3) is still imported lazily only when a
  model actually holds deferred intentions.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from typing import TYPE_CHECKING, Any, Literal, TypeGuard, TypeVar, cast

from . import terms223 as terms
from .core import containment as _containment
from .core.errors import ModelingError
from .core.meta import Registry, _port_requirements
from .core.points import PointGroupRef, PointRef, endpoint_owner
from .core.property_schema import (
    PropertyCapability,
    PropertySchema,
    PropertySet,
    QuantityAmount,
    QuantityDefinition,
)

if TYPE_CHECKING:
    from .core import ConnectionHandle, Entity, EnumValue, Model, PortHandle, TermValue
    from .core.lifecycle import Plan
    from .core.traversal import Direction, Hop

_QUDT = "http://qudt.org/schema/qudt/"
_OBSERVATION_LOCATIONS = (
    terms.CONNECTABLE.iri,
    terms.CONNECTION.iri,
    terms.CONNECTION_POINT.iri,
)
_QUANTITY_CLASSES: dict[PropertyCapability, terms.Class] = {
    "static": terms.QUANTIFIABLE_PROPERTY,
    "observable": terms.QUANTIFIABLE_OBSERVABLE_PROPERTY,
    "actuatable": terms.QUANTIFIABLE_ACTUATABLE_PROPERTY,
}
_PropertyT = TypeVar("_PropertyT", bound="Entity")


def point_direction(cls: type[Entity]) -> str | None:
    """Read semantic point ancestry, independently of Python MRO repair."""
    directions = {
        direction
        for direction, term in terms.DIRECTIONS.items()
        if cls.meta.is_a(term.iri)
    }
    if len(directions) > 1:
        raise ModelingError(f"{cls.meta.iri}: ambiguous point direction")
    if directions:
        return directions.pop()
    return "bi" if cls.meta.is_a(terms.CONNECTION_POINT.iri) else None


class _S223Domain:
    #: Conventional prefix for standard223# whose final path segment is not "s223".
    prefixes: Mapping[str, str] = {terms.NS: "s223"}

    def plan(self, model: Model) -> Plan | None:
        # Return before importing solver223 whenever a model has no deferred
        # intentions so plain/concrete loaded graphs never pay the Z3 import.
        if not (model._connection_intents or model._port_intents):
            return None
        from .solver223 import plan_model

        return plan_model(model)

    def initialize(self, entity: Entity) -> None:
        m = entity.meta.model
        declarations = type(entity)._point_declarations
        if declarations:
            for point_name, declaration in declarations.items():
                refs = []
                for index in range(declaration.count):
                    local = (
                        point_name
                        if declaration.count == 1
                        else f"{point_name}-{index + 1}"
                    )
                    port = m._defer_port(
                        entity,
                        f"{entity.name}-{local}",
                        declaration.direction,
                        medium=declaration.medium,
                        label=declaration.label,
                        fixed_medium=True,
                    )
                    # Members of one named group are interchangeable to the solver.
                    port.symmetry_key = point_name
                    refs.append(PointRef(entity, local, port))
                entity._named_points[point_name] = (
                    refs[0]
                    if len(refs) == 1
                    else PointGroupRef(entity, point_name, tuple(refs))
                )

    def on_create(self, entity: Entity) -> None:
        """Materialize shape-required connection points whose medium is fixed.

        A fresh ``Fan()`` immediately owns its air inlet and outlet so authors
        can inspect, label, or map them before resolution. Slots without a
        medium or whose medium has enum descendants (e.g. WaTr's ``Mix-Fluid``)
        stay lazy for the solver so adjacent intentions can narrow them.
        """
        if not entity.meta.is_a(terms.CONNECTABLE.iri):
            return
        registry = entity.meta.registry
        with _containment.suppressed():
            existing = list(getattr(entity, terms.HAS_CONNECTION_POINT.attribute))
            for slot in _port_requirements(type(entity))[0]:
                if slot.medium is None:
                    continue
                slot_cls = registry.resolve(slot.cp_class)
                medium = registry.resolve_enum(slot.medium)
                # A shape class with enum descendants is a domain, not one
                # exact value. Leave those points for the solver so adjacent
                # intentions can select Water, Sludge, etc. Check value.parents
                # (not only primary value.parent) for multi-parent enum DAGs.
                if any(
                    medium in value.parents for value in registry.enums_by_iri.values()
                ):
                    continue
                already = sum(
                    1
                    for cp in existing
                    if cp.meta.is_a(slot_cls)
                    and getattr(cp, terms.HAS_MEDIUM.attribute) is not None
                    and getattr(cp, terms.HAS_MEDIUM.attribute).is_a(medium)
                )
                already += sum(
                    1
                    for port in entity.meta.model._port_intents
                    if port.owner is entity
                    and slot.direction
                    in (
                        (port.direction,)
                        if isinstance(port.direction, str)
                        else port.direction
                    )
                    and port.medium is not None
                    and port.medium.is_a(medium)
                    and (slot.label is None or port.label == slot.label)
                )
                model = entity.meta.model
                for _ in range(max(slot.min_count - already, 0)):
                    cp = slot_cls(
                        model._unique_name(f"{entity.name}-{slot.direction}"),
                        medium=medium,
                        owner=entity,
                        model=model,
                    )
                    # Points made here are interchangeable until connected
                    # or labelled; the solver must not treat them as choices.
                    setattr(cp, "_from_shape", True)
                    existing.append(cp)

    def connect(
        self,
        a: Entity | PortHandle | PointRef | PointGroupRef,
        b: Entity | PortHandle | PointRef | PointGroupRef,
        *,
        medium: EnumValue | None = None,
        connection: type[Entity] | None = None,
        name: str | None = None,
        ports: Literal["match", "new"] = "match",
    ) -> ConnectionHandle:
        """Record a deferred connection intention and return its handle.

        With ``ports="new"``, bare equipment endpoints first get a fresh
        directed port each (``<name>-out`` / ``<name>-in``), so the
        connection never reuses an existing point.
        """
        if not endpoint_owner(a).meta.is_a(terms.CONNECTABLE.iri):
            raise TypeError(
                f"{type(a).__name__} does not participate in flow connections"
            )
        if isinstance(a, PointRef):
            a = a._port
        if isinstance(b, PointRef):
            b = b._port
        model = endpoint_owner(a).meta.model
        if ports == "match" or not (_is_equipment(a) or _is_equipment(b)):
            return model._defer_connection(
                a, b, medium=medium, connection=connection, name=name
            )
        if endpoint_owner(b).meta.model is not model:
            raise ModelingError("connection endpoints must belong to the same Model")
        with model._atomic():
            if _is_equipment(a):
                a = self._new_port(a, "out", medium)
            if _is_equipment(b):
                b = self._new_port(b, "in", medium)
            return model._defer_connection(
                a, b, medium=medium, connection=connection, name=name
            )

    def _new_port(
        self, entity: Entity, direction: str, medium: EnumValue | None
    ) -> PortHandle:
        """Declare one more port on ``entity`` unless its shapes forbid it."""
        maximum = type(entity)._shape_max_ports
        if maximum is not None and len(entity.ports) >= maximum:
            raise ModelingError(f"{entity.name}: shape prohibits additional ports")
        name = entity.meta.model._unique_name(f"{entity.name}-{direction}")
        return entity.port(name, direction=direction, medium=medium)

    def restore(self, entity: Entity, *, strict: bool) -> None:
        if type(entity)._point_declarations:
            restore_named_points(
                entity, type(entity)._point_declarations, strict=strict
            )

    def finish_snapshot(self, model: Model) -> None:
        if model._loaded_triples is not None:
            # For loaded snapshots, avoid rewriting pre-existing loaded
            # properties; only refresh named-point references on entities that
            # still hold deferred PortHandles from newly authored configurations.
            for entity in model:
                if entity.meta.registry._domain is not self:
                    continue
                if _has_deferred_named_points(entity):
                    self.restore(entity, strict=True)
            return
        for entity in model:
            if entity.meta.registry._domain is not self:
                continue
            propagate_medium(entity)
        for entity in model:
            if entity.meta.registry._domain is self:
                self.restore(entity, strict=True)

    def boundary(self, entity: Entity, points: tuple[Any, ...]) -> None:
        if not hasattr(entity, terms.HAS_BOUNDARY_CONNECTION_POINT.attribute):
            raise TypeError(
                f"{type(entity).__name__} has no boundary connection points"
            )
        from .core.resolution import PortHandle

        entity._model._assert_mutable()
        boundary_points = getattr(entity, terms.HAS_BOUNDARY_CONNECTION_POINT.attribute)
        for point in points:
            if isinstance(point, PointRef):
                point = point._port
            if isinstance(point, PortHandle):
                if point._model is not entity._model:
                    raise ValueError("boundary port must belong to the same Model")
                if entity not in point._boundary_systems:
                    entity._model._append_item(point, "_boundary_systems", entity)
                    entity._model._touch()
            else:
                boundary_points.add(point)

    def port(
        self,
        entity: Entity,
        name: str,
        *,
        direction: str,
        medium: EnumValue | None,
        label: str | None,
    ) -> PortHandle:
        if not entity.meta.is_a(terms.CONNECTABLE.iri):
            raise TypeError(f"{type(entity).__name__} has no connection points")
        return entity.meta.model._defer_port(
            entity, name, direction, medium=medium, label=label
        )

    def ports(self, entity: Entity) -> tuple[Entity | PortHandle, ...]:
        return concrete_points(entity) + tuple(
            port for port in entity.meta.model._port_intents if port.owner is entity
        )

    def resolve_point(self, snapshot: Model, reference: PointRef) -> Entity:
        owner = snapshot[reference.owner.name]
        for point in concrete_points(owner):
            if point.name == reference._port.name:
                return point
        raise KeyError(
            f"point {reference.owner.name}.{reference.name} was not resolved"
        )

    def connection_type(self, handle: ConnectionHandle) -> type[Entity]:
        registry = Registry.for_entities(
            [endpoint_owner(handle.source), endpoint_owner(handle.target)],
            values=[handle.medium],
        )
        return registry.by_iri[terms.CONNECTION.iri]

    def check_mapping(self, port: PortHandle, target: object) -> None:
        from .core import Entity, PortHandle

        if not isinstance(target, PortHandle) and not (
            isinstance(target, Entity) and target.meta.is_a(terms.CONNECTION_POINT.iri)
        ):
            raise TypeError(
                f"{port.owner.name}.{port.name}.maps_to takes a port or "
                f"connection point, got {type(target).__name__}"
            )
        if target._model is not port._model:
            raise ValueError(
                f"{port.owner.name}.{port.name}.maps_to: target belongs to another Model"
            )
        if target is port or endpoint_owner(target) is port.owner:
            raise ModelingError(
                f"{port.owner.name}.{port.name} cannot map to a point of its own "
                "equipment; maps_to names a point of the containing equipment"
            )

    def create_system(
        self, model: Model, name: str, label: str | None, candidates: list[Entity]
    ) -> Entity:
        members = tuple(
            entity
            for entity in candidates
            if entity.meta.is_a(terms.CONNECTABLE.iri)
            or entity.meta.is_a(terms.SYSTEM.iri)
        )
        if not members:
            raise ModelingError(f"system {name!r} has no equipment members")
        registry = Registry.for_entities(members)
        system_cls = registry.by_iri[terms.SYSTEM.iri]
        system = system_cls(name, label=label, has_member=members, model=model)
        model._append_item(model, "_system_intents", (system, members))
        return system

    def quantity(
        self,
        target: Entity | PortHandle | ConnectionHandle,
        name: str,
        value: float | QuantityAmount,
        *,
        unit: TermValue | None = None,
        kind: TermValue,
        capability: PropertyCapability = "static",
        label: str | None = None,
        **properties: Any,
    ) -> Entity:
        from .core.entity import Entity

        if isinstance(target, Entity) and not hasattr(
            target, terms.HAS_PROPERTY.attribute
        ):
            raise TypeError(f"{type(target).__name__} does not support has_property")
        unit = _resolve_unit(value, unit)
        definition = QuantityDefinition(name, "scalar quantity", kind, unit)
        number, selected_unit = definition.unpack(value)
        registry, model = _context(target)
        with model._atomic():
            return _create_quantity(
                _quantity_class(registry, capability),
                name,
                number,
                selected_unit,
                kind,
                of=target,
                label=label,
                **properties,
            )

    def sensor(
        self,
        target: Entity | PortHandle | ConnectionHandle,
        name: str,
        *,
        kind: TermValue | EnumValue,
        unit: TermValue | None = None,
        sensor_class: type[Entity] | None = None,
        value: float | QuantityAmount | EnumValue | None = None,
        label: str | None = None,
        **properties: Any,
    ) -> Entity:
        from .core.entity import Entity

        registry, model = _context(target)
        if isinstance(target, Entity) and not any(
            target.meta.is_a(iri) for iri in _OBSERVATION_LOCATIONS
        ):
            raise TypeError(
                f"{target.type} cannot be a sensor's observation location; use "
                "equipment, a connection, or a connection point"
            )
        base = _require_class(registry, terms.SENSOR)
        if sensor_class is None:
            chosen = registry.sensor_classes.get(kind.iri)
            sensor_class = registry.resolve(chosen) if chosen is not None else base
        elif not (
            isinstance(sensor_class, type)
            and issubclass(sensor_class, Entity)
            and hasattr(sensor_class, "_classinfo")
            and sensor_class.meta.is_a(terms.SENSOR.iri)
        ):
            raise TypeError(
                f"sensor_class must be a Sensor subclass, got {sensor_class!r}"
            )
        constructor: Any = sensor_class
        with model._atomic():
            observed = _dynamic_property(
                target,
                f"{name}-value",
                kind=kind,
                unit=unit,
                value=value,
                capability="observable",
                properties=properties,
            )
            return constructor(
                name,
                has_observation_location=target,
                observes=observed,
                label=label,
                model=model,
            )

    def actuator(
        self,
        target: Entity,
        name: str,
        *,
        kind: TermValue | EnumValue,
        unit: TermValue | None = None,
        value: float | QuantityAmount | EnumValue | None = None,
        label: str | None = None,
        **properties: Any,
    ) -> Entity:
        registry, model = _context(target)
        if not target.meta.is_a(_require_class(registry, terms.EQUIPMENT)):
            raise TypeError(f"{target.type} is not Equipment, so it cannot be actuated")
        with model._atomic():
            command = _dynamic_property(
                target,
                f"{name}-command",
                kind=kind,
                unit=unit,
                value=value,
                capability="actuatable",
                properties=properties,
            )
            getattr(target, terms.ACTUATED_BY_PROPERTY.attribute).add(command)
            return _require_class(registry, terms.ACTUATOR)(
                name,
                actuates=[target],
                actuated_by_property=[command],
                label=label,
                model=model,
            )

    def apply_properties(
        self,
        target: Entity | PortHandle | ConnectionHandle,
        schema: PropertySchema,
        *,
        prefix: str | None = None,
    ) -> PropertySet:
        from .core.entity import Entity

        if isinstance(target, Entity) and not hasattr(
            target, terms.HAS_PROPERTY.attribute
        ):
            raise TypeError(f"{target.type} has no has_property relation")
        registry, model = _context(target)
        model._assert_mutable()
        stem = target.name if prefix is None else prefix
        if not stem:
            raise ValueError("property prefix must not be empty")
        # Validate all quantities and names before creating any entities.
        prepared = []
        for definition in schema._definitions:
            value, unit = definition.unpack(getattr(schema, definition.name))
            name = (
                f"{stem}-{definition.local_name or definition.name.replace('_', '-')}"
            )
            prepared.append((definition, name, value, unit))
        names = [item[1] for item in prepared]
        if len(set(names)) != len(names) or any(
            name in model._by_name or name in model._reserved_names for name in names
        ):
            raise ValueError("property schema would create duplicate model names")
        created: dict[str, Entity] = {}
        with model._atomic(), _containment.suppressed():
            for definition, name, value, unit in prepared:
                properties = dict(definition.properties)
                if definition.of_medium is not None:
                    properties[terms.OF_MEDIUM.attribute] = definition.of_medium
                if definition.of_substance is not None:
                    properties[terms.OF_SUBSTANCE.attribute] = definition.of_substance
                if definition.aspects:
                    properties[terms.HAS_ASPECT.attribute] = definition.aspects
                cls = (
                    registry.by_iri.get(
                        definition.property_class.meta.iri, definition.property_class
                    )
                    if definition.property_class is not None
                    else _quantity_class(registry, "static")
                )
                prop = _create_quantity(
                    cls,
                    name,
                    value,
                    unit,
                    definition.kind,
                    datatype=definition.datatype,
                    of=target,
                    label=definition.label,
                    **properties,
                )
                created[definition.name] = prop
        return PropertySet(created)

    def owner(self, entity: Entity) -> Entity:
        if entity.meta.is_a(terms.CONNECTION_POINT.iri):
            return (
                getattr(entity, terms.IS_CONNECTION_POINT_OF.attribute, None) or entity
            )
        return entity

    def walk(
        self, start: Entity, direction: Direction, **options: Any
    ) -> Iterator[Hop]:
        from .topology223 import walk

        return walk(start, direction, **options)


S223_DOMAIN = _S223Domain()


def _has_deferred_named_points(entity: Entity) -> bool:
    """True if any named-point ref on ``entity`` still wraps an unresolved port."""
    from .core.resolution import PortHandle

    for ref in entity._named_points.values():
        if isinstance(ref, PointRef) and isinstance(ref._port, PortHandle):
            return True
        if isinstance(ref, PointGroupRef) and any(
            isinstance(item._port, PortHandle) for item in ref.points
        ):
            return True
    return False


def _is_equipment(endpoint: object) -> TypeGuard[Entity]:
    """A bare entity that owns connection points (not a port or point)."""
    from .core.entity import Entity

    return isinstance(endpoint, Entity) and hasattr(
        endpoint, terms.HAS_CONNECTION_POINT.attribute
    )


def _context(target: Entity | PortHandle | ConnectionHandle) -> tuple[Registry, Model]:
    """Compose the active schema context for an attachment target.

    Includes medium provenance so a WaTr enum on canonical S223 equipment still
    selects WaTr's sensor and connection policies.
    """
    from .core.entity import Entity
    from .core.resolution import PortHandle

    if isinstance(target, Entity):
        owner = endpoint_owner(target)
        return Registry.for_entities([target, owner]), target.meta.model
    if isinstance(target, PortHandle):
        return Registry.for_entities(
            [target.owner], values=[target.medium]
        ), target._model
    return Registry.for_entities(
        [endpoint_owner(target.source), endpoint_owner(target.target)],
        values=[target.medium],
    ), target._model


def _require_class(registry: Registry, term: terms.Class) -> Any:
    cls = registry.by_iri.get(term.iri)
    if cls is None:
        local = term.iri.rsplit("#", 1)[-1]
        raise TypeError(f"{registry.ontology.name} has no {local} class")
    return cls


def _quantity_class(registry: Registry, capability: PropertyCapability) -> type[Entity]:
    try:
        term = _QUANTITY_CLASSES[capability]
    except KeyError:
        raise ValueError(f"unknown property capability {capability!r}") from None
    return _require_class(registry, term)


def _resolve_unit(
    value: float | QuantityAmount | None, unit: TermValue | None
) -> TermValue:
    if isinstance(value, QuantityAmount):
        if unit is not None and unit.iri != value.unit.iri:
            raise ValueError("explicit amount and unit argument disagree")
        unit = value.unit
    if unit is None:
        raise TypeError("supply unit= or a QuantityAmount")
    return unit


def _attach_property(prop: Entity, of: Entity | ConnectionHandle | PortHandle) -> None:
    from .core.resolution import PortHandle

    if isinstance(of, PortHandle):
        of._model._append_item(of, "_properties", prop)
        of._model._touch()
    else:
        getattr(of, terms.HAS_PROPERTY.attribute).add(prop)


def _create_quantity(
    property_class: type[_PropertyT],
    name: str,
    value: float | None,
    unit: TermValue,
    quantity_kind: TermValue,
    *,
    of: Entity | ConnectionHandle | PortHandle | None = None,
    datatype: str | None = None,
    **properties: Any,
) -> _PropertyT:
    """Instantiate an S223 quantifiable property with QUDT kind and unit."""
    from .core.entity import Entity

    if not unit.is_instance_of(f"{_QUDT}Unit"):
        raise TypeError(f"unit must be a QUDT Unit term, got {unit!r}")
    if not quantity_kind.is_instance_of(f"{_QUDT}QuantityKind"):
        raise TypeError(
            f"quantity_kind must be a QUDT QuantityKind term, got {quantity_kind!r}"
        )
    model = (
        (of.meta.model if isinstance(of, Entity) else of._model)
        if of is not None
        else properties.get("model")
    )
    properties.setdefault("model", model)
    constructor: Any = property_class
    prop = constructor(
        name,
        has_quantity_kind=quantity_kind,
        has_unit=unit,
        has_value=value,
        **properties,
    )
    if datatype is not None and value is not None:
        from rdflib import Literal as RdfLiteral, URIRef

        spec = type(prop)._effective_specs()[terms.HAS_VALUE.attribute]
        prop._set_property(spec, RdfLiteral(value, datatype=URIRef(datatype)))
    if of is not None:
        _attach_property(prop, of)
    return cast(_PropertyT, prop)


def _dynamic_property(
    target: Entity | PortHandle | ConnectionHandle,
    name: str,
    *,
    kind: TermValue | EnumValue,
    unit: TermValue | None,
    value: float | QuantityAmount | EnumValue | None,
    capability: Literal["observable", "actuatable"],
    properties: dict[str, Any],
) -> Entity:
    """Create an observable or actuatable property, quantified or enumerated."""
    from .core.enums import EnumValue

    registry, model = _context(target)
    if isinstance(kind, EnumValue):
        if unit is not None:
            raise TypeError(f"{name}: an enumeration kind takes no unit")
        if value is not None and not (
            isinstance(value, EnumValue) and value is not kind and value.is_a(kind)
        ):
            raise ValueError(f"{name}: value must be a member of {kind!r}")
        term = (
            terms.ENUMERATED_OBSERVABLE_PROPERTY
            if capability == "observable"
            else terms.ENUMERATED_ACTUATABLE_PROPERTY
        )
        prop = _require_class(registry, term)(
            name, has_enumeration_kind=kind, has_value=value, model=model, **properties
        )
        _attach_property(prop, target)
        return prop
    if isinstance(value, EnumValue):
        raise TypeError(f"{name}: a quantity takes a number, not {value!r}")
    selected_unit = _resolve_unit(value, unit)
    # Constructing the definition checks that the unit fits the quantity kind.
    definition = QuantityDefinition(name, "dynamic property", kind, selected_unit)
    number: float | None = None
    if value is not None:
        number, selected_unit = definition.unpack(value)
    return _create_quantity(
        _quantity_class(registry, capability),
        name,
        number,
        selected_unit,
        kind,
        of=target,
        **properties,
    )


def propagate_medium(host: Entity) -> None:
    """Copy a resolved host's ``hasMedium`` onto properties lacking ``ofMedium``."""
    from .core import EnumValue

    medium = getattr(host, terms.HAS_MEDIUM.attribute, None)
    if not isinstance(medium, EnumValue):
        return
    for prop in getattr(host, terms.HAS_PROPERTY.attribute, ()):
        if (
            hasattr(type(prop), terms.OF_MEDIUM.attribute)
            and getattr(prop, terms.OF_MEDIUM.attribute) is None
        ):
            setattr(prop, terms.OF_MEDIUM.attribute, medium)


def concrete_points(entity: Entity) -> tuple[Entity, ...]:
    """Concrete connection points owned by ``entity``.

    Authored models always keep ``has_connection_point`` and ``owner`` in sync
    via inverse descriptors, so reading the attribute directly is O(1). Loaded
    graphs may come from external tools that asserted only one side of the
    inverse pair (e.g. ``isConnectionPointOf`` without ``hasConnectionPoint``),
    so we consult the cached bidirectional topology index in that case.
    """
    if entity.meta.model._loaded_triples is not None:
        from .topology223 import _topology

        return tuple(_topology(entity.meta.model).points.get(entity, ()))
    return tuple(getattr(entity, terms.HAS_CONNECTION_POINT.attribute, ()))


def point_connection(point: Entity) -> Entity | None:
    """The concrete Connection attached to ``point``, if any.

    Falls back to the cached bidirectional topology index on loaded models so
    connections asserted only via ``connectsAt`` still mark points occupied.
    """
    direct = getattr(point, terms.CONNECTS_THROUGH.attribute, None)
    if direct is not None or point.meta.model._loaded_triples is None:
        return direct
    from .topology223 import _topology

    connections = _topology(point.meta.model).connections.get(point, ())
    return connections[0] if connections else None


def restore_named_points(
    entity: Entity, declarations: Mapping[str, Any], *, strict: bool
) -> None:
    """Rebuild generated references from RDF-observable point facts."""
    # Match declared RDF facts, not minted names. Each point can satisfy one
    # declaration; strict mode rejects ambiguous matches.
    candidates = list(concrete_points(entity))
    used: set[Entity] = set()
    for name, declaration in declarations.items():
        direction = terms.DIRECTIONS[declaration.direction]
        medium = declaration.medium
        label = declaration.label
        matching = [
            point
            for point in candidates
            if point not in used
            and point.meta.is_a(direction.iri)
            and (
                medium is None
                or getattr(point, terms.HAS_MEDIUM.attribute, None) is not None
                and getattr(point, terms.HAS_MEDIUM.attribute).iri == medium.iri
            )
            and (label is None or point.label == label)
        ]
        if len(matching) != declaration.count:
            if strict and (matching or declaration.count):
                raise ModelingError(
                    f"cannot identify named point {entity.name}.{name} uniquely "
                    f"from RDF facts (expected {declaration.count}, found {len(matching)})"
                )
            continue
        used.update(matching)
        refs = tuple(
            PointRef(
                entity, name if declaration.count == 1 else f"{name}-{index + 1}", point
            )
            for index, point in enumerate(
                sorted(matching, key=lambda point: point.name)
            )
        )
        entity._named_points[name] = (
            refs[0] if len(refs) == 1 else PointGroupRef(entity, name, refs)
        )
