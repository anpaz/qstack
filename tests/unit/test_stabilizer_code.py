import pytest
import stim

from qstack.encoding import Encoding, readout_premise
from qstack.passes.rep3_bit import Rep3BitLowering
from qstack.passes.rep3_phase import Rep3PhaseLowering
from qstack.passes.stabilizer_code import StabilizerChecks, syndrome_table
from qstack.passes.steane import SteaneLowering
from qstack.passes.surface_code import SurfaceCodeLowering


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
    ("lowering", "z_checks", "x_checks"),
    [
        (Rep3BitLowering, ((0, 1), (1, 2)), ()),
        (Rep3PhaseLowering, (), ((0, 1), (1, 2))),
        (SteaneLowering, _HAMMING, _HAMMING),
    ],
    ids=["rep3-bit", "rep3-phase", "steane"],
)
def test_a_code_pass_reads_its_checks_from_its_encoding(lowering, z_checks, x_checks) -> None:
    checks = lowering().checks
    assert (checks.width, checks.z_checks, checks.x_checks) == (lowering.encoding.physical_qubits, z_checks, x_checks)


def _word(support, letter, width):
    return "+" + "".join(letter if index in support else "I" for index in range(width))


@pytest.mark.parametrize(
    "lowering",
    [Rep3BitLowering, Rep3PhaseLowering, SteaneLowering, lambda: SurfaceCodeLowering(3)],
    ids=["rep3-bit", "rep3-phase", "steane", "surface-d3"],
)
def test_each_destabilizer_flips_its_check_alone_and_keeps_the_logical_state(lowering) -> None:
    lowering = lowering()
    checks, encoding = lowering.checks, lowering.encoding
    words = [_word(s, "Z", checks.width) for s in checks.z_checks] + [
        _word(s, "X", checks.width) for s in checks.x_checks
    ]
    assert len(checks.destabilizers) == len(words)
    for index, fix in enumerate(checks.destabilizers):
        fix = stim.PauliString(fix)
        # A Z check is fixed by an X string and an X check by a Z string.
        letter = "X" if index < len(checks.z_checks) else "Z"
        assert set(str(fix)[1:]) <= {"_", letter}
        assert [not fix.commutes(stim.PauliString(word)) for word in words] == [i == index for i in range(len(words))]
        assert fix.commutes(stim.PauliString(encoding.logical_x)) and fix.commutes(
            stim.PauliString(encoding.logical_z)
        )


def test_the_readout_premise_follows_logical_z_through_the_readout_gates() -> None:
    h = ((2**-0.5, 2**-0.5), (2**-0.5, -(2**-0.5)))
    # The phase code's logical Z is X on qubit 0; after H on every qubit it is Z there.
    encoding = Rep3PhaseLowering.encoding
    assert readout_premise(encoding, [(h, (q,)) for q in range(3)]) == ("+ZII", ("+ZZI", "+IZZ"))
    with pytest.raises(ValueError, match="no form of logical Z has only Z and I"):
        readout_premise(encoding, [])
    # A logical Z with X letters can still be read when a stabilizer cancels them: YY times XX is -ZZ.
    assert readout_premise(Encoding(2, ("+XX",), "+ZZ", "+YY"), []) == ("-ZZ", ())
    assert readout_premise(SteaneLowering.encoding, []) == (
        "+ZZZZZZZ",
        tuple(_word(support, "Z", 7) for support in _HAMMING),
    )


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
