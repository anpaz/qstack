"""Portable, single-step witness data shared by qstack and rule backends."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Literal

import numpy as np
from xdsl.dialects.builtin import FloatAttr, IntegerAttr
from xdsl.ir import Operation

from qstack.dialect.core import UnitaryGateOp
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
    """A gate on ordered circuit wires, including its matrix semantics."""

    name: str
    wires: tuple[int, ...]
    parameters: tuple[tuple[str, float], ...]
    matrix: tuple[tuple[tuple[float, float], ...], ...]
    attributes: tuple[tuple[str, str], ...] = ()

    @classmethod
    def from_op(cls, op: Operation, wires: tuple[int, ...]) -> Gate:
        if not isinstance(op, UnitaryGateOp):
            raise TypeError(f"{op.name} has no unitary semantics")
        parameters: list[tuple[str, float]] = []
        for name, value in sorted(op.properties.items()):
            if isinstance(value, FloatAttr):
                parameters.append((name, float(value.value.data)))
            elif isinstance(value, IntegerAttr):
                parameters.append((name, float(value.value.data)))
            else:
                raise TypeError(f"unsupported gate parameter {name} on {op.name}")
        matrix = np.asarray(op.unitary(), dtype=complex)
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
    """Which case of a rule's ``select`` runs on which value of that select's bits.

    A tag is something the compiler tells the verifier about one rewrite, so
    it lives on the rule, never in the IR.  ``select`` is the index of the
    select among the selects of the rule's target pattern, in pattern order.
    ``outcomes`` pairs bits of that select, by position among its bit
    operands, with the value each has; the case ``label`` runs on every value
    of the bits that agrees with them.  A tag never says what the selector
    does: what the selector must return is read off the tags.
    """

    select: int
    label: str
    outcomes: tuple[tuple[int, int], ...]

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CaseTag:
        return cls(
            int(data["select"]),
            str(data["label"]),
            tuple((int(bit), int(value)) for bit, value in data["outcomes"]),
        )


@dataclass(frozen=True)
class DecoderPremise:
    """What a measurement rule's decoder returns, stated by the pass that introduces it.

    The measurement rule holds on this premise.  Both are signed Z-type words
    over the decoder's bits, in order.  On every word of bits whose parity
    under each of ``stabilizers`` is even, or odd if its sign is ``-``, the
    decoder returns the parity of the bits under ``logical_z``, flipped by a
    ``-`` sign.  Those are the words the code produces without noise.  The
    premise is a classical obligation: qstack reports it and never checks the
    decoder against it.  The measurement rule's check confirms that the
    parity is the logical result.
    """

    logical_z: str
    stabilizers: tuple[str, ...] = ()

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> DecoderPremise:
        return cls(str(data["logical_z"]), tuple(str(word) for word in data.get("stabilizers", ())))


RuleKind = Literal[
    "identity",
    "insertion",
    "gate",
    "inline",
    "unfold",
    "preparation",
    "measurement",
    "widening",
    "encoder",
    "fixup",
    "unsupported",
]
"""The kinds of rule.  A pass names the kind each replacement applies, and the verifier checks the rule by it."""


@dataclass(frozen=True)
class Rule:
    """A reusable rewrite with the source and target patterns it relates.

    ``case_tags`` tag the cases of the selects in the target pattern; only a
    preparation or a fixup has them.  ``decoder_premise`` says what a
    measurement's decoder returns; only a measurement has one.
    """

    id: str
    source: Pattern
    target: Pattern
    kind: RuleKind
    callee: str | None = None
    case_tags: tuple[CaseTag, ...] = ()
    decoder_premise: DecoderPremise | None = None

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Rule:
        return cls(
            str(data["id"]),
            Pattern.from_dict(data["source"]),
            Pattern.from_dict(data["target"]),
            data["kind"],
            None if data.get("callee") is None else str(data["callee"]),
            tuple(CaseTag.from_dict(item) for item in data.get("case_tags", ())),
            None if data.get("decoder_premise") is None else DecoderPremise.from_dict(data["decoder_premise"]),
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
    """A Z measurement of ``wire``."""

    wire: int


@dataclass(frozen=True)
class Encode:
    """``E`` applied to each of ``inputs`` unencoded wires, one bundle of the code per input.

    ``E`` maps ``|0>`` to the code's logical zero and ``|1>`` to logical X
    applied to it, up to one global phase.
    """

    name: str
    inputs: int
    encoding: Encoding


@dataclass(frozen=True)
class Case:
    """One case of a select: its kernel's circuit, and the values of the select's bits it is tagged for.

    Each entry of ``claims`` is the outcomes of one tag: the case runs on
    every value of the bits that agrees with them.  A case with no claims is
    untagged, and no value runs it.
    """

    label: str
    kernel: str
    circuit: Circuit
    claims: tuple[tuple[tuple[int, int], ...], ...] = ()


@dataclass(frozen=True)
class Selection:
    """A select a pass introduced, as a backend receives it.

    ``outcomes`` are the measurements behind its bits, by their order in the
    instrument; ``wires`` are the instrument wires its cases act on, in the
    order of each case circuit's wires.  A backend expands it: on a value of
    the bits a case is tagged for, it applies that case's circuit, and on a
    reachable value no case is tagged for, it declines.
    """

    symbol: str
    outcomes: tuple[int, ...]
    wires: tuple[int, ...]
    cases: tuple[Case, ...]


@dataclass(frozen=True)
class Instrument:
    """A physical circuit with allocated wires, ordered measurements and selects.

    Wires past the circuit's inputs start in ``|0>``.  Only a preparation or a
    fixup has selects.
    """

    width: int
    operations: tuple[Gate | Measurement | Selection, ...]
    outputs: tuple[int, ...]


@dataclass(frozen=True)
class DecoderUse:
    """The decode in a measurement: its decoder, the measurements it reads, in order, and its premise."""

    symbol: str
    outcomes: tuple[int, ...]
    premise: DecoderPremise | None = None


@dataclass(frozen=True)
class InstrumentRule:
    """A rule whose target allocates, prepares or measures, as a backend receives it.

    ``source`` is the logical circuit of a fixup; for a preparation rule, the
    logical instrument, with no inputs and no measurements, whose state the
    target must prepare in the code; and for an encoder rule, the map the
    target must apply to its inputs.
    """

    id: str
    kind: Literal["preparation", "measurement", "encoder", "fixup"]
    target: Instrument
    encoding: Encoding
    source: Circuit | Instrument | Encode | None = None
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
        snapshot_hashes: tuple[str, str] | None = None,
    ) -> Witness:
        """Bind a witness to the exact IR snapshots a compiler will persist.

        Use the source and target hashes from the compilation step when
        available. Standalone callers can supply just the modules.
        """
        if snapshot_hashes is None:
            from qstack.compilation import _digest, module_text

            snapshot_hashes = (_digest(module_text(source_module)), _digest(module_text(target_module)))
        return cls(
            *snapshot_hashes,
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
        for rule in data["rules"]:
            # Only a measurement states a premise for its decoder.
            if rule["decoder_premise"] is None:
                del rule["decoder_premise"]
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
