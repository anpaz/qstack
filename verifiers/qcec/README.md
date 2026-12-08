# MQT QCEC verifier plugin

This independently installable plugin checks serialized circuit rules using
MQT QCEC. It does not import qstack or inspect its IR. From the repository root:

```bash
python -m pip install ./verifiers/qcec
```

Installation registers a `qcec` backend in the `qstack.rule_verifiers` entry-point
group. The plugin translates supported gate names to Qiskit circuits and passes
them to MQT QCEC. Unrecognized gates and unavailable dependencies produce an
`UNSUPPORTED` verdict.

Only exact equivalence or equivalence up to a single global phase verifies a
rule. A generic phase-related verdict is unsupported, since it does not by
itself establish preservation of relative phases on arbitrary inputs. Reports
retain QCEC's raw criterion.

The plugin also checks encoder rules: a circuit whose first `k` wires are its
inputs and whose other wires start in `|0>` must apply a stabilizer code's
encoder to every state of its inputs. With the fresh wires as QCEC ancillas, it
compares the circuit `C` with itself under one Pauli relation per stabilizer and
logical operator of each bundle: `C; S` with `C`, and `Z_b; C; Z_L` and
`X_b; C; X_L` with `C`. QCEC ignores global phase, so each Pauli and its sign act
controlled on one extra wire. Any `not_equivalent` call refutes the rule.

These calls run only QCEC's decision-diagram construction and simulation
checkers. With ancillas, QCEC 3.9.0's ZX checker, run in parallel with the
others as by default, reports equivalence it does not have, and the alternating
checker declines ancillas whose outputs matter. QCEC's timeout does not stop the
construction checker, so the plugin declines encoders wider than
`max_encoder_qubits` (50, including the control). The surface code's encoder at
distance 5, on 41 wires, takes 42 calls of a few seconds each.
