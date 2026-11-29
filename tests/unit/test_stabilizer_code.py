import pytest

from qstack.encoding import Encoding
from qstack.passes.rep3_bit import Rep3BitLowering
from qstack.passes.rep3_phase import Rep3PhaseLowering
from qstack.passes.stabilizer_code import StabilizerChecks, syndrome_table
from qstack.passes.steane import SteaneLowering


def test_syndrome_table_maps_each_single_fault_to_its_qubit() -> None:
    assert syndrome_table(((0, 1), (1, 2)), 3) == {(0, 0): None, (1, 0): 0, (1, 1): 1, (0, 1): 2}


@pytest.mark.parametrize(
    ("supports", "message"),
    [
        (((0, 1),), "qubit 1 has the same syndrome as qubit 0"),
        (((0,), (0,)), "qubit 1 has the same syndrome as no fault"),
    ],
)
def test_syndrome_table_rejects_checks_that_cannot_locate_a_fault(supports, message) -> None:
    with pytest.raises(ValueError, match=message):
        syndrome_table(supports, 2)


_HAMMING = ((0, 1, 3, 4), (0, 2, 3, 5), (1, 2, 3, 6))


@pytest.mark.parametrize(
    ("lowering", "expected"),
    [
        (Rep3BitLowering, StabilizerChecks("rep3_bit", 3, z_checks=((0, 1), (1, 2)))),
        (Rep3PhaseLowering, StabilizerChecks("rep3_phase", 3, x_checks=((0, 1), (1, 2)))),
        (SteaneLowering, StabilizerChecks("steane", 7, z_checks=_HAMMING, x_checks=_HAMMING)),
    ],
    ids=["rep3-bit", "rep3-phase", "steane"],
)
def test_a_code_pass_reads_its_checks_from_its_encoding(lowering, expected) -> None:
    assert lowering().checks == expected


@pytest.mark.parametrize(
    "encoding",
    [
        Encoding(2, ("+XZ",), "+ZX", "+XI"),
        Encoding(2, ("+YY",), "+XX", "+ZZ"),
        Encoding(3, ("-ZZI", "+IZZ"), "+XXX", "+ZII"),
    ],
    ids=["mixed", "y", "minus-sign"],
)
def test_checks_are_only_read_from_css_stabilizers_with_a_plus_sign(encoding) -> None:
    with pytest.raises(ValueError, match="is not a CSS check with a \\+ sign"):
        StabilizerChecks.from_encoding("test", encoding)
