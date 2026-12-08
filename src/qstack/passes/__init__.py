"""Fresh-construction lowerings and optimizations for qstack modules."""

from qstack.encoding import Encoding
from qstack.passes.base import (
    LoweringContext,
    LoweringPass,
    OptimizationPass,
    PASS_HISTORY_ATTR,
    PassError,
)
from qstack.passes.contracts import QubitGroup, Replacement
from qstack.passes.clifford_peephole import (
    CliffordPeepholeOptimization,
    optimize_cliffords,
)
from qstack.passes.cliffords2atoms import (
    CliffordsToAtomsLowering,
    lower_cliffords_to_atoms,
)
from qstack.passes.cliffords2h2 import CliffordsToH2Lowering, lower_cliffords_to_h2
from qstack.passes.encodings import EncodingLowering, lower_encodings
from qstack.passes.factories import FactoryLowering, lower_factories
from qstack.passes.inline import InlineCalls
from qstack.passes.inject_syndrome_extraction import InjectSyndromeExtraction, inject_syndrome_extraction
from qstack.passes.rep3_bit import (
    Rep3BitLowering,
    lower_rep3_bit,
)
from qstack.passes.rep3_phase import (
    Rep3PhaseLowering,
    lower_rep3_phase,
)
from qstack.passes.steane import (
    SteaneLowering,
    lower_steane,
)
from qstack.passes.surface_code import SurfaceCodeLowering, lower_surface_code
from qstack.passes.t_injection import (
    TInjectionLowering,
    lower_t_injection,
)
from qstack.passes.toy2clifford_t import (
    ToyToCliffordTLowering,
    lower_toy_to_clifford_t,
)

__all__ = [
    "CliffordPeepholeOptimization",
    "CliffordsToAtomsLowering",
    "CliffordsToH2Lowering",
    "Encoding",
    "EncodingLowering",
    "FactoryLowering",
    "InlineCalls",
    "InjectSyndromeExtraction",
    "LoweringContext",
    "LoweringPass",
    "OptimizationPass",
    "PASS_HISTORY_ATTR",
    "PassError",
    "QubitGroup",
    "Rep3BitLowering",
    "Rep3PhaseLowering",
    "Replacement",
    "SteaneLowering",
    "SurfaceCodeLowering",
    "TInjectionLowering",
    "ToyToCliffordTLowering",
    "inject_syndrome_extraction",
    "lower_cliffords_to_atoms",
    "lower_cliffords_to_h2",
    "lower_encodings",
    "lower_factories",
    "lower_rep3_bit",
    "lower_rep3_phase",
    "lower_steane",
    "lower_surface_code",
    "lower_t_injection",
    "lower_toy_to_clifford_t",
    "optimize_cliffords",
]
