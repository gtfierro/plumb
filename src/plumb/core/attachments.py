"""Property authoring shared by entities and deferred references.

All three methods validate the receiver and delegate vocabulary-specific
construction (S223 quantifiable/enumerated properties, sensors, and schema
bundles) to the receiver's ``Domain`` capability so ``plumb.core`` remains
free of S223 and QUDT imports.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from .property_schema import (
    PropertyCapability,
    QuantityAmount,
    apply_properties as _apply_properties,
)

if TYPE_CHECKING:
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


def _attachment_domain(target: Entity | PortHandle | ConnectionHandle) -> Any:
    """Resolve the Domain capability for an entity, port, or connection handle."""
    from .lifecycle import require_domain
    from .points import endpoint_owner
    from .resolution import ConnectionHandle

    anchor = target.source if isinstance(target, ConnectionHandle) else target
    return require_domain(endpoint_owner(anchor))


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
        """Create and attach a named quantifiable property here.

        ``capability`` selects a static, observable, or actuatable property.
        Measurement aspects are independent. Pass ``has_aspect`` explicitly.
        A ``QuantityAmount`` supplies its own unit.
        """
        from .entity import Entity

        target = _attachment_target(self)
        if isinstance(target, Entity) and not hasattr(target, "has_property"):
            raise TypeError(f"{type(target).__name__} does not support has_property")
        return _attachment_domain(target).quantity(
            target,
            name,
            value,
            unit=unit,
            kind=kind,
            capability=capability,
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
        from .points import endpoint_owner
        from .resolution import ConnectionHandle

        target = _attachment_target(self)
        anchor = target.source if isinstance(target, ConnectionHandle) else target
        domain = endpoint_owner(anchor).meta.registry._domain
        if domain is None:
            name = target.type if isinstance(target, Entity) else type(target).__name__
            raise TypeError(
                f"{name} cannot be a sensor's observation location; use "
                "equipment, a connection, or a connection point"
            )
        return domain.sensor(
            target,
            name,
            kind=kind,
            unit=unit,
            sensor_class=sensor_class,
            value=value,
            label=label,
            **properties,
        )
