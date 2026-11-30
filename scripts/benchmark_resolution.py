"""Compare authoring and resolution costs with deterministic RDF hashes.

Run with: uv run python scripts/benchmark_resolution.py --repeats 3
Use --resolve-only to time a first resolve() without warming it with check().
Use --edit-label to time another resolve() after a connection label changes.
Construction is timed separately. Graph serialization is outside the timings.
"""

import argparse
from pathlib import Path
from importlib.util import module_from_spec, spec_from_file_location
import hashlib
import json
from statistics import median
from time import perf_counter
from plumb import Model, ResolvedModel, connect, s223, watr

ROOT = Path(__file__).resolve().parents[1]


def air() -> Model:
    with Model("urn:bench:air#") as model:
        for i in range(30):
            connect(s223.Damper(f"d{i}"), s223.Fan(f"f{i}"))
    return model


def isolated_fans() -> Model:
    with Model("urn:bench:isolated-fans#") as model:
        for i in range(30):
            s223.Fan(f"f{i}")
    return model


def water() -> Model:
    with Model("urn:bench:water#") as model:
        nodes = [watr.Tank(f"t{i}") for i in range(20)]
        for a, b in zip(nodes, nodes[1:]):
            connect(a, b, medium=watr.enums.values.Fluid_Water)
    return model


def ro() -> Model:
    path = ROOT / "examples/watr/seawater_ro/watertap_seawater_ro_full.py"
    spec = spec_from_file_location("bench_ro", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load benchmark example {path}")
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.build_model()


def _digest(snapshot: ResolvedModel) -> str:
    triples = sorted(snapshot.graph().serialize(format="nt").splitlines())
    return hashlib.sha256("\n".join(triples).encode()).hexdigest()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument(
        "--resolve-only", action="store_true", help="skip check() before resolve()"
    )
    parser.add_argument(
        "--edit-label",
        action="store_true",
        help="also time resolution after a label edit",
    )
    args = parser.parse_args()
    if args.repeats < 1:
        parser.error("--repeats must be positive")
    results: dict[str, dict[str, object]] = {}
    for name, build in [
        ("air", air),
        ("water", water),
        ("ro", ro),
        ("isolated_fans", isolated_fans),
    ]:
        construction = []
        timings = []
        edit_timings = []
        edited = None
        for _ in range(args.repeats):
            # Use fresh models per iteration; allow check() -> resolve() reuse
            # within an iteration to match the authoring workflow.
            start = perf_counter()
            model = build()
            construction.append(perf_counter() - start)
            start = perf_counter()
            if not args.resolve_only:
                report = model.check()
                if not report.complete:
                    raise RuntimeError(f"{name}: benchmark is not resolvable: {report}")
            snapshot = model.resolve()
            timings.append(perf_counter() - start)
            if args.edit_label and model._connection_intents:
                connection = model._connection_intents[0]
                connection.label = f"{connection.label} (edited)"
                start = perf_counter()
                edited = model.resolve()
                edit_timings.append(perf_counter() - start)
                if edited.connection(connection).label != connection.label:
                    raise RuntimeError(
                        f"{name}: edited label is missing from the snapshot"
                    )
        results[name] = {
            "construction_seconds": median(construction),
            "seconds": median(timings),
            "authored_entities": len(model),
            "entities": len(snapshot),
            "sha256": _digest(snapshot),
        }
        if edited is not None:
            results[name]["after_label_edit"] = {
                "seconds": median(edit_timings),
                "sha256": _digest(edited),
            }
    print(json.dumps(results, indent=2))


if __name__ == "__main__":
    main()
