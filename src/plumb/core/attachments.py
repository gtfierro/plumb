"""Property authoring shared by entities and deferred references."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from .property_schema import QuantityAmount, QuantityDefinition
from .property_schema import apply_properties as _apply_properties

if TYPE_CHECKING:
    from plumb.qudt import PropertyCapability

    from .entity import Entity
    from .enums import EnumValue
    from .resolution import ConnectionHandle, PortHandle
    from .terms import TermValue


def _attachment_target(target: object) -> Entity | PortHandle | ConnectionHandle:
    from .entity import Entity
    from .points import PointRef
    from .resolution import ConnectionHandle, PortHandle

    if isinstance(target, PointRef):
        target = target._port
    if isinstance(target, (Entity, PortHandle, ConnectionHandle)):
        return target
    raise TypeError("target must support RDF properties")


class _PropertyAttachments:
    __slots__ = ()

    apply_properties = _apply_properties

    def quantity(
        self,
        name: str,
        value: float | QuantityAmount,
        *,
        unit: TermValue | None = None,
        kind: TermValue,
        capability: PropertyCapability = "static",
        label: str | None = None,
        **properties: Any,
    ) -> Entity:
        """Create and attach a named S223 quantifiable property here.

        ``capability`` selects a static, observable, or actuatable property.
        Measurement aspects are independent. Pass ``has_aspect`` explicitly.
        A ``QuantityAmount`` supplies its own unit.
        """
        from .entity import Entity

        target = _attachment_target(self)
        if isinstance(target, Entity) and not hasattr(target, "has_property"):
            raise TypeError(f"{type(target).__name__} does not support has_property")
        from plumb.qudt import _context, _create_quantity, _quantity_class

        if isinstance(value, QuantityAmount):
            if unit is not None and unit.iri != value.unit.iri:
                raise ValueError("explicit amount and unit argument disagree")
            unit = value.unit
        if unit is None:
            raise TypeError("supply unit= or a QuantityAmount")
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
        name: str,
        *,
        kind: TermValue | EnumValue,
        unit: TermValue | None = None,
        sensor_class: type[Entity] | None = None,
        value: float | QuantityAmount | EnumValue | None = None,
        label: str | None = None,
        **properties: Any,
    ) -> Entity:
        """Add a sensor that observes a property here.

        Creates an observable ``<name>-value`` property of ``kind`` and a
        sensor named ``name``. Unless ``sensor_class`` is given, the quantity
        kind selects the most specific sensor class, falling back to
        ``Sensor``. Extra keywords such as ``of_medium`` go to the property.
        """
        from .entity import Entity
        from plumb.qudt import _LOCATIONS, _context, _dynamic_property, _s223_class

        target = _attachment_target(self)
        registry, model = _context(target)
        if isinstance(target, Entity) and not any(
            target.meta.is_a(iri) for iri in _LOCATIONS
        ):
            raise TypeError(
                f"{target.type} cannot be a sensor's observation location; use "
                "equipment, a connection, or a connection point"
            )
        base = _s223_class(registry, "Sensor")
        if sensor_class is None:
            chosen = registry.sensor_classes.get(kind.iri)
            sensor_class = registry.resolve(chosen) if chosen is not None else base
        elif not (
            isinstance(sensor_class, type)
            and issubclass(sensor_class, base.meta.canonical)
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
