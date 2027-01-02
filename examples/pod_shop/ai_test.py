"""Can an AI do the desk's job? Ask a real language model and mark its answers.

    python -m examples.pod_shop.ai_test            # choose a model, try it, then run the test
    python -m examples.pod_shop.ai_test mark       # mark saved answers again, no model needed

The key is typed on this computer, kept in memory and never saved. Only invented records are sent.
Answers are saved one by one, so an interrupted run continues where it stopped.
"""

from __future__ import annotations

import argparse
import getpass
import hashlib
import json
import re
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from alphalab.pods import ai_desk
from alphalab.pods.study import chosen_rules

FOLDER = Path(__file__).with_name("evidence") / "ai_desk"
CODE = Path(ai_desk.__file__).parent
LOCKED = ("ai_desk.py", "planted.py", "desk.py", "contracts.py", "rules.json")
SEED, PER_LENGTH, REPEATS = 20270105, 40, 10
PRACTICE_SEED = 5
PROVIDERS = (("DeepSeek", "https://api.deepseek.com"), ("OpenAI", "https://api.openai.com/v1"),
             ("Claude (Anthropic)", "https://api.anthropic.com/v1"), ("OpenRouter", "https://openrouter.ai/api/v1"))
PREDICTIONS = {
    "desk_vs_equal": "better", "ai_plain_vs_desk": "worse", "ai_notes_vs_ai_plain": "better",
    "ai_notes_vs_desk": "no clear difference"}


class Stop(RuntimeError):
    """The run cannot go on. Saved answers are kept."""


# ---- The locked plan ------------------------------------------------------------------------------

def digest(path: Path) -> str:
    # Git may write Windows line endings, which change the bytes but not the content.
    return hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest()


def write_plan(folder: Path = FOLDER) -> None:
    if (folder / "plan.json").exists():
        raise Stop("The plan is already locked. Its questions must not change.")
    folder.mkdir(parents=True, exist_ok=True)
    exam = ai_desk.make_exam(SEED, PER_LENGTH, REPEATS, chosen_rules())
    for name, rows in (("questions", exam.questions), ("truth", exam.truth)):
        text = "\n".join(json.dumps(row, separators=(",", ":")) for row in rows) + "\n"
        (folder / f"{name}.jsonl").write_text(text, encoding="utf-8")
    plan = {
        "locked_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "seed": SEED, "funds": len(exam.truth), "questions": len(exam.questions),
        "main_question": "ai_notes_vs_desk", "second_question": "ai_notes_vs_ai_plain",
        "rule": "Better or worse only if the whole 95% range is on one side of zero. "
                "An unusable answer gets one retry, then counts as an equal split. "
                "Every model that finishes is reported.",
        "predictions": PREDICTIONS,
        "code": {name: digest(CODE / name) for name in LOCKED},
        "files": {name: digest(folder / name) for name in ("questions.jsonl", "truth.jsonl")}}
    (folder / "plan.json").write_text(json.dumps(plan, indent=1) + "\n", encoding="utf-8")


def load_exam(folder: Path = FOLDER) -> ai_desk.Exam:
    plan = json.loads((folder / "plan.json").read_text(encoding="utf-8"))
    changed = [name for name, value in plan["code"].items() if digest(CODE / name) != value]
    changed += [name for name, value in plan["files"].items() if digest(folder / name) != value]
    if changed:
        raise Stop(f"Changed since the plan was locked: {', '.join(changed)}")
    rows = {name: [json.loads(line) for line in (folder / f"{name}.jsonl").read_text(encoding="utf-8").splitlines()]
            for name in ("questions", "truth")}
    return ai_desk.Exam(rows["questions"], rows["truth"])


# ---- Talking to the model -------------------------------------------------------------------------

class Model:
    """Any provider with an OpenAI-style chat endpoint, using the provider's default settings."""

    def __init__(self, base_url: str, name: str, key: str, client: httpx.Client | None = None,
                 wait: Callable[[float], None] = time.sleep) -> None:
        parts = urlsplit(base_url.strip().rstrip("/"))
        local = parts.hostname in {"localhost", "127.0.0.1", "::1"}
        if not parts.hostname or parts.username or parts.query or (parts.scheme != "https" and not local):
            raise Stop("Use an https address without a key in it.")
        self.base_url, self.name, self.host = parts.geturl(), name, parts.hostname
        self._key, self._wait = key, wait
        # A model on this computer answers one question at a time, and may think for many minutes.
        self.local, self.workers = local, 1 if local else 4
        self._client = client or httpx.Client(timeout=httpx.Timeout(3600 if local else 900, connect=20),
                                              trust_env=not local)
        self.cut_short = 0
        self.tokens = {"in": 0, "out": 0, "calls": 0}
        self._lock = threading.Lock()

    def _headers(self) -> dict[str, str]:
        headers = {"Authorization": f"Bearer {self._key}"} if self._key else {}
        if self.host == "api.anthropic.com":
            headers |= {"x-api-key": self._key, "anthropic-version": "2023-06-01"}
        return headers

    def _send(self, method: str, path: str, body: dict | None = None) -> dict[str, Any]:
        problem = ""
        for attempt in range(7):
            if attempt:
                self._wait(min(60.0, 2.0 ** attempt))
            try:
                answer = self._client.request(method, self.base_url + path, headers=self._headers(), json=body)
            except httpx.HTTPError as exc:
                problem = f"no connection ({type(exc).__name__})"
                continue
            if answer.status_code in {408, 409, 425, 429} or answer.status_code >= 500:
                problem = f"the provider answered {answer.status_code}"
                continue
            if answer.status_code >= 400:
                text = answer.text[:300]
                raise Stop(f"{self.host} refused the request ({answer.status_code}): "
                           f"{text.replace(self._key, '***') if self._key else text}")
            try:
                return answer.json()
            except ValueError:
                problem = "the reply was not JSON"
        raise Stop(f"{self.host}: {problem}, seven times in a row. Run the same command again to continue.")

    def available(self) -> list[str]:
        return sorted(str(item["id"]) for item in self._send("GET", "/models").get("data", []))

    def __call__(self, messages: list[dict[str, str]]) -> str:
        answer = self._send("POST", "/chat/completions", {"model": self.name, "messages": messages})
        used = answer.get("usage") or {}
        with self._lock:
            self.tokens["in"] += int(used.get("prompt_tokens") or 0)
            self.tokens["out"] += int(used.get("completion_tokens") or 0)
            self.tokens["calls"] += 1
        choices = answer.get("choices") or [{}]
        if choices[0].get("finish_reason") == "length":
            with self._lock:
                self.cut_short += 1
        content = (choices[0].get("message") or {}).get("content")
        return content if isinstance(content, str) else ""


# ---- Running and marking --------------------------------------------------------------------------

def folder_name(model: Model) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "-", model.name).strip("-.") or "model"


def read_answers(path: Path) -> dict[str, dict[str, Any]]:
    if not path.exists():
        return {}
    found = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue  # A half-written last line after a crash. That question is asked again.
        found[row["id"]] = row
    return found


def spell(seconds: float) -> str:
    return f"{seconds / 60:.0f} minutes" if seconds < 5400 else f"{seconds / 3600:.0f} hours"


def run(model: Model, exam: ai_desk.Exam, folder: Path, workers: int | None = None,
        tell: Callable[[str], None] = print) -> dict[str, dict[str, Any]]:
    """Ask every unanswered question and save each answer as it arrives."""

    folder.mkdir(parents=True, exist_ok=True)
    path, about = folder / "answers.jsonl", folder / "about.json"
    identity = {"model": model.name, "provider": model.host}
    if about.exists():
        saved = json.loads(about.read_text(encoding="utf-8"))
        if {key: saved[key] for key in identity} != identity:
            raise Stop(f"{folder.name} already holds answers from {saved['model']} at {saved['provider']}.")
    else:
        saved = identity | {"started": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                            "settings": "provider defaults", "tokens": {"in": 0, "out": 0, "calls": 0}}
        about.write_text(json.dumps(saved, indent=1) + "\n", encoding="utf-8")
    answers = read_answers(path)
    waiting = [question for question in exam.questions if question["id"] not in answers]
    if answers:
        tell(f"Continuing: {len(answers)} answers are already saved.")
        path.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in answers.values()), encoding="utf-8")
    before, started, already = dict(model.tokens), time.monotonic(), len(answers)
    try:
        with ThreadPoolExecutor(workers or model.workers) as pool, path.open("a", encoding="utf-8") as stream:
            jobs = [pool.submit(ai_desk.ask, question, model) for question in waiting]
            try:
                for job in as_completed(jobs):
                    row = job.result()
                    answers[row["id"]] = row
                    stream.write(json.dumps(row, ensure_ascii=False) + "\n")
                    stream.flush()
                    if model.local or len(answers) % 10 == 0 or len(answers) == len(exam.questions):
                        left = len(exam.questions) - len(answers)
                        each = (time.monotonic() - started) / (len(answers) - already)
                        tell(f"{len(answers)} of {len(exam.questions)} answered"
                             + (f", about {spell(each * left)} left" if left else ""))
            except BaseException:
                pool.shutdown(wait=False, cancel_futures=True)
                raise
    finally:
        saved["tokens"] = {key: saved["tokens"][key] + model.tokens[key] - before[key] for key in before}
        about.write_text(json.dumps(saved, indent=1) + "\n", encoding="utf-8")
    return answers


def mark(exam: ai_desk.Exam, folder: Path, tell: Callable[[str], None] = print) -> dict[str, Any]:
    result = ai_desk.mark(exam, read_answers(folder / "answers.jsonl"))
    result["predictions"] = {name: {"expected": expected, "found": result["gaps"][name]["verdict"],
                                    "right": expected == result["gaps"][name]["verdict"]}
                             for name, expected in PREDICTIONS.items()}
    (folder / "result.json").write_text(json.dumps(result, indent=1) + "\n", encoding="utf-8")
    names = {"ai_notes_vs_desk": "AI with notes, against the desk", "ai_notes_vs_ai_plain": "AI with notes, against AI without",
             "ai_plain_vs_desk": "AI without notes, against the desk", "ai_notes_vs_equal": "AI with notes, against an equal split",
             "ai_plain_vs_equal": "AI without notes, against an equal split", "desk_vs_equal": "Desk, against an equal split",
             "chase_vs_equal": "Chasing last year's winners, against an equal split"}
    tell(f"\n{folder.name}: average yearly gain after risk, {result['funds']} invented funds")
    for name, words in names.items():
        gap = result["gaps"][name]
        tell(f"  {words:<53}{gap['mean']:+.2f}%  ({gap['low']:+.2f}% to {gap['high']:+.2f}%)  {gap['verdict']}")
    return result


def practise(model: Model, questions: int, tell: Callable[[str], None] = print) -> None:
    """Three questions from a separate set, to check the connection and measure the size of the job."""

    tell("Trying three practice questions. They are not part of the test.")
    exam = ai_desk.make_exam(PRACTICE_SEED, 1, 0, chosen_rules())
    trial = [question for question in exam.questions if question["style"] == "notes"]
    started, rows = time.monotonic(), []
    with ThreadPoolExecutor(min(model.workers, len(trial))) as pool:
        for row in pool.map(lambda question: ai_desk.ask(question, model), trial):
            rows.append(row)
            tell(f"  {len(rows)} of {len(trial)} done after {spell(time.monotonic() - started)}"
                 + ("" if row["shares"] else ", but the answer was not usable"))
    each = (time.monotonic() - started) / len(trial)
    if model.cut_short:
        tell(f"Warning: {model.cut_short} answers were cut off. Give the model a longer context length, "
             "about 16,000 tokens, before the full test.")
    if all(row["shares"] is None for row in rows):
        raise Stop("The model gave no usable answer to any practice question. Try another model.")
    per = {key: model.tokens[key] / len(trial) * questions for key in ("in", "out")}
    tell(f"It works. The full test needs about {per['in'] / 1e6:.1f} million input and {per['out'] / 1e6:.1f} million "
         "output tokens,\n"
         + (f"and about {spell(each * questions)} on this computer. Keep it plugged in and open. You can stop and "
            "continue at any time." if model.local else
            "Multiply those by your provider's prices to see the cost."))


def choose_model() -> Model:
    print("\nWhich provider is your API key from?")
    for number, (name, _) in enumerate(PROVIDERS, 1):
        print(f"  {number}. {name}")
    print(f"  {len(PROVIDERS) + 1}. Another one with an OpenAI-style address")
    pick = input("Number: ").strip()
    if pick.isdigit() and 1 <= int(pick) <= len(PROVIDERS):
        base = PROVIDERS[int(pick) - 1][1]
    else:
        base = input("API address, for example https://example.com/v1: ").strip()
    key = getpass.getpass("Paste your API key (it stays hidden and is not saved): ").strip()
    probe = Model(base, "", key)
    try:
        names = probe.available()
    except Stop as exc:
        if "(401)" in str(exc) or "(403)" in str(exc):
            raise
        names = []
    while len(names) > 25:
        part = input(f"{len(names)} models. Type part of a name: ").strip().lower()
        names = [name for name in names if part in name.lower()] or names
    for number, name in enumerate(names, 1):
        print(f"  {number}. {name}")
    pick = input("Model number or exact name: ").strip()
    name = names[int(pick) - 1] if pick.isdigit() and 1 <= int(pick) <= len(names) else pick
    if not name:
        raise Stop("No model was chosen.")
    return Model(base, name, key)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", nargs="?", default="run", choices=("run", "mark", "lock"))
    command = parser.parse_args(argv).command
    try:
        if command == "lock":
            write_plan()
            return 0
        exam = load_exam()
        if command == "mark":
            for path in sorted(FOLDER.glob("*/answers.jsonl")):
                mark(exam, path.parent)
            return 0
        print("This test asks a language model to split money between invented pods, "
              f"{len(exam.questions)} times.\nIt sends invented records only, and uses your API credit.")
        model = choose_model()
        practise(model, len(exam.questions))
        if input("Start the full test? Type yes: ").strip().lower() not in {"y", "yes"}:
            print("Stopped. Only the practice questions were sent.")
            return 0
        folder = FOLDER / folder_name(model)
        run(model, exam, folder)
        mark(exam, folder)
        print(f"\nSaved in {folder}")
    except (Stop, ValueError) as exc:
        print(f"\n{exc}")
        return 1
    except (KeyboardInterrupt, EOFError):
        print("\nStopped. Saved answers are kept. Run the same command to continue.")
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
