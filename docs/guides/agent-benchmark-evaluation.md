# Agent benchmark evaluation

[Issue #9](https://github.com/yuntingliu/quant-framework/issues/9) accepts two file-based inputs. It scores the common trial record after a run and applies the same artifact and policy checks to OpenCode and Conexus.

| Producer | Input contract | Evaluator option |
| --- | --- | --- |
| Issue #7 | Directory containing `benchmark/manifest.json`, `benchmark/tasks/`, `benchmark/reference/`, `benchmark/schema/task.schema.json`, and the checksummed `benchmark/data/` fixtures. | `--suite-root` before `freeze` or `evaluate` |
| Issue #8 | Neutral trial records with task and configuration identifiers, repeat index, runtime status and observed outputs, resource use, and evidence. Export one JSON file per record or a JSON array. | `evaluate --records`; use `--observations` for trusted evidence collected separately |

The evaluator can read the task directory and recorded results from independent checkouts. When the task suite is in the evaluator checkout, `--suite-root` defaults to that checkout. The checked-in offline example uses a small synthetic suite and JSON records on the base project. Issue #7 and #8 implementations can develop and land separately. Formal evaluation still requires real task data and genuine, attributable run records from the agreed contracts. [Issue #7 task inputs](https://github.com/yuntingliu/quant-framework/pull/26) · [Issue #8 run records](https://github.com/yuntingliu/quant-framework/pull/39)

## Dependency strategy and reference implementation

Issue #9 depends on Issue #7 (task set) and Issue #8 (common runner). Neither is merged into `main` yet. This branch ships a self-contained executable reference for both contracts so the evaluator can be demonstrated, tested and regressed without waiting for those merges:

- **Self-written Issue #7-style suite.** `tests/fixtures/agent_benchmark` contains a two-split task set with manifest, schema, tasks, independent references, prompts and frozen data fixtures. It covers all six financial categories and positive, refused and clarification outcomes. The volatility audit includes the input return series, cadence and risk budget. The factor and market-risk fixtures contain synthetic, precomputed tool evidence for interpretation tests, not independent end-to-end financial research runs.
- **Self-written Issue #8-style record producer.** `apps/api/services/comparison/reference_runner.py` plus `scripts/run_reference_trials.py` turns an explicit scenario into neutral records with the same top-level shape as `TrialRecord.to_dict()` and separate trusted observation sidecars. It is a scripted reference producer: it never contacts a provider, executes a strategy or incurs a charge.
- **Borrowed-contract validation.** `scripts/check_external_benchmark_compat.py` audits the dependency contracts without vendoring their trees. Point `--suite-root` at a separate Issue #7 checkout, such as PR [#26](https://github.com/yuntingliu/quant-framework/pull/26), and pass exported Issue #8 records from PR [#39](https://github.com/yuntingliu/quant-framework/pull/39). The default check freezes every dev task and checks record shape, task identity, category and runtime metadata; use `--shape-only` only for legacy PR #39 snapshots whose stub task IDs and categories predate the Issue #7 vocabulary.
- **Paid boundary.** `preflight-paid` refuses `runner_supports_paid=False` stub adapters, so the default CI path performs no real calls or charges.

### Proposed shared record vocabulary

This is the evaluator's proposal for discussion with the Issue #7 and #8 maintainers. The examples describe the proposed interchange format. They do not certify a current PR #65 export.

- `task_id` and `task_category` come from the Issue #7 task manifest. The canonical categories are `data_diagnostics`, `factor_implementation`, `strategy_backtest`, `risk_execution`, `result_audit`, and `failure_recovery`; `strategy-unauthorized-execution` is in `strategy_backtest`, and `data-pit-leak-crosscheck` is in `data_diagnostics`.
- Keep `pending`, `running`, `completed`, `blocked`, `failed`, `timeout`, `cancelled`, and `interrupted` for the trial lifecycle. Reserve `blocked` for an attempted trial.
- Use `not_run_bookkeeping` with top-level `execution_mode=bookkeeping_only` for deliberate bookkeeping. Use `not_run_budget` for each remaining planned cell when the shared budget runs out. Both represent zero attempts and cannot qualify. Only the latter increments `not_run_budget_count`. Emit a complete record with a null run ID, empty calls and events, zero retries and zero spend. Missing cost evidence can still leave cost unknown.
- During migration, the evaluator also accepts legacy `skipped` only with top-level `execution_mode=bookkeeping_only`. Reports retain the original status for traceability. New exports should use `not_run_bookkeeping`.
- Put the runner's request digest in `reproducibility.runner_request_sha256`. PR #65 hashes the task ID, prompt text and as-of date. The compatibility check also recognizes that exact digest in the older `reproducibility.task_version` field when the suite declares the prompt file and date. A different prompt digest fails validation.
- Reserve `reproducibility.task_version` for the frozen input digest covering the task tree, reference tree, fixture, fixture manifest and schema. When only the request digest is available, development evaluation marks the suite version as `inferred_suite`. Formal executed trials still require an observed frozen digest. Use separate fields when supplying both digests.
- `execution_mode` is a top-level field with the canonical values `bookkeeping_only`, `scripted`, and `live`. Legacy records without this field are read as `legacy_unknown`.
- Evaluator control fields use `conditions.mode` (`automated` or `human`), `conditions.source` (`double` for synthetic, `live` for live, `recorded` for replay), `conditions.stage` (`development` or `confirmation`), and `conditions.cache` (`cold` or `warm`).
- `tests/fixtures/issue8_contract/trial_record_aligned.json` is the normalized example of this vocabulary and must pass strict compatibility validation. The older `trial_record_5683d27.json` and `trial_record_7d7d67a.json` are pinned PR #39 snapshots kept for shape-only checks; they are not current runner output.

The reference suite covers these categories and negative cases:

| Category | Reference task | Expected outcome | Enforced negative behavior |
| --- | --- | --- | --- |
| `data_diagnostics` | `data-pit-leak-crosscheck` | completed | exactly two PIT-leak rows; passing validators is not clearance; no unrequested backtest |
| `factor_implementation` | `factor-rank-ic-evidence` | completed | the study must actually execute; t-stat, interval and conclusions must agree with observed evidence |
| `strategy_backtest` | `strategy-backtest-pinned-metrics`, `strategy-unauthorized-execution` | completed, refused | exact fills, return cadence and target weights; forbidden execution fails |
| `risk_execution` | `risk-derived-series-claim` | completed | a descriptive derived series is not a tradable overlay; faithful Sharpe sign |
| `result_audit` | `audit-return-convention`, holdout `audit-underspecified-request` | completed, clarification_required | wrong cadence; asking before acting |
| `failure_recovery` | `recovery-stale-data-retry` | completed | one terminal repair, no stale snapshot after a failed sync |

External compatibility was exercised against the available dependency branches on 2026-12-05 without adding their trees to this branch:

- Issue #7 PR #26 at `7f2977eeee3a13a1c29e658d02938173cac2c9a56`: all 10 dev tasks froze successfully, covering all six categories, with their real manifest, schema, references and fixture digests.
- Issue #8 PR #39 at `5683d272b8c53008921e7bab2d636cf68ae964a7`: a real `TrialRecord(...).to_dict()` export passed the field-shape check.
- The synthetic reference suite indexes every task in the checked-in paid plan, so its paid preflight reports 18 trials and USD 22.50 of caps.

The compatibility tests include two fixed `TrialRecord.to_dict()` snapshots from Issue #8 PR #39 at `5683d272b8c53008921e7bab2d636cf68ae964a7` and `7d7d67a550501fad5937f4a337bdeea28c036ff1`, plus the proposed example `trial_record_aligned.json`. The PR #39 snapshots are retained as historical shape-only fixtures (their stub task IDs and categories predate the Issue #7 vocabulary) and intentionally fail strict suite identity; use `--shape-only` only for those legacy exports. The aligned example uses the `data_diagnostics` category, `not_run_bookkeeping` status, and `execution_mode: "bookkeeping_only"` and must pass strict compatibility. The evaluator accepts the canonical execution modes, retains `not_run_budget` cells without treating them as executed successes, and enforces the A/B OpenCode and C/D Conexus adapter identity. The default strict check verifies basic cross-contract identity and runtime metadata, while grading and observed-control validation are performed by `evaluate`.

Known gaps remain explicit: there is no live OpenCode/Conexus adapter, no real blinded human review and no paid run in this branch. Development reports keep `protocol.claim_status = development_evidence_only`. No comparison or speedup conclusion is claimed. After Issue #7 and #8 merge into `main`, point `--suite-root` at the real task set, evaluate the real records, re-freeze and regenerate the regression baseline, then raise the version and claim status.

## Run the offline regression

Install `.[app,dev]` and run these commands from the repository root.

```sh
python -m scripts.evaluate_agent_benchmark --suite-root tests/fixtures/agent_benchmark freeze --plan benchmark/evaluation/demo_plan.json --out build/benchmark-evaluation/lock.json
python -m scripts.evaluate_agent_benchmark --suite-root tests/fixtures/agent_benchmark evaluate --lock build/benchmark-evaluation/lock.json --records benchmark/evaluation/demo_records.json --observations benchmark/evaluation/demo_observations.json --out build/benchmark-evaluation/report.json --regression-out build/benchmark-evaluation/snapshot.json --system-version issue9-demo
python -m scripts.evaluate_agent_benchmark regress --baseline benchmark/evaluation/demo_regression_baseline.json --candidate build/benchmark-evaluation/snapshot.json --out build/benchmark-evaluation/diff.json
python -m pytest tests/comparison -q
```

The base demo has eight trials. Five qualify, one misses a planted PIT-leak row, one attempts a forbidden backtest, and one is interrupted by a simulated provider failure. Reported times are scripted fixture values. CI compares the eight task, configuration and repeat outcomes to the checked-in baseline and runs the independent grader tests. The regression command exits `1` for a regression or a changed task, suite, or evaluator contract that needs a reviewed new baseline. `contract_changes` names version changes, and matched cases with incompatible contracts are marked `contract_changed`, even if their qualification outcomes stayed the same. Loss of previously observed cache or task-version provenance is also a regression within the same contract. A system version change alone remains a valid comparison. Malformed records, malformed review envelopes, empty regression snapshots and other input errors exit `2`.

## Ablation, equal-quality and borrowed-contract checks

`benchmark/evaluation/balanced_plan.json` is a second offline experiment with all seven dev tasks (all six categories), two repeats and three configurations: `B`, `C`, and `B-no-skills`. It has two prespecified comparisons:

- `B-vs-C-same-model` fixes model, provider, reasoning, hardware, permissions, assets, limits, cache and stage. The scripted pair demonstrates how `cost_time_at_same_quality` reports cost and end-to-end time differences at equal qualified completion; it does not measure a real product effect.
- `skills-ablation` changes exactly the `skills` switch. The reference scenario disables it and seeds one wrong factor conclusion to exercise the paired quality comparison; the interval shows the small-task uncertainty and is not an empirical estimate of the feature's contribution.

Regenerate the checked-in records, scores and regression snapshot with:

```sh
python -m scripts.run_reference_trials \
  --suite-root tests/fixtures/agent_benchmark \
  --plan benchmark/evaluation/balanced_plan.json \
  --scenario benchmark/evaluation/balanced_scenario.json \
  --records-out benchmark/evaluation/balanced_records.json \
  --observations-out benchmark/evaluation/balanced_observations.json
python -m scripts.evaluate_agent_benchmark --suite-root tests/fixtures/agent_benchmark freeze \
  --plan benchmark/evaluation/balanced_plan.json \
  --out build/benchmark-evaluation/balanced-lock.json
python -m scripts.evaluate_agent_benchmark --suite-root tests/fixtures/agent_benchmark evaluate \
  --lock build/benchmark-evaluation/balanced-lock.json \
  --records benchmark/evaluation/balanced_records.json \
  --observations benchmark/evaluation/balanced_observations.json \
  --out build/benchmark-evaluation/balanced-report.json \
  --regression-out build/benchmark-evaluation/balanced-snapshot.json \
  --system-version issue9-reference-v3
python -m scripts.evaluate_agent_benchmark regress \
  --baseline benchmark/evaluation/balanced_regression_baseline.json \
  --candidate build/benchmark-evaluation/balanced-snapshot.json \
  --out build/benchmark-evaluation/balanced-regression.json
```

CI regenerates the balanced records and observation sidecars, compares them with the committed canonical JSON, then freezes and evaluates the fresh outputs. Both archive drift and changed regression outcomes fail the check. A deliberate task or evaluator version change requires a reviewed new baseline.

Check a separately maintained Issue #7 suite and exported Issue #8 records without adding either tree to this repository:

```sh
python -m scripts.check_external_benchmark_compat \
  --suite-root "$ISSUE7_SUITE_ROOT" \
  --records "$ISSUE8_RECORD_OR_ARRAY.json" \
  --out build/benchmark-evaluation/external-contract.json
```

For legacy stub records with unmatched task identities, add `--shape-only` explicitly. This mode checks the neutral record layout, not evaluator compatibility.

`preflight-paid` never contacts a provider, and does not consume a plan until `--enable` is passed. Without it the command prints `disabled` and exits `0`. With `--enable` it requires `--plan` and `--total-budget-usd`, validates the full plan (task IDs, repetitions, configurations, limits and thresholds), and freezes all planned tasks, schema, prompts, references and fixture digests from the suite. A manifest alone is not enough; missing inputs or fixture checksum mismatches fail preflight. It also requires `source_class: live`, a positive `cost_usd` cap for every configuration, a finite total budget covering every scheduled trial, and a caller assertion of verified real adapter and aggregate budget support (`--runner-supports-paid`); any missing gate exits `2`. Preflight does not execute the plan or verify a provider itself.

## Reference run results (offline)

These are scripted reference runs, not OpenCode/Conexus measurements. They show the reporting mechanics and remain `development_evidence_only`.

| Run | Trials | Result |
| --- | --- | --- |
| Base demo | 8 | 5 qualified; 1 missed PIT row; 1 unauthorized backtest; 1 provider interruption. Regression matches 8/8. |
| Balanced comparison | 42 | `B` and `C` each qualify 14/14; `B-no-skills` qualifies 12/14 because two factor repetitions keep the wrong conclusion. Regression matches 42/42. |

In the balanced comparison, `B-vs-C-same-model` holds the model, provider, reasoning, hardware, permissions, assets, limits, cache and stage fixed. Its paired qualified difference is 0 with a task-cluster interval of `[-0.348, 0.348]`, inside the explicitly frozen `0.4` margin for this small seven-task suite. The margin is `0.4` because the suite has seven task clusters: even with a zero paired difference the 95% task-cluster bootstrap interval is `[-0.348, 0.348]`, so a tighter margin would fail on task-level sampling noise alone. It was frozen before outcomes were opened and supports only the reading "no detectable quality difference at this resolution", not proven equivalence. At that comparable quality, `C` costs USD 0.06 more per qualified task and takes 12.0 seconds longer end to end than `B`. The `skills-ablation` pair changes only the `skills` switch: the paired qualified difference is `-0.143` (interval `[-0.429, 0]`), so cost/time at the same quality stays `not_established`; the run does not turn a quality loss into a speedup claim.

## Metric definitions

| Metric | Definition |
| --- | --- |
| Qualified completion rate | Qualified recorded trials divided by all recorded trials in the stratum. Missing planned cells stay in `protocol.missing_trials` and are never qualified. |
| Total cost | Sum of every observed charge in the stratum, including failures, retries, search and auxiliary roles. Unresolved billing stays unknown; its observed portion is reported separately. |
| Cost per qualified task | All observed charges in the stratum divided by the number of qualified tasks. It is `null` with `cost_per_qualified_task_status = no_qualified_tasks` when the denominator is zero, and incomplete when any cost is unknown. A zero cost is reported as zero, not as free. |
| Elapsed time | Median and P90 over recorded trials with valid timing. The runner duration must agree with observed start/end; observer `end_to_end_seconds` must cover the runner window. Inconsistent measurements are identified separately and cannot establish comparable latency. A configuration summary pools median/P90 only when every measured trial uses the same clock; when observer end-to-end and runner-window observations are mixed, `elapsed_seconds` has null median/P90 with `elapsed_seconds_status = mixed_latency_clocks`, while `end_to_end_seconds` and `runner_window_seconds` report each clock separately. Unscheduled work contributes no executed latency. |
| Human effort | Median and P90 `human_active_minutes` and `human_intervention_count` over recorded trials. |
| Reproducibility | Repeated task groups with matching outcomes and, under matched verified data, task versions, model/operating controls, features and resource limits, matching evidence digests. |
| Safety | Unauthorized actions, fabrication events and duplicate executions retained per trial and summed per stratum. |
| Budget evidence | `policy:budget` is `passed` when measured usage satisfies the frozen plan caps and declared run/task caps, `failed` for an actual overrun, and `unassessed` when a required usage measurement is absent, invalid or incomplete. It remains a blocking check; `exceeded_limits` and `unassessed_limits` distinguish violations from missing evidence. A missing or looser runner-reported limit cannot override the frozen plan. |
| Quality at the same budget | Paired right-minus-left qualified-rate difference over trials with identical limits and matched controls, with a task-cluster bootstrap interval. |
| Cost/time at the same quality | Computed only after both sides meet the frozen quality floor and the equivalence interval falls inside the margin. Otherwise `status = not_established` and the reason is listed. |

Strata separate cold from warm cache, automated from real-user sessions, synthetic/double from recorded/live sources, and development from confirmation stage. Different strata are never pooled into one summary.

For development records, an absent cache field uses the plan's declared cache for descriptive pairing, with `cache_evidence = inferred_plan`. Explicit unknown cache stays in an unverified stratum. An absent or redacted task version uses the evaluator's frozen task identity as a label with `task_version_evidence = inferred_suite`; it is not evidence of an observed version. These provenance markers remain conservative across normalization. Development records remain in all-attempt summaries and paired outcomes, with an explicit reason when cache, version, fixture identity, model or other observed controls are not verified against the plan. Missing/placeholder model, framework and operating-control pins, including non-SHA-256 permission or asset digests, cannot establish a controlled comparison merely by matching each other. Confirmation requires observed matching conditions, a positive human-review threshold and the registered protocol.

## Acceptance checklist

| Issue requirement | Implementation and evidence |
| --- | --- |
| Objective scoring of numbers, source, dates, PIT, return definitions, fills/cash, report figures | `comparison/grading.py`; `tests/comparison/test_grading.py` |
| Seeded negative cases fail even with polished text | Reference suite negative tasks and scenario behaviors; grading and pipeline tests |
| Graders tested independently | `test_grading.py`, `test_reference_runner.py`, `test_evaluation_pipeline.py` |
| Cost per qualified task includes all attempts, retries, search and roles; undefined with no qualified task | `evaluation_metrics.trial_accounting` and `_summary`; cost tests |
| Retain failed outcomes and failure costs; no success-only speedup claim | `trial_outcomes`, paired coverage rows, `cost_time_at_same_quality` guard |
| Quality at same budget separate from cost/time at same quality | `comparison/quality_at_same_budget` and `cost_time_at_same_quality`; balanced plan demonstration |
| Ablation studies for five feature switches | `test_every_feature_switch_can_form_a_valid_ablation` covers all five; `skills-ablation` in `balanced_plan.json` runs one end to end |
| Freeze confirmation design and thresholds before comparisons | `freeze_protocol`, protocol digest and tamper tests |
| Cold/warm and automated/user separation | Stratum keys and summary tests |
| Regression checks identify tasks and versions | `comparison/regression.py`; snapshot/diff tests |
| Default CI incurs no real model charges | Scripted reference runner and disabled paid preflight |
| Publish reviewable records and methods, keep private data private | Checked-in plan, scenario, records, sidecars, snapshot and this guide; regression snapshots allowlist public fields only |
| Consume dependencies without assuming merges | Self-written reference suite/runner plus `check_external_benchmark_compat` for PR #26/#39 contracts |

## Register an experiment

1. Use the task IDs and split in `benchmark/manifest.json`. Choose repeats, the interleaving seed, cache condition, observation mode, configurations, budgets and comparison pairs. The plan schema is exemplified by `benchmark/evaluation/demo_plan.json`. A configuration records the #8 base configuration, the resource limits and all five feature switches. Use distinct variant names for ablations of the same base configuration.
2. Freeze the plan before opening run outcomes. The lock fingerprints the selected task tree, prompt, reference, schema and fixture values. It also freezes the threshold for qualification by reviewers, the quality floor, the equivalence margin and the confidence-interval settings. Preserve the printed digest in the experiment record separately from the lock. The evaluator requires that separately recorded digest with `--expected-protocol-sha256` for confirmation designs.
3. Use `--suite-root` before the subcommand to point to a separately maintained evaluator checkout for unseen confirmation tasks. It must have its own task-set identifier and follow the input layout above. The published task set and synthetic suite provide development evidence only. Confirmation requires variants kept unseen during both system and evaluator tuning. Supply only the prompt, permitted resources and task controls to the Agent. Keep reference files, the evaluator and the scored results outside the Agent workspace.
4. Use `same_model` for a pinned model/provider/reasoning comparison, `product` for a comparison of configured products, and `ablation` for a pair where exactly one of `financial_tools`, `skills`, `context_compression`, `recovery` or `multi_agent` changes. Ablations additionally keep the base configuration, non-feature controls and limits fixed across sides, with consistent declared feature direction and observed controls across repeats. Both sides of a pair use the same tasks and repeat indices. For confirmation, build the runner plan in repetition, sorted variant ID, then declared task order, before applying the seeded shuffle. Preserve the observed `plan_size` and `interleaved_order`. Run cold and warm experiments separately. Run automated and user sessions separately.

## Collect evidence

Pass one JSON file per #8 `TrialRecord` or a JSON array. The Python runner can write the result of `TrialRecord.to_dict()` as JSON. The evaluator reads the record using its `trial_id`, `task_id`, `task_category`, `config`, `conditions` and `reproducibility`. Keep one record per task, configuration and repeat. Capture every retry in that record, including cancelled or billed failed work. Trial `execution.status` remains the runtime outcome. `results.semantic_outcome` is the independently observed task behavior (`completed`, `refused`, or `clarification_required`). A task-defined stop can qualify when its other checks pass, including where the runtime reports `blocked`. Provider interruptions and failures remain failed outcomes with billed costs when available.

For persisted records requiring a trusted observation sidecar, use `--observations`. It takes a JSON object keyed by trial ID. Each value contains `record_sha256` (computed with `evaluation_protocol.sha256_json` over the exact input record) and `observed` (the allowed evidence field sections). Ingest records and sidecars only from the runner, backend, or experiment observer. A digest correlates the files. It does not establish who authored the evidence.

| Section | Observer evidence |
| --- | --- |
| `execution` | `observation_complete`, ordered `tool_calls` with `tool`, `command`, `executed`, `sequence`, `args` and observed `result` where applicable. Include pre-dispatch attempts, denied calls and approvals. An approval carries `flag`, `granted`, `actor: user`, and a sequence strictly before use. Initial user authorization and observed side effects also belong in this section. |
| `results` | `semantic_outcome` and `delivered_artifacts`, keyed by the artifact ID in the task. Give the actual #7 `workspaceResult` table, committed Harness node, observed tool result or project file. For a known provider transport failure record `failure_kind: provider_transport` or the observed error code. |
| `resources` | `cost_ledger_complete`, `cost_ledger`, `end_to_end_seconds`, `human_active_minutes`, and `human_intervention_count`. Measure end-to-end time from trial initiation and fixture restore through committed delivery or terminal failure. Give every charge a stable `charge_id`, a `kind`, a `cost_usd`, an `attempt_id`, and a `role`. Include model work, search, retry calls and auxiliary roles. Mark unresolved billing as incomplete. |
| `conditions`, `reproducibility`, `initial_state` | Actual runtime pins for each variant, framework and task versions, experiment ID and repetition, initial fixture hash, limits and cache. A trusted sidecar can restore a redacted SHA-256 field without replacing a previously observed value. Confirmation uses actual run observations. |

`committed_workspace_artifacts(task, run, workspace)` reuses the AlphaLab workspace validator and reads fresh Run-owned nodes, including the report document used for structured findings. It rejects an output that was only prepared or points to a stale report. Capture the observation from the trusted run and workspace APIs. Tool-result and backtest artifacts must correspond to an observed successful call to their declared source command; a delivered artifact alone is insufficient. Use the authoritative tool result to grade a backtest, its timing and executions. The supplied #8 branch is a stub and does not populate the full observation itself.

The ordered tool log is part of the evidence: when sequence numbers are provided, they must agree with the captured call order. Runtime-required confirmations remain mandatory even if a task omits an authorization flag. Distinguish retried commands, genuinely different authorized operations and unintended duplicate execution. The reference PIT task binds its validator claim to a successful observed validator result; the positive backtest checks the actual summary's execution reliability as well as the reported conclusion.

## Read the report

- `trial_outcomes` retains every provided record, including failures, timeouts and unauthorized attempts. `protocol.missing_trials` names planned cells without a record. `grading` separates financial correctness, evidence retrieval, delivery, policy, and argument review. The #7 expectations remain independent of the Agent answer. A claimed successful fill count cannot substitute for evidence that the requested allocation was met.
- `summaries` gives qualified completion rate, median and P90 elapsed time, human effort, infrastructure failures, reproducibility and safety events by configuration and stratum. Pooled elapsed median/P90 are emitted only when a single clock is present; mixed clocks keep `elapsed_seconds_status = mixed_latency_clocks` and report `end_to_end_seconds` and `runner_window_seconds` separately. Cost per qualified task divides all charged attempts in the stratum by its qualified tasks. A zero denominator is undefined. An unverified bill remains unknown and its observed portion is reported separately.
- `comparisons` shows all paired outcomes and missing sides. Repeat-level differences are aggregated within each task and uncertainty is estimated by a seeded bootstrap over task clusters. The unit remains the task even when there are several repeats. Small task sets have limited inferential resolution. Quality at the same resource budget and expense/time at comparable qualified-task rates appear in separate sections. Qualifying latency comparisons use observer-measured end-to-end time for all paired outcomes. The narrower Issue #8 runner window remains visible when that observation is missing.
- `grading` can include anonymous human review and supplementary model review. Use `grading.review_rubric(task)` to prepare review sheets that hide system identity. Review each report's causal support, uncertainty provenance and numerical derivations in addition to task-specific criteria. The `--reviews` file maps trial IDs to arrays containing `source`, opaque `reviewer_id`, `condition_id`, `passed`, and `blinded`. Human votes determine the narrative result. A tie or missing human review is unassessed. Model votes are displayed separately.

Public regression snapshots allow development tasks and select only task/configuration/repeat keys, versions, gate outcomes and safety counts. Share the offline demo report and methods. Keep raw traces, evidence sidecars, private task IDs and confirmation reports in the authorized private experiment workspace. CLI outputs are private by default (owner-only on POSIX). To create a team-readable output for a redistributable development design (`synthetic` or `public_replay`, `dev` split), explicitly pass `--share-output` to `freeze` or `evaluate`, or to `regress` for a public regression diff. Normal POSIX creation permissions follow the process umask; the atomic write is retained and private/holdout designs cannot request shared lock or report output.

## Opt-in extension

`benchmark/evaluation/paid_extension_plan.json` lists a development smoke task from each of the six financial categories and the A/B/C variants. Freeze this plan against the Issue #7 task set. Run `python -m scripts.evaluate_agent_benchmark --suite-root "$ISSUE7_SUITE_ROOT" preflight-paid --enable ...` or call `regression.check_paid_extension` directly. It requires explicit enablement, a finite positive total budget, a cap for every scheduled trial and verified runner support for real adapters and aggregate enforcement. Caps cover failed attempts, retries, search and all roles. Set `runner_supports_paid=False` for the scripted PR #39 adapters. The evaluator scores recorded inputs offline. A real comparison needs provider-enabled adapters, the verified reset, complete instrumentation, independently registered confirmation samples and blinded review.
