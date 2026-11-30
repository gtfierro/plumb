"""Handwritten code reaches S223 vocabulary only through ``plumb.terms223``."""

import ast
import json
from pathlib import Path

from plumb import terms223

SRC = Path(__file__).resolve().parents[1] / "src/plumb"
GENERATED = {"brick", "s223", "watr"}
GENERATED_FILES = {Path("qudt/units.py"), Path("qudt/quantity_kinds.py")}


def handwritten_modules() -> list[Path]:
    return sorted(
        path
        for path in SRC.rglob("*.py")
        if path.relative_to(SRC).parts[0] not in GENERATED
        and path.relative_to(SRC) not in GENERATED_FILES
        and path.name != "terms223.py"
    )


def generated_s223_attributes() -> dict[str, set[str]]:
    """Generated Python attribute -> S223 predicates, from the committed export."""
    names: dict[str, set[str]] = {}

    def walk(value):
        if isinstance(value, dict):
            predicate = value.get("predicate")
            if isinstance(predicate, str) and predicate.startswith(terms223.NS):
                names.setdefault(value["name"], set()).add(predicate)
            for item in value.values():
                walk(item)
        elif isinstance(value, list):
            for item in value:
                walk(item)

    walk(json.loads((SRC / "s223/_symbols.json").read_text()))
    return names


def identifiers(tree: ast.AST) -> set[str]:
    """Attribute accesses, keyword arguments, and strings usable with getattr."""
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            found.add(node.attr)
        elif isinstance(node, ast.keyword) and node.arg:
            found.add(node.arg)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            found.add(node.value)
    return found


def test_handwritten_code_does_not_spell_the_s223_namespace():
    offenders = [
        f"{path.relative_to(SRC)}:{node.lineno}"
        for path in handwritten_modules()
        for node in ast.walk(ast.parse(path.read_text()))
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and terms223.NS in node.value
    ]
    assert offenders == [], "use plumb.terms223 constants instead"


def test_runtime_attributes_for_s223_predicates_are_declared():
    declared = {
        (term.attribute, term.iri)
        for term in terms223.TERMS
        if isinstance(term, terms223.Predicate)
    }
    generated = generated_s223_attributes()
    missing = sorted(
        f"{path.relative_to(SRC)}: {name} ({predicate})"
        for path in handwritten_modules()
        if path.relative_to(SRC).parts[0] != "gen"
        for name in identifiers(ast.parse(path.read_text())) & generated.keys()
        for predicate in generated[name]
        if (name, predicate) not in declared
    )
    assert missing == [], "declare these predicates in plumb.terms223"


def test_declared_attributes_match_the_committed_s223_package():
    generated = generated_s223_attributes()
    for term in terms223.TERMS:
        if isinstance(term, terms223.Predicate):
            assert term.iri in generated.get(term.attribute, set()), term


def test_core_modules_have_no_top_level_vocabulary_or_domain_imports():
    """Enforce strict one-way layering: plumb.core stays vocabulary-agnostic."""
    forbidden = {
        "brick",
        "domain223",
        "qudt",
        "s223",
        "solver223",
        "terms223",
        "topology223",
        "watr",
    }
    offenders: list[str] = []
    for path in sorted((SRC / "core").glob("*.py")):
        tree = ast.parse(path.read_text())
        for node in tree.body:
            if isinstance(node, ast.Import):
                for alias in node.names:
                    parts = set(alias.name.split("."))
                    if parts & forbidden:
                        offenders.append(f"{path.name}:{node.lineno}: {alias.name}")
            elif isinstance(node, ast.ImportFrom):
                module = node.module or ""
                names = {alias.name for alias in node.names}
                if (set(module.split(".")) | names) & forbidden:
                    offenders.append(
                        f"{path.name}:{node.lineno}: from {module} import {sorted(names)}"
                    )
    assert offenders == [], "plumb.core must not import vocabulary or domain modules"
