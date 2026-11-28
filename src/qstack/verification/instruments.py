"""Project checked IR fragments into portable stabilizer verification requests."""

from __future__ import annotations

from dataclasses import replace

from xdsl.context import Context
from xdsl.dialects.builtin import DictionaryAttr, ModuleOp, SymbolRefAttr
from xdsl.parser import Parser

from qstack.dialect.core import DecoderOp, SelectorOp
from qstack.encoding import Encoding
from qstack.verification.model import (
    Correction, DecoderUse, Gate, Instrument, InstrumentRule, Measurement, Pattern,
    Rule, Selection, ValueRef,
)
from qstack.verification.patterns import QUBIT, extract_pattern, pattern_circuit
from qstack.verification.witness_check import _callback_sources, _declarations, _kernels


class UnsupportedInstrument(ValueError):
    """The fragment uses operations outside the instrument contract."""


def _single_operation(pattern: Pattern, name: str, inputs: tuple[str, ...], results: tuple[str, ...]) -> bool:
    if len(pattern.operations) != 1:
        return False
    op = pattern.operations[0]
    return (
        op.name == name
        and not op.hosts
        and pattern.inputs == inputs
        and op.operands == tuple(ValueRef("arg", i) for i in range(len(inputs)))
        and op.result_types == results
        and pattern.outputs == tuple(ValueRef("result", 0, i) for i in range(len(results)))
    )


class _Projector:
    def __init__(self, source: ModuleOp, target: ModuleOp, width: int, kind: str):
        self.kind = kind
        self.width = width
        self.operations: list[Gate | Measurement | Selection] = []
        self.measurements = 0
        self.decoder: DecoderUse | None = None
        self.helpers: dict[str, None] = {}
        self.active_calls: set[str] = set()
        self.kernels = _kernels(target)
        self.introduced = self.kernels.keys() - _kernels(source).keys()
        previous = _declarations(source)
        self.callbacks = {
            str(SymbolRefAttr(name)): op
            for name, op in _declarations(target).items()
            if name not in previous
        }
        self.hosts = _callback_sources(target)

    def helper_pattern(self, name: str) -> Pattern:
        if name not in self.introduced:
            raise UnsupportedInstrument(f"@{name} is not an introduced helper")
        kernel = self.kernels[name]
        block = kernel.body.block
        return extract_pattern(kernel, tuple(range(len(block.ops) - 1)), block.args, block.last_op.operands, self.hosts)

    def emit(self, pattern: Pattern, arguments: tuple[int, ...]) -> tuple[int, ...]:
        values = {ValueRef("arg", i): item for i, item in enumerate(arguments)}
        for index, op in enumerate(pattern.operations):
            operands = tuple(values.pop(ref) for ref in op.operands)
            properties = dict(op.properties)
            if op.gate is not None and not op.hosts:
                self.operations.append(replace(op.gate, wires=operands))
                results = operands
            elif op.name == "qstack.alloc" and self.kind in ("allocation", "fixup"):
                results = (self.width,)
                self.width += 1
            elif op.name == "qstack.measure" and self.kind in ("measurement", "fixup"):
                self.operations.append(Measurement(operands[0]))
                results = (self.measurements,)
                self.measurements += 1
            elif op.name == "qstack.call" and self.kind == "fixup":
                callee = Parser(Context(), properties["callee"]).parse_attribute()
                assert isinstance(callee, SymbolRefAttr)
                name = callee.root_reference.data
                if name in self.active_calls:
                    raise UnsupportedInstrument(f"recursive helper @{name}")
                helper = self.helper_pattern(name)
                if any(typ != QUBIT for typ in helper.inputs):
                    raise UnsupportedInstrument(f"helper @{name} takes classical inputs")
                self.helpers[name] = None
                self.active_calls.add(name)
                results = self.emit(helper, operands)
                self.active_calls.remove(name)
            elif op.name == "qstack.decode" and self.kind == "measurement":
                callback = self.callbacks.get(properties["callee"])
                if not isinstance(callback, DecoderOp) or self.decoder is not None:
                    raise ValueError("measurement requires one fresh decoder")
                self.decoder = DecoderUse(callback.sym_name.data, operands)
                results = (-1,)
            elif op.name == "qstack.select" and self.kind == "fixup":
                callback = self.callbacks.get(properties["callee"])
                if not isinstance(callback, SelectorOp):
                    raise ValueError("fixup requires a fresh selector")
                outcomes, wires = operands[:callback.input_count], operands[callback.input_count:]
                case_map = Parser(Context(), properties["cases"]).parse_attribute()
                assert isinstance(case_map, DictionaryAttr)
                cases = {}
                for label, reference in case_map.data.items():
                    assert isinstance(reference, SymbolRefAttr)
                    name = reference.root_reference.data
                    case = self.helper_pattern(name)
                    try:
                        circuit = pattern_circuit(case)
                    except ValueError as exc:
                        raise UnsupportedInstrument(f"correction @{name} is not gate-only: {exc}") from exc
                    if circuit.width != len(wires):
                        raise ValueError(f"correction @{name} has the wrong wire count")
                    cases[label] = Correction(name, circuit)
                self.operations.append(Selection(callback.sym_name.data, outcomes, wires, cases))
                results = wires
            else:
                raise UnsupportedInstrument(f"{self.kind} instrument cannot project {op.name}")
            for slot, value in enumerate(results):
                values[ValueRef("result", index, slot)] = value
            if len(results) != len(op.result_types):
                raise ValueError(f"{op.name} changed its result count")
        if len(values) != len(pattern.outputs) or set(values) != set(pattern.outputs):
            raise ValueError("instrument leaves live values outside its output boundary")
        return tuple(values[ref] for ref in pattern.outputs)


def project_instrument(rule: Rule, source: ModuleOp, target: ModuleOp, encoding: Encoding) -> InstrumentRule:
    """Normalize a local quantum obligation and take helper bodies from the target IR."""
    width = encoding.physical_qubits
    bit = "!qstack.bit"
    logical = None
    if rule.kind == "allocation":
        if encoding.is_identity or not _single_operation(rule.source, "qstack.alloc", (), (QUBIT,)):
            raise ValueError("allocation must replace a single logical allocation under an encoding")
        inputs, output_count = 0, width
    elif rule.kind == "measurement":
        if encoding.is_identity or not _single_operation(rule.source, "qstack.measure", (QUBIT,), (bit,)):
            raise ValueError("measurement must replace one logical measurement under an encoding")
        inputs, output_count = width, 1
    else:
        logical = pattern_circuit(rule.source)
        if not rule.source.operations:
            raise ValueError("fixup requires a gate-only source")
        inputs = output_count = width * logical.width

    if rule.callee is not None or rule.target.inputs != (QUBIT,) * inputs:
        raise ValueError(f"{rule.kind} has the wrong target input boundary")
    projector = _Projector(source, target, inputs, rule.kind)
    outputs = projector.emit(rule.target, tuple(range(inputs)))
    if len(outputs) != output_count:
        raise ValueError(f"{rule.kind} has the wrong target output boundary")
    if rule.kind == "allocation" and projector.width != width:
        raise ValueError("allocation must prepare exactly one encoded bundle")
    if rule.kind == "measurement":
        decoder = projector.decoder
        if (
            outputs != (-1,)
            or decoder is None
            or set(decoder.outcomes) != set(range(width))
            or len(decoder.outcomes) != width
        ):
            raise ValueError("measurement must decode all physical results into one bit")
        outputs = ()
    if rule.kind == "fixup" and not any(isinstance(op, Selection) for op in projector.operations):
        raise ValueError("fixup requires a selector")
    instrument = Instrument(projector.width, tuple(projector.operations), outputs)
    return InstrumentRule(
        rule.id, rule.kind, instrument, encoding, logical, projector.decoder, tuple(projector.helpers),
    )
