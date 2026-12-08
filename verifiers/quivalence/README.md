# Quivalence

This is a separate distribution from qstack. It checks one serialized circuit
rule by composing its source and target gate matrices in boundary-wire order.
It does not import qstack or inspect compiler IR.

From the qstack repository root:

```bash
python -m pip install ./verifiers/quivalence
```

qstack discovers the installed `quivalence` backend through the
`qstack.rule_verifiers` entry-point group. To run it directly, pass one rule
JSON object to `python -m quivalence rule.json`; the command writes a
JSON verdict to standard output. The check compares matrices up to one global phase, preserving the induced
quantum instrument; relative phases are not ignored. `MatrixVerifier` defaults to six qubits for gate and fixup rules and ten for preparation and encoder rules. A preparation rule's source is the circuit that defines what it prepares, run from `|0...0>`; the target must prepare the same state. A fixup or preparation may contain selects; on each branch Quivalence applies the case whose tags claim the value of the select's bits, and it declines a possible branch that no case is tagged for. An encoder rule's target must apply the code's encoder to every state of its inputs; Quivalence compares its map from inputs to outputs, a `2^width x 2^k` matrix, with the encoder. Standalone callers can choose a different limit with `MatrixVerifier(max_state_qubits=...)`.
