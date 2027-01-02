"""The AI-against-the-desk test: questions, answers, marking and the network runner."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import numpy as np
import pytest

from alphalab.pods import ai_desk
from alphalab.pods.ai_desk import BadAnswer, ask, keep_limit, make_exam, read_shares, worth
from alphalab.pods.desk import DeskState, review
from alphalab.pods.planted import simulate
from alphalab.pods.study import chosen_rules
from examples.pod_shop import ai_test
from examples.pod_shop.ai_test import Model, Stop

EVEN = dict.fromkeys(ai_desk.LETTERS, 10)


@pytest.fixture(scope="module")
def exam():
    return make_exam(3, 4, 2, chosen_rules())


def reply(shares) -> str:
    return "Thinking about {risk}...\n" + json.dumps({"shares": shares, "reason": "because"})


def answers_from(exam, choose) -> dict:
    truth = {item["fund"]: item for item in exam.truth}
    return {q["id"]: {"shares": np.array(choose(truth[q["fund"]]))[q["order"]].tolist()} for q in exam.questions}


# ---- Questions -----------------------------------------------------------------------------------

def test_questions_show_the_record_and_never_the_truth(exam):
    assert len(exam.questions) == (12 + 6) * 2 and len(exam.truth) == 12
    for question in exam.questions:
        assert not {"gain", "skilled", "covariance", "perfect", "desk"} & question.keys()
        assert ("What is known" in question["prompt"]) == (question["style"] == "notes")
    plain, notes = exam.questions[0]["prompt"], exam.questions[1]["prompt"]
    assert notes.replace(ai_desk.NOTES, "") == plain


def test_a_question_uses_only_past_results():
    active = simulate(ai_desk.World(sessions=504), 1, 5).active[0]
    later = active.copy()
    later[252:] = 9.0
    order = np.arange(10)
    assert ai_desk.record_table(active[:252], order) == ai_desk.record_table(later[:252], order)


def test_the_second_asking_is_the_same_fund_with_new_labels(exam):
    rows = [q for q in exam.questions if q["fund"] == "y1-000" and q["style"] == "plain"]
    order = rows[1]["order"]
    assert sorted(order) == list(range(10)) and order != list(range(10))
    first = [line.split("|", 1)[1] for line in rows[0]["prompt"].splitlines() if line[1:3] == " |"][:10]
    second = [line.split("|", 1)[1] for line in rows[1]["prompt"].splitlines() if line[1:3] == " |"][:10]
    assert [first[i] for i in order] == second


def test_the_desk_in_the_exam_is_the_locked_desk(exam):
    funds = simulate(ai_desk.replace(ai_desk.World(), sessions=1260), 4, 3 + 2)
    shares = review(funds.active[:, :504], 0, DeskState.fresh(4, 10), chosen_rules()).shares
    rows = [item["desk"] for item in exam.truth if item["years"] == 2]
    np.testing.assert_allclose(rows, shares)


# ---- Answers -------------------------------------------------------------------------------------

def test_reads_the_last_answer_and_forgives_small_slips():
    draft = json.dumps({"shares": dict.fromkeys("ABCDEFGHIJ", 1)})
    shares, reason = read_shares(draft + "\n```json\n" + reply({"Pod A": 40, "b": "40", "C": 20.5}) + "\n```")
    assert shares.sum() == pytest.approx(1) and shares[0] == shares[1] and reason == "because"


@pytest.mark.parametrize("text, words", [
    ("", "no JSON"), ("{broken", "no JSON"), (reply(EVEN | {"K": 0}), "A to J"), (reply(EVEN | {"A": -5, "B": 25}), "negative"),
    (reply(EVEN | {"A": 30}), "add up to 120"), (reply(EVEN | {"A": "lots"}), "must be a number"),
    (reply(EVEN | {"A": float("nan")}), "negative"), (reply([10] * 10), "no JSON")])
def test_unusable_answers_are_named(text, words):
    with pytest.raises(BadAnswer, match=words):
        read_shares(text)


def test_one_retry_then_no_answer():
    seen = []

    def stubborn(messages):
        seen.append(messages)
        return "I would rather not."

    row = ask({"id": "x", "prompt": "Q"}, stubborn)
    assert row["shares"] is None and row["tries"] == 2 and len(seen[1]) == 3
    replies = iter(["oops", reply(EVEN)])
    assert ask({"id": "x", "prompt": "Q"}, lambda messages: next(replies))["shares"] == [0.1] * 10


@pytest.mark.parametrize("given", [[1] + [0] * 9, [0.5, 0.5] + [0] * 8, [0.6, 0.38, 0.02] + [0] * 7, [0.1] * 10])
def test_the_limit_holds_for_every_answer(given):
    shares = keep_limit(np.array(given, dtype=float))
    assert shares.max() <= 0.4 + 1e-9 and shares.min() >= 0 and shares.sum() == pytest.approx(1)


# ---- Marking -------------------------------------------------------------------------------------

def test_a_mark_worked_out_by_hand():
    truth = {"gain": [0.10] + [0.0] * 9, "covariance": (np.eye(10) * 0.01).tolist()}
    shares = np.array([0.4, 0.2, 0.2, 0.2] + [0.0] * 6)
    # Gain 4%. Risk 5 x 0.01 x (0.16 + 3 x 0.04) = 1.4%. 60% of the money moves, at 0.30%.
    assert worth(shares, truth) == pytest.approx(4 - 1.4 - 0.18)


def test_relabelled_answers_are_put_back_before_marking(exam):
    result = ai_desk.mark(exam, answers_from(exam, lambda truth: truth["perfect"]))
    np.testing.assert_allclose(result["marks"]["ai_plain"], result["marks"]["perfect"], atol=1e-3)
    assert result["moved_when_asked_again"]["notes"]["mean"] == pytest.approx(0, abs=1e-9)
    assert result["gaps"]["ai_notes_vs_equal"]["verdict"] == "better"
    for name in ("equal", "desk", "chase"):
        assert (np.array(result["marks"]["perfect"]) >= np.array(result["marks"][name]) - 0.35).all()


def test_missing_and_unusable_answers_are_never_hidden(exam):
    answers = answers_from(exam, lambda truth: truth["desk"])
    lost = exam.questions[0]["id"]
    with pytest.raises(ValueError, match="1 questions have no answer"):
        ai_desk.mark(exam, {key: value for key, value in answers.items() if key != lost})
    result = ai_desk.mark(exam, answers | {lost: {"shares": None}})
    assert result["unusable_answers"] == {"plain": 1, "notes": 0}
    assert result["marks"]["ai_plain"][0] == result["marks"]["equal"][0]
    greedy = ai_desk.mark(exam, {q["id"]: {"shares": [0.7, 0.3] + [0] * 8} for q in exam.questions})
    assert greedy["ignored_limit"] == {"plain": 18, "notes": 18}


@pytest.mark.parametrize("low, high, words", [(0.1, 1, "better"), (-1, -0.1, "worse"), (-1, 1, "no clear difference")])
def test_a_claim_needs_the_whole_range(low, high, words):
    assert ai_desk.verdict({"mean": 0, "low": low, "high": high}) == words


# ---- The locked plan -----------------------------------------------------------------------------

def test_the_locked_plan_is_intact_and_detects_changes(tmp_path):
    exam = ai_test.load_exam()
    assert len(exam.truth) == 120 and len(exam.questions) == 300
    with pytest.raises(Stop, match="already locked"):
        ai_test.write_plan()
    for name in ("plan.json", "questions.jsonl", "truth.jsonl"):
        (tmp_path / name).write_bytes((ai_test.FOLDER / name).read_bytes())
    ai_test.load_exam(tmp_path)
    truth = (tmp_path / "truth.jsonl").read_bytes().replace(b"\r\n", b"\n")
    (tmp_path / "truth.jsonl").write_bytes(truth.replace(b"\n", b"\r\n"))  # A Windows checkout.
    ai_test.load_exam(tmp_path)
    (tmp_path / "truth.jsonl").write_text("{}\n")
    with pytest.raises(Stop, match="truth.jsonl"):
        ai_test.load_exam(tmp_path)


# ---- The runner, against a real local server -----------------------------------------------------

class Provider:
    """An OpenAI-style server. ``script`` lists (status, body) for the first calls."""

    def __init__(self, script=()):
        self.script, self.calls, self.keys = list(script), 0, set()
        lock, outer = threading.Lock(), self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def answer(self, status, value):
                data = json.dumps(value).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                self.answer(200, {"data": [{"id": "model-b"}, {"id": "model-a"}]})

            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                with lock:
                    outer.calls += 1
                    outer.keys.add(self.headers.get("Authorization"))
                    step = outer.script.pop(0) if outer.script else None
                self.answer(*(step or (200, {"choices": [{"message": {"content": reply(EVEN)}}],
                                             "usage": {"prompt_tokens": 100, "completion_tokens": 50}})))

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_port}/v1"


@pytest.fixture
def provider():
    made = []

    def make(script=()):
        made.append(Provider(script))
        return made[-1]

    yield make
    for item in made:
        item.server.shutdown()
        item.server.server_close()


def quiet(_text: str) -> None:
    pass


def test_a_full_run_is_saved_marked_and_not_repeated(exam, tmp_path, provider):
    server = provider([(503, {}), (429, {})])
    model = Model(server.url, "vendor/model:1", "secret-key", wait=lambda seconds: None)
    assert model.available() == ["model-a", "model-b"]
    folder = tmp_path / ai_test.folder_name(model)
    assert folder.name == "vendor-model-1"
    ai_test.run(model, exam, folder, tell=quiet)
    assert server.calls == len(exam.questions) + 2 and server.keys == {"Bearer secret-key"}
    result = ai_test.mark(exam, folder, tell=quiet)
    assert result["gaps"]["ai_plain_vs_equal"]["mean"] == 0
    assert set(result["predictions"]) == set(ai_test.PREDICTIONS)
    ai_test.run(model, exam, folder, tell=quiet)
    assert server.calls == len(exam.questions) + 2
    assert json.loads((folder / "about.json").read_text())["tokens"]["calls"] == len(exam.questions)
    assert all("secret-key" not in path.read_text() for path in folder.iterdir())


def test_an_interrupted_run_continues(exam, tmp_path, provider):
    good = (200, {"choices": [{"message": {"content": reply(EVEN)}}]})
    server = provider([good] * 5 + [(402, {"error": "no credit for secret-key"})])
    model = Model(server.url, "m", "secret-key", wait=lambda seconds: None)
    with pytest.raises(Stop, match="402") as stopped:
        ai_test.run(model, exam, tmp_path / "m", workers=1, tell=quiet)
    assert "secret-key" not in str(stopped.value)
    path = tmp_path / "m" / "answers.jsonl"
    kept = len(ai_test.read_answers(path))
    assert 1 <= kept <= 5
    with path.open("a") as stream:
        stream.write('{"id": "half')  # The computer lost power here.
    assert len(ai_test.run(model, exam, tmp_path / "m", tell=quiet)) == len(exam.questions)
    assert len(path.read_text().splitlines()) == len(exam.questions)
    with pytest.raises(Stop, match="already holds answers"):
        ai_test.run(Model(server.url, "other", ""), exam, tmp_path / "m", tell=quiet)


def test_a_lost_connection_stops_after_seven_tries():
    tries = []

    def fail(request):
        tries.append(1)
        raise httpx.ConnectError("down")

    model = Model("https://example.com/v1", "m", "k", httpx.Client(transport=httpx.MockTransport(fail)), lambda s: None)
    with pytest.raises(Stop, match="seven times"):
        model([{"role": "user", "content": "x"}])
    assert len(tries) == 7


@pytest.mark.parametrize("address", ["http://example.com/v1", "https://user:pw@example.com", "https://x.com/?key=1", "nonsense"])
def test_unsafe_addresses_are_refused(address):
    with pytest.raises(Stop, match="https address"):
        Model(address, "m", "k")


def test_the_whole_dialogue(monkeypatch, capsys, tmp_path, provider, exam):
    server = provider()
    typed = iter(["5", server.url, "1", "yes"])
    monkeypatch.setattr("builtins.input", lambda text="": next(typed))
    monkeypatch.setattr(ai_test.getpass, "getpass", lambda text="": "secret-key")
    monkeypatch.setattr(ai_test, "FOLDER", tmp_path)
    monkeypatch.setattr(ai_test, "load_exam", lambda: exam)
    assert ai_test.main([]) == 0
    shown = capsys.readouterr().out
    assert "It works" in shown and "Desk, against an equal split" in shown and "secret-key" not in shown
    assert (tmp_path / "model-a" / "result.json").exists()


def test_a_local_model_gets_one_question_at_a_time(tmp_path, provider, exam):
    server = provider()
    busy, most, lock = [0], [0], threading.Lock()
    model = Model(server.url, "m", "")
    assert model.local and model.workers == 1
    assert Model("https://example.com/v1", "m", "k").workers == 4

    class Watched:
        def __getattr__(self, name):
            return getattr(model, name)

        def __call__(self, messages):
            with lock:
                busy[0] += 1
                most[0] = max(most[0], busy[0])
            try:
                return model(messages)
            finally:
                with lock:
                    busy[0] -= 1

    said = []
    ai_test.run(Watched(), exam, tmp_path / "m", tell=said.append)
    assert most[0] == 1 and len(said) == len(exam.questions) and "left" in said[0]


def test_practice_warns_about_answers_cut_off(provider):
    cut = (200, {"choices": [{"message": {"content": reply(EVEN)}, "finish_reason": "length"}]})
    said = []
    ai_test.practise(Model(provider([cut]).url, "m", ""), 300, said.append)
    text = " ".join(said)
    assert "1 answers were cut off" in text and "on this computer" in text and "3 of 3 done" in text
