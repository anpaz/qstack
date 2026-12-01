import pytest

from qstack.encoding import Encoding
from qstack.verification.instruments import (
    UnsupportedInstrument,
    case_instruments,
    default_branches,
    selector_table,
    uncovered_branch,
)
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


def _outcome_select(*cases: tuple[str, tuple[tuple[int, int], ...]], bits: int = 1) -> Selection:
    """A select on ``bits`` measurements whose cases assume the given outcomes."""
    return Selection(
        "test.1:pick",
        tuple(range(bits)),
        (0,),
        {label: Correction(f"case_{label}", Circuit(1, ()), outcomes=outcomes) for label, outcomes in cases},
    )


def test_each_case_replaces_the_select_and_a_tagged_case_follows_its_error() -> None:
    before, after = Measurement(3), _x(2)
    selection, instruments = case_instruments(_rule(before, _select(), after))
    assert selection.symbol == "test.1:fix"
    cases = dict(instruments)
    # With no outcome tags, the default is one instrument covering every branch.
    ((default,),) = (cases["none"],)
    assert default.target.operations == (before, after)
    ((tagged,),) = (cases["1"],)
    error, correction = tagged.target.operations[1:3]
    # Case qubit 1 is physical wire 0: the error lands there, and so does the correction.
    assert (error.name, error.wires, error.matrix) == ("qstack.error_x", (0,), _X)
    assert correction == _x(0)
    assert all(not isinstance(op, Selection) for rules in cases.values() for op in rules[0].target.operations)


@pytest.mark.parametrize("selects", [0, 2])
def test_a_fixup_must_select_exactly_once(selects) -> None:
    with pytest.raises(UnsupportedInstrument, match="select exactly once"):
        case_instruments(_rule(*(_select(f"test.1:fix{i}") for i in range(selects))))


def test_an_outcome_tag_fixes_the_measurement_behind_its_bit() -> None:
    selection = _outcome_select(("0", ((0, 0),)), ("1", ((0, 1),)))
    measured, other = Measurement(3), Measurement(1)
    _, instruments = case_instruments(_rule(measured, other, selection))
    cases = dict(instruments)
    # Bit 0 is the first measurement; the second is left free.
    ((zero,),) = (cases["0"],)
    assert zero.target.operations == (Measurement(3, 0), other)
    ((one,),) = (cases["1"],)
    assert one.target.operations == (Measurement(3, 1), other)


def test_a_default_beside_outcome_tags_covers_only_the_branches_they_leave() -> None:
    selection = _outcome_select(("zero", ((0, 0),)), ("rest", ()), bits=2)
    assert default_branches(selection) == ((1, 0), (1, 1))
    _, instruments = case_instruments(_rule(Measurement(1), Measurement(2), selection))
    rest = dict(instruments)["rest"]
    assert [rule.target.operations for rule in rest] == [
        (Measurement(1, 1), Measurement(2, 0)),
        (Measurement(1, 1), Measurement(2, 1)),
    ]


def test_a_default_with_nothing_left_to_cover_has_no_instruments() -> None:
    selection = _outcome_select(("0", ((0, 0),)), ("1", ((0, 1),)), ("spare", ()))
    _, instruments = case_instruments(_rule(Measurement(1), selection))
    assert dict(instruments)["spare"] == ()


def test_coverage_is_read_from_the_tags() -> None:
    assert uncovered_branch(_outcome_select(("0", ((0, 0),)), ("1", ((0, 1),)))) is None
    assert uncovered_branch(_outcome_select(("0", ((0, 0),)))) == (1,)
    assert uncovered_branch(_outcome_select(("0", ((0, 0),)), ("rest", ()))) is None
    # An error-tagged case claims no noiseless branch.
    assert uncovered_branch(Selection("s", (0,), (0,), {"x": Correction("x", Circuit(1, ()), fixes=(0, "X"))})) == (0,)


def test_a_select_on_many_bits_needs_a_default() -> None:
    wide = _outcome_select(("0", ((0, 0),)), bits=13)
    with pytest.raises(UnsupportedInstrument, match="give it a default case"):
        uncovered_branch(wide)
    assert uncovered_branch(_outcome_select(("0", ((0, 0),)), ("rest", ()), bits=13)) is None


def test_the_selector_table_comes_from_the_tags() -> None:
    assert selector_table(_outcome_select(("0", ((0, 0),)), ("1", ((0, 1),)))) == {"0": "0", "1": "1"}
    assert selector_table(_outcome_select(("zero", ((0, 0),)), ("rest", ()), bits=2)) == {
        "00": "zero",
        "01": "zero",
        "10": "rest",
        "11": "rest",
    }
    # A branch two cases claim gets no row.
    assert selector_table(_outcome_select(("a", ((0, 0),)), ("b", ((0, 0),)), ("c", ((0, 1),)))) == {"1": "c"}
    # Claims under error tags wait on the syndrome each error produces.
    assert selector_table(_select()) is None
