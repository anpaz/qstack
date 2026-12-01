"""Portable, single-step witness data shared by qstack and rule backends."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from hashlib import sha256
from typing import Any, Literal

import numpy as np
from xdsl.dialects.builtin import FloatAttr, IntegerAttr
from xdsl.ir import Operation

from qstack.dialect.core import PreparationOp, UnitaryGateOp
from qstack.encoding import Encoding


@dataclass(frozen=True)
class ValueRef:
    """One SSA value in a kernel: an entry argument or an operation result."""

    kind: Literal["arg", "result"]
    index: int
    slot: int = 0

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ValueRef:
        return cls(data["kind"], int(data["index"]), int(data.get("slot", 0)))


@dataclass(frozen=True)
class Edge:
    id: str
    kernel: str
    source: tuple[ValueRef, ...]
    target: tuple[ValueRef, ...]

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Edge:
        return cls(
            str(data["id"]),
            str(data["kernel"]),
            tuple(ValueRef.from_dict(item) for item in data["source"]),
            tuple(ValueRef.from_dict(item) for item in data["target"]),
        )


@dataclass(frozen=True)
class Gate:
    """A gate on ordered circuit wires, including its matrix semantics.

    In a rule pattern, a preparation is recorded the same way: its matrix is
    its state, a single column, since it maps no qubits to fresh ones.
    """

    name: str
    wires: tuple[int, ...]
    parameters: tuple[tuple[str, float], ...]
    matrix: tuple[tuple[tuple[float, float], ...], ...]
    attributes: tuple[tuple[str, str], ...] = ()

    @classmethod
    def from_op(cls, op: Operation, wires: tuple[int, ...]) -> Gate:
        if not isinstance(op, (UnitaryGateOp, PreparationOp)):
            raise TypeError(f"{op.name} has no unitary semantics")
        parameters: list[tuple[str, float]] = []
        for name, value in sorted(op.properties.items()):
            if isinstance(value, FloatAttr):
                parameters.append((name, float(value.value.data)))
            elif isinstance(value, IntegerAttr):
                parameters.append((name, float(value.value.data)))
            elif not isinstance(op, PreparationOp) or isinstance(op, UnitaryGateOp):
                # A preparation's other properties say what it prepares; its state carries the semantics.
                raise TypeError(f"unsupported gate parameter {name} on {op.name}")
        if isinstance(op, UnitaryGateOp):
            matrix = np.asarray(op.unitary(), dtype=complex)
        else:
            matrix = np.asarray(op.state(), dtype=complex).reshape(-1, 1)
        return cls(
            op.name,
            wires,
            tuple(parameters),
            tuple(tuple((float(value.real), float(value.imag)) for value in row) for row in matrix),
            tuple((name, str(value)) for name, value in sorted(op.attributes.items())),
        )

    def array(self) -> np.ndarray:
        return np.array(
            [[complex(real, imag) for real, imag in row] for row in self.matrix],
            dtype=complex,
        )

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Gate:
        return cls(
            str(data["name"]),
            tuple(int(wire) for wire in data["wires"]),
            tuple((str(name), float(value)) for name, value in data["parameters"]),
            tuple(tuple((float(real), float(imag)) for real, imag in row) for row in data["matrix"]),
            tuple((str(name), str(value)) for name, value in data.get("attributes", [])),
        )


@dataclass(frozen=True)
class Circuit:
    width: int
    gates: tuple[Gate, ...]

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Circuit:
        return cls(int(data["width"]), tuple(Gate.from_dict(gate) for gate in data["gates"]))


@dataclass(frozen=True)
class PatternOp:
    """A concrete operation and its ordered input wires in a rule pattern."""

    name: str
    operands: tuple[ValueRef, ...]
    result_types: tuple[str, ...]
    properties: tuple[tuple[str, str], ...] = ()
    attributes: tuple[tuple[str, str], ...] = ()
    gate: Gate | None = None
    hosts: tuple[str, ...] = ()

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> PatternOp:
        return cls(
            str(data["name"]),
            tuple(ValueRef.from_dict(item) for item in data["operands"]),
            tuple(str(item) for item in data["result_types"]),
            tuple((str(k), str(v)) for k, v in data["properties"]),
            tuple((str(k), str(v)) for k, v in data["attributes"]),
            None if data["gate"] is None else Gate.from_dict(data["gate"]),
            tuple(str(source) for source in data["hosts"]),
        )


@dataclass(frozen=True)
class Pattern:
    """A small graph with ordered boundary ports, independent of an IR site.

    Argument references name input ports; result references name operation
    outputs. Allocations are zero-input ``qstack.alloc`` operations.
    Outputs may forward inputs, including an entirely empty target pattern.
    """

    inputs: tuple[str, ...]
    operations: tuple[PatternOp, ...]
    outputs: tuple[ValueRef, ...]

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Pattern:
        return cls(
            tuple(str(item) for item in data["inputs"]),
            tuple(PatternOp.from_dict(item) for item in data["operations"]),
            tuple(ValueRef.from_dict(item) for item in data["outputs"]),
        )


@dataclass(frozen=True)
class CaseTag:
    """What one case of a rule's ``select`` assumes about its branch.

    A tag is something the compiler tells the verifier about one rewrite, so
    it lives on the rule, never in the IR.  ``fixes`` is ``(qubit, pauli)``:
    the Pauli error happened on that case argument immediately before the
    case.  ``outcomes`` pairs bits of the select, by position, with the value
    each has on the branch.  A case with no tag is a default: it covers the
    branches no other case claims.  A tag never says what the selector does.
    """

    label: str
    fixes: tuple[int, str] | None = None
    outcomes: tuple[tuple[int, int], ...] = ()

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CaseTag:
        fixes = data.get("fixes")
        return cls(
            str(data["label"]),
            None if fixes is None else (int(fixes[0]), str(fixes[1])),
            tuple((int(bit), int(value)) for bit, value in data.get("outcomes", ())),
        )


RuleKind = Literal[
    "identity",
    "identity_insertion",
    "gate",
    "inline",
    "allocation",
    "measurement",
    "preparation",
    "widening",
    "fixup",
    "unsupported",
]
"""The kinds of rule.  A pass names the kind each replacement applies, and the verifier checks the rule by it."""


@dataclass(frozen=True)
class Rule:
    """A reusable rewrite with the source and target patterns it relates.

    ``case_tags`` tag the cases of the select in the target pattern; only a
    fixup has them.
    """

    id: str
    source: Pattern
    target: Pattern
    kind: RuleKind
    callee: str | None = None
    case_tags: tuple[CaseTag, ...] = ()

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Rule:
        return cls(
            str(data["id"]),
            Pattern.from_dict(data["source"]),
            Pattern.from_dict(data["target"]),
            data["kind"],
            None if data.get("callee") is None else str(data["callee"]),
            tuple(CaseTag.from_dict(item) for item in data.get("case_tags", ())),
        )


@dataclass(frozen=True)
class CircuitRule:
    """A gate rule under a stabilizer encoding."""

    id: str
    source: Circuit
    target: Circuit
    encoding: Encoding = field(default_factory=Encoding.identity)


@dataclass(frozen=True)
class Measurement:
    """A Z measurement of ``wire``; with an ``outcome``, only the branch where it gives that value."""

    wire: int
    outcome: int | None = None


@dataclass(frozen=True)
class Preparation:
    """Fresh ``wires`` prepared in ``state``, a vector in standard wire order."""

    name: str
    wires: tuple[int, ...]
    state: tuple[tuple[float, float], ...]


@dataclass(frozen=True)
class Correction:
    """A gate-only case kernel and what its tag assumes about its branch.

    ``fixes`` is the ``(qubit, pauli)`` error the case undoes, and
    ``outcomes`` the values of select bits on its branch.  A case with
    neither is a default.
    """

    kernel: str
    circuit: Circuit
    fixes: tuple[int, str] | None = None
    outcomes: tuple[tuple[int, int], ...] = ()

    @property
    def is_default(self) -> bool:
        return self.fixes is None and not self.outcomes


@dataclass(frozen=True)
class Selection:
    """An introduced select; the core inlines each of its cases before any backend runs."""

    symbol: str
    outcomes: tuple[int, ...]
    wires: tuple[int, ...]
    cases: dict[str, Correction]


@dataclass(frozen=True)
class Instrument:
    """A physical circuit with allocated wires and ordered measurements.

    A projected fixup may contain one :class:`Selection`; what a backend
    receives contains only gates, preparations and measurements.
    """

    width: int
    operations: tuple[Gate | Preparation | Measurement | Selection, ...]
    outputs: tuple[int, ...]


@dataclass(frozen=True)
class DecoderUse:
    symbol: str
    outcomes: tuple[int, ...]


@dataclass(frozen=True)
class InstrumentRule:
    """A rule whose target allocates, prepares or measures, as a backend receives it.

    ``source`` is the logical circuit of a fixup, and the state a preparation
    rule's target must prepare on its outputs.
    """

    id: str
    kind: Literal["allocation", "measurement", "preparation", "fixup"]
    target: Instrument
    encoding: Encoding
    source: Circuit | Preparation | None = None
    decoder: DecoderUse | None = None
    helpers: tuple[str, ...] = ()


@dataclass(frozen=True)
class Claim:
    """One application of a named rule, with both IR sites and edge bindings."""

    id: str
    kernel: str
    rule: str
    source_ops: tuple[int, ...]
    target_ops: tuple[int, ...]
    inputs: tuple[str, ...]
    outputs: tuple[str, ...]

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Claim:
        return cls(
            str(data["id"]),
            str(data["kernel"]),
            str(data["rule"]),
            tuple(int(index) for index in data["source_ops"]),
            tuple(int(index) for index in data["target_ops"]),
            tuple(str(edge) for edge in data["inputs"]),
            tuple(str(edge) for edge in data["outputs"]),
        )


@dataclass(frozen=True)
class KernelBoundary:
    name: str
    inputs: tuple[str, ...]

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> KernelBoundary:
        return cls(str(data["name"]), tuple(str(edge) for edge in data["inputs"]))


@dataclass(frozen=True)
class Witness:
    """Claims for paired kernels and an inventory of target-only kernels."""

    source_sha256: str
    target_sha256: str
    rules: tuple[Rule, ...]
    claims: tuple[Claim, ...]
    edges: tuple[Edge, ...]
    kernels: tuple[KernelBoundary, ...]
    encoding: Encoding = field(default_factory=Encoding.identity)
    introduced_kernels: tuple[str, ...] = ()

    @classmethod
    def bind(
        cls,
        source_module: Any,
        target_module: Any,
        *,
        rules: tuple[Rule, ...],
        claims: tuple[Claim, ...],
        edges: tuple[Edge, ...],
        kernels: tuple[KernelBoundary, ...],
        encoding: Encoding = Encoding.identity(),
        introduced_kernels: tuple[str, ...] = (),
    ) -> Witness:
        """Bind a witness to the exact IR snapshots a compiler will persist."""
        from qstack.compilation import module_text

        source_hash = sha256(module_text(source_module).encode("utf-8")).hexdigest()
        target_hash = sha256(module_text(target_module).encode("utf-8")).hexdigest()
        return cls(
            source_hash,
            target_hash,
            rules,
            claims,
            edges,
            kernels,
            encoding,
            introduced_kernels,
        )

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        # Preserve fingerprints for artifacts with no introduced kernels.
        if not self.introduced_kernels:
            del data["introduced_kernels"]
        # Keep the v3 artifact format readable by older versions of qstack.
        data["source_width"] = 1
        data["target_width"] = self.encoding.physical_qubits
        if self.encoding.is_identity:
            data["encoding"] = None
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Witness:
        if not isinstance(data, dict):
            raise TypeError("witness must be a JSON object")
        raw_encoding = data.get("encoding")
        encoding = Encoding.identity() if raw_encoding is None else Encoding.from_dict(raw_encoding)
        if int(data["source_width"]) != 1 or int(data["target_width"]) != encoding.physical_qubits:
            raise ValueError("witness widths disagree with its encoding")
        return cls(
            str(data["source_sha256"]),
            str(data["target_sha256"]),
            tuple(Rule.from_dict(item) for item in data["rules"]),
            tuple(Claim.from_dict(item) for item in data["claims"]),
            tuple(Edge.from_dict(item) for item in data["edges"]),
            tuple(KernelBoundary.from_dict(item) for item in data["kernels"]),
            encoding,
            tuple(str(name) for name in data.get("introduced_kernels", ())),
        )
