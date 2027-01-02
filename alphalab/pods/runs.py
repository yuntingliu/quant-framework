"""Run user-built funds in the background, one at a time.

Runs live in memory. They are cheap to repeat and hold nothing that needs keeping.
"""

from __future__ import annotations

import logging
from collections import OrderedDict
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from threading import Condition
from typing import Any
from uuid import uuid4

from alphalab.strategy.repository import StrategyRepository

from .custom import FundError, Member, build_fund, find_members

KEPT = 20
FINISHED = frozenset({"succeeded", "failed"})
LOGGER = logging.getLogger(__name__)


class FundRuns:
    def __init__(self, runner: Callable[..., dict[str, Any]] = build_fund) -> None:
        self._runner = runner
        self._runs: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._change = Condition()
        self._executor = ThreadPoolExecutor(1, thread_name_prefix="fund-run")

    def submit(self, members: Sequence[Member], start: str, end: str) -> dict[str, Any]:
        """Queue a run, or return the one already answering the same question."""

        question = (tuple((m.id, m.name, m.source, repr(sorted(m.settings.items())))
                          for m in members), start, end)
        with self._change:
            for run in self._runs.values():
                if run["question"] == question and run["status"] != "failed":
                    return self._public(run)
            run = {"id": uuid4().hex, "question": question, "status": "queued", "done": 0,
                   "total": len(members), "error": None, "result": None}
            self._runs[run["id"]] = run
            for old in [key for key, item in self._runs.items() if item["status"] in FINISHED]:
                if len(self._runs) <= KEPT:
                    break
                del self._runs[old]
            answer = self._public(run)
        self._executor.submit(self._work, run, members, start, end)
        return answer

    def get(self, run_id: str, wait: float = 0.0) -> dict[str, Any] | None:
        """The run now, or up to ``wait`` seconds later if it finishes in that time."""

        with self._change:
            run = self._runs.get(run_id)
            if run is None:
                return None
            self._change.wait_for(lambda: run["status"] in FINISHED, timeout=max(0.0, wait))
            return self._public(run)

    def _set(self, run: dict[str, Any], **values: Any) -> None:
        with self._change:
            run.update(values)
            self._change.notify_all()

    def _work(self, run: dict[str, Any], members: Sequence[Member], start: str, end: str) -> None:
        self._set(run, status="running")
        try:
            result = self._runner(members, start, end,
                                  progress=lambda done, _total: self._set(run, done=done))
        except FundError as exc:
            self._set(run, status="failed", error=str(exc))
        except Exception:
            LOGGER.exception("fund run failed")
            self._set(run, status="failed",
                      error="The fund could not be built. The server log has the details.")
        else:
            self._set(run, status="succeeded", result=result)

    @staticmethod
    def _public(run: dict[str, Any]) -> dict[str, Any]:
        return {key: value for key, value in run.items() if key != "question"}


RUNS = FundRuns()


def submit(ids: Sequence[str], start: str, end: str) -> dict[str, Any]:
    repository = StrategyRepository()
    try:
        members = find_members(repository, ids)
    finally:
        repository.close()
    return RUNS.submit(members, start, end)


__all__ = ["FundRuns", "RUNS", "submit"]
