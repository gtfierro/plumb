---
file_format: mystnb
kernelspec:
  name: python3
mystnb:
  execution_in_temp: true
---

# Plumb

Plumb lets you describe water treatment plants and building systems in plain,
typed Python — and export standards-compliant [RDF](https://www.w3.org/RDF/)
graphs for [WaTr](https://github.com/DataDrivenCPS/water-ontology),
[ASHRAE 223P](https://open223.info), and [Brick](https://brickschema.org).

## Why Plumb?

An **ontology** defines a shared vocabulary of equipment, substances, and
relationships so analytics, controls, and digital twins can read the same
plant description. Writing those descriptions directly as RDF triples is
tedious: every single pipe requires connection points on both ends, matching
fluid types, inverse links, and exact class names — and you only discover
mistakes after running an external validator.

With Plumb, you state what the plant is in Python. Plumb checks types as you
write, fills in connection points and pipes using the ontology's own rules,
validates the result, and draws a flow sheet.

Here is a small drinking-water plant modeled, instrumented, saved, and drawn
in a dozen lines:

```{code-cell} python3
from plumb import Model, connect, flowsheet
from plumb.qudt import quantity_kinds, units
from plumb.watr import Pump
from plumb.watr.drinking_water import (
    ClarificationStage,
    CoagulationStage,
    RapidSandFiltrationStage,
)

with Model("urn:example:plant#") as model:
    intake = Pump("intake-pump")
    coagulation = CoagulationStage("coagulation")
    clarifier = ClarificationStage("clarifier")
    sand_filter = RapidSandFiltrationStage("sand-filter")

raw_water = connect(intake, coagulation.inlet, name="raw-water")
connect(coagulation.outlet, clarifier.inlet, name="coagulated-water")
settled = connect(clarifier.clarified_water, sand_filter.inlet, name="settled-water")

raw_water.quantity("raw-turbidity", 18.0, unit=units.NTU, kind=quantity_kinds.Turbidity)
settled.sensor("settled-turbidity", kind=quantity_kinds.Turbidity, unit=units.NTU)

model.save("plant.ttl")
flowsheet(model)
```

Notice what you did *not* have to write: you never created a `Pipe`, never
instantiated inlet or outlet connection points for the pump, and never wrote
a single line of Turtle or SPARQL.

## Install

Plumb requires Python 3.12 or newer.

From a checkout of the repository, install with [uv](https://docs.astral.sh/uv/):

```bash
uv sync
```

To install into another project:

```bash
pip install git+https://github.com/gtfierro/plumb
```

The WaTr, ASHRAE 223P (S223), Brick, QUDT, and bundled domain packages all
ship with Plumb. To render flow sheets with `flowsheet()`, install
[Graphviz](https://graphviz.org/download/) so `dot` is on your `PATH`.

## Where to go next

This book is organized into four sections by what you want to do:

- **Tutorials** — learn by building complete systems step by step, with every
  term explained as it comes up:
  1. [Build your first plant model](tutorials/first-model.md) — models,
     equipment, connections, ambiguity, domain packages, validation, and flow
     sheets.
  2. [Add measurements, sensors, and controls](tutorials/instrument-and-measure.md)
     — physical quantities with QUDT units, reusable property sets, sensors,
     and actuators.
  3. [Model a building HVAC system (S223)](tutorials/building-air-and-water.md)
     — rooms, equipment inside equipment, port mapping (`maps_to`), and
     walking across containers.
- **How-to guides** — jump straight to a task when you already know what you
  want to accomplish:
  - [Build equipment, connections, and layouts](how-to/build-and-connect.md)
  - [Quantities, property sets, sensors, and actuators](how-to/measure-and-instrument.md)
  - [Search, walk, validate, and draw models](how-to/query-and-visualize.md)
  - [Save, load, and edit existing RDF graphs](how-to/save-load-and-extend.md)
  - [Write and compile a domain package](how-to/create-a-domain-package.md)
- **Explanation** — understand how Plumb works under the hood:
  - [Model lifecycle and connection resolution](explanation/how-plumb-works.md)
  - [Ontologies, WaTr vocabulary, and domain extensions](explanation/ontologies-and-extensions.md)
- **Reference** — look up exact signatures, compiler rules, and generated
  classes:
  - [Runtime API reference](reference/runtime.rst)
  - [Compiler and extension reference](reference/compiler.md)
  - [Class catalog](reference/catalog.md)
