# Benchmarks

Scripts that reproduce the measurements and experiments the thesis reports. Run them from the repository root, with qstack installed and the Pauliverse and Quivalence backends installed ([Installation instructions](../README.md#optional-verifiers)):

```
python benchmarks/<script>.py
```

Counts of rules, claims and qubits, verdicts and outcomes are exact. Times vary from machine to machine and from run to run.

| Script | Thesis | What it shows |
| --- | --- | --- |
| `code_size.py` | Ch. 8, the table of what the guarantee rests on, and the pass sizes | qstack's code by its role in the guarantee, in lines that are neither blank nor comments, docstrings included |
| `encoder_check.py` | Ch. 8, how magic states are built | The time Pauliverse takes to check the surface code's encoder kernel at distances 3 to 9, with the kernel's qubits and gates |
| `prepare_one_log.py` | Ch. 8, the step log of `prepare_one` | Each step from `toy` gates through the Steane code to `atoms` gates, with no cached verdicts: verdict, rules, compile and check times |
| `wrong_handler.py` | Ch. 8, writing a pass | A handler that lowers `x` to one `sx` is refuted at its rule, and every other rule verifies |
| `across_layers.py` | Ch. 9, verified compilation across layers | `prepare_one` through the Steane code to `atoms` and `h2` gates and through the surface code at distance 3; the Steane code stacked on itself; the two repetition codes stacked. Verdicts, claims and rules by kind, gates, and outcomes of the programs that can be run |
| `broken_passes.py` | Ch. 9, the checker catches errors | Passes broken in one place each (Steane's S, the peephole optimizer's `s; s`, T-injection's correction and tags, the encoder kernel, the rounds' tags and destabilizers, the surface code's preparation): the rules refuted, by which backend, and the outcomes of three of them compiled unchecked |
| `rep3_defect.py` | Ch. 9, the checker catches errors | The bit-flip code's H rule is refuted, while the program compiled without a backend returns the right outcome on every shot |
| `wrong_syndrome_extraction.py` | Ch. 9, the checker catches errors | Changes to a Steane check circuit: two are refuted, and one that measures another stabilizer verifies |
| `ghz.py` | Ch. 9, scale and cost | GHZ states through the surface code at growing distance and number of patches: qubits, rules, claims, times, and outcomes in Stim |
| `quops.py` | Ch. 9, mirror circuits from QUOPS and cost | Mirror circuits of the QUOPS benchmark (arXiv:2609.12146), with angles that are multiples of pi/4, through T-injection and the surface code to atoms gates, at growing width, depth and distance: rules, claims, times, and the predicted outcome checked on the small sources |
| `shor.py` | Ch. 9, Shor's order finding and cost | Order finding for N = 15, run in the state-vector simulator, and for N = 21 and N = 3233, whose multiplications are tested classically on every input, through the Steane and surface codes to atoms gates (N = 3233 only through Steane): claims, semantic checks, times |
| `semantic_checks.py` | Ch. 9, one checker for every layer and checking at scale | For `prepare_one`, the GHZ states, the QUOPS mirror circuits and order finding: how many rules of each step a rule verifier decides, and the callbacks left as classical obligations |

`ghz.py` and `quops.py` compile each program with an empty verdict cache (`support.cold_cache` points `XDG_CACHE_HOME` at a fresh directory) and, with `--warm`, again with the verdicts the first run left. With `--csv`, they also write their rows to a file. The thesis's runs:

```
python benchmarks/ghz.py --distances 3 5 7 --patches 2 4 8 16 --warm --shots 16 --csv ghz.csv
python benchmarks/quops.py --widths 4 8 16 32 --layers 4 --distances 3 --warm --source-shots 20 --csv quops-width.csv
python benchmarks/quops.py --widths 8 --layers 4 8 16 32 --distances 3 --warm --source-shots 20 --csv quops-layers.csv
python benchmarks/quops.py --widths 4 --layers 4 --distances 3 5 7 --warm --source-shots 20 --csv quops-distance.csv
python benchmarks/shor.py 15 2 --small --shots 1000 --codes steane surface --warm --csv shor-15.csv
python benchmarks/shor.py 21 2 --check-arithmetic --codes steane surface --warm --csv shor-21.csv
python benchmarks/shor.py 3233 3 --check-arithmetic --codes steane --csv shor-3233.csv
```

`results/2026-12-17/` holds the rows of the thesis's runs, the GHZ log with the Stim outcomes, and `machine.txt`, the machine and the versions of qstack, the backends and Stim they ran with.

`results/2026-12-19/` holds the output of the other scripts of Chapter 9, run with `across_layers.py steane --shots 20`, `across_layers.py surface stack repetition --shots 50`, `across_layers.py surface --surface-minutes 50`, `broken_passes.py`, `rep3_defect.py 1000`, `wrong_syndrome_extraction.py` and `wrong_handler.py`, with its own `machine.txt`. Outcomes sampled from a program that is not checked, such as the wrong T-injection correction's, differ from run to run.

`results/2026-12-24/` holds a rerun of every script above, with the same arguments, after magic states moved to the encoder kernel (qstack `46085f4`): the rows of `ghz.py` and `quops.py`, the logs of the other scripts, the output of `code_size.py` and `encoder_check.py`, and its own `machine.txt`. It supersedes the two earlier folders for the thesis's numbers.

`results/2026-12-28/` holds a rerun of the scripts above, with the same arguments, after a whole round of syndrome extraction became a single fixup claim (qstack `2c153fb`; run at `10cd818`), with its own `machine.txt`. It leaves out `across_layers.py surface --surface-minutes 50`, whose shot does not finish; that result stays in `results/2026-12-24/`. For everything else, it supersedes the earlier folders for the thesis's numbers.

`results/2026-12-29/` holds the output of `broken_passes.py peephole-ss`, a case added after the 2026-12-28 run, with its own `machine.txt`. The other cases gave the same verdicts as on 2026-12-28.

`results/2026-12-30/` holds the rows of `quops.py` after its circuits became mirror circuits, which supersede the earlier QUOPS rows, and the output of `semantic_checks.py`, with its own `machine.txt`. In its order-finding files the pass `qstack.ccx-to-clifford-t` has its earlier name, `qstack.ccx-lowering`. `quops-layers-run2` and `quops-layers-run3` repeat the depth series without `--warm`, to measure how much times vary. The claims and rules of the GHZ states match the 2026-12-28 rows. It also holds the rows of `shor.py`, the output of `semantic_checks.py shor`, and `code_size.py` rerun after the `ccx` gate and its pass were added.

`results/2026-12-31/` holds the rows of `shor.py` for N = 3233, which took 25 minutes and about 12 GB of memory, with its own `machine.txt`. Its `semantic` column counts the rules a rule verifier decides; `semantic_checks.py` leaves this program out because it would compile it again.
