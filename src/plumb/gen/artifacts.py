"""Assemble generated packages and track the files they own."""

from __future__ import annotations

from collections.abc import Iterable
import hashlib
import json
from pathlib import Path
from typing import Any, Literal

from rdflib import Graph

from .diagnostics import FILENAME as SUPPORT_FILE, support_report
from .emit import emit_enums_module
from .ir import ClassIR, SchemaIR
from .symbols import FILENAME as SYMBOLS_FILE, export_symbols

MANIFEST = "_generated.json"


def assemble_package(
    graph: Graph,
    ir: SchemaIR,
    main_source: str,
    *,
    shapes_format: Literal["turtle", "nt"] = "turtle",
    bindings: Iterable[dict[str, Any]] = (),
    quantities: Iterable[dict[str, Any]] = (),
    profiles: Iterable[ClassIR] = (),
) -> dict[str, str]:
    """Bundle generated sources with the exact input shapes and their metadata."""
    shapes = graph.serialize(format=shapes_format)
    if shapes_format == "nt":
        shapes = "\n".join(sorted(shapes.splitlines())) + "\n"
    modules = {
        "__init__.py": main_source,
        SUPPORT_FILE: support_report(
            graph,
            ir.classes,
            bindings=bindings,
            connections=ir.connection_support,
            quantities=quantities,
            profiles=profiles,
        ),
        "_shapes.ttl": shapes,
        SYMBOLS_FILE: export_symbols(
            ir, graph_digest=hashlib.sha256(shapes.encode("utf-8")).hexdigest()
        ),
    }
    if enums_source := emit_enums_module(ir):
        modules["enums.py"] = enums_source
    return modules


def write_modules(modules: dict[str, str], out: Path) -> None:
    """Write compiler output and remove files owned by the preceding build."""
    # Remove only manifest-owned files to preserve nested packages and helpers.
    # Validate all filenames before writing.
    files = sorted(modules)
    for filename in files:
        _filename(filename)
    previous = out / MANIFEST
    stale = (
        set(json.loads(previous.read_text())["files"]) if previous.exists() else set()
    )
    for filename in stale - set(files):
        _filename(filename)
    out.mkdir(parents=True, exist_ok=True)
    for filename, source in modules.items():
        (out / filename).write_bytes(source.encode("utf-8"))
    for filename in stale - set(files):
        (out / filename).unlink(missing_ok=True)
    previous.write_text(
        json.dumps({"format": 1, "files": files}, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )


def _filename(filename: str) -> None:
    if Path(filename).name != filename or filename in {".", "..", MANIFEST}:
        raise ValueError(f"invalid generated filename: {filename!r}")
