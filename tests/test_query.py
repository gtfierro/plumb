"""Loading RDF graphs as generated objects and querying them."""

import pytest
import toy
from rdflib import OWL, RDF, RDFS, XSD, BNode, Graph, Literal, Namespace, URIRef

from plumb import Model, ModelingError, connect

EX = Namespace("urn:example#")
TOY = Namespace("urn:toy#")


def _graph() -> Graph:
    graph = Graph()
    graph.add((EX.fan, RDF.type, TOY.Fan))
    graph.add((EX.fan, RDF.type, TOY.Equipment))
    graph.add((EX.fan, RDFS.label, Literal("Supply fan")))
    graph.add((EX.fan, TOY.feeds, EX.pump))
    graph.add((EX.fan, TOY.ratedPower, Literal(7.5)))
    graph.add((EX.pump, RDF.type, TOY.Equipment))
    graph.add((EX.pump, RDFS.label, Literal("Primary pump")))
    return graph


def test_from_graph_hydrates_generated_objects_and_relationships():
    model = Model.from_graph(_graph(), registries=toy.Fan.meta.registry)

    fan = model["fan"]
    pump = model["urn:example#pump"]
    assert isinstance(fan, toy.Fan)
    assert isinstance(pump, toy.Equipment)
    assert fan.label == "Supply fan"
    assert fan.rated_power == 7.5
    assert list(fan.feeds) == [pump]


def test_find_all_includes_subclasses_and_filters_attributes():
    model = Model.from_graph(_graph(), registries=toy.Fan.meta.registry)
    pump = model["pump"]

    assert model.find_all(toy.Fan) == [model["fan"]]
    assert model.find_all(toy.Equipment, feeds=pump) == [model["fan"]]
    assert model.find(toy.Equipment, label="Primary pump") is pump
    assert model.find(toy.Sensor) is None
    assert model.find_all(toy.Equipment, label=lambda value: "pump" in value) == [pump]


def test_loaded_object_edits_preserve_unmodeled_rdf():
    source = _graph()
    source.add((EX.unknown, URIRef("urn:unmodeled"), Literal("kept")))
    original = set(source)
    model = Model.from_graph(source, registries=toy.Fan.meta.registry)

    fan = model["fan"]
    assert isinstance(fan, toy.Fan)
    fan.label = "Changed"
    fan.comment = "Retrofitted"
    fan.rated_power = 9.0

    graph = model.graph()
    assert (EX.fan, RDFS.label, Literal("Supply fan")) not in graph
    assert (EX.fan, RDFS.label, Literal("Changed")) in graph
    assert (EX.fan, RDFS.comment, Literal("Retrofitted")) in graph
    assert (EX.fan, TOY.ratedPower, Literal(7.5)) not in graph
    assert (EX.fan, TOY.ratedPower, Literal(9.0)) in graph
    assert (EX.unknown, URIRef("urn:unmodeled"), Literal("kept")) in graph
    assert set(source) == original


def test_model_owns_imported_triples_and_namespace_bindings():
    source = _graph()
    source.bind("facility", EX)
    foreign = URIRef("urn:external#fan")
    lexical = Literal("07.50", datatype=XSD.float, normalize=False)
    source.add((foreign, RDF.type, TOY.Fan))
    source.add((foreign, TOY.ratedPower, lexical))
    original = set(source)
    model = Model.from_graph(source, registries=toy.Fan.meta.registry)

    source.remove((foreign, None, None))
    source.add((EX.unknown, EX.externalEdit, Literal("Outside the model")))
    source.bind("later", Namespace("urn:later#"))

    exported = model.graph()
    assert set(exported) == original
    assert dict(exported.namespaces())["facility"] == URIRef(EX)
    assert "later" not in dict(exported.namespaces())
    assert model[str(foreign)].meta.instance_iri == str(foreign)
    exported.remove((None, None, None))
    assert set(model.resolve().graph()) == set(model.graph()) == original


def test_loaded_comment_edit_preserves_other_rdf_and_snapshots(tmp_path):
    source = _graph()
    source.set((EX.fan, RDFS.label, Literal("Ventilateur", lang="fr")))
    source.set((EX.fan, TOY.ratedPower, Literal(7.5, datatype=XSD.float)))
    old_comment = (EX.fan, RDFS.comment, Literal("Ancien", lang="fr"))
    new_comment = (EX.fan, RDFS.comment, Literal("Retrofitted"))
    source.add(old_comment)
    source.add((EX.fan, TOY.hasPart, EX.external))
    source.add((EX.fan, EX.unmodeled, Literal("kept")))
    original = set(source)
    registry = toy.Fan.meta.registry
    model = Model.from_graph(source, registries=registry, strict=False)
    before = model.resolve()

    model["fan"].comment = "Retrofitted"

    expected = (original - {old_comment}) | {new_comment}
    after = model.resolve()
    assert set(source) == original
    assert set(model.graph()) == set(after.graph()) == expected
    assert set(before.graph()) == original
    assert before["fan"].comment == "Ancien"
    assert after["fan"].comment == "Retrofitted"

    path = tmp_path / "edited.ttl"
    model.save(path)
    reloaded = Model.from_graph(path, registries=registry, strict=False)
    assert reloaded["fan"].comment == "Retrofitted"
    assert set(reloaded.graph()) == expected


def test_loaded_brick_inverse_edits_preserve_other_rdf_and_snapshots(tmp_path):
    from plumb.brick import Equipment

    brick = Namespace("https://brickschema.org/schema/Brick#")
    source = Graph()
    for subject, label in ((EX.fan, "Soufflante"), (EX.pump, "Pompe")):
        source.add((subject, RDF.type, URIRef(Equipment.meta.iri)))
        source.add((subject, RDFS.label, Literal(label, lang="fr")))
    source.add((EX.fan, brick.feeds, EX.external))
    original = set(source)
    registry = Equipment.meta.registry
    model = Model.from_graph(source, registries=registry, strict=False)
    fan, pump = model["fan"], model["pump"]
    assert isinstance(fan, Equipment)
    assert isinstance(pump, Equipment)
    before = model.resolve()

    fan.feeds.add(pump)

    added = {(EX.fan, brick.feeds, EX.pump), (EX.pump, brick.isFedBy, EX.fan)}
    after = model.resolve()
    assert set(source) == original
    assert set(model.graph()) == set(after.graph()) == original | added
    assert set(before.graph()) == original
    assert list(before["fan"].feeds) == list(before["pump"].is_fed_by) == []
    assert list(after["fan"].feeds) == [after["pump"]]
    assert list(after["pump"].is_fed_by) == [after["fan"]]

    path = tmp_path / "linked.ttl"
    model.save(path)
    reloaded = Model.from_graph(path, registries=registry, strict=False)
    assert set(reloaded.graph()) == original | added
    restored = reloaded.resolve()
    assert list(restored["fan"].feeds) == [restored["pump"]]
    assert list(restored["pump"].is_fed_by) == [restored["fan"]]

    pump.is_fed_by.remove(fan)

    assert set(source) == original
    assert set(model.graph()) == original
    assert list(fan.feeds) == list(pump.is_fed_by) == []
    assert set(after.graph()) == original | added


def test_loaded_relationship_edits_and_new_objects_export():
    model = Model.from_graph(_graph(), registries=toy.Fan.meta.registry)
    fan = model["fan"]
    pump = model["pump"]
    assert isinstance(fan, toy.Fan)
    assert isinstance(pump, toy.Equipment)

    extra = toy.Equipment("secondary-pump", model=model)
    fan.feeds.add(extra)
    fan.feeds.remove(pump)

    graph = model.graph()
    extra_iri = URIRef("urn:example#secondary-pump")
    assert extra.meta.instance_iri == str(extra_iri)
    assert (extra_iri, RDF.type, TOY.Equipment) in graph
    assert (EX.fan, TOY.feeds, extra_iri) in graph
    assert (extra_iri, TOY.fedBy, EX.fan) in graph
    assert (EX.fan, TOY.feeds, EX.pump) not in graph
    assert (None, OWL.imports, None) not in graph


def test_failed_new_object_construction_rolls_back_graph_triples():
    model = Model.from_graph(_graph(), registries=toy.Fan.meta.registry)

    with pytest.raises(ModelingError, match="missing required"):
        toy.Meter("bad-meter", model=model)

    assert list(model.graph().triples((EX["bad-meter"], None, None))) == []


def test_lenient_loading_preserves_an_unprojected_known_predicate():
    source = _graph()
    source.add((EX.fan, TOY.hasPart, EX.external))
    model = Model.from_graph(
        source,
        registries=toy.Fan.meta.registry,
        strict=False,
    )

    model["fan"].label = "Changed"

    assert (EX.fan, TOY.hasPart, EX.external) in model.graph()


def test_unknown_object_target_names_the_missing_registry():
    graph = _graph()
    graph.add((EX.fan, TOY.hasPart, EX.external))

    with pytest.raises(ModelingError, match="include its registry"):
        Model.from_graph(graph, registries=toy.Fan.meta.registry)


def test_incompatible_known_types_are_rejected():
    graph = Graph()
    graph.add((EX.item, RDF.type, TOY.Fan))
    graph.add((EX.item, RDF.type, TOY.Location))

    with pytest.raises(ModelingError, match="incompatible generated Python types"):
        Model.from_graph(graph, registries=toy.Fan.meta.registry)


@pytest.mark.parametrize("from_file", [False, True])
def test_shifty_inference_runs_before_relationships_are_hydrated(tmp_path, from_file):
    graph = Graph().parse(
        data="""
            @prefix ex: <urn:example#> .
            @prefix toy: <urn:toy#> .
            ex:fan a toy:Fan .
            ex:pump a toy:Equipment .
        """,
        format="turtle",
    )
    graph.add((BNode(), EX.detail, Literal("Unprojected")))
    original = set(graph)
    shapes = Graph().parse(
        data="""
            @prefix ex: <urn:example#> .
            @prefix toy: <urn:toy#> .
            @prefix sh: <http://www.w3.org/ns/shacl#> .

            ex:FanShape a sh:NodeShape ;
                sh:targetClass toy:Fan ;
                sh:rule [
                    a sh:TripleRule ;
                    sh:subject sh:this ;
                    sh:predicate toy:feeds ;
                    sh:object ex:pump
                ] .
        """,
        format="turtle",
    )

    source = graph
    if from_file:
        source = tmp_path / "model.ttl"
        graph.serialize(source, format="turtle")
    model = Model.from_graph(
        source,
        registries=toy.Fan.meta.registry,
        infer=True,
        shapes=shapes,
    )

    fan = model["fan"]
    assert isinstance(fan, toy.Fan)
    assert list(fan.feeds) == [model["pump"]]
    exported = model.graph()
    assert (EX.fan, TOY.feeds, EX.pump) in exported
    assert set(graph) == original
    if from_file:
        assert list(exported.objects(None, EX.detail)) == [Literal("Unprojected")]


def test_loaded_graph_can_be_validated_without_authoring_resolution():
    shapes = Graph().parse(
        data="""
            @prefix toy: <urn:toy#> .
            @prefix sh: <http://www.w3.org/ns/shacl#> .

            toy:FanShape a sh:NodeShape ;
                sh:targetClass toy:Fan ;
                sh:property [
                    sh:path toy:hasLocation ;
                    sh:minCount 1
                ] .
        """,
        format="turtle",
    )
    model = Model.from_graph(_graph(), registries=toy.Fan.meta.registry)

    report = model.validate(shapes, infer=False)

    assert not report
    assert report.violations[0].entity is model["fan"]


def test_graph_backed_model_resolves_added_connections_and_preserves_rdf():
    from plumb.qudt import quantity_kinds, units
    from plumb.watr import Pump, Tank, enums

    graph = Graph()
    graph.add((EX.pump, RDF.type, URIRef(Pump.meta.iri)))
    graph.add((EX.tank, RDF.type, URIRef(Tank.meta.iri)))
    graph.add((EX.tank, EX.customTag, Literal("keep-me")))
    model = Model.from_graph(graph, registries=Pump.meta.registry)

    handle = connect(model["pump"], model["tank"], medium=enums.values.Fluid_Water)
    assert handle is not None
    sensor = handle.sensor(
        "flow", kind=quantity_kinds.VolumeFlowRate, unit=units.M3_PER_SEC
    )
    resolved = model.resolve()
    pipe = resolved.connection(handle)
    assert pipe.medium is enums.values.Fluid_Water
    assert resolved[sensor.name].has_observation_location is pipe
    assert resolved["pump"].find_next(Tank) is resolved["tank"]

    out = model.graph()
    assert (EX.tank, EX.customTag, Literal("keep-me")) in out
    assert (
        URIRef(resolved[sensor.name].meta.instance_iri),
        URIRef("http://data.ashrae.org/standard223#hasObservationLocation"),
        URIRef(pipe.meta.instance_iri),
    ) in out
    assert model.validate()


def test_graph_backed_model_supports_domain_configs_and_systems():
    from plumb import s223
    from plumb.s223 import hvac

    with Model("urn:existing#") as original:
        s223.Fan("fan")
    loaded = Model.from_graph(
        original.graph(), registries=[s223.REGISTRY, hvac.REGISTRY]
    )

    with loaded.system("coil-loop") as loop:
        coil = hvac.AirWaterCoolingCoil("coil", model=loaded)
        connect(loaded["fan"], coil.air_inlet)
    resolved = loaded.resolve()
    assert resolved["fan"].find_next(hvac.AirWaterCoolingCoil) is resolved["coil"]
    assert resolved["coil"].air_inlet.name == "air_inlet"
    assert resolved.point(coil.air_inlet).owner is resolved["coil"]
    assert loop.entity is not None
    assert resolved["coil-loop"].has_boundary_connection_point
    assert loaded.validate()


@pytest.mark.parametrize(
    ("existing_headers", "expected_header", "declares_brick"),
    [
        (("urn:custom:model",), "urn:custom:model", True),
        (("urn:custom:model",), "urn:custom:model", False),
        ((), "urn:example", False),
        (("urn:custom:first", "urn:custom:second"), "urn:example", True),
        (("urn:custom:first", "urn:example"), "urn:example", True),
    ],
)
def test_loaded_model_imports_new_entity_ontologies(
    existing_headers, expected_header, declares_brick, tmp_path
):
    from plumb import brick, watr
    from plumb.s223.enums import values

    source = Graph()
    source.add((EX.fan, RDF.type, URIRef(brick.Equipment.meta.iri)))
    source.add((EX.fan, RDFS.label, Literal("Soufflante", lang="fr")))
    source.add((EX.fan, EX.unmodeled, Literal("original")))
    brick_iri = URIRef(brick.ONTOLOGY.iri)
    watr_iri = URIRef(watr.ONTOLOGY.iri)
    header = URIRef(expected_header)
    for original_header in map(URIRef, existing_headers):
        source.add((original_header, RDF.type, OWL.Ontology))
        if declares_brick:
            source.add((original_header, OWL.imports, brick_iri))
            source.add((original_header, OWL.imports, EX.customVocabulary))
    original = set(source)

    registries = None if declares_brick else brick.REGISTRY
    model = Model.from_graph(source, registries=registries)
    before = model.resolve()
    assert set(before.graph()) == original
    assert set(source) == original

    comment = (EX.fan, RDFS.comment, Literal("Existing fan"))
    model["fan"].comment = "Existing fan"
    assert set(model.graph()) == original | {comment}

    with pytest.raises(ModelingError):
        watr.Pump("pump", has_role=[values.Fluid_Air], model=model)
    assert set(model.graph()) == original | {comment}

    watr.Pump("pump", model=model)

    assert set(source) == original
    graph = model.graph()
    assert original | {comment} <= set(graph)
    assert set(before.graph()) == original
    assert set(graph.subjects(OWL.imports, watr_iri)) == {header}
    assert (header, RDF.type, OWL.Ontology) in graph
    assert (watr_iri, OWL.versionInfo, Literal(watr.ONTOLOGY.version)) in graph
    if declares_brick:
        assert (brick_iri, OWL.versionInfo, None) not in graph
    else:
        assert (header, OWL.imports, brick_iri) in graph

    path = tmp_path / "pump.ttl"
    model.save(path)
    reloaded = Model.from_graph(path)
    assert isinstance(reloaded["fan"], brick.Equipment)
    assert isinstance(reloaded["pump"], watr.Pump)


def test_auto_discovery_checks_incompatible_inferred_class_identities():
    from plumb import brick, watr

    header = URIRef("urn:custom:model")
    source = Graph()
    source.add((header, RDF.type, OWL.Ontology))
    for ontology in (brick.ONTOLOGY, watr.ONTOLOGY):
        source.add((header, OWL.imports, URIRef(ontology.iri)))
    source.add((EX.fan, RDF.type, URIRef(brick.Equipment.meta.iri)))
    original = set(source)
    shapes = Graph().parse(
        data="""
            @prefix ex: <urn:example#> .
            @prefix brick: <https://brickschema.org/schema/Brick#> .
            @prefix qudt: <http://qudt.org/schema/qudt/> .
            @prefix sh: <http://www.w3.org/ns/shacl#> .
            @prefix rdf: <http://www.w3.org/1999/02/22-rdf-syntax-ns#> .

            ex:Shape a sh:NodeShape ;
                sh:targetClass brick:Equipment ;
                sh:rule [
                    a sh:TripleRule ;
                    sh:subject sh:this ;
                    sh:predicate rdf:type ;
                    sh:object qudt:Concept
                ] .
        """,
        format="turtle",
    )

    assert isinstance(Model.from_graph(source)["fan"], brick.Equipment)
    with pytest.raises(
        ValueError, match="incompatible imported class identity.*Concept"
    ):
        Model.from_graph(source, infer=True, shapes=shapes)
    assert set(source) == original


def test_loaded_model_imports_new_vocabulary_term(tmp_path):
    from plumb import s223
    from plumb.qudt import ONTOLOGY, quantity_kinds

    source = Graph()
    header = URIRef("urn:custom:model")
    source.add((header, RDF.type, OWL.Ontology))
    source.add((header, OWL.imports, URIRef(s223.ONTOLOGY.iri)))
    source.add((EX.pressure, RDF.type, URIRef(s223.QuantifiableProperty.meta.iri)))
    original = set(source)
    model = Model.from_graph(source)
    pressure = model["pressure"]
    assert isinstance(pressure, s223.QuantifiableProperty)

    pressure.has_quantity_kind = quantity_kinds.Pressure

    kind = URIRef("http://qudt.org/schema/qudt/hasQuantityKind")
    assert set(source) == original
    assert set(model.graph()) == original | {
        (header, OWL.imports, URIRef(ONTOLOGY.iri)),
        (EX.pressure, kind, URIRef(quantity_kinds.Pressure.iri)),
    }
    path = tmp_path / "pressure.ttl"
    model.save(path)
    reloaded = Model.from_graph(path)
    assert isinstance(restored := reloaded["pressure"], s223.QuantifiableProperty)
    assert restored.has_quantity_kind is quantity_kinds.Pressure


def test_loaded_model_imports_new_class_used_as_property_value():
    from plumb import s223, watr
    from plumb.core import ClassInfo, OntologyInfo, Registry

    ontology = OntologyInfo("Treatment extension", "urn:treatment", "1")
    registry = Registry(ontology)

    class ExtensionProcess(watr.Process):
        _classinfo = ClassInfo("urn:treatment#Process", ontology, registry)

    source = Graph()
    header = URIRef("urn:custom:model")
    dependency = URIRef(ontology.iri)
    source.add((header, RDF.type, OWL.Ontology))
    source.add((header, OWL.imports, URIRef(watr.ONTOLOGY.iri)))
    source.add((header, OWL.imports, URIRef(s223.ONTOLOGY.iri)))
    source.add((dependency, OWL.versionInfo, Literal("1", datatype=XSD.string)))
    source.add((EX.tank, RDF.type, URIRef(watr.Tank.meta.iri)))
    original = set(source)
    model = Model.from_graph(source)
    tank = model["tank"]
    assert isinstance(tank, watr.Tank)

    tank.has_process.add(ExtensionProcess)

    predicate = URIRef("https://watermetadata.org/ontology/watr#hasProcess")
    assert set(source) == original
    graph = model.graph()
    assert set(graph) == original | {
        (header, OWL.imports, dependency),
        (EX.tank, predicate, URIRef(ExtensionProcess.meta.iri)),
    }
    restored = Model.from_graph(graph, registries=[watr.REGISTRY, registry])["tank"]
    assert isinstance(restored, watr.Tank)
    assert list(restored.has_process) == [ExtensionProcess]


def test_from_graph_and_containment_honor_mro_repaired_rdf_ancestry():
    from plumb.core import ClassInfo, Entity, OntologyInfo, PropertySpec, Registry, Rel

    ontology = OntologyInfo("Repaired", "urn:repaired")
    registry = Registry(ontology)
    has_child_spec = PropertySpec(
        name="has_child",
        predicate="urn:repaired#hasChild",
        kind="object",
        ranges=("Item",),
    )

    class Container(Entity):
        _classinfo = ClassInfo(
            "urn:repaired#Container", ontology, registry, properties=(has_child_spec,)
        )
        has_child: Rel[Entity] = Rel(has_child_spec)

    class Item(Entity):
        _classinfo = ClassInfo("urn:repaired#Item", ontology, registry)

    # Simulate an MRO-repaired subclass: Item was dropped from Python bases,
    # but remains recorded in ancestor_iris.
    class RepairedItem(Entity):
        _classinfo = ClassInfo(
            "urn:repaired#RepairedItem",
            ontology,
            registry,
            parent_iris=(Item.meta.iri,),
            ancestor_iris=(Item.meta.iri,),
        )

    registry.containment.register("Container", "Item", "has_child")

    source = Graph()
    source.add((EX.box, RDF.type, URIRef(Container.meta.iri)))
    source.add((EX.item, RDF.type, URIRef(Item.meta.iri)))
    source.add((EX.item, RDF.type, URIRef(RepairedItem.meta.iri)))
    source.add((EX.box, URIRef(has_child_spec.predicate), EX.item))

    model = Model.from_graph(source, registries=registry, strict=True)
    box, item = model["box"], model["item"]
    assert type(item) is RepairedItem
    assert box.contents == (item,)
    assert item.container is box


def test_builtin_ontology_index_matches_packages_and_imports_lazily():
    import subprocess
    import sys
    from importlib import import_module

    from plumb.core.model import _ontology_key
    from plumb.core.query import _BUILTIN_ONTOLOGIES

    for key, module_path in _BUILTIN_ONTOLOGIES.items():
        registry = import_module(module_path)._REGISTRY
        assert _ontology_key(registry.ontology.iri) == key

    script = """
import sys
from rdflib import OWL, RDF, Graph, URIRef
from plumb import Model

g = Graph()
header = URIRef("urn:lazy:model")
g.add((header, RDF.type, OWL.Ontology))
g.add((header, OWL.imports, URIRef("https://brickschema.org/schema/1.4/Brick")))
g.add((URIRef("urn:lazy#ahu"), RDF.type, URIRef("https://brickschema.org/schema/Brick#AHU")))
m = Model.from_graph(g)
assert m["ahu"].type == "AHU"
assert "plumb.s223" not in sys.modules
assert "plumb.watr" not in sys.modules
assert "plumb.qudt" not in sys.modules
"""
    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_loaded_s223_graph_with_one_sided_inverses_exposes_ports_and_solves():
    from plumb import s223
    from plumb.s223 import hvac

    S = "http://data.ashrae.org/standard223#"
    with Model("urn:one-sided#") as original:
        fan = s223.Fan("fan")
        coil = hvac.AirWaterCoolingCoil("coil")
        connect(fan, coil.air_inlet)
    graph = original.graph()
    # Drop hasConnectionPoint and connectsThrough, leaving only their inverses.
    graph.remove((None, URIRef(S + "hasConnectionPoint"), None))
    graph.remove((None, URIRef(S + "connectsThrough"), None))

    loaded = Model.from_graph(graph, registries=[s223.REGISTRY, hvac.REGISTRY])
    loaded_coil = loaded["coil"]
    assert isinstance(loaded_coil, hvac.AirWaterCoolingCoil)
    assert {p.name for p in loaded["fan"].ports} == {"fan-in", "fan-out"}
    assert loaded_coil.air_inlet.name == "air_inlet"

    # Wiring a new fan downstream must reuse coil's free air_outlet rather than
    # treating the already-connected air_inlet as free.
    downstream = s223.Fan("downstream", model=loaded)
    handle = connect(loaded_coil.air_outlet, downstream)
    assert handle is not None
    resolved = loaded.resolve()
    assert resolved["fan"].find_all_next() == [resolved["coil"], resolved["downstream"]]


def test_loaded_model_binds_readable_prefixes_for_newly_added_vocabularies():
    from plumb import brick, s223, watr

    source = Graph()
    source.bind("ex", EX)
    source.bind("brick", URIRef("https://brickschema.org/schema/Brick#"))
    source.add((EX.ahu, RDF.type, URIRef(brick.AHU.meta.iri)))
    model = Model.from_graph(source, registries=brick.REGISTRY)

    watr.Pump("pump", model=model)
    s223.Fan("fan", model=model)
    out = model.graph()
    prefixes = {prefix: str(ns) for prefix, ns in out.namespaces()}
    assert prefixes.get("watr") == "https://watermetadata.org/ontology/watr#"
    assert prefixes.get("s223") == "http://data.ashrae.org/standard223#"
    assert prefixes.get("ex") == str(EX)


def test_from_graph_hydrates_typed_blank_nodes_and_preserves_bnode_identity():
    source = Graph()
    inline_sensor = BNode()
    untyped_bnode = BNode()
    source.add((EX.meter, RDF.type, TOY.Meter))
    source.add((EX.meter, TOY.hasPoint, inline_sensor))
    source.add((inline_sensor, RDF.type, TOY.Sensor))
    source.add((inline_sensor, RDFS.comment, Literal("inline sensor")))
    source.add((untyped_bnode, EX.note, Literal("untyped")))

    model = Model.from_graph(source, registries=toy.Meter.meta.registry)
    meter = model["meter"]
    assert isinstance(meter, toy.Meter)
    (sensor,) = list(meter.has_point)
    assert isinstance(sensor, toy.Sensor)
    assert sensor.comment == "inline sensor"
    # Untyped blank nodes are not hydrated as entities but stay in the graph.
    assert len(model) == 2

    sensor.comment = "updated inline"
    out = model.graph()
    assert (EX.meter, TOY.hasPoint, inline_sensor) in out
    assert (inline_sensor, RDFS.comment, Literal("updated inline")) in out
    assert (inline_sensor, RDFS.comment, Literal("inline sensor")) not in out
    assert (untyped_bnode, EX.note, Literal("untyped")) in out

    # Snapshots preserve hydrated blank nodes and their edited properties.
    resolved = model.resolve()
    assert resolved[sensor.name].comment == "updated inline"
    assert (inline_sensor, RDFS.comment, Literal("updated inline")) in resolved.graph()

    # SHACL validation runs cleanly on graphs containing hydrated blank nodes
    # (note: shifty relabels BNodes across the RDF boundary, so focus is a BNode).
    shapes = Graph().parse(
        data="""
            @prefix sh: <http://www.w3.org/ns/shacl#> .
            @prefix toy: <urn:toy#> .
            @prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
            toy:SensorShape a sh:NodeShape ;
                sh:targetClass toy:Sensor ;
                sh:property [ sh:path rdfs:label ; sh:minCount 1 ] .
        """,
        format="turtle",
    )
    report = model.validate(shapes=shapes, infer=False)
    assert not report
    assert report.violations[0].focus is not None
    assert report.violations[0].focus.startswith("_:")


def test_from_graph_does_not_import_qudt_for_non_qudt_graphs():
    import subprocess
    import sys

    script = """
import sys
from rdflib import Graph, Namespace, OWL, RDF, URIRef
from plumb import Model

EX = Namespace("urn:test/brick-lazy#")
BRICK = Namespace("https://brickschema.org/schema/Brick#")
g = Graph()
g.add((URIRef("urn:test/brick-lazy"), RDF.type, OWL.Ontology))
g.add((URIRef("urn:test/brick-lazy"), OWL.imports, URIRef("https://brickschema.org/schema/1.4/Brick")))
g.add((EX.ahu, RDF.type, BRICK.AHU))
g.add((EX.ahu, BRICK.feeds, EX.external_untyped))
model = Model.from_graph(g, strict=False)
assert "ahu" in model._by_name
assert "plumb.qudt" not in sys.modules
assert "plumb.qudt.units" not in sys.modules
assert "plumb.qudt.quantity_kinds" not in sys.modules
"""
    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True
    )
    assert result.returncode == 0, result.stdout + result.stderr
