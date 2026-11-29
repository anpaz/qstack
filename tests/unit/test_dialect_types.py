"""Phase 1.0 + 1a tests: dialect registers; !qstack.qubit and !qstack.bit round-trip."""

from io import StringIO

import pytest
from xdsl.context import Context
from xdsl.dialects.builtin import Builtin, ModuleOp
from xdsl.parser import Parser
from xdsl.printer import Printer


def _ctx() -> Context:
    from qstack.dialect import QStack

    ctx = Context()
    ctx.load_dialect(Builtin)
    ctx.load_dialect(QStack)
    return ctx


def test_dialect_loads() -> None:
    ctx = _ctx()
    assert ctx.get_optional_dialect("qstack") is not None


def test_qubit_type_roundtrip() -> None:
    ctx = _ctx()
    text = "builtin.module {\n" '  "test.use"() {ty = !qstack.qubit} : () -> ()\n' "}\n"
    # Custom ops aren't registered; allow unregistered ops just for this round-trip probe.
    ctx.allow_unregistered = True
    m = Parser(ctx, text).parse_module()
    buf = StringIO()
    Printer(stream=buf).print_op(m)
    assert "!qstack.qubit" in buf.getvalue()


def test_bit_type_roundtrip() -> None:
    ctx = _ctx()
    ctx.allow_unregistered = True
    text = "builtin.module {\n" '  "test.use"() {ty = !qstack.bit} : () -> ()\n' "}\n"
    m = Parser(ctx, text).parse_module()
    buf = StringIO()
    Printer(stream=buf).print_op(m)
    assert "!qstack.bit" in buf.getvalue()


def test_qubit_and_bit_are_distinct_types() -> None:
    from qstack.dialect import BitType, QubitType

    assert QubitType() != BitType()
    assert QubitType() == QubitType()
    assert BitType() == BitType()


def test_fixes_tag_round_trips_and_names_one_pauli_on_one_qubit() -> None:
    from qstack.dialect.core import FixesAttr

    ctx = _ctx()
    tag = FixesAttr(2, "Z")
    assert str(tag) == "#qstack.fixes<2, Z>"
    assert Parser(ctx, str(tag)).parse_attribute() == tag
    with pytest.raises(Exception, match="not X, Y or Z"):
        Parser(ctx, "#qstack.fixes<0, W>").parse_attribute()
    with pytest.raises(Exception, match="Expected integer literal"):
        Parser(ctx, "#qstack.fixes<-1, X>").parse_attribute()
