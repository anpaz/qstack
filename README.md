# qstack

qstack is a Python research framework for building quantum compilers and verifying
their passes. A pass can lower a circuit to a hardware gate set or encode it for
quantum error correction. It also emits a *witness* that identifies which
rewrite rule it applied at each site. An independent verifier checks those
claims against the IR before and after the pass.

Programs can be written in QSTACKQASM, a subset of OpenQASM 3, or built directly
in qstack’s linear IR using [xDSL](https://github.com/xdslproject/xdsl). In
hybrid programs, the IR records which measurement bits go to a classical
callback and which quantum kernels it can select. The callback implementation
is supplied by name at runtime.

## Install qstack

From the repository root, create a virtual environment with Python 3.12 or
newer and install qstack.

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install .
```

### Optional verifiers

qstack uses external verifier packages to check whether rewrites preserve a
program’s behavior. It automatically discovers verifiers installed in the same
Python environment as qstack. For the example below, install Quivalence from
the repository root.

| Verifier | What it checks | Install command |
| --- | --- | --- |
| [Quivalence](verifiers/quivalence/) | Equivalence of small circuits by comparing their matrices | `python -m pip install ./verifiers/quivalence` |
| [Pauliverse](verifiers/pauliverse/) | Clifford rewrites and stabilizer encodings | `python -m pip install ./verifiers/pauliverse` |
| [MQT QCEC](verifiers/qcec/) | Equivalence of gate decompositions, and stabilizer-code encoders | `python -m pip install ./verifiers/qcec` |

## Compile, verify, and run a program

This program flips one qubit and measures it. The pass translates the Clifford
X gate into the H2 hardware gate set.

```python
from qstack.passes import lower_cliffords_to_h2
from qstack.runtime import Machine
from qstack.surface import compile_qasm

source = compile_qasm("""
QSTACKQASM 0.1;
include "qstack/cliffords.inc";
qubit[1] q;
bit[1] c;
x q[0];
measure q[0] -> c[0];
""")
step = lower_cliffords_to_h2(source)

print(step.status)                              # VERIFIED
print(Machine(num_qubits=1).single_shot(step))  # [1]
```

The frontend and passes check IR structure, types, and linearity automatically.
Each pass also checks, with the installed rule backends, that its step
preserved the program’s behavior under its declared encoding, and returns a
`CheckedCompilation`: a result you compile further or run like any other, with
one report per step in `step.reports`. Inspect `step.report.rules` for each
rewrite of the last step, its verdict and the backends that checked it. A step
can be `VERIFIED` or `UNSUPPORTED` (for instance, when no installed backend
supports one of its rules), and `step.status` is the weakest along the chain; a
`REFUTED` step raises `VerificationError`, whose `report` says why and whose
`result` is the step. For `VERIFIED_MODULO_CLASSICAL_OBLIGATIONS`,
`step.obligations` lists the conditions that remain, such as the parity a
decoder must return.

The verifier does not depend on the compiler. `verify(step, backends=...)`
checks every step that is still `UNSUPPORTED` again from scratch, against its
recorded IR and witness, trying the given backends on the rules no backend has
verified yet. It also checks a step loaded with `CompilationResult.load`.

Verdicts are cached by rule ID, backend, and version under `$XDG_CACHE_HOME/qstack`
(default `~/.cache/qstack`). Use `verify(step, cache=False)` to check unsettled steps
without the cache.

## Inspect a compilation step

Docket lets you select a rewrite in the kernel’s claim graph, compare its
source and target patterns, and see where else the pass used it. With Graphviz
(`dot`) on your path, export the step above and open `docket.html` in a browser.
The docket renders the step's report and never verifies; for a step loaded
from disk, run `verify` first. A refuted step renders too: the pass raises
`VerificationError`, whose `result` is the step with its report.

```python
from qstack.verification import generate_docket

generate_docket(step)
```

Compilation steps and their witnesses stay in memory by default. To write the
IR and witness to disk, use `step.save("step.json")`, and to keep its verdicts,
`step.report.save("report.json")`. `python -m qstack.verification.viewer step.json`
checks the saved step again and renders it.

## Examples and design

- Prepare a Bell pair, view its dataflow, and sample measurement outcomes. [Bell notebook](examples/0.bell.ipynb)
- Follow one program through several compiler passes. [Compilation notebook](examples/5.compile.ipynb)
- Verify an encoding and inspect its decoder obligations. [Repetition-code notebook](examples/rep3_demo.ipynb)
- Encode a Bell pair in an unrotated surface code, prepared by measuring its X checks, and execute its Atom IR. [Surface-code notebook](examples/8.surface-code.ipynb)
- Explore the language, IR, and verification model. [QSTACKQASM](docs/QSTACKQASM-design.md) · [IR design](docs/DESIGN.md) · [Pass verification](docs/verification-design.md)

## Development

For an editable install with test and build tools, run these commands from
the repository root.

```bash
python -m pip install -e '.[dev]'
python -m pytest
python -m build
```

`python -m pytest` also runs the tests of each installed verifier in
`verifiers/*/tests`, including its verdicts on the steps of qstack's passes.
qstack's own tests in `tests/` need no verifier: the few that do need one are
skipped when it is not installed.

For notebook use, run `python -m pip install -e '.[jupyter]'` and load
the extension with `%load_ext qstack.jupyter`.

qstack is distributed under the [MIT License](LICENSE).
