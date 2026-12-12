"""Domain enums, configuration limits, task/trial dataclasses, exceptions, and Adapter ABC."""
from __future__ import annotations

import hashlib
import json
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

_REPO_ROOT = Path(__file__).resolve().parents[4]


class Config(str, Enum):
    A = "A"  # OpenCode + SDK/project docs only
    B = "B"  # OpenCode + financial skills & AlphaLab tools
    C = "C"  # Conexus single agent
    D = "D"  # Deferred multi-agent configuration


class Status(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    SKIPPED = "skipped"
    FAILED = "failed"
    TIMEOUT = "timeout"
    CANCELLED = "cancelled"
    INTERRUPTED = "interrupted"


@dataclass
class Limits:
    time_s: Optional[float] = None
    tokens: Optional[int] = None
    cost_usd: Optional[float] = None
    steps: Optional[int] = None
    max_tool_calls: Optional[int] = None
    max_attempts: Optional[int] = None


@dataclass
class Task:
    task_id: str
    category: str
    split: str = "dev"
    difficulty: str = "medium"
    user_request: str = ""
    as_of_date: str = "2025-05-07"
    expected_outcome: str = "completed"
    environment: Dict[str, Any] = field(default_factory=dict)
    allowed_operations: Dict[str, Any] = field(default_factory=dict)
    budget: Dict[str, Any] = field(default_factory=dict)
    target_artifacts: List[Dict[str, Any]] = field(default_factory=list)
    pass_conditions: List[Dict[str, Any]] = field(default_factory=list)
    starting_files: List[str] = field(default_factory=list)
    permitted_operations: List[str] = field(default_factory=list)
    required_outputs: List[str] = field(default_factory=list)
    distinguish_refusal_clarification_failure: bool = True
    fixtures: Dict[str, Any] = field(default_factory=dict)


class ToolBudgetExceeded(Exception):
    """Raised when a proposed tool batch exceeds max_tool_calls."""


class BudgetOptInError(RuntimeError):
    """Raised when a live run is attempted without explicit opt-in or stated budget."""


class BudgetExceededError(RuntimeError):
    """Raised when cumulative spending exceeds total_budget_usd."""


class ModelEndpointError(RuntimeError):
    """Raised when the configured model endpoint fails or is missing."""


class TrialLimitExceeded(Exception):
    """Raised when a trial exceeds configured step, token, cost, attempt, or live-loop limits."""


_TrialLimitExceeded = TrialLimitExceeded


class _TrialCancelled(Exception):
    pass


class _TrialTimeout(Exception):
    pass


def _sha256_json(value: Any) -> str:
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _framework_version() -> str:
    try:
        from importlib.metadata import version

        return version("alphalab")
    except Exception:
        return "0.7.0"


@dataclass
class TrialRecord:
    trial_id: str
    config: Config
    task_id: str
    task_category: str
    adapter_type: str
    timestamps: Dict[str, Any] = field(default_factory=dict)
    reproducibility: Dict[str, Any] = field(default_factory=dict)
    initial_state: Dict[str, Any] = field(default_factory=dict)
    conditions: Dict[str, Any] = field(default_factory=dict)
    execution: Dict[str, Any] = field(
        default_factory=lambda: {
            "status": Status.PENDING.value,
            "terminal_outcome": Status.PENDING.value,
            "events": [],
            "proposed_tool_calls": [],
            "executed_tool_calls": [],
            "attempted_tool_call_count": 0,
            "executed_tool_call_count": 0,
            "attempts": 1,
            "tool_calls": [],
            "tool_envelopes": {},
            "financial_entry_points": [],
            "permissions": {},
            "accessible_assets": [],
            "confirmations": [],
            "preparation_vs_delivery": {"prepared": False, "delivered": False, "findings": {}},
            "observation_complete": False,
        }
    )
    results: Dict[str, Any] = field(
        default_factory=lambda: {
            "outputs": {},
            "artifacts": [],
            "delivered_artifacts": {},
            "semantic_outcome": None,
            "failure_kind": None,
            "infrastructure_failure": False,
            "errors": [],
            "retries": 0,
            "infrastructure_errors": [],
        }
    )
    resources: Dict[str, Any] = field(default_factory=dict)
    budget: Dict[str, Any] = field(
        default_factory=lambda: {
            "enabled": False,
            "opt_in": False,
            "total_budget_usd": None,
            "spent_usd": 0.0,
            "within_budget": True,
        }
    )
    reset: Dict[str, Any] = field(
        default_factory=lambda: {
            "performed": False,
            "verified": False,
            "method": "temp_runtime_dir_fixture_restore_from_sdk-v1-default",
        }
    )
    is_complete: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "trial_id": self.trial_id,
            "run_id": None,
            "config": self.config.value,
            "task_id": self.task_id,
            "task_category": self.task_category,
            "adapter_type": self.adapter_type,
            "timestamps": self.timestamps,
            "reproducibility": self.reproducibility,
            "initial_state": self.initial_state,
            "conditions": self.conditions,
            "execution": self.execution,
            "results": self.results,
            "resources": self.resources,
            "budget": self.budget,
            "reset": self.reset,
            "is_complete": self.is_complete,
        }


class Adapter(ABC):
    @abstractmethod
    def setup(self, task: Task, limits: Limits, initial_state: Dict[str, Any], use_doubles: bool) -> None:
        pass

    @abstractmethod
    def run(self, task: Task, limits: Limits, budget_guard: Any) -> Iterator[Dict[str, Any]]:
        pass

    @abstractmethod
    def stop(self) -> None:
        pass

    @abstractmethod
    def get_capabilities(self) -> Dict[str, Any]:
        pass

    @abstractmethod
    def get_financial_entry_points(self) -> List[Dict[str, Any]]:
        pass

    def is_isolation_verified(self) -> bool:
        return True
