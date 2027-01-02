# Codatiel benchmark specification — `codatiel-benchmark-v2.1`

Status: Phase 3 corrected benchmark (v2.1 follow-up corrections; v2.0 standardised results preserved and separately identifiable). Existing Phase 1/2 artifacts (`qwen4-01/`,
`inkling-01/`, `qwen4-phase2/`) are preserved as historical diagnostic results
and are **not directly comparable** to v2 scores without the qualification
notes in the Phase 3 report.

The benchmark asks what a model contributes to Codatiel review usefulness. A
poor score on a correctly functioning harness is a valid result. Model recall
is measured separately from harness/infrastructure correctness.

## 1. Corpus and ground truth

- Corpus manifest: `regression-suite/manifest.json` (12 cases: 10 positive
  finding cases with 13 expected historical findings; 2 genuine silence
  controls).
- Each case pins exact `base_sha..head_sha` in local clones under
  `semdup-08/devstate/clones/<owner>__<repo>`.
- Expected finding labels, historical GPT findings, fix discussion and
  regression tests remain hidden from every model-facing prompt.
- Historical expected findings are not assumed exhaustive. Unmatched model
  findings are classified as `unresolved`, never automatically as false
  positives, until a recorded adjudication assigns `valid_novel`, `incorrect`
  or `duplicate`.

## 2. Benchmark versioning and preserved baselines

- New corrected benchmark version: **`codatiel-benchmark-v2.1`** (v2.0 remains recorded in preserved Phase 3 standardised results)
  (`BENCHMARK_VERSION` in `codatiel_i2/benchmark/__init__.py`).
- Canonical Phase 1/2 baseline (`canonical-service-0.1`, `canonical-minimal-0.1`,
  `qwen4-01`, `inkling-01`, `qwen4-phase2`) is retained unchanged. Its local
  model completion/recall figures were affected by the H1/H2 harness defects
  documented in the Phase 2 report and must not be presented as directly
  comparable to v2 records.
- Every run record includes `benchmark_version`, track, profile, model
  metadata (checkpoint, quantization, engine, reasoning setting, sampling,
  seed), prompt version, configuration, prompt/generated/reasoning tokens,
  wall time, raw run/artifact paths, outcome/error class and score.
- Two configuration categories are kept separate:
  - **Standardised:** common task semantics, evidence access, scoring and
    declared resource budgets. Defaults below.
  - **Model-optimised:** resource-budget, prompt or orchestration overrides
    beyond the frozen standardised config. Permitted, but must be recorded under
    this profile and never merged into standardised results. Model-native
    runtime settings (`reasoning_effort`, `sampling`, `seed`, `extra_body`,
    transport field mapping, endpoint) are recorded per-model in metadata and
    allowed in standardised runs; they do not change task semantics, evidence
    access, prompt versions, scoring or declared resource budgets.

### Standardised defaults (v2.0)

| Track | Invocation | Investigation budget | Output / context | Finalization |
|---|---|---|---|---|
| A `autonomous` | corrected service harness with source tools | 11 requested turns and 40 requested tool calls; `enable_final=True` reserves 1 turn + 1 tool, leaving **10 investigation turns / 39 investigation tool calls** + 1 tools-disabled finalization generation | `max_tokens=8192` per request; finalization evidence budget `160,000` chars (deterministic retention metadata) | explicit budget prompt; reserved final generation receives original task + tool history + actual evidence content |
| B `focused` | single pass, no tools | deterministic focused evidence pack; no model tool navigation | `max_tokens=8192`; `120,000` char evidence budget; diff context 25 lines | natural single-pass final JSON |
| C `verification` | single pass, no tools | deterministic focused evidence pack + candidate list | `max_tokens=8192`; `120,000` char evidence budget | model returns confirm/reject decisions for every candidate |

These are versioned defaults, not immutable production requirements. Old
Phase 1/2 limits (10 turns, 40 tools, 8192 tokens) are not fixed constraints;
they are retained where useful for continuity and explicitly versioned here.
Local qualification uses fixed `seed=42` where supported (gufo supports seed),
temperature 1.0, and `reasoning_effort=off` for the Qwen4 standardised result;
the same parameters are recorded in every result record.

## 3. Tracks (independently executable, shared corpus/scoring)

### Track A — autonomous review
The model receives repository access, PR/change information and the seven
canonical source tools through the corrected service harness. Measures
end-to-end exploration, recognition, validation, termination and finalization
including forced finalization when investigation budget is exhausted.
Corrected harness guarantees:
- one coherent asyncio event loop per review (investigation, delegation,
  retries and finalization), generic to prebuilt adapters;
- finalization is tools-disabled and receives actual bounded evidence plus
  chronological tool-call history and original task;
- finalization exceptions are surfaced (never swallowed) and all requests are
  recorded in usage/accounting;
- explicit outcome/error classification and explicit investigation budget
  guidance in the task.

### Track B — focused review
No tools. The harness deterministically selects and supplies actual diff,
surrounding source context, directly referenced local dependencies, changed
and applicable tests, and changed/referenced contracts/docs. Selection is
derived solely from BASE..HEAD structure and repository search; it does not use
expected finding labels/locations and does **not** concatenate all changed HEAD
files.
Measures independent defect recognition with reduced navigation burden.

### Track C — finding verification
No tools. Supplies the focused evidence pack plus candidate findings
(genuine findings and plausible incorrect candidates), with ground-truth
labels stripped from the prompt. Model must confirm or reject each candidate.
This is explicitly not independent discovery; it measures discrimination,
technical reasoning and susceptibility to false assertions.

Candidate set version: `verification-candidates-v2.0` at
`benchmark-v2/candidates/verification-candidates-v2.0.json` (genuine candidates
from expected findings plus incorrect mislocated/out-of-scope/distractor
candidates; labels stored only for evaluation).

## 4. Scoring

### 4.1 Expected findings
- **Strict historical recall** (continuity): same repo-relative path and line
  ranges within ±5 lines; one-to-one greedy assignment.
- **Issue-level recall** (separately reported): same path and either
  (a) semantic token overlap ≥ 0.55 between expected title/verdict/notes and
  finding title/claim/detector words, or (b) line proximity within ±20 lines
  plus token overlap ≥ 0.20; one-to-one assignment so one finding cannot satisfy
  two expected issues. Semantic overlap is mandatory: a strict ±5-line location
  match without semantic overlap does **not** count as an issue-level match.
  v2.1 tightens the earlier v2.0 heuristic after audit found unrelated same-path
  findings could be over-credited.
- Both numerator/denominator are reported; controls have no expected findings
  and instead score silence correctness.

### 4.2 Finding adjudication
Each emitted finding is classified as one of:
`expected`, `valid_novel`, `duplicate`, `incorrect`, `unresolved`.
- matched expected findings = `expected`;
- repeat match to an already-matched expected or duplicate emitted finding =
  `duplicate`;
- unmatched findings with an adjudication entry = adjudicated status;
- unmatched without adjudication = `unresolved` (never an automatic false
  positive).
Adjudications live in `benchmark-v2/adjudications.json` with rationale and
first-seen runs. **Adjudicated precision** =
`(expected + valid_novel) / (expected + valid_novel + incorrect)`; undefined
(`null`) when no adjudicated positive/negative denominator exists.
Novel valid findings, duplicates, incorrect and unresolved counts are reported
separately.

### 4.3 Required observability
Each run records: completed/not, natural vs forced completion, review status,
strict/issue recall, adjudication counts, silence-control correctness, relevant
evidence coverage, tool calls/repeated exploration signals, prompt/generated/
reasoning tokens, wall time, finish reasons, provider termination,
infrastructure failures, parse errors, outcome/error class, prompt version,
model checkpoint/quantization/engine/sampling/reasoning/seed and configuration.
Scorecards report run-to-run variability when repeats exist (min/max/mean/
stdev and raw values).

### Outcomes and error classes
`outcome_class` distinguishes:
- `complete` (valid finding/silence completion),
- `inconclusive` (valid final inconclusive disposition),
- `investigation_budget_exhausted`,
- `output_length_exhausted`,
- `invalid_output`,
- `incomplete_no_tool_use`,
- `budget_ceiling`,
- `infrastructure_error`.
`error_class` is the corresponding machine-readable error category (null on
success). Finalization failures are `failed` / stage `finalization_error` /
`infrastructure_error` and are never collapsed into budget exhaustion.

## 5. Follow-up v2.1 notes

- Model JSON parser accepts **only** unescaped control characters inside JSON
  strings as a disclosed `lenient_control_chars` transformation (strict JSON is
  tried first; structural, quote, schema or truncation errors remain invalid).
- v2.1 review lifecycle closes adapter clients explicitly on the review loop and
  cancels/drains dangling tasks before loop close; finalization accounting now
  also records reported reasoning tokens through chat-completions provenance.
- Versioned adjudication records (e.g. `benchmark-v2/adjudications-v1.1-qwen38.json`)
  are applied by `rescore` to copies; original standardised model outputs are
  never modified.
- v2.0 standardised results (`qwen4-standardised`, `qwen38-standardised`) are
  preserved. Issue-level scoring changes require separate adjudicated rescoring
  (e.g. `qwen38-adjudicated`), not silent overwrite.

## 6. Frozen v2.1 artifacts and reusable entry point

- Frozen machine-readable contract: `benchmark/v2.1/standardised.json`
  (benchmark/scoring versions, standardised configs, prompt versions, parser
  policy, scoring tolerances, adjudication policy, reliability metric names).
  A test (`tests/test_benchmark_v2.py`) asserts this frozen JSON matches code
  constants and standardised config.
- Reusable entry point: `python benchmark/run_model_benchmark.py --model-name ...
  --model ... --base-url ... --out ...` runs focused, verification and
  autonomous tracks sequentially and writes `combined-summary.json` and
  per-track outputs. Corpus paths can be flags or
  `CODATIEL_BENCHMARK_{MANIFEST,CLONES,CANDIDATES,ADJUDICATIONS}` env vars.
- Truncated or pre-truncated context sections are marked `truncated` and excluded
  from expected-location evidence-coverage credit. Verification responses that
  omit a candidate decision, supply an invalid verdict, or omit a verdict are
  `invalid_output`/incomplete, not completed runs.
- Reliability metrics explicitly expose `parser_repaired_count`,
  `parser_repaired_cases`, `parser_repair_rate`, `invalid_output_count` and
  `infrastructure_failures`; parser repairs are never silent.
- Historical v2.0 outputs are reconciled separately by versioned adjudication/
  scoring records; original files are retained and not overwritten.

## 7. Commands

Run from `/data/coding/codatiel-i2/repo` with
`/data/coding/codatiel-i2/.venv/bin/python`. Model spec shown is Qwen4 on the
local endpoint; substitute endpoint/model for another candidate.

```bash
# Track A — autonomous, all 12 cases, standardised
python -m codatiel_i2.benchmark.cli run --track autonomous \
  --manifest /data/coding/codatiel-i2/regression-suite/manifest.json \
  --clones /data/coding/codatiel-i2/semdup-08/devstate/clones --all-cases \
  --model-name qwen4 --model Qwen4-35B-A3B --base-url http://192.168.2.216:8745/v1 \
  --checkpoint Qwen4-35B-A3B --quantization UD-Q4_K_XL --engine "gufo 0.46.0" \
  --reasoning-effort off --sampling '{"temperature":1.0}' --seed 42 \
  --adjudications /data/coding/codatiel-i2/benchmark-v2/adjudications.json \
  --out /data/coding/codatiel-i2/benchmark-v2/results/qwen4-standardised/autonomous

# Track B — focused review, all 12 cases
python -m codatiel_i2.benchmark.cli run --track focused \
  --manifest /data/coding/codatiel-i2/regression-suite/manifest.json \
  --clones /data/coding/codatiel-i2/semdup-08/devstate/clones --all-cases \
  --model-name qwen4 --model Qwen4-35B-A3B --base-url http://192.168.2.216:8745/v1 \
  --checkpoint Qwen4-35B-A3B --quantization UD-Q4_K_XL --engine "gufo 0.46.0" \
  --reasoning-effort off --sampling '{"temperature":1.0}' --seed 42 \
  --adjudications /data/coding/codatiel-i2/benchmark-v2/adjudications.json \
  --out /data/coding/codatiel-i2/benchmark-v2/results/qwen4-standardised/focused

# Track C — finding verification, all 12 cases
python -m codatiel_i2.benchmark.cli run --track verification \
  --manifest /data/coding/codatiel-i2/regression-suite/manifest.json \
  --clones /data/coding/codatiel-i2/semdup-08/devstate/clones --all-cases \
  --model-name qwen4 --model Qwen4-35B-A3B --base-url http://192.168.2.216:8745/v1 \
  --checkpoint Qwen4-35B-A3B --quantization UD-Q4_K_XL --engine "gufo 0.46.0" \
  --reasoning-effort off --sampling '{"temperature":1.0}' --seed 42 \
  --candidate-set /data/coding/codatiel-i2/benchmark-v2/candidates/verification-candidates-v2.0.json \
  --out /data/coding/codatiel-i2/benchmark-v2/results/qwen4-standardised/verification

# Repeats/variability: add --case <id> and --repeats N
# Frontier/OpenAI-compatible Chat Completions models: add
#   --max-tokens-field max_completion_tokens --api-key-env OPENAI_API_KEY
#   --extra-body '{"store":false}' and use --base-url https://api.openai.com/v1
# Rescore saved autonomous/focused results after adjudication updates:
python -m codatiel_i2.benchmark.cli rescore \
  --results <out>/results.jsonl \
  --manifest /data/coding/codatiel-i2/regression-suite/manifest.json \
  --adjudications /data/coding/codatiel-i2/benchmark-v2/adjudications.json \
  --out <new-adjudicated-output-dir>
```

Artifacts per run directory: `results.jsonl` (raw run records + parsed
findings/decisions + score), `summary.json`, `scorecard.md`; per-case focused/
verification prompt/response/context-manifest under `artifacts/`; autonomous
runs retain full service run artifacts including `finalization.json` and
`model_output.json`.

## 8. Historical baseline calibration (no new frontier spend)
Preserved production/fresh baseline outputs in
`regression-suite/benchmarks/baselines.json` scored under the v2 scoring
rules: Terra `gpt-6.1-terra` = 13/13 strict, 13/13 issue-level, both silence
controls correct; Luna `gpt-6-luna` = 1/13 strict, 2/13 issue-level, both
silence controls correct. No new frontier inference credits were spent for
Phase 3; tracks B/C were not live-calibrated against frontier models.
