# Spatial Defect Analysis Toolkit

Version 1.0.0.

This toolkit analyses the output of testing tools for spatial SQL engines (PostgreSQL with
PostGIS and GEOS). It does not generate tests. It reads what a testing tool wrote and answers
five questions about it:

- Which defect class does each finding belong to? (`match`, `cases`, `pairs`)
- Do the defect rules in the ledger hold on known positives and reject same-form negatives?
  (`ledger-sets`, `ledger-validate`)
- Do a tool's inputs reach each defect class, and do its oracles flag them? (`corpus-*`,
  `reach`, `sees`)
- Which ledger rule explains each finding of a fresh run? (`attrib-*`, `attrib`, `q2post`)
- Do the triggering inputs fail on a library build before a fix and pass after it?
  (`fixreplay-inputs`, `fixreplay`, `fixreplay-eval`)

## Inputs from testing tools

The toolkit reads two kinds of tool output.

- **Spatter seed folders.** Spatter is a fuzzer for spatial databases
  (https://github.com/cuteDen-ECNU/Spatter). Spatter is not included in this repository. A run
  root holds `lane-<i>/seed-<n>/` folders. Each holds `t0.csv` and `t1.csv` (the two tables as
  `id, valid, hexewkb`), `log.tar.gz` (Spatter's `log/spatter/result-*.log` and the record files
  under `log/trigger-cases/`) and `summary.json`. This layout is written by a runner around
  Spatter's PostGIS harness that also dumps the two tables. The runner is not included.
- **TAVS campaigns.** TAVS is the Spatial consistency tester (Python package `tavs`, rules R1
  to R12), a separate program by the same authors. Its campaign folders hold per-lane SQLite
  stores and `runs/e3/triage/findings.json`. Several components also import `tavs` itself.
  The tester is not included. Point `SCC_X_DIR` (host) or `SCC_X` (inside containers) at a
  checkout of it (https://github.com/alexandre-zatti/spatial-consistency-tester), the folder
  that holds the `tavs` package. `corpus-build-e3`, `attrib` and `fixreplay` first look for a
  copy at `$SCC_DATA_DIR/journal-2026-11-09/cell1/x` and use `SCC_X_DIR` when it is absent.

Names used in the code: `X` is the tester, `Q1` is the reach and sight analysis, `Q2` is the
attribution of fresh runs, and a cell is one tool configuration of those runs.

## Defect classes

The ledger (`ledger/scc_ledger/rules.py`, with SQL helpers in `rules.sql` and
`remove_empty.sql`) defines eight rules: `A`, `Crash1594`, `B`, `V1`, `O1`, `O2`, `N2` and `N1`.
Each rule takes one ordered geometry pair and returns holds, does not hold or rule error. The
rules run on three PostGIS servers: `pinned` (the target version), `before` (GEOS at the parent of
a fix) and `fix` (GEOS at the fix commit).

## Components

Every component runs through one dispatcher. The arguments after the component name go to the
component unchanged.

```
python -m sdat --help
python -m sdat <component> --help
python -m sdat <component> [args...]
```

Most database steps run inside Docker. Each component folder has a PowerShell 7 launcher and a
compose file that start the servers, run the step in the `scc-match-runner` image and remove the
containers.

### match: matching rules for fuzzer records

- Purpose: gives each crash and discrepancy record of a Spatter run a verdict. Rule A (crash
  records): the crash statement is replayed on `pinned`, `before` and `fix`. Rule B
  (discrepancy records for Contains and Within): the tables are rebuilt with a byte check, both
  COUNT queries are replayed, the disagreeing id pairs are found and each pair is checked with
  the TAVS R3 oracle before and after EMPTY removal. A discrepancy whose query crashed is
  attributed to the crash record.
- Input: a run root of seed folders.
- Output: `matches.csv`, `matches-summary.json`, `matches-details.jsonl`.
- Command: `python -m sdat match --run-root <run root> --out <dir> --no-known-issue [--seeds GLOB]`.
  Launcher: `match/match.ps1 -Command match -RunRoot <run root> -Out <dir>`.
- Also: `match-control2` (rule B on known pairs), `match-devseed` (writes a synthetic seed
  folder), `match-unit-seedio` and `match-unit-remove-empty` (unit checks).
- Note: the known-issue flag ran Spatter's own known-issue filter. That module is not included,
  so pass `--no-known-issue`. Without it every discrepancy record gets the verdict `error`. The
  launcher passes the flag.

### cases: case extractor for unmatched records

- Purpose: replays every record whose matcher verdict is `Q2` or `unreproduced`, rewrites
  `COUNT(*)` to `a1.id, a2.id`, keeps the disagreeing id pairs and deduplicates records into
  cases by normalised query and rows.
- Input: a run root and the `match` output folders.
- Output: `records.jsonl`, `cases.csv`, `case-pairs.csv`, `failures.csv`, `summary.json`.
- Command: `python -m sdat cases --run-root <run root> --match-root <dir> --out <dir> --run-label <label>`.
  Merge across lanes: `python -m sdat cases-merge --in <dir> --out <dir>/merged`.
  Unit check: `python -m sdat cases-unit`. Launchers: `cases/q2.ps1`, `cases/start-q2-lanes.ps1`.

### pairs: pair evaluator

- Purpose: evaluates geometry pairs from the seed dumps with the TAVS properties (R1 to R12 and
  crashes) and with the pair-level parts of rules A and B.
- Input: a run root, or a CSV pair list (`seed,table,id_a,id_b`).
- Output: `pairs.csv`, `evals.jsonl`, `violations.jsonl`, per-seed files and a report.
- Command: `python -m sdat pairs {eval,replay,report} --out <dir> [--run-root <run root>] [--pairs <list.csv>]`.
  Launchers: `pairs/pairs.ps1`, `pairs/start-pairs-lanes.ps1`, `pairs/stop-pairs-lanes.ps1`.

### ledger: defect rules and their validation

- Purpose: `ledger-sets` builds the validation inputs: known positive sets per rule and 100
  same-form negatives per rule, drawn with a fixed seed. `ledger-validate` runs every rule on
  every input in both argument orders and reports the confusion table.
- Input: TAVS findings, pair-sweep output and Spatter dumps (for `ledger-sets`);
  `<out>/inputs/known.jsonl` and `<out>/inputs/negatives.jsonl` (for `ledger-validate`).
- Output: `results-<shard>.jsonl`, `reruns.jsonl`, `confusion.csv`, `summary.json`.
- Command: `python -m sdat ledger-sets --out <dir>`;
  `python -m sdat ledger-validate {smoke,run,finish,report,recheck} --out <dir>`.
  Launcher: `ledger/run-validation.ps1`.

### corpus: input corpora and form features

- Purpose: collects the inputs of both tools into SQLite corpora. `corpus-build-e3` stores the
  pairs of a TAVS campaign and regenerates each from its seed. `corpus-build-spatter` stores the
  row pairs of the Spatter dumps. `corpus-features` adds per-geometry form features.
  `corpus-parse-check` and `corpus-summary` check and count them.
- Input and output: fixed folders under `SCC_DATA_DIR` (see `corpus/common.py`). These scripts
  take no arguments.
- Command: `python -m sdat corpus-build-e3` (and the other four). Launchers: `corpus/run_step.ps1 -Step <name>`, `corpus/chain.ps1`.

### reach: do the inputs reach each class?

- Purpose: filters each corpus input by the form a class needs, then runs the ledger rules on
  the distinct inputs. No oracle runs here.
- Input: the corpora and `features.sqlite`, plus the validation inputs.
- Output: queue files, `reach.csv`, `multi_rule.csv`, `per_input.jsonl`, `report.json`.
- Command: `python -m sdat reach {plan-spatter,plan-known,plan-e3-pre,plan-e3,prep,run,report} --out <dir>`.
  Launcher: `reach/launch.ps1`.

### sees: do the oracles flag the inputs of each class?

- Purpose: draws inputs per class from the reach output, prepares exact and repaired forms,
  runs oracle 1 (the TAVS properties) and attributes every flag to a class.
- Input: the reach output folder.
- Output: `draw/`, `chunks/`, `attribution/` and `measures/` under `--out`.
- Command: `python -m sdat sees {draw,plan,prepare,oracle1,attribute,measures} ...`.
  Launchers: `sees/launch-draw.ps1`, `sees/run-sees.ps1`, `sees/run-lane.ps1`.
- Note: oracles 2 to 4 and the own-pair definition come from a separate Spatter-based harness
  that is not included. Set `SCC_SWAP_DIR` to it for the full pipeline.

### attrib: attribution of fresh-run findings

- Purpose: turns every finding of fresh runs into a flag with candidate inputs, runs the ledger
  rules on the candidates, and reports which rule explains each flag. Unmatched flags are
  grouped, not classified.
- Helpers: `attrib-validity` (pair list with `ST_IsValid` recomputed) and `attrib-extract` (the
  disagreeing row pairs of every Spatter discrepancy record).
- Input: TAVS campaign lanes, Spatter seed folders and pair-sweep output.
- Output: `plan.sqlite`, `results/`, `attribution.csv`, `measures.json`, `measures.csv`.
- Command: `python -m sdat attrib {plan,plan-check,run,report,measures} [--q2 <dir>] [--work <dir>]`.
  Launchers: `attrib/attrib-shard.ps1`, `attrib/cell2-lane.ps1`.

### q2post: checks after attribution

- Purpose: three checks on finished attribution data: the kinds of rule errors for rule B, the
  reach of the dumped tables for B, O2 and N2, and a replay of selected unmatched flags on a GEOS
  main build.
- Command: `python -m sdat q2post {plan,b-errors,reach,replay,report} --out <dir>`. Launcher: `q2post/run.ps1`.

### fixreplay: before and after a fix

- Purpose: replays triggering inputs on PostGIS images whose GEOS was built at a fix commit and
  at its parent. It verifies the GEOS build of each image before and after use, then runs the
  ledger rules in a runner container (`fixreplay-eval`).
- Input: the drawn items of `sees`, or a list from `fixreplay-inputs`.
- Output: `EXPECTATION.txt`, `inputs.jsonl`, `raw/`, `targets.json`, `results.csv`,
  `details.jsonl`, `summary.md`.
- Command: `python -m sdat fixreplay {run,report} --out <dir> [--inputs <file>]`. Launcher: `fixreplay/launch.ps1`.
- Note: `fixreplay` checks `ledger/SHA256SUMS` against the ledger files before it runs.
  Regenerate that list after a change to the ledger.

### e3-measures: detection times of a TAVS campaign

- Purpose: per-lane detection times and throughput of a finished TAVS campaign. Its SQLite files
  are opened read-only.
- Command: `python -m sdat e3-measures [EXPERIMENT_DIR]`. Output: `e3/e3_lane_measures.csv`.

## How the components chain

1. A Spatter run gives seed folders. `match` gives each record a verdict.
2. `cases` takes the records that no rule matched and extracts their disagreeing pairs.
   `pairs` evaluates those pairs, or all pairs of the dumps, with the TAVS properties.
3. `ledger-sets` builds validation inputs from these outputs. `ledger-validate` checks the rules.
4. `corpus-*` collects the inputs of both tools. `reach` finds which inputs reach each class.
   `sees` checks whether the oracles flag them.
5. On fresh runs, `attrib-validity`, `attrib-extract` and `pairs` prepare the flags, `attrib`
   attributes them and `q2post` checks the result.
6. `fixreplay-inputs` and `fixreplay` replay the triggering inputs before and after a fix.

## Requirements

- Python 3.14 with the packages in `requirements.txt` (`pip install -r requirements.txt`).
  The pins come from `match/Dockerfile`.
- The Spatial consistency tester, version 1.0.0 (package `tavs`, not included), found through `SCC_X_DIR` or `SCC_X`.
- PowerShell 7 for the launchers.
- Docker with Compose. Build the runner image once with `docker build -t scc-match-runner match`.
- PostGIS images. `pinned` is `postgis/postgis` (PostgreSQL 18.6, PostGIS 3.6.4, GEOS 3.14.1)
  pinned by digest in the compose files. The `before` and `fix` images (`tavs-geos:*`) are
  PostGIS images with GEOS rebuilt at the named commits. They are built locally and are not
  included.

Environment variables used by the code and launchers:

| Variable | Meaning |
|---|---|
| `SCC_X_DIR`, `SCC_X` | folder that holds the `tavs` package (host, container) |
| `SCC_DATA_DIR` | root of the data folders that host commands read and write (default `./data`) |
| `SCC_RUN_ROOT`, `SCC_OUT_DIR` | run root and output folder mounted by the compose files |
| `SCC_PYTHON` | Python interpreter for host steps in the launchers (default `python`) |
| `SCC_SWAP_DIR` | external harness for oracles 2 to 4 of `sees` |
| `SCC_PINNED_HOST`, `SCC_BEFORE_HOST`, `SCC_FIX_HOST`, `PGPASSWORD` | database servers |

Some host commands read fixed sub-folders of `SCC_DATA_DIR`. Their names are set at the top of
`corpus/common.py`, `ledger/scc_ledger/sets.py`, `reach/reach.py`, `attrib/attrib.py`,
`q2post/q2post.py` and `fixreplay/fixreplay.py`.

## Repository layout

```
sdat/        dispatcher (python -m sdat)
match/       scc_match: matching rules A and B, controls, seed folder reader
cases/       scc_q2: case extractor and cross-lane merge
pairs/       scc_pairs: pair evaluator
ledger/      scc_ledger: defect rules, SQL helpers, validation
corpus/      input corpora and form features
reach/       reach scan
sees/        oracle flags per class
attrib/      attribution of fresh-run findings and its helpers
q2post/      checks after attribution
fixreplay/   replay before and after a fix
e3/          detection times of a TAVS campaign
```

## Authors

Alexandre Zatti, Arthur Antonio Bertoglio, Davi Augusto Marangoni Mocva, Samuel da Silva Feitosa.

## Licence

MIT. See `LICENSE`.

AI disclosure: the authors designed, coded, ran and documented this software with the assistance of AI tools and are responsible for the content.
