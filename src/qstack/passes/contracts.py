"""Shared value representations and replacement contracts for compiler passes."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TypeAlias

from xdsl.ir import Attribute, Operation, SSAValue

from qstack.dialect import QubitType
from qstack.verification.model import CaseTag, DecoderPremise, RuleKind

# An SSA handle whose qstack IR type is ``!qstack.qubit``.
Qubit: TypeAlias = SSAValue[QubitType]

FIXUP_CASES = ("done", "fixup")
"""The case labels of a fixup select, indexed by its one bit: ``done`` runs on 0 and ``fixup`` on 1."""


def fixup_case(bit: int) -> str:
    """Return the label of the fixup case that runs when the select's bit is ``bit``."""
    return FIXUP_CASES[bit]


def fixup_tags(select: int) -> tuple[CaseTag, ...]:
    """Tag the two cases of the fixup select at position ``select``: ``done`` on 0, ``fixup`` on 1."""
    return tuple(CaseTag(select, label, ((0, bit),)) for bit, label in enumerate(FIXUP_CASES))


@dataclass(frozen=True)
class QubitGroup:
    """The target SSA values that jointly represent one source qubit.

    For a non-identity encoding, the lowering engine maps a source qubit to a
    group and passes that group to operation handlers.  A repetition-code
    lowering therefore receives three target qubits as one ``QubitGroup`` when
    lowering a gate on one source qubit.

    A group is bookkeeping for a single pass run.  It is not an IR value and is
    never stored in the output module; a later pass sees the emitted target
    qubits and builds its own mappings.
    """

    qubits: tuple[Qubit, ...]


@dataclass(frozen=True)
class KernelSignature:
    """The signature a source kernel will have after the current lowering.

    The engine derives these types from the pass's encoding before it
    lowers any kernel bodies.  Keeping all target signatures up front lets a
    call be rebuilt correctly even when its callee appears later in the module
    or is recursive.  ``inputs`` contains the borrowed kernel inputs, which are
    also the kernel's entry-block arguments.
    """

    inputs: tuple[Attribute, ...]
    results: tuple[Attribute, ...]


@dataclass(frozen=True)
class Replacement:
    """A source fragment, its target implementation, and their shared boundary.

    ``source_operations`` identifies the original operations covered by this
    transformation.  ``target_operations`` contains detached operations in
    execution order, ready for the kernel driver to append.  A fragment may
    cover one operation, an optimization such as ``S;S``, or a whole body.

    ``inputs`` and ``outputs`` pair each source boundary value with its target
    representation.  Bits and identity-encoded qubits have scalar partners;
    other qubits have a ``QubitGroup`` whose width is defined by the encoding.
    Internal source results have no boundary entry.  An unused terminal result
    is still an output, so single-operation replacements cover every result.

    Cancelling ``H;H`` has no target operations and pairs the second H result
    with the target input.  A source ``qstack.alloc`` has no inputs: its
    replacement holds the target allocations and any preparation of encoded
    zero, and its one output is the prepared representation.

    An insertion has no source operations. Its boundaries name the same live
    source qubits in order, with target outputs becoming their new representations.

    A target that selects may tag the cases of its selects in
    ``case_tags``: each tag names a select by its position among the target's
    selects, in the order of ``target_operations``, and says which case runs
    on which values of that select's bits.  A target that decodes a
    measurement states what its decoder returns in ``decoder_premise``.  Both
    describe this one rewrite, so they go to the witness's rule, never into
    the IR.

    ``kind`` names the rule the replacement applies, such as ``gate`` for a
    cancelled ``H;H`` or ``fixup`` for a T injection.  The pass states it
    because the pass knows what it built.  The record asserts nothing the
    verifier trusts: each rule is checked by its kind, so a wrong kind is
    refuted, never accepted.
    """

    source_operations: tuple[Operation, ...]
    target_operations: tuple[Operation, ...]
    inputs: tuple[tuple[SSAValue, SSAValue | QubitGroup], ...]
    outputs: tuple[tuple[SSAValue, SSAValue | QubitGroup], ...]
    case_tags: tuple[CaseTag, ...] = ()
    kind: RuleKind = field(kw_only=True)
    decoder_premise: DecoderPremise | None = field(default=None, kw_only=True)
