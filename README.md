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
program’s behavior. Each package provides a backend that checks rewrite rules,
and qstack discovers the ones installed in its Python environment. For the
example below, install any one of them; the install commands run from the
repository root.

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

Every pass checks its own step before returning it. The frontend and passes
check the IR’s structure, types, and linearity. The pass then gives each
rewrite rule in its witness to the installed verifier backends, which check
that the rule preserves the program’s behavior under the pass’s declared
encoding. The pass returns a `CheckedCompilation`, which you compile further or
run like any other result.

`step.status` is the weakest verdict of any step in the chain:

- `VERIFIED`: every rule was verified.
- `VERIFIED_MODULO_CLASSICAL_OBLIGATIONS`: the rules hold if the classical
  callbacks meet the conditions listed in `step.obligations`, such as the
  parity a decoder must return.
- `UNSUPPORTED`: no installed backend could check one of the rules.

If a backend refutes a rule, the pass raises `VerificationError` instead of
returning. The error’s `report` says which rule failed and why, and its
`result` is the refuted step. `step.reports` holds one report per step and
`step.report` the last one, whose `rules` list each rewrite with its verdict
and the backends that checked it.

The verifier does not depend on the compiler. `verify(step)` checks every step
that is not settled yet from scratch, against its recorded IR and witness.
Pass `backends=` to try other backends on the rules that are still
unsupported. Verdicts are cached by rule ID, backend, and backend version under
`$XDG_CACHE_HOME/qstack` (default `~/.cache/qstack`); use
`verify(step, cache=False)` to check without the cache.

## Inspect a compilation step

Docket renders a checked step as a web page. Select a rewrite in the kernel’s
claim graph to compare its source and target patterns, see where else the
pass used it, and read its verdict. With Graphviz (`dot`) on your path, write
`docket.html` for the step above and open it in a browser.

```python
from qstack.verification import generate_docket

generate_docket(step)
```

Docket shows the verdicts the verifier already gave the step and never
verifies anything itself. To render a refuted step, pass the `result` of its
`VerificationError`.

## Save a compilation step

Steps and their witnesses stay in memory by default. `step.save("step.json")`
writes the IR and the witness, and `CompilationResult.load("step.json")` reads
them back without verdicts: run `verify` on the loaded step before rendering
it, or render only its witness with `generate_docket(loaded, witness_only=True)`.
`step.report.save("report.json")` keeps a record of the verdicts.

From the command line, `python -m qstack.verification.viewer step.json` checks
a saved step and renders it; `--witness-only` skips the check.

## Examples and design

- Prepare a Bell pair, view its dataflow, and sample measurement outcomes. [Bell notebook](examples/0.bell.ipynb)
- Follow one program through Clifford, H2, and Steane lowerings, see the verifier refuse a wrong repetition-code step, and build Shor’s code from two repetition codes. [Compilation notebook](examples/5.compile.ipynb)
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

`python -m pytest` runs qstack’s tests in `tests/` and, for each installed
verifier, its tests in `verifiers/*/tests`, which include its verdicts on the
steps of qstack’s passes. The few qstack tests that need a verifier are skipped
when it is not installed.

For notebook use, run `python -m pip install -e '.[jupyter]'` and load
the extension with `%load_ext qstack.jupyter`.

qstack is distributed under the [MIT License](LICENSE).
