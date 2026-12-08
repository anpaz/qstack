"""Runtime backend-compatibility analyses."""

from __future__ import annotations

import math
from dataclasses import dataclass

from xdsl.dialects.builtin import ModuleOp
from xdsl.ir import Block

from qstack.dialect.atoms import RzOp
from qstack.dialect.core import DerivedOp, UnitaryGateOp

_STIM_GATES = {
    "cliffords.h": "H",
    "cliffords.s": "S",
    "cliffords.x": "X",
    "cliffords.y": "Y",
    "cliffords.z": "Z",
    "cliffords.cx": "CX",
    "cliffords.cz": "CZ",
    "qec.syndrome_extraction": "I",
    "atoms.sx": "SQRT_X",
    "atoms.cz": "CZ",
}


def stim_gate_name(op) -> str | None:
    """The exact stabilizer action of an executable operation, when known."""
    if isinstance(op, RzOp):
        angle = op.theta.value.data
        quarter = math.pi / 2
        if math.isfinite(angle) and math.remainder(angle, quarter) == 0:
            turns = round(math.remainder(angle, math.tau) / quarter) % 4
            return ("I", "S", "Z", "S_DAG")[turns]
        return None
    return _STIM_GATES.get(op.name)


@dataclass(frozen=True)
class StimCompatibility:
    """Result of checking whether a module can run on ``StimQPU``."""

    ok: bool
    reason: str | None = None


class StimCompatibilityError(ValueError):
    """Raised when explicit STIM execution is requested for unsupported IR."""


def check_stim_compatible(module: ModuleOp) -> StimCompatibility:
    """Return whether all executable quantum gates are supported by Stim.

    The lowered MLIR operation stream is the source of truth for backend
    selection. Surface includes are intentionally ignored because modules can
    be constructed directly or rewritten by compiler passes.
    """

    # A derived operation runs as its definition, and qec.encode as a Clifford encoder.
    pending = list(module.walk())
    while pending:
        op = pending.pop()
        if isinstance(op, DerivedOp):
            placeholders = Block(arg_types=[operand.type for operand in op.operands]).args
            pending.extend(op.definition(placeholders)[0])
        elif isinstance(op, UnitaryGateOp) and stim_gate_name(op) is None:
            return StimCompatibility(ok=False, reason=f"STIM does not support {op.name} with these parameters")
    return StimCompatibility(ok=True)


def is_stim_compatible(module: ModuleOp) -> bool:
    return check_stim_compatible(module).ok


def require_stim_compatible(module: ModuleOp) -> None:
    result = check_stim_compatible(module)
    if not result.ok:
        raise StimCompatibilityError(result.reason or "module is not STIM-compatible")
