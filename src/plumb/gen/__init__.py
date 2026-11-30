"""The plumb compiler: ontology + SHACL -> generated Python package.

Pipeline: load the ontology graph (with its imports closure, resolved by
ontoenv when fetching by IRI), extract a plain intermediate representation
(``schema.extract``), then render Python source (``emit.emit_module``) with
optional UX overlays (``overlays``).
"""

from __future__ import annotations

from pathlib import Path

import rdflib

from . import overlays
from .artifacts import assemble_package, write_modules
from .diagnostics import CompilationError
from .emit import emit_module
from .schema import SchemaIR, extract

__all__ = [
    "CompilationError",
    "SchemaIR",
    "compile_modules",
    "compile_source",
    "extract",
    "generate",
    "overlays",
]


def _resolve_overlay(
    name: str, overlay: overlays.Overlay | None | str
) -> overlays.Overlay | None:
    """``"auto"`` picks the built-in overlay matching ``name`` (if any)."""
    if overlay == "auto":
        return overlays.for_ontology(name)
    assert overlay is None or isinstance(overlay, overlays.Overlay)
    return overlay


# Normalize constraints into IR before rendering.
# Return filename -> text; generate() writes files after compilation succeeds.
def compile_modules(
    graph: rdflib.Graph,
    *,
    name: str,
    source: str | None = None,
    overlay: overlays.Overlay | None | str = "auto",
) -> dict[str, str]:
    """Compile an ontology graph to Python sources, keyed by file name.

    Always contains ``__init__.py``; ontologies with a punned enumeration
    hierarchy (the overlay's ``enum_root``) also get an ``enums.py``.
    """
    from .configurations import CODEGEN, compile_configurations

    if any(graph.objects(None, CODEGEN.baseModule)):
        if overlay not in ("auto", None):
            raise ValueError(
                "configuration packages inherit base policy; custom overlay bindings are not supported"
            )
        from rdflib.compare import to_canonical_graph

        return compile_configurations(
            to_canonical_graph(graph), name=name, source=source
        )
    from .stable import stable_graph

    # Stabilize blank-node labels and triple order before extraction and hashing.
    graph = stable_graph(graph)
    resolved = _resolve_overlay(name, overlay)
    ir = extract(
        graph,
        name=name,
        source=source,
        enum_root=resolved.enum_root if resolved else None,
        ontology_iri=resolved.ontology_iri if resolved else None,
        primary_namespace=resolved.primary_namespace if resolved else None,
        class_properties=resolved.class_properties if resolved else (),
        deferred_properties=resolved.deferred_properties if resolved else (),
    )
    bindings = overlays.resolve(resolved, ir, graph) if resolved is not None else None
    dependency = None
    if resolved is not None and resolved.base_module:
        from .linking import link
        from .symbols import Symbols

        dependency = Symbols.load(resolved.base_module)
        link(ir, dependency, resolved)
    return assemble_package(
        graph,
        ir,
        emit_module(ir, bindings, dependency=dependency),
        bindings=bindings.diagnostics if bindings else (),
    )


def compile_source(
    graph: rdflib.Graph,
    *,
    name: str,
    source: str | None = None,
    overlay: overlays.Overlay | None | str = "auto",
) -> str:
    """Compile to the main module's source (convenience for tests/tools)."""
    return compile_modules(graph, name=name, source=source, overlay=overlay)[
        "__init__.py"
    ]


def generate(
    graph: rdflib.Graph,
    out_dir: str | Path,
    *,
    name: str,
    source: str | None = None,
    overlay: overlays.Overlay | None | str = "auto",
) -> Path:
    """Compile and write a generated package; returns the package __init__."""
    out = Path(out_dir)
    modules = compile_modules(graph, name=name, source=source, overlay=overlay)
    write_modules(modules, out)
    return out / "__init__.py"
