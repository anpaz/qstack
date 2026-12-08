"""Encode one logical qubit in a square, unrotated planar surface code.

Data occupy the even checkerboard of a (2d-1)-square grid. X checks lie
between horizontal pairs of even/even sites, Z checks between vertical
pairs. Reflection in the main diagonal exchanges both checks and logical
strings. The physical order of a bundle is always raster order.

Logical zero is prepared by projection: the X checks of fresh ``|0...0>``
are measured and each is fixed by its destabilizer.  Syndrome extraction
measures every check and fixes each the same way.  There is no Pauli frame:
after every step the patch holds exactly the encoded state.
"""

from __future__ import annotations

from xdsl.dialects.builtin import ModuleOp

from qstack.compilation import CompilationResult
from qstack.dialect.cliffords import CxOp, CzOp, HOp, SOp, XOp, YOp, ZOp
from qstack.dialect.core import DecodeOp, DecoderOp, MeasureOp
from qstack.encoding import Encoding
from qstack.passes.contracts import QubitGroup
from qstack.passes.stabilizer_code import StabilizerCodePass
from qstack.runtime.registry import CallbackRegistry


class SurfaceCodeLowering(StabilizerCodePass):
    """Noiseless surface-code encoding, with logical zero prepared by measuring the X checks.

    Fresh ``|0...0>`` already has every Z check and logical Z at +1; only the
    X checks are random.  Each is measured and, if it gives 1, fixed by its
    destabilizer, a Z string that flips it alone, so the result is exactly
    logical zero.  Readout measures every data qubit and decodes the parity
    of the bits under logical Z.
    """

    pass_id = "qstack.surface-code"
    preserve_unhandled_operations = False
    prepares_by_projection = True

    def __init__(self, distance: int):
        if type(distance) is not int or distance < 3:
            raise ValueError("surface-code distance must be an integer of at least 3")
        self.distance = distance
        self.family = f"surface_d{distance}"
        side = 2 * distance - 1
        sites = [(r, c) for r in range(side) for c in range(r % 2, side, 2)]
        index = {site: i for i, site in enumerate(sites)}
        self.reflection = tuple(index[c, r] for r, c in sites)
        self.diagonal = tuple(index[i, i] for i in range(side))
        self.logical_x = tuple(index[r, 0] for r in range(0, side, 2))
        self.logical_z = tuple(index[0, c] for c in range(0, side, 2))

        def word(pauli, support):
            letters = ["I"] * len(sites)
            for q in support:
                letters[q] = pauli
            return "".join(letters)

        checks = []
        for r in range(side):
            for c in range(1 - r % 2, side, 2):
                neighbors = ((r - 1, c), (r + 1, c), (r, c - 1), (r, c + 1))
                support = (index[p] for p in neighbors if p in index)
                checks.append("+" + word("X" if r % 2 == 0 else "Z", support))
        self.encoding = Encoding(
            len(sites), tuple(checks), "+" + word("X", self.logical_x), "+" + word("Z", self.logical_z)
        )

    def prepare_run(self, module: ModuleOp):
        context = super().prepare_run(module)
        name = f"{self.family}.{context.pass_index}:read_z"
        context.compiler_callbacks["read_z"] = DecoderOp(name, self.encoding.physical_qubits)
        return context

    def prepare_encoded_zero(self, target_value, context):
        """Measure each X check of fresh ``|0...0>`` and fix it if it gives 1."""
        first = len(self.checks.z_checks)
        x_checks = range(first, first + len(self.checks.x_checks))
        operations, data = self.checks.round(target_value.qubits, context, x_checks)
        return operations, (QubitGroup(data),)

    def read_z(self, bits):
        """Return the parity of the measured bits under logical Z."""
        return sum(bits[q] for q in self.logical_z) % 2

    def register_callbacks(self, registry: CallbackRegistry) -> None:
        self.checks.register_callbacks(registry)
        readout = f"{self.family}:read_z"
        if not registry.has_decoder(readout):
            registry.decoder(readout)(self.read_z)

    def operation_handlers(self):
        return {gate: self._lower_gate for gate in (XOp, YOp, ZOp, HOp, SOp, CxOp)}

    def _lower_gate(self, source, operands, context):
        # Work in canonical block coordinates. H changes the output wire order.
        data = list(operands[0].qubits)
        operations = []

        def single(gate, i):
            op = gate(data[i])
            operations.append(op)
            data[i] = op.result

        outputs = []
        if isinstance(source, (XOp, YOp)):
            for i in self.logical_x:
                single(XOp, i)
        if isinstance(source, (ZOp, YOp)):
            for i in self.logical_z:
                single(ZOp, i)
        if isinstance(source, HOp):
            for i in range(len(data)):
                single(HOp, i)
            data = [data[i] for i in self.reflection]
        if isinstance(source, SOp):
            for i, j in enumerate(self.reflection):
                if i < j:
                    cz = CzOp(data[i], data[j])
                    operations.append(cz)
                    data[i], data[j] = cz.results
            for position, i in enumerate(self.diagonal):
                single(SOp, i)
                if position % 2:
                    single(ZOp, i)  # Z S = S dagger.
        if isinstance(source, CxOp):
            targets = []
            for i, target in enumerate(operands[1].qubits):
                cx = CxOp(data[i], target)
                operations.append(cx)
                data[i], target_out = cx.results
                targets.append(target_out)
            outputs.append(QubitGroup(tuple(targets)))
        for op in operations:
            op.location = source.location
        operations[-1].attributes.update(source.attributes)
        return operations, (QubitGroup(tuple(data)), *outputs)

    def lower_measure(self, source, mapped_operands, context):
        measures = [MeasureOp(operand=q) for q in mapped_operands[0].qubits]
        readout = DecodeOp(
            callee=context.compiler_callbacks["read_z"].sym_name.data,
            bit_operands=[m.result for m in measures],
        )
        for op in (*measures, readout):
            op.location = source.location
        readout.attributes.update(source.attributes)
        return [*measures, readout], (readout.result,)


def lower_surface_code(
    result: ModuleOp | CompilationResult, registry: CallbackRegistry, *, distance: int
) -> CompilationResult:
    """Encode a module at the given distance and install its classical callbacks."""
    lowering = SurfaceCodeLowering(distance)
    output = lowering.run(result)
    lowering.register_callbacks(registry)
    return output
