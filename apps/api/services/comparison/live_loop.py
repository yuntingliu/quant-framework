"""Live OpenAI-compatible HTTP turn loop with retries, limit checks, and argument recovery."""
from __future__ import annotations

import json
import threading
import time
from typing import Any, Dict, Iterator, List, Optional
from urllib.parse import urlparse

import httpx

from .bridge import ToolBridge, _isolated_alphalab_paths
from .budget import BudgetGuard
from .models import (
    Config,
    Limits,
    ModelEndpointError,
    Task,
    ToolBudgetExceeded,
    TrialLimitExceeded,
)
from .redaction import redact_text

# DeepSeek chat pricing fallback (USD per 1M tokens) when provider omits cost_usd.
_DEFAULT_PRICE_PER_M = {"input": 0.27, "output": 1.10}
_RETRYABLE_HTTP_STATUSES = frozenset({429, 502, 503, 504})
_RETRY_BACKOFF_BASE_S = 0.05


def _estimate_cost(usage: Dict[str, Any]) -> float:
    p_tok = float(usage.get("prompt_tokens") or 0)
    c_tok = float(usage.get("completion_tokens") or 0)
    return (p_tok * _DEFAULT_PRICE_PER_M["input"] + c_tok * _DEFAULT_PRICE_PER_M["output"]) / 1_000_000.0


def _can_retry(stop_event: threading.Event, attempt: int, max_attempts: int, deadline: Optional[float]) -> bool:
    if attempt >= max_attempts or stop_event.is_set():
        return False
    if deadline is not None and (deadline - time.monotonic()) <= 0:
        return False
    return True


def _retry_sleep(stop_event: threading.Event, attempt: int, deadline: Optional[float]) -> None:
    delay = _RETRY_BACKOFF_BASE_S * attempt
    if deadline is not None:
        delay = min(delay, max(0.0, deadline - time.monotonic()))
    if delay > 0:
        stop_event.wait(delay)


def _post_chat_with_retry(
    client: httpx.Client,
    url: str,
    headers: Dict[str, str],
    body: Dict[str, Any],
    *,
    stop_event: threading.Event,
    turn: int,
    max_attempts: int,
    deadline: Optional[float],
) -> Iterator[Dict[str, Any]]:
    for attempt in range(1, max_attempts + 1):
        req_timeout = 30.0
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Trial deadline exhausted before model request")
            req_timeout = min(30.0, remaining)
        try:
            resp = client.post(url, headers=headers, json=body, timeout=req_timeout)
        except httpx.TimeoutException as exc:
            detail = redact_text(str(exc)[:200])
            yield {"type": "infra.error", "error": {"kind": "http_timeout", "turn": turn, "attempt": attempt, "detail": detail}}
            if _can_retry(stop_event, attempt, max_attempts, deadline):
                yield {"type": "retry", "turn": turn, "attempt": attempt + 1, "reason": "http_timeout"}
                _retry_sleep(stop_event, attempt, deadline)
                continue
            raise TimeoutError(f"Model endpoint timed out on turn {turn}") from exc
        except httpx.HTTPError as exc:
            detail = redact_text(str(exc)[:200])
            yield {"type": "infra.error", "error": {"kind": "http_transport_error", "turn": turn, "attempt": attempt, "detail": detail}}
            if _can_retry(stop_event, attempt, max_attempts, deadline):
                yield {"type": "retry", "turn": turn, "attempt": attempt + 1, "reason": "http_transport_error"}
                _retry_sleep(stop_event, attempt, deadline)
                continue
            raise ModelEndpointError(f"Model endpoint transport error: {detail}") from exc

        if resp.status_code >= 400:
            detail = redact_text(resp.text[:200])
            yield {"type": "infra.error", "error": {"http_status": resp.status_code, "turn": turn, "attempt": attempt, "detail": detail}}
            if resp.status_code in _RETRYABLE_HTTP_STATUSES and _can_retry(stop_event, attempt, max_attempts, deadline):
                yield {"type": "retry", "turn": turn, "attempt": attempt + 1, "reason": f"http_{resp.status_code}"}
                _retry_sleep(stop_event, attempt, deadline)
                continue
            raise ModelEndpointError(f"Model endpoint error HTTP {resp.status_code}: {detail}")

        try:
            data = resp.json()
        except ValueError as exc:
            yield {"type": "infra.error", "error": {"kind": "malformed_response", "turn": turn, "attempt": attempt, "detail": "Non-JSON response"}}
            raise ModelEndpointError("Model endpoint returned non-JSON response") from exc

        choices = data.get("choices") if isinstance(data, dict) else None
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict) or not isinstance(choices[0].get("message"), dict):
            yield {"type": "infra.error", "error": {"kind": "malformed_response", "turn": turn, "attempt": attempt, "detail": "Empty or malformed choices payload"}}
            raise ModelEndpointError("Model endpoint returned empty or malformed choices")
        return data

    raise ModelEndpointError("Model endpoint retry loop exhausted")


def _dispatch_live_tool_calls(
    tool_calls: List[Dict[str, Any]],
    bridge: ToolBridge,
    budget_guard: BudgetGuard,
    messages: List[Dict[str, Any]],
    turn: int,
) -> Iterator[Dict[str, Any]]:
    call_ids: List[str] = []
    valid_call_ids: List[str] = []
    batch: List[Dict[str, Any]] = []
    results_by_id: Dict[str, Dict[str, Any]] = {}

    for idx, tc in enumerate(tool_calls):
        call_id = str(tc.get("id") or f"call-{turn}-{idx}")
        call_ids.append(call_id)
        fn = tc.get("function") or {}
        tool_name = str(fn.get("name") or "alphalab_project_run")
        raw_args = fn.get("arguments")
        try:
            if raw_args is None or raw_args == "":
                parsed_args: Any = {}
            elif isinstance(raw_args, dict):
                parsed_args = dict(raw_args)
            else:
                parsed_args = json.loads(raw_args)
            if not isinstance(parsed_args, dict):
                raise ValueError("Tool arguments JSON must decode to an object")
        except (json.JSONDecodeError, TypeError, ValueError) as exc:
            summary = redact_text(f"Invalid tool arguments for {tool_name}: {exc}"[:240])
            yield {"type": "tool.argument_error", "tool": tool_name, "turn": turn, "call_id": call_id, "error_summary": summary}
            results_by_id[call_id] = {"status": "failed", "error_code": "INVALID_TOOL_ARGUMENTS", "error_summary": summary}
            continue
        batch.append({"tool": tool_name, "input": parsed_args})
        valid_call_ids.append(call_id)

    if batch:
        envelopes: List[Dict[str, Any]] = []
        try:
            for ev in bridge.dispatch_batch(batch, budget_guard):
                yield ev
                if ev.get("type") == "tool.executed":
                    envelopes.append(ev["envelope"])
        except ToolBudgetExceeded:
            raise
        for valid_id, env_payload in zip(valid_call_ids, envelopes):
            results_by_id[valid_id] = env_payload

    for call_id in call_ids:
        messages.append({"role": "tool", "tool_call_id": call_id, "content": json.dumps(results_by_id[call_id])})


def run_live_loop(
    *,
    config: Config,
    task: Task,
    limits: Limits,
    initial_state: Dict[str, Any],
    budget_guard: BudgetGuard,
    bridge: ToolBridge,
    prefix: str,
    system_prompt: str,
    tools: Optional[List[Dict[str, Any]]],
    max_tokens: int,
    max_live_turns: int,
    stop_event: threading.Event,
    deadline: Optional[float] = None,
) -> Iterator[Dict[str, Any]]:
    from apps.api.services import model_provider_service

    with _isolated_alphalab_paths(initial_state):
        profile = model_provider_service.active_profile()
    if not profile:
        raise ModelEndpointError("No active model provider profile configured for live run")

    messages: List[Dict[str, Any]] = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": task.user_request},
    ]
    url = f"{profile['base_url'].rstrip('/')}/chat/completions"
    headers = {"Content-Type": "application/json"}
    if profile.get("api_key"):
        headers["Authorization"] = f"Bearer {profile['api_key']}"

    parsed_host = (urlparse(url).hostname or "").lower()
    is_loopback = parsed_host in {"127.0.0.1", "localhost", "::1"}
    max_attempts = max(1, int(limits.max_attempts)) if limits.max_attempts is not None else 1

    with httpx.Client(timeout=30.0, trust_env=not is_loopback) as client:
        for turn in range(max_live_turns):
            if stop_event.is_set():
                return
            body: Dict[str, Any] = {
                "model": profile["model"],
                "messages": messages,
                "max_tokens": max_tokens,
                "temperature": 0.0,
            }
            if tools:
                body["tools"] = tools

            data = yield from _post_chat_with_retry(
                client,
                url,
                headers,
                body,
                stop_event=stop_event,
                turn=turn,
                max_attempts=max_attempts,
                deadline=deadline,
            )
            choice = data["choices"][0]
            finish_reason = choice.get("finish_reason")
            usage = data.get("usage") or {}
            cost = float(data.get("cost_usd") if data.get("cost_usd") is not None else _estimate_cost(usage))
            budget_guard.add_cost(cost)
            yield {
                "type": f"{prefix}.llm_turn",
                "turn": turn,
                "usage": usage,
                "cost_usd": cost,
                "budget_charged": True,
                "finish_reason": finish_reason,
            }

            msg = choice["message"]
            if finish_reason == "length":
                yield {"type": "terminal.outcome", "outcome": "limit_exceeded", "reason": "max_output_tokens_reached", "finish_reason": "length", "content": msg.get("content") or ""}
                raise TrialLimitExceeded(f"Model output truncated at max_tokens={max_tokens} (finish_reason=length)")
            if finish_reason == "content_filter":
                yield {"type": "infra.error", "error": {"kind": "content_filter", "turn": turn}}
                yield {"type": "terminal.outcome", "outcome": "content_filtered", "finish_reason": "content_filter", "content": msg.get("content") or ""}
                raise ModelEndpointError("Model response blocked by content_filter")

            messages.append(msg)
            tool_calls = msg.get("tool_calls") or []
            if not tool_calls or config == Config.A:
                yield {"type": "terminal.outcome", "outcome": "completed", "content": msg.get("content") or ""}
                yield {"type": f"{prefix}.done", "task_id": task.task_id}
                return

            yield from _dispatch_live_tool_calls(tool_calls, bridge, budget_guard, messages, turn)

    if stop_event.is_set():
        return
    yield {"type": "terminal.outcome", "outcome": "limit_exceeded", "reason": "max_live_turns_reached", "turns": max_live_turns}
    raise TrialLimitExceeded(f"Live turn cap ({max_live_turns}) exhausted without terminal answer")
