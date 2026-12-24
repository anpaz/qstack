import numpy as np
import pytest

from qstack.dialect.core import DerivedOp, UnitaryGateOp, is_preparation
from qstack.dialect.magic import TStateOp
from qstack.dialect.registry import registered_isa_dialects
from qstack.encoding import _pauli_matrix
from qstack.passes.steane import _STEANE_ENCODING


def _expectation(state: np.ndarray, word: str) -> float:
    return float(np.vdot(state, _pauli_matrix(word) @ state).real)


@pytest.mark.parametrize("bit", [0, 1])
def test_logical_basis_states_are_fixed_by_the_code(bit):
    state = _STEANE_ENCODING.encode_state(np.eye(2)[bit])
    assert np.isclose(np.linalg.norm(state), 1)
    assert all(np.isclose(_expectation(state, word), 1) for word in _STEANE_ENCODING.stabilizers)
    assert np.isclose(_expectation(state, _STEANE_ENCODING.logical_z), 1 - 2 * bit)


def test_every_operation_has_one_meaning():
    """A derived operation has no unitary, so its definition and a matrix cannot disagree."""
    for dialect in registered_isa_dialects():
        for op_type in dialect.operations:
            assert not (issubclass(op_type, DerivedOp) and issubclass(op_type, UnitaryGateOp)), op_type.name


def test_the_magic_state_is_defined_as_h_then_t_on_a_fresh_qubit():
    op = TStateOp()
    assert is_preparation(op)
    operations, outputs = op.definition(())
    assert [o.name for o in operations] == ["qstack.alloc", "cliffords.h", "magic.t"]
    state = np.eye(2)[0]
    for gate in operations[1:]:
        state = gate.unitary() @ state
    assert np.allclose(state, np.array([1, np.exp(1j * np.pi / 4)]) / np.sqrt(2))
    assert outputs == [operations[-1].results[0]]
