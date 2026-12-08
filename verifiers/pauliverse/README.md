# Pauliverse stabilizer checker

From the qstack repository root, install the checker in the Python environment running qstack:

```sh
python -m pip install ./verifiers/pauliverse
```

Call `verify(lower_rep3_bit(program, registry))` and inspect `.report.rules` on the result, as in the [Rep3 notebook](../../examples/rep3_demo.ipynb). The report includes individual verdicts, the premise each introduced decoder must meet, and the table each introduced selector must keep.

For a gate rule, Pauliverse constructs an encoded Bell pair for each logical input. It propagates physical gates on the data and the complex conjugates of the logical gates on the reference. Preserving every signed generator shows that the two actions agree on the entire code space up to a global phase. A preparation rule's source is a Clifford circuit from `|0...0>`; Pauliverse checks that the target prepares its state in the code: the source state's stabilizers, encoded with the code's logical operators, and the code's stabilizers on each bundle. A measurement rule states its decoder's premise: the parity of the bits under a Z-type word, on the words whose parity under each stated stabilizer is even, or odd if its sign is `-`. Pauliverse applies the target's gates to the encoded Bell pair and checks that the word, on the measured wires, times Z on the reference is a stabilizer, and that each stated stabilizer is one; nothing is enumerated, so it costs the same at any code distance. A measurement without a premise is `UNSUPPORTED`. A fixup or preparation may contain selects, each with its cases' circuits and the values of its bits their tags claim, and Pauliverse expands them: when every select has one bit, both values claimed, and Pauli cases, it applies each case as a Pauli conditioned on its bit and checks every branch in one outcome-complete run; otherwise it runs each branch on its own and applies the claimed case. A reachable value that no case is tagged for is `UNSUPPORTED`. A fixup must keep the encoded Bell generators on every branch. An encoder rule's circuit must apply a code's encoder to every state of its inputs: Pauliverse gives each input a Bell pair with a reference qubit, runs the circuit with the fresh wires in `|0>`, and checks the signed encoded Bell generators on each output bundle.

The adapter identifies each gate by its matrix, not its name: conjugating each X and Z generator by the matrix gives the gate's Clifford tableau. Any Clifford gate on up to three qubits is supported, from any dialect, including output permutations expressed as swaps and identities such as `qec.syndrome_extraction`. Other matrices, such as T, are declined as `UNSUPPORTED`. A branch-by-branch check enumerates noiseless outcomes exactly, up to 12 random measurements. Pauliverse registers through `qstack.rule_verifiers`.

List installed backends and their encoding capabilities from the same Python environment as qstack.

```python
from qstack.verification import installed_rule_backends

for backend in installed_rule_backends():
    print(backend.name, backend.supported_encodings, backend.supported_rule_kinds)
```
