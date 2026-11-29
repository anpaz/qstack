"""Custom textual syntax is available for every qstack operation."""

from __future__ import annotations

from io import StringIO

import pytest
from xdsl.context import Context
from xdsl.dialects.builtin import Builtin, ModuleOp, SymbolRefAttr
from xdsl.ir import Block, Region
from xdsl.parser import Parser
from xdsl.printer import Printer
from xdsl.utils.exceptions import VerifyException

from qstack.dialect.atoms import Atoms, CzOp as AtomsCzOp, RzOp as AtomsRzOp, SxOp
from qstack.dialect.cliffords import Cliffords, CxOp, CzOp, HOp, SOp, XOp, YOp, ZOp
from qstack.dialect.core import (
    AllocOp,
    BitType,
    CallOp,
    DecodeOp,
    DecoderOp,
    FixesAttr,
    KernelOp,
    MeasureOp,
    QStack,
    QubitType,
    ReturnOp,
    SelectOp,
    SelectorOp,
)
from qstack.dialect.h2 import H2, RzOp as H2RzOp, RzzOp, U1Op, ZzOp
from qstack.dialect.toy import EntangleOp, FlipOp, MixOp, SkewOp, Toy
from qstack.validation import validate_module


def _print(op: ModuleOp) -> str:
    stream = StringIO()
    Printer(stream=stream).print_op(op)
    return stream.getvalue()


def _parse(text: str, *dialects: object) -> ModuleOp:
    context = Context()
    context.load_dialect(Builtin)
    context.load_dialect(QStack)
    for dialect in dialects:
        context.load_dialect(dialect)  # type: ignore[arg-type]
    return Parser(context, text).parse_module()


def test_every_isa_gate_uses_compact_syntax_and_roundtrips() -> None:
    gates = (
        (Toy, lambda first, second: FlipOp(first)),
        (Toy, lambda first, second: MixOp(first)),
        (Toy, lambda first, second: SkewOp(first, 0.25)),
        (Toy, lambda first, second: EntangleOp(first, second)),
        (Cliffords, lambda first, second: HOp(first)),
        (Cliffords, lambda first, second: XOp(first)),
        (Cliffords, lambda first, second: YOp(first)),
        (Cliffords, lambda first, second: ZOp(first)),
        (Cliffords, lambda first, second: SOp(first)),
        (Cliffords, lambda first, second: CxOp(first, second)),
        (Cliffords, lambda first, second: CzOp(first, second)),
        (H2, lambda first, second: U1Op(first, 1.0, 2.0)),
        (H2, lambda first, second: H2RzOp(first, 1.0)),
        (H2, lambda first, second: RzzOp(first, second, 1.0)),
        (H2, lambda first, second: ZzOp(first, second)),
        (Atoms, lambda first, second: AtomsRzOp(first, 1.0)),
        (Atoms, lambda first, second: SxOp(first)),
        (Atoms, lambda first, second: AtomsCzOp(first, second)),
    )

    for dialect, build_gate in gates:
        block = Block(arg_types=[QubitType(), QubitType()])
        gate = build_gate(block.args[0], block.args[1])
        block.add_op(gate)
        module = ModuleOp(
            [
                KernelOp(
                    "main",
                    input_types=[QubitType(), QubitType()],
                    result_types=[],
                    region=Region([block]),
                )
            ]
        )

        text = _print(module)
        assert f'"{gate.name}"' not in text
        _parse(text, dialect)


def test_core_symbols_and_control_ops_use_compact_syntax_and_roundtrip() -> None:
    worker_block = Block(arg_types=[QubitType()])
    mixed = MixOp(worker_block.args[0])
    worker_block.add_op(mixed)
    worker_block.add_op(ReturnOp(operands=[mixed.result]))
    worker = KernelOp(
        "worker",
        input_types=[QubitType()],
        result_types=[QubitType()],
        region=Region([worker_block]),
    )

    case_block = Block(arg_types=[QubitType()])
    case_block.add_op(ReturnOp(operands=[case_block.args[0]]))
    case = KernelOp(
        "case_one",
        input_types=[QubitType()],
        result_types=[QubitType()],
        region=Region([case_block]),
    )

    main_block = Block()
    allocations = [AllocOp(), AllocOp()]
    main_block.add_ops(allocations)
    call = CallOp("worker", [allocations[0].result], [QubitType()])
    main_block.add_op(call)
    first_measurement = MeasureOp(operand=call.results[0])
    main_block.add_op(first_measurement)
    decoded = DecodeOp(callee="decode", bit_operands=[first_measurement.result])
    main_block.add_op(decoded)
    selected = SelectOp(
        callee="choose",
        bit_operands=[decoded.result],
        cases={"one": SymbolRefAttr("case_one")},
        case_arguments=[allocations[1].result],
        result_types=[QubitType()],
    )
    main_block.add_op(selected)
    second_measurement = MeasureOp(operand=selected.results[0])
    main_block.add_op(second_measurement)
    main_block.add_op(ReturnOp(operands=[second_measurement.result]))
    main = KernelOp(
        "main",
        input_types=[],
        result_types=[BitType()],
        region=Region([main_block]),
    )

    module = ModuleOp(
        [
            SelectorOp("choose", 1),
            DecoderOp("decode", 1),
            worker,
            case,
            main,
        ]
    )
    text = _print(module)
    for name in (
        "qstack.kernel",
        "qstack.selector",
        "qstack.decoder",
        "qstack.call",
        "qstack.decode",
        "qstack.select",
        "qstack.alloc",
        "qstack.measure",
        "qstack.return",
    ):
        assert f'"{name}"' not in text
    assert "qstack.kernel @main <[], [!qstack.bit]> {" in text
    assert text.count("= qstack.alloc\n") == 2
    assert "allocates" not in text
    assert "qstack.selector @choose arity 1" in text
    assert "qstack.decoder @decode arity 1" in text

    reparsed = _parse(text, Toy)
    validate_module(reparsed)

    cloned = reparsed.clone()
    validate_module(cloned)
    cloned_main = next(op for op in cloned.body.ops if isinstance(op, KernelOp) and op.sym_name.data == "main")
    assert tuple(cloned_main.result_types) == ()
    assert cloned_main.declared_result_types == (BitType(),)


def _tagged_select(fixes: dict[str, object]) -> tuple[ModuleOp, SelectOp]:
    def case(name: str) -> KernelOp:
        block = Block(arg_types=[QubitType()] * 2)
        block.add_op(ReturnOp(operands=list(block.args)))
        return KernelOp(name, input_types=[QubitType()] * 2, result_types=[QubitType()] * 2, region=Region([block]))

    block = Block()
    qubits = [AllocOp(), AllocOp(), AllocOp()]
    block.add_ops(qubits)
    bit = MeasureOp(operand=qubits[0].result)
    block.add_op(bit)
    select = SelectOp(
        callee="pick",
        bit_operands=[bit.result],
        cases={"none": SymbolRefAttr("keep"), "0": SymbolRefAttr("fix")},
        case_arguments=[qubits[1].result, qubits[2].result],
        result_types=[QubitType()] * 2,
        fixes=fixes,
    )
    block.add_op(select)
    measured = [MeasureOp(operand=result) for result in select.results]
    block.add_ops(measured)
    block.add_op(ReturnOp(operands=[op.result for op in measured]))
    main = KernelOp("main", input_types=[], result_types=[BitType()] * 2, region=Region([block]))
    return ModuleOp([SelectorOp("pick", 1), case("keep"), case("fix"), main]), select


def test_a_select_case_carries_its_tag_on_its_label() -> None:
    untagged, _ = _tagged_select({})
    assert '{none = @keep, "0" = @fix}' in _print(untagged)

    module, _ = _tagged_select({"0": FixesAttr(1, "X")})
    text = _print(module)
    assert '{none = @keep, "0" #qstack.fixes<1, X> = @fix}' in text
    reparsed = _parse(text)
    validate_module(reparsed)
    assert _print(reparsed) == text
    (select,) = (op for op in reparsed.walk() if isinstance(op, SelectOp))
    assert dict(select.cases.data) == {"none": SymbolRefAttr("keep"), "0": SymbolRefAttr("fix")}
    assert dict(select.fixes.data) == {"0": FixesAttr(1, "X")}


@pytest.mark.parametrize(
    ("fixes", "message"),
    [
        ({"1": FixesAttr(0, "X")}, "not one of its cases"),
        ({"0": SymbolRefAttr("fix")}, "not qstack.fixes"),
        ({"0": FixesAttr(2, "X")}, "fixes argument 2, which is not a qubit"),
    ],
    ids=["unknown-case", "not-a-tag", "out-of-range"],
)
def test_a_select_tag_names_one_of_its_cases_and_qubit_arguments(fixes, message) -> None:
    _, select = _tagged_select(fixes)
    with pytest.raises(VerifyException, match=message):
        select.verify()
