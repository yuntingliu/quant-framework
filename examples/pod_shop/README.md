# Run the Pod Shop project

All commands run from the repository root with Python 3.12. No licensed data is needed: the project
uses the sample that ships with AlphaLab.

```bash
python -m pip install -e ".[app,dev]" matplotlib
```

## The application

```bash
npm --prefix apps/desktop ci
npm --prefix apps/desktop run build:web
python -m uvicorn apps.api.main:app --port 8000
```

Open <http://127.0.0.1:8000/app/?mode=fund>. On a Mac, `Start_AlphaLab.command` in the submitted
folder does all of this.

## Check the results

```bash
python -m examples.pod_shop.verify_evidence      # five independent checks, about 3 minutes
python -m alphalab.pods.study holdout            # repeat the locked unseen test, about 3 minutes
python -m pytest tests/pods -q                   # 193 tests, about a minute
```

`holdout` stops if any locked file has changed since `freeze`. On a different processor the rewritten files can
differ after about the 13th decimal, so git may list them as changed although the results are the same.

## Repeat everything

```bash
python -m alphalab.pods.tune                     # choose rules on simulated funds, about 10 minutes
python -m alphalab.pods.study develop            # real pods, 2022-2024
python -m alphalab.pods.study lab                # 600 funds of fake pods, about 10 minutes
python -m alphalab.pods.explore                  # why the desk failed (done after the unseen test)
python -m alphalab.pods.publish                  # rebuild the file behind the screen and the agent
```

## The AI agent

```bash
python scripts/build_conexus_runtime.py          # needs Node.js 22.18+; once
python -m examples.pod_shop.agent_demo           # a fixed script stands in for the model
python -m examples.pod_shop.agent_demo --live    # any OpenAI-compatible model
```

`--live` reads `MODEL_BASE_URL`, `MODEL_ID` and `MODEL_API_KEY`.

## Can an AI do the desk's job?

```bash
python -m examples.pod_shop.ai_test              # choose a model, try it, then answer 300 questions
python -m examples.pod_shop.ai_test mark         # mark the saved answers again, no key needed
```

On a Mac, double-click `Run_AI_Test.command`. The key is typed on your computer and never saved. Only invented
pod records are sent. The questions, marking code and predictions were locked in `evidence/ai_desk/plan.json`
before any model was asked. **I have not run this test**, so there are no results. An interrupted run continues
where it stopped.

## Contents

| Path | Contents |
| --- | --- |
| `REPORT.md`, `REPORT.pdf` | Report |
| `AI_DISCLOSURE.md` | How AI was used |
| `evidence/simulated` | The rule search, its winner and the discarded first search |
| `evidence/frozen.json` | Rules, predictions and file hashes, locked before the unseen test |
| `evidence/development`, `evidence/holdout`, `evidence/lab`, `evidence/explore` | Results |
| `evidence/verification.json`, `evidence/agent_trace.json` | Independent checks and the agent run |
| `../../alphalab/pods`, `../../tests/pods` | Feature code and tests |
| `../../alphalab/pods/custom.py`, `mixed.py`, `runs.py` | **Build your own fund**, added after the study |
| `../../apps/desktop/src/widgets/fund` | The Fund page |
