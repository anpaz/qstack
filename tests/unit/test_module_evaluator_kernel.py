from qstack.runtime import Machine
from qstack.surface.lowering import lower
from qstack.surface.parser import parse


def test_kernel_evaluator_restarts_and_releases_measured_qubits() -> None:
    module = lower(
        parse("""syrup 0.1; include "qstack/cliffords.inc"; qubit[1] q; bit[1] c; x q[0]; measure q[0] -> c[0];""")
    )
    machine = Machine(num_qubits=1)
    assert machine.single_shot(module) == [1]
    assert machine.single_shot(module) == [1]
