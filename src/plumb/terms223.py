"""S223 terms that plumb interprets by IRI, shared by the compiler and runtime.

The compiler requires every term in :data:`TERMS` when it compiles with the
S223 connector, and requires each predicate's generated Python attribute to
equal :attr:`Predicate.attribute`. Runtime code may therefore read these
attributes directly. Refer to S223 IRIs through this module rather than
spelling the namespace; ``tests/test_terms223.py`` checks the runtime modules.
"""

from __future__ import annotations

from dataclasses import dataclass

NS = "http://data.ashrae.org/standard223#"


@dataclass(frozen=True)
class Class:
    iri: str


@dataclass(frozen=True)
class Predicate:
    iri: str
    attribute: str
    """Generated Python attribute name the runtime reads and writes."""


@dataclass(frozen=True)
class Enumeration:
    iri: str


@dataclass(frozen=True)
class Resource:
    """A term the compiler reads from the source graph rather than the IR."""

    iri: str


type Term = Class | Predicate | Enumeration | Resource

CONNECTABLE = Class(NS + "Connectable")
CONNECTION = Class(NS + "Connection")
CONNECTION_POINT = Class(NS + "ConnectionPoint")
INLET_CONNECTION_POINT = Class(NS + "InletConnectionPoint")
OUTLET_CONNECTION_POINT = Class(NS + "OutletConnectionPoint")
BIDIRECTIONAL_CONNECTION_POINT = Class(NS + "BidirectionalConnectionPoint")
EQUIPMENT = Class(NS + "Equipment")
SYSTEM = Class(NS + "System")
SENSOR = Class(NS + "Sensor")
ACTUATOR = Class(NS + "Actuator")
JUNCTION = Class(NS + "Junction")
QUANTIFIABLE_PROPERTY = Class(NS + "QuantifiableProperty")
QUANTIFIABLE_OBSERVABLE_PROPERTY = Class(NS + "QuantifiableObservableProperty")
QUANTIFIABLE_ACTUATABLE_PROPERTY = Class(NS + "QuantifiableActuatableProperty")
ENUMERATED_OBSERVABLE_PROPERTY = Class(NS + "EnumeratedObservableProperty")
ENUMERATED_ACTUATABLE_PROPERTY = Class(NS + "EnumeratedActuatableProperty")

HAS_CONNECTION_POINT = Predicate(NS + "hasConnectionPoint", "has_connection_point")
HAS_OPTIONAL_CONNECTION_POINT = Predicate(
    NS + "hasOptionalConnectionPoint", "has_optional_connection_point"
)
HAS_BOUNDARY_CONNECTION_POINT = Predicate(
    NS + "hasBoundaryConnectionPoint", "has_boundary_connection_point"
)
HAS_MEDIUM = Predicate(NS + "hasMedium", "medium")
IS_CONNECTION_POINT_OF = Predicate(NS + "isConnectionPointOf", "owner")
CONNECTS_AT = Predicate(NS + "connectsAt", "connects_at")
CONNECTS_THROUGH = Predicate(NS + "connectsThrough", "connection")
PAIRED_CONNECTION_POINT = Predicate(NS + "pairedConnectionPoint", "paired_with")
MAPS_TO = Predicate(NS + "mapsTo", "maps_to")
HAS_MEMBER = Predicate(NS + "hasMember", "has_member")
HAS_PROPERTY = Predicate(NS + "hasProperty", "has_property")
HAS_ASPECT = Predicate(NS + "hasAspect", "has_aspect")
HAS_ROLE = Predicate(NS + "hasRole", "has_role")
HAS_VALUE = Predicate(NS + "hasValue", "has_value")
HAS_ENUMERATION_KIND = Predicate(NS + "hasEnumerationKind", "has_enumeration_kind")
OF_MEDIUM = Predicate(NS + "ofMedium", "of_medium")
OF_SUBSTANCE = Predicate(NS + "ofSubstance", "of_substance")
OBSERVES = Predicate(NS + "observes", "observes")
ACTUATES = Predicate(NS + "actuates", "actuates")
ACTUATED_BY_PROPERTY = Predicate(NS + "actuatedByProperty", "actuated_by_property")
HAS_OBSERVATION_LOCATION = Predicate(
    NS + "hasObservationLocation", "has_observation_location"
)

SUBSTANCE_MEDIUM = Enumeration(NS + "Substance-Medium")

ABSTRACT_CLASS = Resource(NS + "AbstractClass")
COMPOSED_OF = Resource(NS + "composedOf")
OF_CONSTITUENT = Resource(NS + "ofConstituent")
INVERSE_OF = Resource(NS + "inverseOf")

#: Point classes whose ancestry gives a connection point its flow direction.
DIRECTIONS: dict[str, Class] = {
    "in": INLET_CONNECTION_POINT,
    "out": OUTLET_CONNECTION_POINT,
    "bi": BIDIRECTIONAL_CONNECTION_POINT,
}

TERMS: tuple[Term, ...] = tuple(
    value
    for value in tuple(globals().values())
    if isinstance(value, (Class, Predicate, Enumeration, Resource))
)
