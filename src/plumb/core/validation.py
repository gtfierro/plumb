"""SHACL validation (via shifty), reported in Python terms.

The report translator does one job: turn a standard SHACL validation report
graph into :class:`Issue` objects that name *entities and attributes*, not
focus nodes and IRIs. Users should be able to read an issue and know which
line of their authoring script to fix.

shifty also exposes a structured result API (``validate_algebra``); we use
the W3C-report path for now because its vocabulary is stable, and revisit
once the structured API covers result paths end-to-end.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
import sys
from typing import TYPE_CHECKING, Any

import rdflib
from rdflib import BNode, RDF
from rdflib.namespace import SH

from .terms import TermValue, local_name

if TYPE_CHECKING:
    from .entity import Entity
    from .meta import Registry
    from .model import Model


@dataclass(frozen=True)
class Issue:
    """One validation result, mapped back to the authoring layer."""

    severity: str
    """``violation`` | ``warning`` | ``info``."""

    message: str
    """Human-readable description (SHACL ``resultMessage``)."""

    entity: Entity | None
    """The entity the result focuses on, when it maps to one."""

    focus: str | None
    """The raw focus node IRI (useful when ``entity`` is None)."""

    path: str | None
    """The offending property path (IRI), if reported."""

    def __str__(self) -> str:
        where = (
            f"{self.entity.name} ({type(self.entity).__name__})"
            if self.entity is not None
            else self.focus or "<model>"
        )
        prop = f" [{local_name(self.path)}]" if self.path else ""
        return f"{self.severity}: {where}{prop}: {self.message}"

    def _repr_pretty_(self, printer: Any, cycle: bool) -> None:
        # IPython and Jupyter display the readable form; repr() keeps fields.
        printer.text(str(self))


@dataclass(frozen=True)
class ValidationReport:
    """Outcome of :meth:`Model.validate`.

    Truthy when there are no *violations*; warnings/infos (223 uses info
    severity for advisory notices like dangling boundary connection points)
    are listed in ``issues`` but don't fail the model.
    """

    ok: bool
    issues: tuple[Issue, ...]

    @property
    def violations(self) -> tuple[Issue, ...]:
        return tuple(i for i in self.issues if i.severity == "violation")

    def __bool__(self) -> bool:
        return self.ok

    def __str__(self) -> str:
        if not self.issues:
            return "conforms"
        return "\n".join(str(issue) for issue in self.issues)

    def _repr_pretty_(self, printer: Any, cycle: bool) -> None:
        # IPython and Jupyter display the readable form; repr() keeps fields.
        printer.text(str(self))


def validate_model(
    model: Model, shapes: object = None, *, infer: bool = True
) -> ValidationReport:
    """Run shifty over the model's graph and map results to entities.

    ``shapes`` may be an rdflib Graph, a Turtle file path/URL, or None; with
    None, the selected packages' bundled schemas and profiles are used, with
    recorded ontology sources as a fallback for packages without a bundle.
    """
    import shifty

    if shapes is not None and not isinstance(shapes, (rdflib.Graph, str, Path)):
        raise TypeError(
            f"shapes must be a Graph, path/URL, or None; got {type(shapes).__name__}"
        )
    # Resolve models with deferred intentions (authored or extended loaded
    # graphs) before collecting shapes so extension registries and vocabulary
    # terms introduced only on deferred handles or ports are validated too.
    if model._loaded_triples is not None and not (
        model._connection_intents or model._port_intents
    ):
        target_model = model
        data_graph = model.graph()
        fallback = None
    else:
        snapshot = model.resolve()
        target_model = snapshot._model
        data_graph = snapshot.graph()
        fallback = snapshot._model
    shapes_graph = _resolve_shapes(target_model, shapes)
    conforms, report, _text = shifty.validate(data_graph, shapes_graph, infer=infer)
    issues = tuple(_issues_from_report(model, report, fallback=fallback))
    ok = bool(conforms) or not any(i.severity == "violation" for i in issues)
    return ValidationReport(ok=ok, issues=issues)


def _resolve_shapes(model: Model, shapes: object) -> rdflib.Graph:
    """Normalize the ``shapes`` argument to an rdflib Graph."""
    if isinstance(shapes, rdflib.Graph):
        return shapes
    if isinstance(shapes, (str, Path)):
        g = rdflib.Graph()
        g.parse(str(shapes))
        return g
    if shapes is None:
        return _package_shapes(model)
    raise TypeError(
        f"shapes must be a Graph, path/URL, or None; got {type(shapes).__name__}"
    )


def shapes_for(classes: Iterable[type], registries: Iterable[Registry]) -> rdflib.Graph:
    """The shapes (and SHACL-AF rules) of the packages defining ``classes``.

    Prefers each package's bundled ``_shapes.ttl``, falling back to the
    ontology source it records, and adds extension packages' schema graphs.
    """
    package_files: set[Path] = set()
    sources: set[str] = set()
    pending = list(registries)
    candidates = []
    for entity_type in classes:
        for cls in entity_type.__mro__:
            if "_classinfo" not in cls.__dict__:
                continue
            registry = cls.__dict__["_classinfo"].registry
            pending.append(registry)
            candidates.append(cls)
    selected: set[Registry] = set()
    while pending:
        registry = pending.pop()
        if registry in selected:
            continue
        selected.add(registry)
        pending.extend(registry._dependencies)
    # A linked ontology bundles its full imports closure; local configuration
    # schemas contain only their own additions. Do not parse a covered base a
    # second time, which would duplicate anonymous SHACL expression/list nodes.
    covered: set[Registry] = set()
    pending = [
        dependency
        for registry in selected
        if registry._schema_covers_dependencies and registry.schema_graph is not None
        for dependency in registry._dependencies
    ]
    while pending:
        registry = pending.pop()
        if registry in covered:
            continue
        covered.add(registry)
        pending.extend(registry._dependencies)
    for cls in candidates:
        info = cls.__dict__["_classinfo"]
        if info.registry in covered or info.registry.schema_graph is not None:
            continue
        module = sys.modules.get(cls.__module__)
        module_file = getattr(module, "__file__", None)
        bundled = Path(module_file).with_name("_shapes.ttl") if module_file else None
        if bundled is not None and bundled.exists():
            package_files.add(bundled)
        elif info.ontology.source is not None:
            sources.add(info.ontology.source)
    schemas = [
        schema
        for registry in selected - covered
        if (schema := getattr(registry, "schema_graph", None)) is not None
    ]
    if not package_files and not sources and not schemas:
        raise ValueError(
            "no shapes given and no generated package in this model "
            "records an ontology source; pass shapes= explicitly"
        )
    g = rdflib.Graph()
    for schema in schemas:
        for triple in schema:
            g.add(triple)
    for package_file in sorted(package_files):
        g.parse(package_file)
    for source in sorted(sources):
        g.parse(source)
    return g


def _package_shapes(model: Model) -> rdflib.Graph:
    """Collect selected package schemas, profiles, and vocabulary type facts.

    Explicitly loaded registries and referenced enums may select an extension
    even when every entity uses a canonical dependency class.
    """
    from .enums import EnumValue

    registries = {
        *model._loaded_registries,
        *(entity.meta.registry for entity in model),
    }
    term_triples: list[tuple[rdflib.URIRef, rdflib.URIRef, rdflib.URIRef]] = []
    for entity in model:
        for _spec, value in entity._property_values():
            if isinstance(value, EnumValue) and value._registry is not None:
                registries.add(value._registry)
            elif isinstance(value, TermValue):
                # Vocabulary references carry authoritative types compiled from
                # their catalogs. A base package's bundled closure need not
                # contain every unit or quantity-kind referenced by the model.
                subject = rdflib.URIRef(value.iri)
                for class_iri in value.types:
                    term_triples.append((subject, RDF.type, rdflib.URIRef(class_iri)))
    g = shapes_for([type(entity) for entity in model], registries)
    for triple in term_triples:
        g.add(triple)
    return g


def _issues_from_report(
    model: Model, report: rdflib.Graph, *, fallback: Model | None = None
):
    """Yield an Issue per ``sh:ValidationResult`` in a report graph."""
    for result in report.subjects(RDF.type, SH.ValidationResult):
        focus = report.value(result, SH.focusNode)
        severity = report.value(result, SH.resultSeverity)
        path = report.value(result, SH.resultPath)
        messages = [str(m) for m in report.objects(result, SH.resultMessage)]
        focus_iri = (
            focus.n3()
            if isinstance(focus, BNode)
            else str(focus)
            if focus is not None
            else None
        )
        entity = model._by_iri.get(focus_iri) if focus_iri else None
        if entity is None and focus_iri and fallback is not None:
            entity = fallback._by_iri.get(focus_iri)
        yield Issue(
            severity=local_name(str(severity)).lower() if severity else "violation",
            message="; ".join(messages) or "constraint violated",
            entity=entity,
            focus=focus_iri,
            path=str(path) if path is not None else None,
        )
