# Pauliverse stabilizer checker

From the qstack repository root, install the checker in the Python environment running qstack:

```sh
python -m pip install ./verifiers/pauliverse
```

Call `verify(lower_rep3_bit(program, registry))` and inspect `report.rules` as in the [Rep3 notebook](../../examples/rep3_demo.ipynb). The report includes individual verdicts and the required behavior of introduced callbacks on reachable inputs.

For a gate rule, Pauliverse constructs an encoded Bell pair for each logical input. It propagates physical gates on the data and the complex conjugates of the logical gates on the reference. Preserving every signed generator shows that the two actions agree on the entire code space up to a global phase. Allocation checks the code stabilizers and logical Z on the actual preparation. Measurement derives a decoder table by checking the reference qubit for every reachable raw measurement. A fixup checks the encoded Bell generators on each reachable branch and derives the selector table. Unused correction cases report `UNSUPPORTED` pending error tags.

The adapter identifies each gate by its matrix, not its name: conjugating each X and Z generator by the matrix gives the gate's Clifford tableau. Any Clifford gate on up to three qubits is supported, from any dialect, including output permutations expressed as swaps and identities such as `qec.syndrome_extraction`. Other matrices, such as T, are declined as `UNSUPPORTED`. Fixup supports introduced syndrome helpers and gate-only correction helpers. Branch checks enumerate noiseless outcomes exactly, subject to the adapter's search limits. Pauliverse registers through `qstack.rule_verifiers`.

List installed backends and their encoding capabilities from the same Python environment as qstack.

```python
from qstack.verification import installed_rule_backends

for backend in installed_rule_backends():
    print(backend.name, backend.supported_encodings, backend.supported_rule_kinds)
```
