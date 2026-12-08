"""IPython cell magic for the qstack MLIR surface.

Usage in a notebook::

    %load_ext qstack.jupyter

    %%qasm
    QSTACKQASM 0.1;
    include "qstack/cliffords.inc";
    ...

The cell body is parsed by :mod:`qstack.surface.parser`, lowered to a
``ModuleOp`` via :mod:`qstack.surface`, verified structurally, and bound
in the user namespace under the name given on the magic line (default
``module``).  The cell shows the module as its IR text, as does any cell
whose value is a module.
"""

from __future__ import annotations

from IPython.core.magic import Magics, cell_magic, magics_class
from xdsl.dialects.builtin import ModuleOp

from qstack.surface import compile_qasm
from qstack.visualize import dataflow


@magics_class
class QStackMagics(Magics):
    @cell_magic
    def qasm(self, line: str, cell: str):
        var_name = line.strip() or "module"
        module = compile_qasm(cell)
        self.shell.user_ns[var_name] = module
        return module


def load_ipython_extension(ipython) -> None:
    ipython.register_magics(QStackMagics)
    plain = ipython.display_formatter.formatters["text/plain"]
    plain.for_type(ModuleOp, lambda module, printer, cycle: printer.text(str(module)))
    ipython.user_ns.setdefault("dataflow", dataflow)
