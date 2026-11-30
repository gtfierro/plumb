"""Typed descriptors that back generated attributes.

Every generated property — whether scalar or multi-valued, entity link, enum,
vocabulary term, or literal — stores its state in ``entity._data[spec.name]``.
Scalars store the value (or ``None``); multi-valued properties store a plain
``list``. Keeping a single storage dict per entity avoids parallel ``_rels`` /
``_data`` plumbing across snapshots, hydration, rollback, and deferred-link
resolution, and means a live view (:class:`RelSet` / :class:`EnumValues`) held
across a rollback never goes stale when ``_data`` is restored.

Descriptors validate ranges, cardinality, and SHACL value constraints
(``sh:hasValue`` / ``sh:in``) before mutating either side of an inverse pair,
so failed updates leave the model untouched.
"""

from __future__ import annotations

from typing import (
    TYPE_CHECKING,
    Any,
    Generic,
    Iterable,
    Iterator,
    Self,
    TypeVar,
    overload,
)

from .errors import RangeError
from .meta import PropertySpec

if TYPE_CHECKING:
    from .entity import Entity

T = TypeVar("T")
#: Literal values are plain Python objects, not entities.
V = TypeVar("V")


class _ValueSet(Generic[T]):
    """Live, ordered, duplicate-free view over ``owner._data[spec.name]``.

    Views hold no mutable copy of their own: every read delegates to
    ``owner._data`` and every write validates the complete proposed list
    before replacing the entry through ``Model._set_item``.
    """

    __slots__ = ("_owner", "_spec")

    def __init__(self, owner: Entity, spec: PropertySpec) -> None:
        self._owner = owner
        self._spec = spec

    def _current(self) -> list[T]:
        return self._owner._data.get(self._spec.name, [])

    def _replace(self, items: Iterable[T]) -> None:  # pragma: no cover - overridden
        raise NotImplementedError

    def add(self, *items: T) -> None:
        """Append values atomically; duplicates are ignored."""
        self._replace([*self._current(), *items])

    def remove(self, item: T) -> None:
        """Remove a value; raises ``ValueError`` if absent."""
        proposed = list(self._current())
        proposed.remove(item)
        self._replace(proposed)

    def clear(self) -> None:
        """Remove every value as one validated update."""
        self._replace([])

    def __iter__(self) -> Iterator[T]:
        return iter(list(self._current()))

    def __len__(self) -> int:
        return len(self._current())

    def __contains__(self, item: object) -> bool:
        return item in self._current()

    def __repr__(self) -> str:
        return f"{type(self).__name__}({self._spec.name}={self._current()!r})"


class RelSet(_ValueSet[T]):
    """Live, ordered, duplicate-free set of links from one entity.

    Obtained by accessing a :class:`Rel` attribute on an instance
    (``ahu.feeds``). Mutations preflight ranges, cardinality, value rules,
    and inverse edges before writing either side.
    """

    __slots__ = ()

    def _replace(self, items: Iterable[T]) -> None:
        """Validate the complete update before touching either side of an edge."""
        owner, spec = self._owner, self._spec
        owner._model._assert_mutable()
        current = self._current()
        proposed = list(dict.fromkeys(_link_value(spec, item) for item in items))
        for item in proposed:
            owner._check_range(spec, item)
        _check_maximum(owner, spec, len(proposed))
        if spec.has_value_constraints:
            _check_value_constraints(owner, spec, proposed)
        added = [item for item in proposed if item not in current]
        removed = [item for item in current if item not in proposed]
        edits = [(owner, spec.predicate)]
        if spec.kind == "object":
            # Preflight every inverse target before mutating any of them so a
            # failure halfway through never leaves asymmetric edges behind.
            for item in added:
                _check_inverse(owner, spec, item)
            for item in removed:
                if edit := _unlink_inverse(owner, spec, item):
                    edits.append(edit)
            for item in added:
                if edit := _link_inverse(owner, spec, item):
                    edits.append(edit)
        owner._model._set_item(owner, "_data", spec.name, proposed)
        if added or removed:
            owner._model._touch(*edits)


class EnumValues(_ValueSet[V]):
    """Live, ordered, duplicate-free enum values of one entity property.

    Obtained by reading an :class:`EnumSet` attribute (``duct.has_role``).
    Compares equal to a list or tuple of the same values.
    """

    __slots__ = ()

    def _replace(self, items: Iterable[V]) -> None:
        owner, spec = self._owner, self._spec
        owner._model._assert_mutable()
        current = self._current()
        proposed = list(dict.fromkeys(items))
        for value in proposed:
            _check_enum(owner, spec, value)
        _check_maximum(owner, spec, len(proposed))
        if spec.has_value_constraints:
            _check_value_constraints(owner, spec, proposed)
        if proposed != current:
            owner._set_property(spec, proposed)

    def __eq__(self, other: object) -> bool:
        if isinstance(other, EnumValues):
            return self._current() == other._current()
        if isinstance(other, (list, tuple)):
            return self._current() == list(other)
        return NotImplemented

    __hash__ = None  # type: ignore[assignment]


class _Descriptor:
    """Shared init and attribute-name guard for all property descriptors."""

    def __init__(self, spec: PropertySpec) -> None:
        self.spec = spec

    def __set_name__(self, owner: type, name: str) -> None:
        if name != self.spec.name:  # pragma: no cover - generator invariant
            raise TypeError(
                f"attribute {name!r} does not match spec name {self.spec.name!r}"
            )


class _ScalarDescriptor(_Descriptor, Generic[V]):
    """Shared read path for scalar descriptors stored directly in ``_data``."""

    @overload
    def __get__(self, obj: None, owner: type) -> Self: ...
    @overload
    def __get__(self, obj: Entity, owner: type) -> V | None: ...

    def __get__(self, obj: Entity | None, owner: type) -> Self | V | None:
        if obj is None:
            return self
        return obj._data.get(self.spec.name)


class Rel(_Descriptor, Generic[T]):
    """Descriptor for an unbounded object or punned-class property.

    Generated code declares ``feeds: Rel[Equipment] = Rel(_P_feeds)``; the
    annotation gives type checkers ``RelSet[Equipment]`` on read and
    ``Iterable[Equipment]`` on assignment.
    """

    @overload
    def __get__(self, obj: None, owner: type) -> Rel[T]: ...
    @overload
    def __get__(self, obj: Entity, owner: type) -> RelSet[T]: ...

    def __get__(self, obj: Entity | None, owner: type) -> Rel[T] | RelSet[T]:
        if obj is None:
            return self
        return RelSet(obj, self.spec)

    def __set__(self, obj: Entity, value: Iterable[T]) -> None:
        """Replace the full contents (used by constructor kwargs and assignment)."""
        RelSet(obj, self.spec)._replace(_collection(obj, self.spec, value))


class RelOne(_ScalarDescriptor[T]):
    """Descriptor for an object or punned-class property with ``maxCount 1``."""

    def __set__(self, obj: Entity, value: T | None) -> None:
        obj._model._assert_mutable()
        if value is not None:
            value = _link_value(self.spec, value)
            obj._check_range(self.spec, value)
        _check_scalar(obj, self.spec, value)
        if value is not None:
            _check_inverse(obj, self.spec, value)
        previous = obj._data.get(self.spec.name)
        edits = [(obj, self.spec.predicate)]
        if previous is not None and (edit := _unlink_inverse(obj, self.spec, previous)):
            edits.append(edit)
        obj._model._set_item(obj, "_data", self.spec.name, value)
        if value is not None and (edit := _link_inverse(obj, self.spec, value)):
            edits.append(edit)
        obj._model._touch(*edits)


class TermOne(_ScalarDescriptor[V]):
    """Descriptor for a scalar link to a compiled vocabulary individual."""

    def __set__(self, obj: Entity, value: V | None) -> None:
        from .terms import TermValue

        obj._model._assert_mutable()
        _check_scalar(obj, self.spec, value)
        if value is not None and not isinstance(value, TermValue):
            raise RangeError(
                f"{type(obj).__name__}.{self.spec.name} expects a compiled "
                f"vocabulary term, got {type(value).__name__} ({value!r})"
            )
        if value is not None and self.spec.range_groups:
            obj._check_range(self.spec, value)
        if (
            value is not None
            and self.spec.term_ranges
            and not any(
                value.is_instance_of(class_iri) for class_iri in self.spec.term_ranges
            )
        ):
            allowed = " | ".join(self.spec.term_ranges)
            raise RangeError(
                f"{type(obj).__name__}.{self.spec.name} expects an instance "
                f"of {allowed}, got {value!r}"
            )
        obj._set_property(self.spec, value)


class ValueOne(_ScalarDescriptor[V]):
    """Descriptor for one unconstrained RDF value (e.g. S223 ``hasValue``).

    Permits either a simple literal or a named RDF resource; when an explicit
    rdflib ``Literal`` is stored (for example to preserve a specific XSD
    datatype), reading returns its Python value.
    """

    @overload
    def __get__(self, obj: None, owner: type) -> ValueOne[V]: ...
    @overload
    def __get__(self, obj: Entity, owner: type) -> V | None: ...

    def __get__(self, obj: Entity | None, owner: type) -> ValueOne[V] | V | None:
        if obj is None:
            return self
        from rdflib import Literal

        value = obj._data.get(self.spec.name)
        return value.toPython() if isinstance(value, Literal) else value

    def __set__(self, obj: Entity, value: V | None) -> None:
        obj._model._assert_mutable()
        _check_scalar(obj, self.spec, value)
        obj._set_property(self.spec, value)


class EnumOne(_ScalarDescriptor[V]):
    """Descriptor for a scalar enum property (``maxCount 1``)."""

    def __set__(self, obj: Entity, value: V | None) -> None:
        obj._model._assert_mutable()
        _check_scalar(obj, self.spec, value)
        if value is not None:
            _check_enum(obj, self.spec, value)
        obj._set_property(self.spec, value)


class EnumSet(_Descriptor, Generic[V]):
    """Descriptor for a multi-valued enum property (e.g. 223 ``hasRole``)."""

    @overload
    def __get__(self, obj: None, owner: type) -> EnumSet[V]: ...
    @overload
    def __get__(self, obj: Entity, owner: type) -> EnumValues[V]: ...

    def __get__(self, obj: Entity | None, owner: type) -> EnumSet[V] | EnumValues[V]:
        if obj is None:
            return self
        return EnumValues(obj, self.spec)

    def __set__(self, obj: Entity, value: Iterable[V]) -> None:
        EnumValues(obj, self.spec)._replace(_collection(obj, self.spec, value))


class Lit(_ScalarDescriptor[V]):
    """Descriptor for a scalar datatype property (a Python literal)."""

    def __set__(self, obj: Entity, value: V | None) -> None:
        obj._model._assert_mutable()
        _check_scalar(obj, self.spec, value)
        if value is not None and not _literal_ok(self.spec.datatype, value):
            raise RangeError(
                f"{type(obj).__name__}.{self.spec.name} expects "
                f"{self.spec.datatype.__name__ if self.spec.datatype else 'a literal'}, "
                f"got {type(value).__name__} ({value!r})"
            )
        obj._set_property(self.spec, value)


def _collection(obj: Entity, spec: PropertySpec, value: object) -> list[Any]:
    """Extract items for a multi-valued assignment; a lone value is an error.

    Enum constants support ``[...]`` hierarchy lookup, so iterating one by
    accident fails with a baffling KeyError rather than a TypeError.
    """
    from .entity import Entity
    from .enums import EnumValue

    if isinstance(value, (str, bytes, Entity, EnumValue, type)) or not isinstance(
        value, Iterable
    ):
        shown = value.__name__ if isinstance(value, type) else repr(value)
        raise RangeError(
            f"{type(obj).__name__}.{spec.name} takes a collection of values; "
            f"pass [{shown}]"
        )
    return list(value)


def _check_enum(obj: Entity, spec: PropertySpec, value: object) -> None:
    """Runtime enum-range check: value must live under an allowed root."""
    from .enums import EnumValue, _local

    if not isinstance(value, EnumValue):
        raise RangeError(
            f"{type(obj).__name__}.{spec.name} expects an enum constant "
            f"(from the generated enums module), got {type(value).__name__} "
            f"({value!r})"
        )
    groups = spec.range_groups or ((spec.enum_ranges,) if spec.enum_ranges else ())
    if not groups:
        return
    registry = obj.meta.registry
    if all(
        any(
            (root := registry.enums_by_iri.get(iri)) is not None and value.is_a(root)
            for iri in group
        )
        for group in groups
    ):
        return
    allowed = " & ".join(
        "(" + " | ".join(_local(iri) for iri in group) + ")" for group in groups
    )
    raise RangeError(
        f"{type(obj).__name__}.{spec.name} expects {allowed} (or a "
        f"descendant), got {_local(value.iri)}"
    )


def _check_scalar(obj: Entity, spec: PropertySpec, value: object) -> None:
    _check_maximum(obj, spec, int(value is not None))
    if spec.has_value_constraints:
        _check_value_constraints(obj, spec, [] if value is None else [value])


def _check_value_constraints(
    entity: Entity, spec: PropertySpec, values: list[Any]
) -> None:
    """Enforce ``sh:hasValue`` and ``sh:in`` directly from ``spec``.

    Minimum counts are intentionally omitted here: they are enforced at
    constructor completion and SHACL validation so live edits may briefly
    remove one endpoint while rerouting a connection.
    """
    from .errors import ModelingError

    source = ", ".join(spec.sources)
    keys = {_value_key(value) for value in values}
    if any(_value_key(required) not in keys for required in spec.required_values):
        raise ModelingError(
            f"{entity.name}.{spec.name}: missing sh:hasValue member ({source})"
        )
    if spec.choices is not None:
        allowed = {_value_key(choice) for choice in spec.choices}
        if any(_value_key(value) not in allowed for value in values):
            raise ModelingError(
                f"{entity.name}.{spec.name}: value is outside sh:in ({source})"
            )


def _initial_values(
    entity: Entity, supplied: dict[str, Any], specs: tuple[PropertySpec, ...]
) -> dict[str, Any]:
    """Merge ``sh:defaultValue`` and ``sh:hasValue`` into constructor kwargs.

    Supplied values replace defaults, while ``sh:hasValue`` members always
    accumulate on multi-valued properties. Applied only during construction,
    never during RDF hydration (which must faithfully reflect loaded triples).
    """
    values = dict(supplied)
    for spec in specs:
        required = [
            _resolve_spec_value(entity, spec.kind, value)
            for value in spec.required_values
        ]
        current = values.get(spec.name)
        if current is None and spec.default_values:
            current = tuple(
                _resolve_spec_value(entity, spec.kind, value)
                for value in spec.default_values
            )
        if current is None and not required:
            continue
        if spec.is_many:
            current = _collection(entity, spec, () if current is None else current)
            keys = {_value_key(value) for value in current}
            for value in required:
                if _value_key(value) not in keys:
                    current.append(value)
                    keys.add(_value_key(value))
        else:
            if isinstance(current, tuple):
                current = current[0] if current else None
            if current is None and required:
                current = required[0]
        if current is not None:
            values[spec.name] = current
    return values


def _resolve_spec_value(entity: Entity, kind: str, value: Any) -> Any:
    """Resolve a module-level ``TermValue`` constant into a class or enum."""
    from .errors import ModelingError
    from .terms import TermValue

    if isinstance(value, TermValue):
        registry = entity.meta.registry
        if kind == "class":
            try:
                return registry.by_iri[value.iri]
            except KeyError:
                raise ModelingError(
                    f"{entity.name}: unlinked class default {value.iri}"
                ) from None
        if kind == "enum":
            return registry.resolve_enum(value.iri)
    return value


def _value_key(value: Any) -> Any:
    """Semantic equality key so TermValue, Entity, EnumValue, and bool compare cleanly."""
    from .entity import Entity

    if isinstance(value, type) and issubclass(value, Entity):
        return ("iri", value.meta.iri)
    if isinstance(value, Entity):
        return ("iri", value.meta.instance_iri)
    if hasattr(value, "iri"):
        return ("iri", value.iri)
    if isinstance(value, bool):
        return ("bool", value)
    return ("literal", value)


def _check_maximum(obj: Entity, spec: PropertySpec, count: int) -> None:
    if spec.max_count is not None and count > spec.max_count:
        raise RangeError(
            f"{type(obj).__name__}.{spec.name} permits at most {spec.max_count} values"
        )


def _literal_ok(datatype: type | None, value: object) -> bool:
    """Check a literal value against the spec's Python datatype.

    ``int`` is accepted where ``float`` is expected (but ``bool`` is not a
    number here, despite being an ``int`` subclass in Python).
    """
    if datatype is None:
        return True
    if datatype is float:
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if datatype is int:
        return isinstance(value, int) and not isinstance(value, bool)
    return isinstance(value, datatype)


def _link_value(spec: PropertySpec, value: Any) -> Any:
    """Store a declared point as its port, or as its concrete point."""
    if spec.deferred:
        from .points import PointRef

        if isinstance(value, PointRef):
            return value._port
    return value


def _check_inverse(owner: Entity, spec: PropertySpec, target: object) -> None:
    """Validate an inverse edge without mutating the target."""
    from .entity import Entity

    if spec.inverse is None or not isinstance(target, Entity):
        return
    desc = getattr(type(target), spec.inverse, None)
    if not isinstance(desc, (Rel, RelOne)):
        return
    target._check_range(desc.spec, owner)
    if isinstance(desc, Rel):
        values = list(target._data.get(desc.spec.name, ()))
        if owner not in values:
            values.append(owner)
    else:
        current = target._data.get(desc.spec.name)
        if current is not None and current is not owner:
            from .errors import ModelingError

            raise ModelingError(
                f"{target!r}.{desc.spec.name} is already {current!r}; "
                f"linking {owner!r}.{spec.name} would conflict "
                f"(remove the existing link first)"
            )
        values = [owner]
    _check_maximum(target, desc.spec, len(values))
    if desc.spec.has_value_constraints:
        _check_value_constraints(target, desc.spec, values)


def _link_inverse(
    owner: Entity, spec: PropertySpec, target: object
) -> tuple[Entity, str] | None:
    """Write a preflighted inverse and return its edited predicate.

    Writes a fresh list via ``_set_item`` rather than mutating the existing
    list in place so undo logging needs only key-level restoration and live
    iterators over the previous view are never disturbed.
    """
    from .entity import Entity

    if spec.inverse is None or not isinstance(target, Entity):
        return None
    desc = getattr(type(target), spec.inverse, None)
    if isinstance(desc, Rel):
        current = target._data.get(desc.spec.name, ())
        if owner not in current:
            owner._model._set_item(target, "_data", desc.spec.name, [*current, owner])
            return target, desc.spec.predicate
    elif isinstance(desc, RelOne) and target._data.get(desc.spec.name) is not owner:
        owner._model._set_item(target, "_data", desc.spec.name, owner)
        return target, desc.spec.predicate
    return None


def _unlink_inverse(
    owner: Entity, spec: PropertySpec, target: object
) -> tuple[Entity, str] | None:
    """Remove a mirrored inverse edge and return its edited predicate."""
    from .entity import Entity

    if spec.inverse is None or not isinstance(target, Entity):
        return None
    desc = getattr(type(target), spec.inverse, None)
    if isinstance(desc, Rel):
        current = target._data.get(desc.spec.name, ())
        if owner in current:
            updated = [item for item in current if item is not owner]
            owner._model._set_item(target, "_data", desc.spec.name, updated)
            return target, desc.spec.predicate
    elif isinstance(desc, RelOne) and target._data.get(desc.spec.name) is owner:
        owner._model._set_item(target, "_data", desc.spec.name, None)
        return target, desc.spec.predicate
    return None
