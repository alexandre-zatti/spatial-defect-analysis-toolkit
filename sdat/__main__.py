"""Thin dispatcher: python -m sdat <component> [args...]

The remaining arguments go unchanged to the component's own entry point (its module run as
__main__, or its script). The package folders are put on sys.path first, so the components
import each other from this repository.
"""
from __future__ import annotations

import runpy
import sys

from . import ROOT, __version__

# name: (kind, target, one-line purpose); kind "module" runs `python -m target`,
# kind "script" runs the file target (relative to the repository root).
COMPONENTS = {
    "match": ("module", "scc_match.match",
              "rules A and B on fuzzer seed folders: verdict per crash and discrepancy record"),
    "match-control2": ("module", "scc_match.control2", "control 2: the B rule's pair-level part on known pairs"),
    "match-devseed": ("module", "scc_match.devseed", "write a synthetic seed folder (family A or B)"),
    "match-unit-seedio": ("module", "scc_match.unit_seedio", "unit check of the result-log model (no database)"),
    "match-unit-remove-empty": ("module", "scc_match.unit_remove_empty",
                                "unit check of the EMPTY removal SQL (needs the pinned server)"),
    "pairs": ("module", "scc_pairs.pairs",
              "evaluate geometry pairs from seed dumps with the TAVS properties and the A and B pair rules"),
    "cases": ("module", "scc_q2.extract", "replay unmatched records, extract disagreeing id pairs, dedupe cases"),
    "cases-merge": ("module", "scc_q2.merge", "merge and dedupe case extractor output across lanes"),
    "cases-unit": ("module", "scc_q2.unit_q2", "unit check of the COUNT rewrite and the case key (no database)"),
    "e3-measures": ("script", "e3/e3_lane_measures.py",
                    "per-lane detection times and throughput of a finished TAVS campaign"),
    "ledger-validate": ("module", "scc_ledger.validate", "validate the defect-rule ledger on known positives and negatives"),
    "ledger-sets": ("script", "ledger/scc_ledger/sets.py", "build the rule-validation input sets"),
    "corpus-build-e3": ("script", "corpus/build_e3.py", "build the corpus of stored TAVS campaign pairs (no arguments)"),
    "corpus-build-spatter": ("script", "corpus/build_spatter.py",
                             "build the corpus of row pairs from Spatter dumps (no arguments)"),
    "corpus-features": ("script", "corpus/features.py", "per-geometry form features of the corpora (no arguments)"),
    "corpus-parse-check": ("script", "corpus/parse_check.py", "parse check of the corpus geometries (no arguments)"),
    "corpus-summary": ("script", "corpus/summary.py", "summary counts per corpus group (no arguments)"),
    "reach": ("script", "reach/reach.py", "reach scan: which defect classes a tool's inputs reach"),
    "sees": ("script", "sees/sees.py", "sees pipeline: whether the oracles flag the inputs of each class"),
    "attrib": ("script", "attrib/attrib.py", "attribute the findings of fresh runs to the ledger rules"),
    "attrib-validity": ("script", "attrib/validity.py", "pair list with ST_IsValid recomputed for the pair sweep"),
    "attrib-extract": ("script", "attrib/spatter_extract.py",
                       "disagreeing row pairs of every Spatter discrepancy record"),
    "q2post": ("script", "q2post/q2post.py", "post-attribution checks (reach sweep, B errors, replay)"),
    "fixreplay": ("script", "fixreplay/fixreplay.py",
                  "replay triggering inputs on library builds before and after a fix"),
    "fixreplay-inputs": ("script", "fixreplay/build_all_inputs.py", "build the full fix-replay input list"),
    "fixreplay-eval": ("script", "fixreplay/replay_eval.py", "container side of the fix replay: ledger rules on one image"),
}
PACKAGE_DIRS = ("match", "pairs", "cases", "ledger")


def usage() -> str:
    w = max(len(n) for n in COMPONENTS)
    lines = [f"spatial-defect-analysis-toolkit {__version__}",
             "usage: python -m sdat <component> [args...]   (args go to the component unchanged)",
             "       python -m sdat <component> --help      (the component's own help)", "",
             "components:"]
    lines += [f"  {n:<{w}}  {d}" for n, (_, _, d) in COMPONENTS.items()]
    return "\n".join(lines)


def main(argv: list[str]) -> int:
    if not argv or argv[0] in ("-h", "--help", "help"):
        print(usage())
        return 0
    if argv[0] == "--version":
        print(__version__)
        return 0
    name, rest = argv[0], argv[1:]
    if name not in COMPONENTS:
        print(f"unknown component: {name}\n\n{usage()}", file=sys.stderr)
        return 2
    kind, target, _ = COMPONENTS[name]
    for d in reversed(PACKAGE_DIRS):
        p = str(ROOT / d)
        if p not in sys.path:
            sys.path.insert(0, p)
    if kind == "module":
        sys.argv = [target] + rest
        runpy.run_module(target, run_name="__main__", alter_sys=True)
    else:
        path = ROOT / target
        sys.path.insert(0, str(path.parent))
        sys.argv = [str(path)] + rest
        runpy.run_path(str(path), run_name="__main__")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
