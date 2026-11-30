"""Hydrate generated Python objects from RDF and select them."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Mapping
from importlib import import_module
from importlib.metadata import entry_points
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import unquote

import rdflib
from rdflib import BNode, OWL, RDF, RDFS, Literal, URIRef

from .entity import Entity
from .errors import ModelingError
from .meta import PropertySpec, Registry
from .model import _add_triples, _ontology_key
from .terms import TermValue, split_namespace
from .traversal import matches as matches

if TYPE_CHECKING:
    from .model import Model


# Hydrate without constructor defaults or hooks. strict controls projection
# errors; SHACL validation is a separate check of the backing graph.
def load_graph(
    model_type: type[Model],
    source: rdflib.Graph | str | Path,
    *,
    registries: Registry | Iterable[Registry] | None,
    namespace: str | None,
    infer: bool,
    shapes: rdflib.Graph | str | Path | None,
    strict: bool,
) -> Model:
    """Build a Model that owns its imported RDF."""
    graph = _read_graph(source)
    namespaces = tuple(graph.namespaces())
    registry_list = (
        _discover_registries(graph)
        if registries is None
        else (registries,)
        if isinstance(registries, Registry)
        else tuple(registries)
    )
    if not registry_list:
        raise ValueError("at least one generated package registry is required")
    # Explicit registries describe one schema and must agree in full.
    symbols = Registry.compose(registry_list) if registries is not None else None
    if infer:
        import shifty

        if shapes is None:
            # Like validate(): the rules ship with the generated packages,
            # not with the model graph being loaded.
            from .validation import shapes_for

            shapes = shapes_for(
                [cls for registry in registry_list for cls in registry.classes],
                registry_list,
            )
        inferred = shifty.infer(graph, shapes).graph()
        graph = graph + inferred if isinstance(source, rdflib.Graph) else inferred
    if symbols is None and len(registry_list) == 1:
        symbols = registry_list[0]
    if symbols is None:
        # Independently installed packages can define unrelated foreign terms.
        symbols = Registry.compose(
            registry_list, _symbol_iris=_used_symbol_iris(graph, registry_list)
        )

    model = model_type(namespace or _infer_namespace(graph, symbols.by_iri))
    model._loaded_triples = {}
    _add_triples(model._loaded_triples, graph)
    model._loaded_namespaces = namespaces
    model._loaded_registries = registry_list
    by_node: dict[URIRef | BNode, Entity] = {}

    # Allocate resources first so forward and cyclic links reuse the same object.
    # Named resources (URIRef) are hydrated first so auto-named blank nodes
    # never steal a named entity's local name.
    subjects = sorted(
        (
            subject
            for subject in set(graph.subjects(RDF.type))
            if isinstance(subject, (URIRef, BNode))
        ),
        key=lambda node: (isinstance(node, BNode), str(node)),
    )
    for subject in subjects:
        candidates: list[type[Entity]] = []
        for rdf_type in graph.objects(subject, RDF.type):
            if (candidate := symbols.by_iri.get(str(rdf_type))) is not None:
                candidates.append(candidate)
        entity_type = _most_specific(subject, candidates, strict=strict)
        if entity_type is None:
            continue
        entity = entity_type.__new__(entity_type)
        label_node = next(iter(graph.objects(subject, RDFS.label)), None)
        comment_node = next(iter(graph.objects(subject, RDFS.comment)), None)
        entity._label = str(label_node) if label_node is not None else None
        entity._comment = str(comment_node) if comment_node is not None else None
        entity._data = {}
        entity._named_points = {}
        if isinstance(subject, BNode):
            # Blank nodes have no IRI; retain the exact BNode on _node so edits
            # update and serialize the original blank node instead of minting a
            # bogus URIRef("_:...").
            entity._node = subject
            key = subject.n3()
            name = model._auto_name(entity_type)
        else:
            key = str(subject)
            name = _local_name(key)
        if entity._label is None:
            entity._label = name
        model._bind_loaded(entity, key, name)
        by_node[subject] = entity
        managed = model._managed_triples.setdefault(key, set())
        managed.add((subject, RDF.type, URIRef(entity_type.meta.iri)))
        if label_node is not None:
            managed.add((subject, RDFS.label, label_node))
        if comment_node is not None:
            managed.add((subject, RDFS.comment, comment_node))

    for subject, entity in by_node.items():
        subject_key = entity._iri
        specs = {
            spec.predicate: spec for spec in type(entity)._effective_specs().values()
        }
        for predicate, spec in specs.items():
            # rdflib yields objects in arbitrary set order. Sort by N3 form so
            # multi-valued collections and permissive (strict=False) scalar
            # truncation produce identical results across Python runs.
            values = sorted(
                graph.objects(subject, URIRef(predicate)),
                key=lambda node: node.n3(),
            )
            if not values:
                continue
            converted: list[object] = []
            accepted_nodes: list[rdflib.term.Node] = []
            for value in values:
                item = _convert_value(
                    graph,
                    value,
                    spec,
                    symbols,
                    by_node,
                    strict=strict,
                )
                if item is _SKIP:
                    continue
                converted.append(item)
                accepted_nodes.append(value)
            managed_count = _store_values(
                entity,
                spec,
                converted,
                strict=strict,
            )
            # Manage only accepted values. Permissive loading may leave extra
            # scalar values in RDF; later edits must preserve those extras.
            for value in accepted_nodes[:managed_count]:
                model._managed_triples[subject_key].add(
                    (subject, URIRef(predicate), value)
                )

    for entity in model.entities:
        declarations = getattr(type(entity), "_point_declarations", {})
        if declarations:
            domain = entity.meta.registry._domain
            if domain is None:
                raise ModelingError("named points require a connection domain")
            domain.restore(entity, strict=strict)
    model._initialize_loaded_dependencies(graph)
    return model


# Normalized ontology IRI (trailing '#'/'/' stripped) -> built-in module path.
# Matching owl:imports against this table *before* importing lets
# Model.from_graph() load only the 1-2 packages a graph actually uses instead
# of eagerly importing all ~100k lines of generated Python on every call.
# External packages compiled with `plumb gen` can opt into auto-discovery by
# registering an entry point under group ``plumb.ontologies`` whose name is
# the ontology IRI and whose target is ``pkg.module`` or ``pkg.module:REGISTRY``.
_BUILTIN_ONTOLOGIES: dict[str, str] = {
    "https://watermetadata.org/ontology/watr": "plumb.watr",
    "https://watermetadata.org/plumb/asm2d": "plumb.watr.asm2d",
    "https://watermetadata.org/plumb/drinking-water": "plumb.watr.drinking_water",
    "https://watermetadata.org/plumb/seawater-ro": "plumb.watr.seawater_ro",
    "http://data.ashrae.org/standard223/1.0/model/all": "plumb.s223",
    "https://watermetadata.org/plumb/hvac": "plumb.s223.hvac",
    "https://brickschema.org/schema/1.4/Brick": "plumb.brick",
    "http://qudt.org/3.4.0/qudt-all": "plumb.qudt",
}


def _used_symbol_iris(
    graph: rdflib.Graph, registries: tuple[Registry, ...]
) -> set[str]:
    """Find used class and enum identities for automatic schema selection."""
    used: set[str] = set()
    for subject, node in graph.subject_objects(RDF.type):
        if not isinstance(subject, (URIRef, BNode)) or not isinstance(node, URIRef):
            continue
        iri = str(node)
        used.add(iri)
        for registry in registries:
            entity_type = registry.by_iri.get(iri)
            if entity_type is None:
                continue
            for spec in entity_type._effective_specs().values():
                if spec.kind in {"class", "enum"}:
                    used.update(
                        str(value)
                        for value in graph.objects(subject, URIRef(spec.predicate))
                        if isinstance(value, URIRef)
                    )
    return used


def _discover_registries(graph: rdflib.Graph) -> tuple[Registry, ...]:
    """Select installed packages from the model ontology's ``owl:imports``.

    Resolves ontology IRIs against lightweight metadata before importing any
    generated package, then verifies ``owl:versionInfo`` when the graph pins
    one. Any registry strictly subsumed by another selected registry (e.g.
    ``s223`` when ``watr`` is also imported) is dropped so the extension wins.
    """
    imports = {
        _ontology_key(str(dependency))
        for ontology in graph.subjects(RDF.type, OWL.Ontology)
        for dependency in graph.objects(ontology, OWL.imports)
    }
    loaded: list[Registry] = []
    seen_modules: set[str] = set()
    for key, module_path in _BUILTIN_ONTOLOGIES.items():
        if key in imports and module_path not in seen_modules:
            seen_modules.add(module_path)
            loaded.append(import_module(module_path)._REGISTRY)
    for ep in entry_points(group="plumb.ontologies"):
        if _ontology_key(ep.name) not in imports:
            continue
        target = ep.load()
        registry = target if isinstance(target, Registry) else target._REGISTRY
        if registry not in loaded:
            loaded.append(registry)

    candidates: list[Registry] = []
    for registry in loaded:
        identity = registry.ontology
        ontology_iri = identity.iri or identity.source
        if ontology_iri is None or _ontology_key(ontology_iri) not in imports:
            continue
        declared_versions = (
            {
                str(version)
                for version in graph.objects(URIRef(identity.iri), OWL.versionInfo)
            }
            if identity.iri
            else set()
        )
        if declared_versions and identity.version not in declared_versions:
            raise ValueError(
                f"{identity.name} ontology version in graph is "
                f"{', '.join(sorted(declared_versions))}, but the installed "
                f"package has {identity.version or 'no version'}"
            )
        candidates.append(registry)
    if not candidates:
        raise ValueError(
            "no installed ontology package matches this graph's owl:imports; "
            "pass registries= explicitly"
        )
    return tuple(
        registry
        for registry in candidates
        if not any(
            registry is not other and set(registry.by_iri) < set(other.by_iri)
            for other in candidates
        )
    )


def _read_graph(source: rdflib.Graph | str | Path) -> rdflib.Graph:
    if isinstance(source, rdflib.Graph):
        return source
    graph = rdflib.Graph()
    graph.parse(str(source))
    return graph


def _most_specific(
    subject: URIRef | BNode,
    candidates: list[type[Entity]],
    *,
    strict: bool,
) -> type[Entity] | None:
    """Pick the single most-specific generated class among an RDF node's types.

    We test semantic RDF ancestry via ``meta.is_a`` rather than Python's
    ``issubclass``: when the compiler repairs an unlinearizable C3 hierarchy
    by dropping a Python base, the child still retains that superclass in
    ``ancestor_iris``. Using ``issubclass`` would falsely treat a class and
    its MRO-dropped RDF parent as incompatible types under ``strict=True``.
    """
    candidates = list(dict.fromkeys(candidates))
    if not candidates:
        return None
    most_specific = [
        candidate
        for candidate in candidates
        if all(candidate.meta.is_a(other) for other in candidates)
    ]
    if len(most_specific) == 1:
        return most_specific[0]
    if strict:
        names = ", ".join(sorted(candidate.__name__ for candidate in candidates))
        raise ModelingError(
            f"{subject} has incompatible generated Python types: {names}"
        )
    return max(
        candidates,
        key=lambda candidate: (
            len(candidate._classinfo.ancestor_iris),
            len(candidate.__mro__),
        ),
    )


def _convert_value(
    graph: rdflib.Graph,
    value: rdflib.term.Node,
    spec: PropertySpec,
    registry: Registry,
    by_node: Mapping[URIRef | BNode, Entity],
    *,
    strict: bool,
) -> object:
    if spec.kind == "literal":
        if isinstance(value, Literal):
            return value.toPython()
        return _bad_value(value, spec, "an RDF literal", strict=strict)

    if spec.kind == "object":
        if isinstance(value, (URIRef, BNode)):
            if value in by_node:
                return by_node[value]
            if isinstance(value, URIRef):
                compiled = _reference_term(str(value))
                if compiled is not None:
                    return compiled
            return _bad_value(
                value,
                spec,
                "a resource with a generated Python type (include its registry)",
                strict=strict,
            )
        return _bad_value(
            value,
            spec,
            "a resource with a generated Python type",
            strict=strict,
        )

    if spec.kind == "class":
        if isinstance(value, URIRef):
            generated_class = registry.by_iri.get(str(value))
            if generated_class is not None:
                return generated_class
        return _bad_value(value, spec, "a registered ontology class", strict=strict)

    if spec.kind == "enum":
        if isinstance(value, URIRef):
            try:
                return registry.resolve_enum(str(value))
            except KeyError:
                return _bad_value(value, spec, "a registered enum value", strict=strict)
        return _bad_value(value, spec, "a registered enum value", strict=strict)

    if spec.kind == "term":
        if isinstance(value, URIRef):
            known = registry.terms_by_iri.get(str(value)) or _reference_term(str(value))
            if known is not None:
                return known
            return _term(graph, value)
        return _bad_value(value, spec, "a named RDF resource", strict=strict)

    if isinstance(value, Literal):
        return value
    if isinstance(value, (URIRef, BNode)):
        if value in by_node:
            return by_node[value]
        if isinstance(value, URIRef):
            return _term(graph, value)
    return _bad_value(value, spec, "a literal or named RDF resource", strict=strict)


def _bad_value(
    value: rdflib.term.Node,
    spec: PropertySpec,
    expected: str,
    *,
    strict: bool,
) -> object:
    if strict:
        raise ModelingError(
            f"cannot load {value.n3()} as {spec.name}: expected {expected}"
        )
    return _SKIP


def _store_values(
    entity: Entity,
    spec: PropertySpec,
    values: list[object],
    *,
    strict: bool,
) -> int:
    if not values:
        return 0
    if spec.is_many:
        entity._data[spec.name] = list(values)
        return len(values)
    if len(values) > 1 and strict:
        raise ModelingError(
            f"{entity.meta.instance_iri} has {len(values)} values for scalar "
            f"property {spec.name}"
        )
    entity._data[spec.name] = values[0]
    return 1


_QUDT_UNIT_NS = "http://qudt.org/vocab/unit/"
_QUDT_KIND_NS = "http://qudt.org/vocab/quantitykind/"


@lru_cache(maxsize=1)
def _qudt_units() -> dict[str, TermValue]:
    from plumb.qudt import units

    return {
        term.iri: term for term in vars(units).values() if isinstance(term, TermValue)
    }


@lru_cache(maxsize=1)
def _qudt_quantity_kinds() -> dict[str, TermValue]:
    from plumb.qudt import quantity_kinds

    return {
        term.iri: term
        for term in vars(quantity_kinds).values()
        if isinstance(term, TermValue)
    }


def _reference_term(iri: str) -> TermValue | None:
    """Resolve a compiled QUDT individual lazily by namespace.

    Gating imports on the QUDT unit / quantity-kind namespaces keeps loading
    non-QUDT graphs (e.g. Brick) from importing ~40k lines of generated QUDT
    constants on every unresolved URIRef.
    """
    if iri.startswith(_QUDT_UNIT_NS):
        return _qudt_units().get(iri)
    if iri.startswith(_QUDT_KIND_NS):
        return _qudt_quantity_kinds().get(iri)
    return None


def _term(graph: rdflib.Graph, value: URIRef) -> TermValue:
    known = _reference_term(str(value))
    if known is not None:
        return known
    return TermValue(
        str(value),
        label=_first_text(graph.objects(value, RDFS.label)),
        types=tuple(str(rdf_type) for rdf_type in graph.objects(value, RDF.type)),
    )


def _first_text(values: Iterable[rdflib.term.Node]) -> str | None:
    return next((str(value) for value in values), None)


def _local_name(iri: str) -> str:
    local = iri.rsplit("#", 1)[-1].rsplit("/", 1)[-1].rsplit(":", 1)[-1]
    return unquote(local) or iri


def _infer_namespace(
    graph: rdflib.Graph,
    classes_by_iri: Mapping[str, type[Entity]],
) -> str:
    namespaces: Counter[str] = Counter()
    for subject in set(graph.subjects(RDF.type)):
        if not isinstance(subject, URIRef):
            continue
        if not any(
            str(rdf_type) in classes_by_iri
            for rdf_type in graph.objects(subject, RDF.type)
        ):
            continue
        ns = split_namespace(str(subject))
        if ns is not None:
            namespaces[ns] += 1
    if namespaces:
        return min(namespaces, key=lambda value: (-namespaces[value], value))
    return "urn:plumb:loaded#"


_SKIP = object()
