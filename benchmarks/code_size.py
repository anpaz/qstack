"""qstack's code by its role in the guarantee, and the sizes of the passes, in lines.

Thesis: Table "tab:impl-trusted" and the pass sizes of Section "Writing a pass"
(Chapter 9).  A line counts if it is not blank and not only a comment
(``#`` in Python and ``//`` in the grammar); docstrings count.

    python benchmarks/code_size.py
"""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src/qstack"
COMMENT_OR_BLANK = re.compile(r"^\s*(#.*|//.*)?$")

GROUPS = {
    "Checker: claim graphs, rule projection, syntactic rule checks, verdicts, cache": [
        "callbacks.py",
        *(
            f"verification/{name}.py"
            for name in ("cache", "instruments", "model", "patterns", "plugins", "rules", "verifier", "witness_check")
        ),
    ],
    "Dialects: the core operations, and each instruction set's matrices and definitions": ["dialect/*.py"],
    "Validation": ["validation.py"],
    "Steps: printing, hashing, saving and loading": ["compilation.py"],
    "Frontend: parser, grammar, include files, translation": [
        "surface/*.py",
        "surface/syrup.lark",
        "surface/includes/*.inc",
    ],
    "Pass framework, passes, witness builder": ["passes/[!_]*.py", "verification/builder.py"],
    "Runtime, diagrams, docket": ["runtime/*.py", "visualize.py", "verification/docket.py", "verification/viewer.py"],
    "Description of codes (encoding.py)": ["encoding.py"],
}
BACKENDS = {
    "Pauliverse": "verifiers/pauliverse/src/**/*.py",
    "Quivalence": "verifiers/quivalence/src/**/*.py",
    "QCEC": "verifiers/qcec/src/**/*.py",
}
PASSES = ("cliffords2atoms", "cliffords2h2", "surface_code", "steane", "rep3_bit", "rep3_phase", "stabilizer_code")


def lines(path: Path) -> int:
    return sum(not COMMENT_OR_BLANK.match(line) for line in path.read_text().splitlines())


def total(root: Path, patterns) -> int:
    return sum(lines(path) for pattern in patterns for path in sorted(root.glob(pattern)))


def main():
    counted = set()
    for name, patterns in GROUPS.items():
        counted.update(path for pattern in patterns for path in SRC.glob(pattern))
        print(f"{total(SRC, patterns):6,}  {name}")
    for name, pattern in BACKENDS.items():
        print(f"{total(ROOT, [pattern]):6,}  Backend: {name}")
    print()
    for name in PASSES:
        print(f"{lines(SRC / f'passes/{name}.py'):6,}  passes/{name}.py")
    python = sum(lines(p) for p in SRC.rglob("*.py") if "__pycache__" not in p.parts)
    backends = sum(total(ROOT, [pattern]) for pattern in BACKENDS.values())
    print(f"{python:6,}  all of qstack's Python")
    print(f"{backends:6,}  all three backends")
    others = sorted(p.relative_to(SRC) for p in SRC.rglob("*.py") if p not in counted and "__pycache__" not in p.parts)
    print("not counted:", ", ".join(f"{p} ({lines(SRC / p)})" for p in others))


if __name__ == "__main__":
    main()
