"""Flow-sheet rendering of resolved S223/WaTr models."""

import re
import shutil

import pytest
from rdflib import URIRef

from plumb import Flowsheet, Model, connect, flowsheet, s223, terms223
from plumb.qudt import quantity_kinds, units
from plumb.watr import LevelSensor, Pump, Tank, enums
from plumb.watr.drinking_water import (
    ClarificationStage,
    RapidSandFiltrationStage,
)

values = enums.values


@pytest.fixture
def plant() -> Model:
    model = Model("urn:example:flowsheet#")
    with model, model.system("plant"):
        pump = Pump("intake")
        clarifier = ClarificationStage("clarifier")
        sand_filter = RapidSandFiltrationStage("filter")
        Tank("clearwell")
    raw = connect(pump, clarifier.inlet, name="raw-water")
    connect(clarifier.clarified_water, sand_filter.inlet, name="settled")
    connect(sand_filter.filtered_water, model["clearwell"], name="filtered")
    connect(
        clarifier.sludge,
        Tank("sludge-tank", model=model),
        name="sludge",
        medium=values.Fluid_Sludge,
    )
    raw.quantity(
        "raw-flow", 40_000, unit=units.M3_PER_DAY, kind=quantity_kinds.VolumeFlowRate
    )
    raw.sensor(
        "raw-water-flow", kind=quantity_kinds.VolumeFlowRate, unit=units.M3_PER_DAY
    )
    model["clearwell"].sensor(
        "clearwell-level",
        kind=quantity_kinds.Length,
        unit=units.M,
        sensor_class=LevelSensor,
    )
    pump.actuator("intake-speed", kind=quantity_kinds.Frequency, unit=units.HZ)
    model["plant"].boundary(pump.port("suction", direction="in"))
    return model


def test_streams_are_lines_between_equipment(plant):
    source = flowsheet(plant).source
    # Connections are edges, not nodes: no node carries a Pipe class label.
    assert "Pipe" not in source
    # Stream names are tooltips, not drawn labels.
    assert 'tooltip="settled (Water)"' in source
    assert "<B>settled</B>" not in source
    assert "#8c564b" in source  # sludge line colour
    assert "#1f77b4" in source  # water line colour


@pytest.mark.parametrize(
    "removed",
    [
        (terms223.HAS_CONNECTION_POINT, terms223.CONNECTS_AT),
        (terms223.IS_CONNECTION_POINT_OF, terms223.CONNECTS_THROUGH),
    ],
    ids=["point-assertions", "equipment-and-connection-assertions"],
)
def test_loaded_stream_uses_either_side_of_inverse_predicates(removed):
    with Model("urn:example:inverse-flowsheet#") as model:
        damper, fan = s223.Damper("damper"), s223.Fan("fan")
        connect(damper, fan, name="supply")
    graph = model.resolve().graph()
    for predicate in removed:
        graph.remove((None, URIRef(predicate.iri), None))
    snapshot = Model.from_graph(graph).resolve()

    assert snapshot["damper"].find_all_next() == [snapshot["fan"]]
    source = flowsheet(snapshot).source
    nodes = {}
    for name in ("damper", "fan"):
        node = re.search(rf"^  (n\d+) .*>{name}</FONT>", source, re.MULTILINE)
        assert node is not None
        nodes[name] = node[1]
    edge = f"  {nodes['damper']} -> {nodes['fan']} "
    assert any(
        line.startswith(edge) and 'tooltip="supply (' in line
        for line in source.splitlines()
    )


def test_loaded_branch_keeps_point_instrument_and_unconnected_boundary():
    air = s223.enums.values.Fluid_Air
    with Model("urn:example:branch-flowsheet#") as model:
        damper = s223.Equipment("damper")
        fan = s223.Equipment("fan")
        other = s223.Equipment("other")
        outlet = s223.OutletConnectionPoint("outlet", owner=damper, medium=air)
        inlet = s223.InletConnectionPoint("inlet", owner=fan, medium=air)
        branch_inlet = s223.InletConnectionPoint(
            "branch-inlet", owner=other, medium=air
        )
        feed = s223.InletConnectionPoint("feed", owner=damper, medium=air)
        duct = s223.Duct(
            "branch", connects_at=[outlet, inlet, branch_inlet], medium=air
        )
        duct.sensor(
            "temperature", kind=quantity_kinds.Temperature, unit=units.DEG_C
        ).has_observation_location = outlet
        s223.System(
            "air-system",
            has_member=[damper, fan, other],
            has_boundary_connection_point=[feed, inlet],
        )
    graph = model.resolve().graph()
    for predicate in (terms223.HAS_CONNECTION_POINT, terms223.CONNECTS_AT):
        graph.remove((None, URIRef(predicate.iri), None))

    source = flowsheet(Model.from_graph(graph)).source

    assert source.count('tooltip="branch (Air)"') == 3
    assert re.search(r'^    j0 \[shape="point"', source, re.MULTILINE)
    assert "j0 -> " in source and "{rank=same; j0;" in source
    assert source.count('shape="cds"') == 1 and "<B>feed</B>" in source


def test_unit_operations_list_processes_and_objectives(plant):
    source = flowsheet(plant).source
    assert "Processes" in source and "Objectives" in source
    assert "Rapid Sand Filtration" in source
    assert "Settling" in source


def test_instruments_sit_beside_what_they_observe(plant):
    source = flowsheet(plant).source
    assert "<B>FT</B>" in source and "raw-water-flow" in source
    assert "<B>LT</B>" in source and "clearwell-level" in source
    assert "<B>ZC</B>" in source and "intake-speed" in source
    assert source.count("{rank=same;") == 3
    # The observed flow is shown on its instrument, not as a stream property.
    assert "raw-water-flow-value" not in source
    assert "raw-flow = <B>40,000" in source


def test_systems_become_clusters_and_boundaries_terminals(plant):
    source = flowsheet(plant).source
    assert "subgraph cluster_" in source and "<B>plant</B>" in source
    assert 'shape="cds"' in source and "suction" in source


def test_options_hide_instruments_and_properties(plant):
    source = flowsheet(plant, instruments=False, properties=False).source
    assert "<B>FT</B>" not in source
    assert "raw-flow =" not in source
    assert "rank=same" not in source


def test_source_is_deterministic(plant):
    resolved = plant.resolve()
    assert flowsheet(resolved).source == flowsheet(resolved).source


@pytest.mark.skipif(shutil.which("dot") is None, reason="Graphviz not installed")
def test_renders_svg(plant, tmp_path):
    sheet = flowsheet(plant, title="Plant")
    assert isinstance(sheet, Flowsheet)
    svg = sheet._repr_svg_()
    assert svg is not None and "<svg" in svg
    assert sheet.save(tmp_path / "plant.png").read_bytes()[:4] == b"\x89PNG"
    assert sheet.save(tmp_path / "plant.dot").read_text() == sheet.source


def test_a_model_loaded_from_turtle_draws_the_same_sheet(plant, tmp_path):
    resolved = plant.resolve()
    path = tmp_path / "plant.ttl"
    resolved.graph().serialize(path, format="turtle")
    loaded = Model.from_graph(path)

    def shape(source: str) -> list[str]:
        # Node ids follow iteration order, which RDF does not preserve.
        return sorted(re.sub(r"\b[nj]\d+\b", "#", line) for line in source.splitlines())

    assert shape(flowsheet(loaded).source) == shape(flowsheet(resolved).source)
