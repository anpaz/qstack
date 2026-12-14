# qstack MLIR Refactor — Design Specification

## 1. Scope

This document specifies qstack's executable IR and its noiseless semantics.

qstack is a quantum IR with opaque host-language callbacks. Its unit of quantum code is the **kernel**: a named, function-like definition that borrows qubits and bits from its caller, may allocate fresh qubits, applies gates and measurements, may hand measurement bits to a callback or call other kernels, and returns qubits and bits to its caller. Unlike a host function, a kernel is not a value: it is reached only by naming it, and its body is a linear dataflow graph rather than a sequence of statements with control flow. A program is a closed collection of named kernels rooted at `@main`; quantum work is expressed only in those kernels, and the host is reached only through explicit `qstack.select` and `qstack.decode` operations. Compiler passes transform one closed module into another and do not inspect registered host callback implementations.

Textual syntax in this document is the syntax the implementation actually parses and prints. Blocks fenced as `mlir` are complete modules that parse and pass `qstack.validation.validate_module`; blocks fenced as `text` are syntax templates with placeholders.

### 1.1 Principles

1. **A program is rooted at a kernel.** A module has exactly one entry kernel, `qstack.kernel @main`; executing it executes the statically reachable collection of kernels that makes up the program.
2. **The core is quantum plus explicit callback boundaries.** A kernel contains only target-dialect unitaries, measurement, decoding, selection, and calls to other kernels.
3. **Qubits and bits are linear.** Each is used once. Gates thread a qubit to a new SSA name; measurement is the only core qubit destructor.
4. **A kernel means its instrument, not its realization.** A kernel denotes the quantum instrument it implements (§3.2). Its gates, decompositions, and allocations are details of how that instrument is realized, so a pass may change them as long as the instrument is preserved.
5. **Existing callbacks are fixed interfaces.** A callback is registered once under its family-qualified implementation name and may be stateful: its output and next state are determined by its source-local state and received values. Callbacks from the same source may share state, so a pass preserves their order on that source's host wire as well as every existing callback invocation's interface and multiplicity. Different sources have disjoint host state. A callback introduced by a pass uses a fresh source and carries a finite classical obligation derived by semantic verification.

### 1.2 Noiseless scope

This specification makes no claim about code distance, fault tolerance, faulty syndrome extraction, or a noise model.

A pass that introduces a select may _tag_ its cases in the witness, never in the IR: a tag names the values of the select's bits on which a case runs. A tag supports a local, noiseless correctness obligation: [`verification-design.md`](verification-design.md) has a backend apply, on each branch, the case the tags claim for that branch. A future noisy design may add tags with a stronger meaning, such as the error a case corrects, without changing the kernel/callback model below.

## 2. Module and kernel model

A module contains only named `qstack.kernel` definitions and `qstack.selector`/`qstack.decoder` declarations. Exactly one kernel is named `@main`; it has no kernel arguments. Private kernels may be called directly or selected as cases. Every invocation target is therefore statically known, although not every declared kernel need be reachable from `@main`. No other executable top-level construct exists.

### 2.1 Named kernel definitions

A kernel declares its borrowed input types and its result types:

```text
qstack.kernel @name <[input-types], [result-types]> {
^bb0(%borrowed...):
    // kernel body
    qstack.return %results... : result-types
}
```

The signature is an attribute on the kernel (`!qstack.kernel_signature`, a pair of type lists), not a value the IR can pass around. A kernel is reached only by naming it in a `qstack.call`, so nothing holds a kernel as an operand and there is no indirect call. The signature carries **types only**: parameters are not named in it, and they correspond positionally to the entry-block arguments.

A kernel definition produces no values of its own, even when its signature declares results. Results appear at the call site, one set per invocation, because a kernel may be called any number of times. Code that needs a kernel's declared results reads `KernelOp.declared_result_types`. The inherited xDSL accessor `Operation.result_types` answers a different question, namely which values this operation itself defines, and correctly reports none.

The declared inputs and the entry-block arguments correspond positionally. A kernel gets fresh `|0⟩` qubits from `qstack.alloc` operations in its body (§2.3), not from its entry block.

Arguments and results may contain `!qstack.qubit` and `!qstack.bit`. A qubit result may come from a borrowed input or a fresh allocation. A measurement bit may be returned or consumed by `decode` or `select`.

### 2.2 Kernel calls

`qstack.call` is the only direct invocation operation:

```text
%results... = qstack.call @name(%args...) : (argument-types) -> (result-types)
```

It names a `qstack.kernel`, supplies exactly its declared arguments, and yields exactly its declared results, in the callee's declared order. There is no bit-before-qubit or qubit-before-bit convention: result order is whatever the callee's signature says. Recursive and mutually recursive kernel calls are ordinary symbol references; no call targets arbitrary host or MLIR code.

### 2.3 Permitted body operations

Other than its `qstack.return` terminator, a kernel body may contain only:

1. a unitary operation from a registered external dialect;
2. a preparation from a registered external dialect, which takes no operands and gives fresh qubits in a fixed state;
3. `qstack.alloc`, which takes no operands and gives one fresh qubit in `|0⟩`;
4. `qstack.measure`;
5. `qstack.decode`;
6. `qstack.select`; and
7. `qstack.call`.

No generic control flow, arithmetic, memory, or arbitrary MLIR operation is permitted. An allocated qubit is linear like any other (§3.1), so it must be consumed: a kernel cannot allocate a qubit and leave it unused. `qstack.alloc` does not touch host state. Classical computation is either an opaque callback boundary or belongs to a future, separately specified dialect.

A unitary operation satisfies the `UnitaryGateOp` protocol, which exposes a `unitary()` method returning its matrix in standard operand order. An operation that stands for a composition of other operations satisfies the `DerivedOp` protocol, which exposes a `definition()` method returning those operations; an operation has either a unitary or a definition, never both. A preparation is a derived operation with no operands: like `qstack.alloc` it starts new wires, and its definition starts from `alloc` and applies gates. A kernel can mix operations from registered dialects. The built-in dialects are `toy`, `cliffords`, `magic`, `h2`, `atoms`, and `qec`. A unitary threads its qubit operands to successor results positionally, which is what lets the verifier follow a qubit along its chain.

The `magic` dialect holds non-Clifford gates and the magic states that inject them: the gate `magic.t` and the preparation `magic.t_state`, which gives `T|+⟩` and is defined as `alloc; h; t`. A program that includes `cliffords` and `magic` is a Clifford+T program. Its include declares only `t`, so programs write the gate and only passes create the state. The `lower_t_injection` pass implements each `magic.t` with a `magic.t_state`, a `cx`, a measurement, and a select between no correction and an `s`.

The `qec` dialect defines `syndrome_extraction`, a one-qubit identity unitary in the ideal logical semantics, and `factory`, a preparation. The encoder, `qstack.encode`, an isometry, is in the core dialect beside `qstack.decode`. An encoding pass emits `qec.factory` for a preparation it cannot build, such as `magic.t_state`: the operation names the logical preparation, spells out the code's stabilizers and logical operators, and is defined as the named preparation, unencoded, followed by `qstack.encode` in that code, one bundle per logical result. `qstack.encode` has no definition: its meaning is the encoder `E` the code determines, which maps `|0⟩` to logical zero and `|1⟩` to logical X applied to it, and many circuits implement it. `lower_factories` replaces each factory with its definition, and `lower_encodings` replaces each `qstack.encode` with `n − 1` more fresh qubits per input and the code's encoder in `cliffords` gates, which stim synthesizes from the stabilizers and logical operators the operation spells out. The preparation itself stays on one qubit for the instruction-set lowering: `lower_cliffords_to_atoms` builds `magic.t_state` from `sx` and `rz(3π/4)`. The `inject_syndrome_extraction` pass inserts it after allocation and on each qubit output of a gate. A code lowering implements each extraction with its own stabilizer measurements, followed by the correction the syndrome selects. The syndrome bits stay inside that implementation. No separate recovery precedes measurement, because the code's decoder corrects the measured bits.

### 2.4 Structural rules

The executable-IR verifier is intentionally structural: it establishes the IR invariants execution depends on, and does not compare the semantics of a pass's input and output. Beyond the rules stated above, it is required to enforce:

- The module's top level contains only `qstack.kernel`, `qstack.selector`, and `qstack.decoder`, and symbol names are unique across all three.
- A kernel body has exactly one block, and no operation in it carries a nested region.
- `@main` has no borrowed inputs and cannot return a qubit. Its declared results are bits, which are the program's observable output.
- The entry block's argument types equal exactly the declared inputs, and `qstack.return`'s operand types equal the declared result types.
- A kernel body contains exactly one `qstack.return`, its final operation.
- `qstack.measure` consumes a qubit, and the bit operands of `qstack.decode` and `qstack.select` are bits.

## 3. Types, linearity, and kernel semantics

### 3.1 Types and linearity

| Type            | Meaning                                      |
| --------------- | -------------------------------------------- |
| `!qstack.qubit` | A single-party handle to one qubit register. |
| `!qstack.bit`   | A classical measurement outcome.             |

Both types are linear: every SSA value has exactly one use. Unitaries and calls thread qubits to successor values; measurement consumes a qubit and produces a bit. Bits are consumed by decoding, selection, a kernel call, or kernel return.

Within a kernel body, every borrowed or fresh qubit is consumed exactly once: by a unitary, measurement, call, select, or return. Calls and selects may transfer ownership across kernel boundaries, including returning a qubit allocated by the invoked kernel, so qubit conservation is a property of the composed invocation rather than a count of only the caller's local measurements and results. There is no aliasing, implicit copying, or silent discard.

Linearity forbids aliasing and implicit copying. It lets the verifier establish qubit conservation and identify the exact classical values delivered to a callback. The core has no first-class function, continuation, qubit-array, or unitary type.

### 3.2 Kernel graphs and instruments

A kernel body denotes a dataflow graph: operations are nodes, linear SSA values are wires, borrowed inputs are sources, as is each `qstack.alloc` (a node with no inputs), and `qstack.return` is the sink. The graph also contains one implicit host wire for each callback source used by the kernel. A `decode` or `select` lies on the host wire of its declaration's callback source, and a call lies on every host wire used transitively by its callee. These wires carry source-local host state and order callbacks that may share it. A call is an opaque node in its caller's graph; its callee is a separate graph. A select similarly refers to separate case-kernel graphs.

Two bodies have the same graph when their nodes, symbols, attributes, and wiring match.

Semantically, a kernel maps an input quantum state `ρ` to one subnormalized state `ρ_b` of its returned qubits for each possible returned bitstring `b`. The trace of `ρ_b` is the probability of `b`; this outcome-indexed map, including the correlation between `b` and `ρ_b`, is a quantum instrument. Fresh qubits begin in `|0⟩`, and measurement results consumed inside the kernel affect its instrument without appearing in `b`. Calls and selects incorporate the instruments of the kernels they invoke. The instrument of `@main`, which returns no qubits, is the program's probability distribution over returned bitstrings.

## 4. Callback declarations and operations

Callbacks are host-language implementations registered by family-qualified implementation name. Their bodies are absent from qstack IR; the registry is the only quantum/classical boundary.

### 4.1 Declarations

A callback declaration carries a symbol name and the size of the bit bundle it receives. A qualified symbol also identifies its callback source:

```text
qstack.selector @repeat_until_one arity 1
qstack.decoder @rep3.1:decode arity 3
```

An unqualified callback symbol belongs to the empty source and resolves by its exact symbol; `@repeat_until_one` therefore uses the registry entry `repeat_until_one`.

A compiler-introduced declaration has the form `family.layer:name`, where `layer` is the one-based position, in the module's compilation history, of the pass that introduced it. The `family.layer` prefix is its callback source; it is authoritative rather than repeated in a separate attribute. The decoder above therefore has the qualified identity `rep3.1:decode`. A second immediately applied repetition pass uses `rep3.2:decode`; if another pass occurs between them, its layer reflects the later global position instead. Registry lookup removes the layer component, so all of these declarations use the single registered implementation `rep3:decode`. The full source remains significant for state: declarations from different layers have distinct host wires and distinct state even when they execute the same implementation.

Callbacks with the same full source may share state, while callbacks with different sources cannot observe or modify one another's state. A compiler preserves an existing declaration's full symbol, including whether it is qualified, and assigns a fresh qualified source prefix to each new callback layer it introduces.

Types are not written: every callback input is a `!qstack.bit`, a decoder always returns exactly one bit, and a selector returns a case label to the runtime rather than an SSA value. Declarations have no body and cannot be kernel-call targets. Selector and decoder implementations occupy separate runtime registry namespaces, but their declarations share the module's qstack symbol namespace, so a valid module cannot declare the same string as both.

The declaration names no bit parameters, because there are none to bind. Both kinds of callback receive their bits as a single positional tuple of `int`, in operand order. A stateless implementation therefore has the shape `def callback(bits)`. When an implementation needs state, the runtime supplies the state of the full callback source as a separate parameter; sharing the implementation does not share state between layers. Nothing downstream of the declaration repeats an input name, and no invocation site carries one.

### 4.2 Decode

```text
%logical = qstack.decode @decoder(%b0, %b1, ...)
```

`qstack.decode` invokes an opaque decoder, consuming its full bit bundle and yielding a bit. The operand count must equal the declaration's input count. Its explicit operands make it impossible to hide decoding in a wrapper callback. Because both operand and result types are fixed as `!qstack.bit`, no type signature is printed. The runtime delivers the bundle to the declaration's family-qualified registered implementation as one tuple in operand order.

```mlir
builtin.module {
  qstack.decoder @majority_vote arity 3
  qstack.kernel @main <[], [!qstack.bit]> {
    %0 = qstack.alloc
    %1 = qstack.alloc
    %2 = qstack.alloc
    %3 = cliffords.h %0
    %4, %5 = cliffords.cx %3, %1
    %6, %7 = cliffords.cx %4, %2
    %8 = qstack.measure %6
    %9 = qstack.measure %5
    %10 = qstack.measure %7
    %11 = qstack.decode @majority_vote(%8, %9, %10)
    qstack.return %11 : !qstack.bit
  }
}
```

### 4.3 Select and direct case invocation

```text
%results... = qstack.select @selector(%bits...) [%case_args...]
    {label = @kernel, ...} : (case-argument-types) -> (case-result-types)
```

The selector consumes bit operands and returns one of its finite case labels. The selected case kernel is invoked directly with `%case_args...`.

What a case is for is not part of the IR. A pass that introduces a select tags its cases on the rule of the claim that introduces it, in the witness ([`verification-design.md`](verification-design.md) Section 3.2): a tag describes that one rewrite, so later passes never see it and never have to keep or drop it. Tags do not affect execution.

Bit operands are positional and their count must match the selector's declared arity. The runtime delivers them to the host callback as one tuple, exactly as it does for a decoder. Every case names a `qstack.kernel` whose declared inputs match `%case_args...` and whose declared results match the select's results, so the select has one known result signature. The callback cannot synthesize a new kernel at runtime. This closed case menu is a validation boundary: the verifier can inspect every quantum behavior the callback may select, while the callback may choose only among those already validated kernels.

Like a decode, a select resolves its registered implementation by removing the layer component from the qualified name of its declaration.

Selection and invocation are deliberately one operation. There is no function-valued result, continuation type, or indirect invocation operation.

### 4.4 Callback preservation

For every callback invocation already present in a pass input, compilation must preserve:

- callback source, symbol, and declaration signature;
- selector arity, bit operand order, and finite case map;
- corresponding runtime bit values;
- invocation order and multiplicity; and
- reachability, including correlations with surviving quantum state.

The compiler does not inspect callback code. A callback is a deterministic stateful computation: its output and next state are fixed by its current source-local state and input values. Preserving the qualified declaration name and input values alone is therefore insufficient; order and multiplicity preserve the callback source's state evolution as well. The preserved order spans all callback symbols with the same source.

This order is represented semantically by one derived **host wire** per callback source. A `decode` or `select` threads the wire identified by its declaration symbol, and a call threads every host wire used transitively by its callee. Host wires are not printed in the IR. Operations unconnected by an SSA wire may otherwise be reordered without changing the kernel graph, but moving a pre-existing callback along its host wire changes program behavior. Callbacks on different host wires need no additional ordering unless an ordinary dataflow dependency connects them.

A semantic pass verifier checks callback preservation from the source module, target module, and pass witness. A pre-existing callback use must be claimed by an identity or widening rule or copied by an inline rule; a pass cannot wrap, retarget, change its callback source, drop, duplicate, or add a use of a callback declared in its source module. Exact inlining may copy the static operation while preserving the runtime trace, because an execution takes either the original call or the inline copy, never both.

A callback introduced by a pass must use a declaration, use, and callback source fresh relative to the source module. Its fresh source gives it a separate host wire and state domain. Callbacks introduced together may share that source only when their stateful behavior is verified jointly. A new decoder appears only in a measurement rule; a new selector appears only in a fixup rule. Its required finite behavior is derived as a classical obligation. The full witness conditions and obligation handoff are specified in [`verification-design.md`](verification-design.md).

### 4.5 Semantic pass verification

Executable-IR verification and pass verification are separate checks. The former validates one closed module structurally. The latter checks a source module, target module, and pass-produced witness together, and returns VERIFIED, VERIFIED MODULO CLASSICAL OBLIGATIONS, REFUTED, or UNSUPPORTED.

A witness records the pass's encoding isometry, the rules the pass applied, and the claims of each kernel. A rule is a pair of small source and target patterns; a claim applies one rule at one place in a kernel. The claims of a kernel form a claim graph that must expand, with the rules' source patterns, into the source kernel and, with their target patterns, into the target kernel, so every node is accounted for by exactly one claim. Rules come in a closed but extensible set of kinds, and the pass names the kind of each rule it applies: identity and widening rules are checked syntactically, inline and unfold rules by graph matching against the callee or the dialect's definition, gate and insertion rules by circuit checks through the encoding, preparation rules by comparing the state the target prepares with the encoded state the source's definition prepares, and encoder rules by confirming that the circuit applies the encoder to every input state. Measurement and fixup rules derive a classical obligation for the decoder or selector they introduce. Each source-target kernel pair is checked independently, and the local results compose through calls to the claim about `@main`. Rewrites outside this rule vocabulary are unsupported rather than accepted by whole-program guessing, while claims that fail to expand into either kernel refute the witness. The complete contract, including its known limitations, is specified in [`verification-design.md`](verification-design.md).

## 5. Example: repeat until one

```mlir
builtin.module {
  qstack.selector @repeat_until_one arity 1
  qstack.kernel @id <[!qstack.qubit], [!qstack.qubit]> {
  ^bb0(%0: !qstack.qubit):
    qstack.return %0 : !qstack.qubit
  }
  qstack.kernel @prepare_one <[!qstack.qubit], [!qstack.qubit]> {
  ^bb0(%0: !qstack.qubit):
    %1 = qstack.alloc
    %2 = cliffords.h %0
    %3, %4 = cliffords.cx %2, %1
    %5 = qstack.measure %4
    %6 = qstack.select @repeat_until_one(%5) [%3] {done = @id, retry = @prepare_one} : (!qstack.qubit) -> !qstack.qubit
    qstack.return %6 : !qstack.qubit
  }
  qstack.kernel @main <[], [!qstack.bit]> {
    %0 = qstack.alloc
    %1 = qstack.call @prepare_one(%0) : (!qstack.qubit) -> !qstack.qubit
    %2 = qstack.measure %1
    qstack.return %2 : !qstack.bit
  }
}
```

`@main` allocates `%0` and passes it to `@prepare_one`, which allocates its own ancilla, `%1`, measures it, and returns the qubit it borrowed. The selector executes inside the kernel where `%5` is measured. Every possible continuation is a named kernel, so the module is closed for ahead-of-time compilation.

After a repetition-code transformation, physical measurement bits are decoded inside the transformed kernel before the unchanged source selector consumes the logical bit. No function-scope plumbing and no callback wrapper are required.

## 6. MLIR role

MLIR remains the substrate for SSA, rewriting, symbol tables, and dialect composition. qstack does not reuse MLIR's function dialect for executable quantum code: the qstack dialect owns its kernel and callback symbols. The implementation is built on xDSL.

## 7. Design and implementation status

The following parts of this design are implemented:

- **Parser and printer syntax.** Every core operation has custom textual syntax and round-trips. `qstack.kernel` uses hand-written `parse`/`print`; the rest use declarative assembly formats.
- **Executable-IR validation.** `qstack.validation.validate_module` checks xDSL well-formedness and enforces the current structural, linearity, declaration, and signature-compatibility rules.
- **Runtime.** A `Machine(num_qubits=..., registry=..., seed=..., noise=..., qpu=...)` evaluates modules through `single_shot(module)` and `eval(module, shots=...)`. One machine can run multiple programs against its callback registry and physical-qubit budget. When `qpu` is omitted, it selects and caches a statevector or Stim backend per evaluated program; an explicit backend fixes that choice for the machine.
- **Surface language.** QSTACKQASM is a parsed surface syntax with `extern` declarations (a decoder returns `bit`, a selector `int`), `switch`/`case` continuations, and per-ISA `.inc` includes; it lowers to the IR above.
- **Fresh-construction passes.** Lowering and optimization passes construct new kernels from explicit source-to-target SSA mappings. Lowering handlers replace one source operation at a time, the Clifford peephole optimizer handles small multi-operation regions, and the QEC scheduler inserts identities on live qubit wires. Each replacement names the rule it applies. A handler's lowering is a gate rule unless the handler names another kind, and the built-in lowerings name theirs: a copy is an identity rule, and under an encoding an allocation, a measurement, and a call, select, or return with qubit ports get allocation, measurement, and widening rules.
- **Pass provenance.** Each successful pass records its stable identifier in
  `qstack.pass_history`; its global position determines generated callback and
  helper namespaces.
- **Callback sources and state.** Compiler-created callbacks receive fresh `family.layer` sources, resolve through shared `family:name` implementations, and have source-local runtime state. Stateful callbacks receive that state explicitly, and each shot starts with fresh state.
- **Pass verification.** Passes emit encodings, rules, and claims. The verifier checks the claim graph and implicit host wires and invokes rule checkers, which expand each introduced select by its tags. It reports what introduced selectors must return, read off the tags, and what introduced decoders return, as the claim about logical Z each measurement rule states.

The remaining gaps relative to the reviewed pass-verification design are:

- **Classical discharge** of the callback obligations in the verification report.
- **Noisy semantics**, including any fault-tolerance claim.

Section 5 of [`verification-design.md`](verification-design.md) lists further extensions.
