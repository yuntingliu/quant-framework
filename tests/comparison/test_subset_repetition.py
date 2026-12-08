"""Tests for task subsets, split/category filtering, repetitions, interleaving, and paired blocks."""
from __future__ import annotations

import json

from apps.api.services.comparison import ComparisonRunner, Config, TaskLoader


def test_subset_and_category_selection():
    loader = TaskLoader()
    tasks = loader.load_subset(["data-coverage-gap-scope"])
    assert [task.task_id for task in tasks] == ["data-coverage-gap-scope"]

    by_cat = loader.load_subset(category="result_audit")
    assert len(by_cat) >= 1 and all(t.category == "result_audit" for t in by_cat)

    runner = ComparisonRunner(loader)
    results = runner.run([Config.A], task_subset=["data-coverage-gap-scope"], repetitions=2, use_doubles=True)
    assert len(results) == 2
    assert {rec.task_id for rec in results} == {"data-coverage-gap-scope"}
    assert {rec.reproducibility["repetition_index"] for rec in results} == {0, 1}


def test_unknown_subset_ids_produce_no_trials():
    runner = ComparisonRunner()
    assert runner.run([Config.A, Config.B], task_subset=["does_not_exist"], use_doubles=True) == []


def test_trial_count_and_seeded_interleave_replay():
    def order(seed):
        runner = ComparisonRunner()
        records = runner.run([Config.A, Config.B], repetitions=2, seed=seed, use_doubles=True)
        return [(rec.config.value, rec.task_id) for rec in records], records

    first, records = order(7)
    second, _ = order(7)
    other, _ = order(8)
    assert first == second
    assert first != other
    assert all(rec.reproducibility["interleave_seed"] == 7 for rec in records)


def test_paired_interleaving_keeps_abc_blocks_together():
    runner = ComparisonRunner()
    records = runner.run(
        [Config.A, Config.B, Config.C],
        task_subset=["data-coverage-gap-scope", "factor-rank-ic-evidence"],
        repetitions=2,
        interleave=True,
        paired=True,
        seed=99,
        use_doubles=True,
    )
    assert len(records) == 12
    for idx in range(0, 12, 3):
        block = records[idx:idx + 3]
        assert len({r.task_id for r in block}) == 1
        assert len({r.reproducibility["repetition_index"] for r in block}) == 1
        assert {r.config for r in block} == {Config.A, Config.B, Config.C}


def test_no_interleaving_keeps_declared_order():
    runner = ComparisonRunner()
    records = runner.run([Config.A, Config.B], repetitions=1, interleave=False, use_doubles=True)
    expected = [(cfg.value, task.task_id) for cfg in [Config.A, Config.B] for task in runner.loader.load_subset()]
    assert [(rec.config.value, rec.task_id) for rec in records] == expected
    assert all(rec.reproducibility["interleave_seed"] is None for rec in records)


def test_manifest_loader_reads_tasks_and_never_loads_reference(tmp_path):
    task_dir = tmp_path / "tasks" / "dev" / "sample-task"
    ref_dir = tmp_path / "reference" / "dev" / "sample-task"
    task_dir.mkdir(parents=True)
    ref_dir.mkdir(parents=True)
    (task_dir / "prompt.md").write_text("Prompt text only.", encoding="utf-8")
    (ref_dir / "expected.json").write_text('{"secret_answer": 42}', encoding="utf-8")
    (task_dir / "task.json").write_text(
        json.dumps(
            {
                "task_id": "sample-task",
                "schema_version": 1,
                "split": "dev",
                "category": "data_diagnostics",
                "difficulty": "easy",
                "title": "Sample",
                "request": {"prompt_file": "prompt.md", "as_of_date": "2025-05-07"},
                "environment": {"profile": "runtime", "fixture": "clean-small", "restore": {"mode": "copy_to_temp"}},
                "allowed_operations": {"commands_allow": ["data.validate"], "commands_deny": ["backtest.run"]},
                "budget": {"max_tool_calls": 10},
                "expected_outcome": "completed",
                "target_artifacts": [],
                "reference": {},
                "pass_conditions": [],
            }
        ),
        encoding="utf-8",
    )

    loader = TaskLoader(benchmark_root=tmp_path)
    loaded = loader.load_subset()
    assert len(loaded) == 1
    assert loaded[0].user_request == "Prompt text only."
    assert "secret_answer" not in str(loaded[0])
