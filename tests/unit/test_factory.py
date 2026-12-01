import numpy as np
import pytest
from xdsl.dialects.builtin import ArrayAttr, StringAttr
from xdsl.utils.exceptions import VerifyException

from qstack.dialect import QubitType
from qstack.dialect.core import PreparationOp
from qstack.dialect.qec import FactoryOp
from qstack.encoding import Encoding, _pauli_matrix
from qstack.passes.steane import _STEANE_ENCODING


def _expectation(state: np.ndarray, word: str) -> float:
    return float(np.vdot(state, _pauli_matrix(word) @ state).real)


def _logical_y(encoding: Encoding) -> np.ndarray:
    return 1j * _pauli_matrix(encoding.logical_x) @ _pauli_matrix(encoding.logical_z)


@pytest.mark.parametrize("bit", [0, 1])
def test_logical_basis_states_are_fixed_by_the_code(bit):
    state = _STEANE_ENCODING.encode_state(np.eye(2)[bit])
    assert np.isclose(np.linalg.norm(state), 1)
    assert all(np.isclose(_expectation(state, word), 1) for word in _STEANE_ENCODING.stabilizers)
    assert np.isclose(_expectation(state, _STEANE_ENCODING.logical_z), 1 - 2 * bit)


def test_a_factory_keeps_its_logical_bloch_vector():
    op = FactoryOp("magic.t_state", _STEANE_ENCODING, 1)
    op.verify()
    assert isinstance(op, PreparationOp)
    assert op.encoding == _STEANE_ENCODING
    state = op.state()
    assert state.shape == (2**7,)
    # T|+> has logical X and Y expectations cos(pi/4) and sin(pi/4), and no Z.
    x = _expectation(state, _STEANE_ENCODING.logical_x)
    y = float(np.vdot(state, _logical_y(_STEANE_ENCODING) @ state).real)
    z = _expectation(state, _STEANE_ENCODING.logical_z)
    assert np.allclose((x, y, z), (np.sqrt(0.5), np.sqrt(0.5), 0))


def test_a_factory_returns_whole_bundles():
    op = FactoryOp.create(
        properties={
            "preparation": StringAttr("magic.t_state"),
            "stabilizers": ArrayAttr([StringAttr(word) for word in _STEANE_ENCODING.stabilizers]),
            "logical_x": StringAttr(_STEANE_ENCODING.logical_x),
            "logical_z": StringAttr(_STEANE_ENCODING.logical_z),
        },
        result_types=[QubitType()] * 3,
    )
    with pytest.raises(VerifyException, match="whole bundles of 7 qubits"):
        op.verify()


def test_a_factory_names_a_preparation():
    op = FactoryOp("cliffords.h", _STEANE_ENCODING, 1)
    with pytest.raises(ValueError):
        op.state()
