import pytest

from qstack.encoding import Encoding
from qstack.verification.instruments import UnsupportedInstrument, case_instruments
from qstack.verification.model import Circuit, Correction, Gate, Instrument, InstrumentRule, Measurement, Selection

_X = (((0.0, 0.0), (1.0, 0.0)), ((1.0, 0.0), (0.0, 0.0)))


def _x(wire: int) -> Gate:
    return Gate("cliffords.x", (wire,), (), _X)


def _rule(*operations) -> InstrumentRule:
    return InstrumentRule(
        "rule", "fixup", Instrument(4, tuple(operations), (0, 1, 2)), Encoding.identity(), Circuit(3, ())
    )


def _select(symbol: str = "test.1:fix") -> Selection:
    cases = {
        "none": Correction("identity", Circuit(3, ())),
        "1": Correction("correct_x_1", Circuit(3, (_x(1),)), fixes=(1, "X")),
    }
    # The case arguments are physical wires 2, 0 and 1, in that order.
    return Selection(symbol, (0,), (2, 0, 1), cases)


def test_each_case_replaces_the_select_and_a_tagged_case_follows_its_error() -> None:
    before, after = Measurement(3), _x(2)
    selection, instruments = case_instruments(_rule(before, _select(), after))
    assert selection.symbol == "test.1:fix"
    cases = dict(instruments)
    assert cases["none"].target.operations == (before, after)
    error, correction = cases["1"].target.operations[1:3]
    # Case qubit 1 is physical wire 0: the error lands there, and so does the correction.
    assert (error.name, error.wires, error.matrix) == ("qstack.error_x", (0,), _X)
    assert correction == _x(0)
    assert all(not isinstance(op, Selection) for rule in cases.values() for op in rule.target.operations)


@pytest.mark.parametrize("selects", [0, 2])
def test_a_fixup_must_select_exactly_once(selects) -> None:
    with pytest.raises(UnsupportedInstrument, match="select exactly once"):
        case_instruments(_rule(*(_select(f"test.1:fix{i}") for i in range(selects))))
