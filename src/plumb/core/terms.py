"""Immutable vocabulary terms and small shared IRI/formatting utilities."""

from __future__ import annotations

from collections.abc import Callable, Sequence
import re
from typing import TypeVar

_NodeT = TypeVar("_NodeT")
_PREFIX_CHARS = re.compile(r"[^A-Za-z0-9_-]")


def local_name(iri: str) -> str:
    """Return the fragment or last path segment of an IRI.

    Checks ``#`` before ``/`` so fragment identifiers containing slashes stay
    intact, matching RDF/Turtle CURIE conventions.
    """
    for sep in ("#", "/"):
        if sep in iri:
            return iri.rsplit(sep, 1)[1]
    return iri


def split_namespace(iri: str) -> str | None:
    """Return the namespace portion of ``iri`` (through ``#`` or the last ``/``)."""
    for sep in ("#", "/"):
        if sep in iri:
            return iri.rsplit(sep, 1)[0] + sep
    return None


def namespace_stem(namespace: str) -> str:
    """Derive a stable, readable prefix stem from a namespace's final path segment.

    Shared by runtime serialization (``core/model.py``) and compiler graph
    stabilization (``gen/stable.py``) so generated shape bundles and saved
    models pick identical prefixes for the same vocabularies.
    """
    segment = namespace.rstrip("#/").rsplit("/", 1)[-1]
    stem = _PREFIX_CHARS.sub("", segment).lower().strip("-")
    if not stem or not stem[0].isalpha():
        return "ns"
    return stem


def render_tree(
    root: _NodeT,
    children_of: Callable[[_NodeT], Sequence[_NodeT]],
    label_of: Callable[[_NodeT], str],
    *,
    max_depth: int | None = None,
    show_ellipsis: bool = False,
) -> str:
    """Render a deterministic box-drawing hierarchy rooted at ``root``.

    Shared by enum hierarchy display (``EnumValue.tree_text``) and class
    taxonomy display (``Registry.tree``). Guards against cycles on the
    active ancestor stack so DAG/multiple-inheritance graphs still display
    a node under each parent without infinite recursion.
    """
    if max_depth is not None and (isinstance(max_depth, bool) or max_depth < 0):
        raise ValueError("max_depth must be a non-negative integer or None")
    lines = [label_of(root)]
    active = {root}

    def walk(node: _NodeT, prefix: str, depth: int) -> None:
        children = children_of(node)
        if max_depth is not None and depth >= max_depth:
            if show_ellipsis and children:
                lines.append(f"{prefix}└── …")
            return
        for index, child in enumerate(children):
            last = index == len(children) - 1
            branch = "└── " if last else "├── "
            lines.append(f"{prefix}{branch}{label_of(child)}")
            if child not in active:
                active.add(child)
                walk(child, prefix + ("    " if last else "│   "), depth + 1)
                active.remove(child)

    walk(root, "", 0)
    return "\n".join(lines)


class TermValue:
    """A compiled vocabulary individual, referenced by IRI rather than minted."""

    __slots__ = (
        "iri",
        "label",
        "definition",
        "types",
        "ontology_iri",
        "dimension_vector",
    )

    def __init__(
        self,
        iri: str,
        *,
        label: str | None = None,
        definition: str | None = None,
        types: tuple[str, ...] = (),
        ontology_iri: str | None = None,
        dimension_vector: str | None = None,
    ) -> None:
        self.iri = iri
        self.label = label
        self.definition = definition
        self.types = types
        self.ontology_iri = ontology_iri
        self.dimension_vector = dimension_vector

    def is_instance_of(self, class_iri: str) -> bool:
        """Return whether the vocabulary declares this term with ``class_iri``."""
        return class_iri in self.types

    def __setattr__(self, name: str, value: object) -> None:
        if hasattr(self, name):
            raise AttributeError("compiled vocabulary terms are immutable")
        object.__setattr__(self, name, value)

    def __repr__(self) -> str:
        return f"<term {local_name(self.iri)}>"
