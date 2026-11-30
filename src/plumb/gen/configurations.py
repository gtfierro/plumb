"""Compile reusable SHACL property groups and ontology extension classes.

The optional codegen annotations select Python projections and a compiler symbol
dependency. Domain facts come from RDF and SHACL, never live Python classes.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, replace
from keyword import iskeyword
from math import isfinite
from typing import Any

import rdflib
from rdflib import OWL, RDF, RDFS, SKOS, URIRef
from rdflib.namespace import SH


from .. import terms223
from . import naming
from .artifacts import assemble_package
from .constraints import (
    cardinality,
    class_groups,
    property_shapes,
    project_ranges,
    refine_property,
)
from .emit import (
    emit_class,
    emit_constructor,
    emit_preamble,
    constant_source,
)
from .ir import ClassIR, CPSlotIR, PointIR, PropIR, SchemaIR
from .symbols import Symbols
from . import s223 as adapter

CODEGEN = rdflib.Namespace("https://watermetadata.org/plumb/codegen#")
_HAS_VALUE = rdflib.URIRef(terms223.HAS_VALUE.iri)
_HAS_CONNECTION_POINT = rdflib.URIRef(terms223.HAS_CONNECTION_POINT.iri)
_HAS_MEDIUM = rdflib.URIRef(terms223.HAS_MEDIUM.iri)
_HAS_PROPERTY = rdflib.URIRef(terms223.HAS_PROPERTY.iri)
_OF_MEDIUM = rdflib.URIRef(terms223.OF_MEDIUM.iri)
_OF_SUBSTANCE = rdflib.URIRef(terms223.OF_SUBSTANCE.iri)
_HAS_ASPECT = rdflib.URIRef(terms223.HAS_ASPECT.iri)
QUDT = rdflib.Namespace("http://qudt.org/schema/qudt/")


@dataclass
class QuantityIR:
    name: str
    shape: str
    kind: str
    unit: str
    datatype: str
    fixed_unit: bool
    allowed_units: tuple[str, ...]
    property_class: str
    constants: dict[str, list[rdflib.term.Node]]
    default: float | None
    minimum: float | None
    maximum: float | None
    choices: tuple[float, ...]
    label: str | None
    description: str | None
    notation: str | None
    local_name: str | None


def _one(graph: rdflib.Graph, node: rdflib.term.Node, predicate: URIRef) -> Any:
    values = sorted(set(graph.objects(node, predicate)), key=str)
    if len(values) > 1:
        raise ValueError(f"{node}: ambiguous {predicate}")
    return values[0] if values else None


def _fields(
    graph: rdflib.Graph, shape: rdflib.term.Node
) -> dict[str, list[rdflib.term.Node]]:
    result: dict[str, list[rdflib.term.Node]] = {}
    for prop in property_shapes(graph, shape, reject_disjunction=True):
        path = _one(graph, prop, SH.path)
        if not isinstance(path, URIRef):
            raise ValueError(f"{shape}: complex property paths are validation-only")
        result.setdefault(str(path), []).append(prop)
    return result


def _constants(
    graph: rdflib.Graph, props: list[rdflib.term.Node], pred: URIRef
) -> list[rdflib.term.Node]:
    return sorted(
        {value for prop in props for value in graph.objects(prop, pred)}, key=str
    )


def _value(graph: rdflib.Graph, props: list[rdflib.term.Node], pred: URIRef) -> Any:
    values = _constants(graph, props, pred)
    if len(values) > 1:
        raise ValueError(f"conflicting singleton constraint {pred}: {values}")
    return values[0] if values else None


def _name(graph: rdflib.Graph, node: rdflib.term.Node, fallback: str) -> str:
    value = graph.value(node, CODEGEN.pythonName) or graph.value(node, SH.name)
    name = str(value) if value is not None else fallback
    if not name.isidentifier() or iskeyword(name) or name.startswith("_"):
        raise ValueError(f"{node}: invalid Python name {name!r}")
    return name


def _quantity(graph: rdflib.Graph, prop: rdflib.term.Node) -> QuantityIR:
    if graph.value(prop, SH.qualifiedMinCount) != rdflib.Literal(1) or graph.value(
        prop, SH.qualifiedMaxCount
    ) != rdflib.Literal(1):
        raise ValueError(
            f"{prop}: scalar quantity fields require qualified counts of one"
        )
    shape = _one(graph, prop, SH.qualifiedValueShape)
    if not isinstance(shape, URIRef):
        raise ValueError(f"{prop}: quantity value shapes must have stable IRIs")
    fields = _fields(graph, shape)
    kind = _value(graph, fields.get(str(QUDT.hasQuantityKind), []), SH.hasValue)
    unit_props = fields.get(str(QUDT.hasUnit), [])
    fixed_unit = _value(graph, unit_props, SH.hasValue)
    unit = fixed_unit or _value(graph, unit_props, SH.defaultValue)
    cls = _one(graph, shape, SH["class"])
    if kind is None or unit is None or cls is None:
        raise ValueError(
            f"{shape}: quantity needs a class, kind, and unit/default unit"
        )
    unit_choices = _value(graph, unit_props, SH["in"])
    allowed_units = (
        tuple(str(value) for value in graph.items(unit_choices))
        if unit_choices is not None
        else ()
    )
    if allowed_units and str(unit) not in allowed_units:
        raise ValueError(f"{shape}: default unit is outside sh:in")
    values = fields.get(str(_HAS_VALUE), [])
    if not values:
        raise ValueError(f"{shape}: numeric hasValue shape is required")
    if _value(graph, values, SH.minCount) != rdflib.Literal(1) or _value(
        graph, values, SH.maxCount
    ) != rdflib.Literal(1):
        raise ValueError(f"{shape}: numeric value requires singleton cardinality")
    datatype = _value(graph, values, SH.datatype)
    if datatype not in {rdflib.XSD.double, rdflib.XSD.float, rdflib.XSD.decimal}:
        raise ValueError(f"{shape}: unsupported quantity datatype {datatype}")
    numeric_default = _value(graph, values, SH.defaultValue)
    required_number = _value(graph, values, SH.hasValue)
    if required_number is not None:
        numeric_default = required_number
    choices: tuple[float, ...] = ()
    choices_node = _value(graph, values, SH["in"])
    if choices_node is not None:
        choices = tuple(float(str(value)) for value in graph.items(choices_node))
    if required_number is not None:
        choices = (float(required_number),)
    minimum = _optional_float(_value(graph, values, SH.minInclusive))
    maximum = _optional_float(_value(graph, values, SH.maxInclusive))
    if minimum is not None and maximum is not None and minimum > maximum:
        raise ValueError(f"{shape}: contradictory numeric bounds")
    if numeric_default is not None:
        number = float(numeric_default)
        if (
            not isfinite(number)
            or (minimum is not None and number < minimum)
            or (maximum is not None and number > maximum)
            or (choices and number not in choices)
        ):
            raise ValueError(
                f"{shape}: numeric default violates the source constraints"
            )
    constants = {
        path: _constants(graph, constraints, SH.hasValue)
        for path, constraints in fields.items()
        if path
        not in {
            str(_HAS_VALUE),
            str(QUDT.hasUnit),
            str(QUDT.hasQuantityKind),
            str(RDFS.label),
        }
    }
    fixed_label = _value(graph, fields.get(str(RDFS.label), []), SH.hasValue)
    return QuantityIR(
        name=_name(graph, prop, naming.property_name(str(shape))),
        shape=str(shape),
        kind=str(kind),
        unit=str(unit),
        datatype=str(datatype),
        fixed_unit=fixed_unit is not None,
        property_class=str(cls),
        allowed_units=allowed_units,
        constants={path: values for path, values in constants.items() if values},
        default=float(numeric_default) if numeric_default is not None else None,
        minimum=minimum,
        maximum=maximum,
        choices=choices,
        label=(
            str(fixed_label)
            if fixed_label is not None
            else str(
                graph.value(prop, SH.description)
                or graph.value(shape, RDFS.label)
                or ""
            )
            or None
        ),
        description=str(
            graph.value(shape, SH.description) or graph.value(shape, RDFS.comment) or ""
        )
        or None,
        notation=str(graph.value(shape, SKOS.notation) or "") or None,
        local_name=str(graph.value(prop, CODEGEN.localName) or "") or None,
    )


def _optional_float(value: Any) -> float | None:
    return float(value) if value is not None else None


def _make_is_a(graph: rdflib.Graph, dependency: Symbols) -> Any:
    """Build a cached semantic ``is_a(child, ancestor)`` predicate for configs.

    Combines imported class/enum ancestry from ``dependency`` with local
    ``rdfs:subClassOf`` edges in ``graph`` while indexing dependency enum names
    once rather than rebuilding the lookup table per traversal step.
    """
    enum_by_name = {item.name: item.iri for item in dependency.enums.values()}

    def is_a(child: str, ancestor: str) -> bool:
        pending = [URIRef(child)]
        seen: set[str] = set()
        while pending:
            node = pending.pop()
            key = str(node)
            if key == ancestor:
                return True
            if key in seen:
                continue
            seen.add(key)
            symbol = dependency.classes.get(key)
            if symbol is not None and ancestor in symbol.ancestor_iris:
                return True
            enum = dependency.enums.get(key)
            if enum is not None:
                pending.extend(URIRef(enum_by_name[name]) for name in enum.parents)
            pending.extend(
                parent
                for parent in graph.objects(node, RDFS.subClassOf)
                if isinstance(parent, URIRef)
            )
        return False

    return is_a


def _extract_named_points(
    graph: rdflib.Graph,
    props: list[rdflib.term.Node],
    dependency: Symbols,
) -> tuple[list[PointIR], int | None]:
    """Extract named point declarations and total port cap from ``hasConnectionPoint`` shapes."""
    unqualified = [
        prop for prop in props if graph.value(prop, SH.qualifiedValueShape) is None
    ]
    _, maximum_ports = cardinality(graph, unqualified)
    points: list[PointIR] = []
    for prop in props:
        qualified = graph.value(prop, SH.qualifiedValueShape)
        if qualified is None:
            continue
        cp_class = _one(graph, qualified, SH["class"])
        cp_symbol = dependency.classes.get(str(cp_class))
        direction = (
            adapter.direction(
                graph,
                cp_class,
                imported_ancestors=cp_symbol.ancestor_iris if cp_symbol else (),
            )
            if isinstance(cp_class, URIRef)
            else None
        )
        fields = _fields(graph, qualified)
        medium = _value(graph, fields.get(str(_HAS_MEDIUM), []), SH.hasValue)
        label = _value(graph, fields.get(str(RDFS.label), []), SH.hasValue)
        count = _one(graph, prop, SH.qualifiedMinCount)
        maximum = _one(graph, prop, SH.qualifiedMaxCount)
        # Named ports require fixed RDF facts that hydration can match uniquely.
        if (
            direction is None
            or medium is None
            or count is None
            or count != maximum
            or int(str(count)) < 1
        ):
            raise ValueError(
                f"{prop}: named ports need a direction, exact medium, and exact count"
            )
        if str(cp_class) not in dependency.classes:
            raise ValueError(f"{prop}: unlinked point class {cp_class}")
        points.append(
            PointIR(
                _name(graph, prop, "port"),
                str(prop),
                direction,
                str(medium),
                str(label) if label is not None else None,
                int(str(count)),
                dependency.classes[str(cp_class)].name,
            )
        )
    return points, maximum_ports


def _configuration(
    graph: rdflib.Graph,
    iri: URIRef,
    dependency: Symbols,
    known: dict[str, ClassIR],
    local_names: dict[str, str],
    *,
    is_a: Any,
) -> ClassIR:
    parents = list(graph.objects(iri, RDFS.subClassOf))
    if len(parents) != 1:
        raise ValueError(f"{iri}: configuration needs one constructive parent class")
    parent = str(parents[0])
    base = known.get(parent) or dependency.classes.get(parent)
    if base is None:
        raise ValueError(f"{iri}: unlinked parent {parent}")
    specs = dict(base.effective_props)
    # Refine inherited PropIR records by replacement to preserve the dependency.
    original = dict(specs)
    by_predicate = {spec.predicate: spec for spec in specs.values()}
    names = {key: cls.name for key, cls in dependency.classes.items()} | local_names

    grouped: dict[str, list[rdflib.term.Node]] = {}
    for node in [iri, *sorted(graph.subjects(SH.targetClass, iri), key=str)]:
        for path, props in _fields(graph, node).items():
            grouped.setdefault(path, []).extend(props)
    points: list[PointIR] = []
    maximum_ports: int | None = None
    for path, props in sorted(grouped.items()):
        if path == str(_HAS_CONNECTION_POINT):
            extracted, maximum_ports = _extract_named_points(graph, props, dependency)
            points.extend(extracted)
            continue
        if path in {str(RDFS.label), str(RDFS.comment)}:
            continue
        spec = by_predicate.get(path)
        if spec is None:
            name = naming.property_name(path)
            if name in specs:
                raise ValueError(f"{iri}: property name collision {name} on {path}")
            datatype = any(graph.value(prop, SH.datatype) is not None for prop in props)
            groups = {
                item
                for prop in props
                for group in class_groups(graph, prop)
                for item in group
            }
            kind = "object" if datatype or groups.intersection(names) else "term"
            spec = PropIR(
                name=name,
                predicate=path,
                kind=kind,
                max_count=1 if kind == "term" else None,
            )
        spec = refine_property(spec, graph, props)
        spec = project_ranges(spec, names, set(dependency.enums), is_a)
        specs[spec.name] = spec
    if len({point.name for point in points}) != len(points):
        raise ValueError(f"{iri}: duplicate point names")
    inherited_points = {point.name: point for point in base.points}
    for point in points:
        previous = inherited_points.get(point.name)
        if previous is not None and replace(previous, source=point.source) != point:
            raise ValueError(f"{iri}: conflicting inherited port {point.name}")
        if point.name in specs or point.name in naming.RESERVED:
            raise ValueError(
                f"{iri}: port name {point.name} collides with the entity API"
            )
        inherited_points[point.name] = point
    points = list(inherited_points.values())
    inherited_maximum = base.maximum_ports
    if inherited_maximum is not None:
        maximum_ports = (
            min(maximum_ports, inherited_maximum)
            if maximum_ports is not None
            else inherited_maximum
        )
    if (
        maximum_ports is not None
        and sum(point.count for point in points) > maximum_ports
    ):
        raise ValueError(f"{iri}: named points exceed inherited maximum")
    return ClassIR(
        iri=str(iri),
        name=local_names[str(iri)],
        label=str(graph.value(iri, RDFS.label) or "") or None,
        definition=str(graph.value(iri, RDFS.comment) or "") or None,
        parents=(base.name,),
        parent_iris=(parent,),
        ancestor_iris=tuple(sorted({parent, *base.ancestor_iris})),
        own_props=[prop for name, prop in specs.items() if original.get(name) != prop],
        effective_props=specs,
        cp_slots=[
            *base.cp_slots,
            *(
                CPSlotIR(
                    cp_class=point.cp_class,
                    direction=point.direction,
                    medium=point.medium,
                    min_count=point.count,
                    max_count=point.count,
                    name=point.name,
                    label=point.label,
                )
                for point in points
            ),
        ],
        cp_constraints=list(base.cp_constraints),
        class_defaults=list(base.class_defaults),
        points=points,
        maximum_ports=maximum_ports,
    )


def compile_configurations(
    graph: rdflib.Graph,
    *,
    name: str,
    source: str | None,
) -> dict[str, str]:
    """Compile an extension against data-only dependency symbols."""
    ontologies = sorted(graph.subjects(RDF.type, OWL.Ontology), key=str)
    selected = [node for node in ontologies if graph.value(node, CODEGEN.baseModule)]
    if len(selected) != 1:
        raise ValueError(
            "configuration input needs one ontology with codegen:baseModule"
        )
    ontology = selected[0]
    module_name = str(_one(graph, ontology, CODEGEN.baseModule))
    dependency = Symbols.load(module_name)
    # Imported profiles affect validation only; keep their constraints separate
    # from the IR used to construct local classes.
    profiles = _imported_profiles(graph, dependency)
    imported_modules: dict[str, str] = {}

    def class_reference(iri: str, *, canonical: bool = False) -> str:
        symbol = dependency.classes[iri]
        module = (
            symbol.canonical_module
            if canonical and symbol.canonical_module
            else symbol.python_module
        )
        name = (
            symbol.canonical_name
            if canonical and symbol.canonical_module
            else symbol.name
        )
        if module is None or module == module_name:
            return f"_BASE.{name}"
        if module not in imported_modules:
            imported_modules[module] = f"_DEP{len(imported_modules)}"
        return f"{imported_modules[module]}.{name}"

    pending = {
        str(iri): iri
        for iri in graph.subjects(RDF.type, OWL.Class)
        if isinstance(iri, URIRef)
        and list(graph.objects(iri, RDFS.subClassOf))
        and str(iri) not in dependency.classes
    }
    local_names = {
        iri: _name(graph, node, naming.class_name(iri)) for iri, node in pending.items()
    }
    if len(set(local_names.values())) != len(local_names):
        raise ValueError("configuration class name collision")
    # Compile parents first so each child receives effective inherited metadata.
    is_a = _make_is_a(graph, dependency)
    known: dict[str, ClassIR] = {}
    while pending:
        ready = sorted(
            iri
            for iri, node in pending.items()
            if all(
                str(parent) not in pending
                for parent in graph.objects(node, RDFS.subClassOf)
            )
        )
        if not ready:
            raise ValueError("cyclic configuration class inheritance")
        for iri in ready:
            known[iri] = _configuration(
                graph, pending.pop(iri), dependency, known, local_names, is_a=is_a
            )
    configurations = list(known.values())
    local_names = {item.iri: item.name for item in configurations}
    class_names = {symbol.name: iri for iri, symbol in dependency.classes.items()}
    for iri, local_name in local_names.items():
        if local_name in class_names:
            raise ValueError(
                f"{iri}: generated name collision {local_name} with dependency"
            )
        class_names[local_name] = iri
    for item in configurations:
        if item.name in naming.MODULE_RESERVED:
            raise ValueError(f"{item.iri}: generated name collision {item.name}")
    terms: dict[str, str] = {}

    def reference(node: rdflib.term.Node | str) -> str:
        if isinstance(node, rdflib.Literal):
            return repr(node.toPython())
        iri = str(node)
        if iri in local_names:
            return local_names[iri]
        # QUDT individuals remain individuals even when their IRIs are punned.
        if iri.startswith("http://qudt.org/vocab/unit/"):
            return f"_units.{naming.class_name(iri)}"
        if iri.startswith("http://qudt.org/vocab/quantitykind/"):
            return f"_kinds.{naming.class_name(iri)}"
        if iri in dependency.classes:
            return class_reference(iri)
        if iri in dependency.enums:
            return f"_BASE.REGISTRY.resolve_enum({iri!r})"
        if iri not in terms:
            terms[iri] = f"_term_{len(terms)}"
        return terms[iri]

    def references(nodes: list[rdflib.term.Node]) -> str:
        values = [reference(node) for node in nodes]
        return "(" + ", ".join(values) + ("," if values else "") + ")"

    def value_reference(node):
        if isinstance(node, rdflib.Literal):
            return constant_source(node)
        if (
            str(node) in local_names
            or str(node) in dependency.classes
            or str(node) in dependency.enums
        ):
            return constant_source(node)
        return reference(node)

    ir = SchemaIR(
        name,
        str(ontology),
        None,
        source,
        configurations,
        dependencies=[
            {
                "module": module_name,
                "sha256": dependency.digest,
                "ontology": dependency.ontology,
            }
        ],
    )
    by_name = {
        symbol.name: symbol
        for symbol in [*dependency.classes.values(), *configurations]
    }
    body = []

    def annotation_reference(iri):
        if iri in dependency.classes:
            return class_reference(iri, canonical=True)
        return reference(iri)

    for item in configurations:
        annotations = {
            name: annotation_reference(class_names[name])
            for prop in item.effective_props.values()
            for name in prop.ranges
        }
        body.append(
            emit_class(
                item,
                ir,
                emit_constructor(
                    item, by_name, by_name[item.parents[0]], annotations=annotations
                ),
                bases=[reference(item.parent_iris[0])],
                annotations=annotations,
                reference=value_reference,
            )
        )
    group_names, schema_lines, quantity_records = _emit_property_schemas(
        graph,
        dependency,
        configurations,
        known,
        local_names,
        reference=reference,
        references=references,
    )
    body.extend(schema_lines)
    ir.term_types = {
        iri: tuple(
            sorted(
                {str(value) for value in graph.objects(URIRef(iri), RDF.type)}
                | set(dependency.term_types.get(iri, ()))
            )
        )
        for iri in terms
    }
    term_lines = [
        f"{symbol} = _TermValue({iri!r}, types={ir.term_types[iri]!r}, ontology_iri={str(ontology)!r})"
        for iri, symbol in terms.items()
    ]
    if terms:
        term_lines.append(
            "_REGISTRY.terms_by_iri.update({"
            + ", ".join(f"{iri!r}: {symbol}" for iri, symbol in terms.items())
            + "})"
        )
    body_text = "\n".join(body)
    extra_core_imports = ["DeferredEndpoint as _DeferredEndpoint"]
    extra_imports: list[str] = []
    if group_names:
        extra_core_imports.extend(
            [
                "PropertySchema as _PropertySchema",
                "QuantityDefinition as _QuantityDefinition",
                "QuantityAmount as _QuantityAmount",
            ]
        )
        extra_imports.append("from dataclasses import dataclass as _dataclass")
    if any(item.points for item in configurations):
        extra_imports.append(
            "from plumb.core.points import (PointDeclaration as _PointDeclaration, "
            "PointRef as _PointRef, PointGroupRef as _PointGroupRef)"
        )
    # Import QUDT vocabularies only when the generated module actually references
    # _units or _kinds so point-only configurations (e.g. s223.hvac) skip loading
    # thousands of unit/quantity-kind constants on import.
    if "_units." in body_text or "_kinds." in body_text:
        extra_imports.append(
            "from plumb.qudt import units as _units, quantity_kinds as _kinds"
        )
    lines = [
        emit_preamble(
            ir,
            module_imports={module_name: "_BASE", **imported_modules},
            extra_core_imports=extra_core_imports,
            extra_imports=extra_imports,
            include_base=True,
            covers_dependencies=False,
        ),
        *term_lines,
        "",
        *body,
        f"__all__ = {['ONTOLOGY', 'REGISTRY', *local_names.values(), *group_names]!r}",
    ]
    ir.connection_support = [
        {
            "target": item.iri,
            "source": point.source,
            "path": str(_HAS_CONNECTION_POINT),
            "support": "solver",
            "projection": asdict(point),
            "asserted_directly": True,
        }
        for item in configurations
        for point in item.points
    ]
    return assemble_package(
        graph,
        ir,
        "\n".join(lines) + "\n",
        shapes_format="nt",
        quantities=quantity_records,
        profiles=profiles,
    )


def _emit_property_schemas(
    graph: rdflib.Graph,
    dependency: Symbols,
    configurations: list[ClassIR],
    known: dict[str, ClassIR],
    local_names: dict[str, str],
    *,
    reference: Any,
    references: Any,
) -> tuple[list[str], list[str], list[dict[str, Any]]]:
    """Compile and render ``codegen:PropertySchema`` shapes into frozen dataclasses."""
    groups = sorted(graph.subjects(CODEGEN.projection, CODEGEN.PropertySchema), key=str)
    group_names: list[str] = []
    body: list[str] = []
    quantity_records: list[dict[str, Any]] = []
    for group in groups:
        group_name = _name(
            graph, group, naming.class_name(str(group)).removesuffix("Shape")
        )
        if group_name in {*local_names.values(), *group_names, *naming.MODULE_RESERVED}:
            raise ValueError(f"{group}: generated name collision {group_name}")
        group_names.append(group_name)
        fields = []
        for prop in property_shapes(graph, group, reject_disjunction=True):
            if graph.value(prop, SH.path) != _HAS_PROPERTY:
                raise ValueError(
                    f"{group}: property schema fields must follow s223:hasProperty"
                )
            fields.append(_quantity(graph, prop))
        if any(field.name in {"describe", "source_shape"} for field in fields):
            raise ValueError(f"{group}: field name collides with the schema API")
        if len({field.name for field in fields}) != len(fields):
            raise ValueError(f"{group}: duplicate quantity field names")
        body.extend(
            [
                "@_dataclass(frozen=True, kw_only=True)",
                f"class {group_name}(_PropertySchema):",
                f"    {str(graph.value(group, SH.description) or graph.value(group, RDFS.label) or group_name)!r}",
                f"    source_shape = {str(group)!r}",
                "    _definitions = (",
            ]
        )
        for field in fields:
            quantity_records.append(asdict(field))
            if (
                field.property_class not in dependency.classes
                and field.property_class not in known
            ):
                raise ValueError(
                    f"{field.shape}: unlinked quantity property class {field.property_class}"
                )
            kwargs = [
                f"name={field.name!r}",
                f"source_shape={field.shape!r}",
                f"kind={reference(field.kind)}",
                f"unit={reference(field.unit)}",
                f"datatype={field.datatype!r}",
                f"fixed_unit={field.fixed_unit!r}",
                f"label={field.label!r}",
                "allowed_units=("
                + ", ".join(reference(unit) for unit in field.allowed_units)
                + ("," if field.allowed_units else "")
                + ")",
                f"description={field.description!r}",
                f"notation={field.notation!r}",
                f"local_name={field.local_name!r}",
                f"minimum={field.minimum!r}",
                f"maximum={field.maximum!r}",
                f"allowed_values={field.choices!r}",
                f"property_class={reference(field.property_class)}",
            ]
            extras = []
            property_cls = dependency.classes.get(field.property_class)
            if property_cls is None:
                config = next(
                    (
                        item
                        for item in configurations
                        if item.iri == field.property_class
                    ),
                    None,
                )
                property_specs = config.effective_props if config else {}
            else:
                property_specs = property_cls.effective_props
            for path, values in field.constants.items():
                if path == str(_OF_MEDIUM):
                    kwargs.append(f"of_medium={reference(values[0])}")
                elif path == str(_OF_SUBSTANCE):
                    kwargs.append(f"of_substance={reference(values[0])}")
                elif path == str(_HAS_ASPECT):
                    kwargs.append(f"aspects={references(values)}")
                else:
                    spec = next(
                        (
                            spec
                            for spec in property_specs.values()
                            if spec.predicate == path
                        ),
                        None,
                    )
                    if spec is None:
                        raise ValueError(
                            f"{field.shape}: unknown constructor predicate {path}"
                        )
                    value = (
                        reference(values[0])
                        if spec.max_count == 1
                        else references(values)
                    )
                    extras.append(f"({spec.name!r}, {value})")
            kwargs.append(
                "properties=(" + ", ".join(extras) + ("," if extras else "") + ")"
            )
            body.append(f"        _QuantityDefinition({', '.join(kwargs)}),")
        body.append("    )")
        for field in fields:
            default = f" = {field.default!r}" if field.default is not None else ""
            body.append(f"    {field.name}: float | _QuantityAmount{default}")
            docs = f"{field.label or field.name}; {field.notation or ''}; default unit {field.unit}; source {field.shape}"
            body.append(f"    {docs!r}")
        body.append("")
    return group_names, body, quantity_records


def _imported_profiles(graph: rdflib.Graph, dependency: Symbols) -> list[ClassIR]:
    """Separate validation profiles from the dependency's canonical symbols.

    Profiles may constrain instances but cannot redefine imported identities or
    promise constructor defaults on classes owned by another package.
    """
    profiles = []
    for iri, symbol in sorted(dependency.classes.items()):
        node = URIRef(iri)
        for parent in graph.objects(node, RDFS.subClassOf):
            if not isinstance(parent, URIRef) or str(parent) not in {
                *symbol.parent_iris,
                *symbol.ancestor_iris,
            }:
                raise ValueError(
                    f"{iri}: cannot redefine imported ancestry with {parent.n3()}; "
                    "declare a local subclass instead"
                )
        python_name = _one(graph, node, CODEGEN.pythonName)
        if python_name is not None and str(python_name) != symbol.name:
            raise ValueError(f"{iri}: cannot rename imported class {symbol.name}")
        roots = [node, *graph.subjects(SH.targetClass, node)]
        if not any(
            str(parameter).startswith(str(SH))
            for root in roots
            for parameter in graph.predicates(root)
        ):
            continue
        pending = list(roots)
        visited = set()
        while pending:
            constraint = pending.pop()
            if constraint in visited:
                continue
            visited.add(constraint)
            if graph.value(constraint, SH.defaultValue) is not None:
                raise ValueError(
                    f"{iri}: imported profile default at {constraint.n3()} "
                    "cannot change the canonical constructor; "
                    "declare a local subclass instead"
                )
            # This is a validation profile: preserve complex paths and boolean
            # constraints without trying to construct a Python projection.
            for parameter in (SH.property, SH.node, SH.qualifiedValueShape, SH["not"]):
                pending.extend(graph.objects(constraint, parameter))
            for parameter in (SH["and"], SH["or"], SH.xone):
                for members in graph.objects(constraint, parameter):
                    pending.extend(graph.items(members))
        profiles.append(symbol)
    return profiles
