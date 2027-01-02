# Pod Shop

Pod Shop runs several AlphaLab strategies ("pods") as one research fund. A central desk shares out the
money, one trading book swaps opposite orders, and a hiring test checks new pods. It places no orders.

## Use it

- **Workstation:** open **Fund**, or `/app/?mode=fund`. No project needs to be open.
  **Build your own fund** runs 2 to 10 saved strategies or ready-made pods as one fund on the sample data.
- **Agent:** `fund.evidence`, `fund.explain`, `fund.interview` and `fund.build` through
  `alphalab_project_run`. The last two run project Python, so the host asks the user first.
- **HTTP:** `POST /api/agent/data-tools/fund.explain/invoke` with
  `{"input": {"as_of": "2024-12-31", "pod": "quiet"}}`.

The tools use the bundled sample data and need no vendor account.

## Modules

| Module | Responsibility |
| --- | --- |
| `contracts.py`, `rules.json` | Trading costs and the desk's locked rules |
| `library.py` | The ten founding pods as SDK v1 source |
| `market.py` | Aligned prices with missing bars and price limits made explicit |
| `book.py` | One trading book, crossing and per-pod accounts, with checked identities |
| `desk.py` | Monthly allocation. Runs many funds at once, so simulated and real funds share it |
| `fund.py` | Combines pods, desk and book, and measures results |
| `planted.py`, `tune.py` | Simulated funds with known skill, and the rule search on them |
| `lab.py` | Fake pods with known skill on real prices |
| `mixed.py` | Trading book for strategies that trade on different days |
| `custom.py`, `runs.py` | Build your own fund, and its background queue |
| `admission.py` | Hiring test: hidden future, copycat, cost and doubted skill |
| `study.py`, `explore.py` | Locked experiment, and the analysis done after it |
| `tools.py`, `publish.py` | Agent tools, and the evidence and saved pod decisions they use |

## Rules for changes

- `frozen.json` records the hash of every module that affects results. Changing one ends the validity of
  the recorded unseen test. Start a new evidence folder with a new unseen period.
- Never tune the desk on real pod results. Use `tune.py`.
- `lab.py` may read future prices. Nothing outside the lab may import its pods.
- `ai_desk.py` makes and marks the test of a language model against the desk. It is locked by
  `examples/pod_shop/evidence/ai_desk/plan.json`. `examples/pod_shop/ai_test.py` talks to the model.
- `custom.py`, `mixed.py` and `runs.py` are not part of the study and can change. Strategies that trade at the
  closing price are refused, because the fund trades at the open.
- No tool may move the fund's money.

See the [report](../../examples/pod_shop/REPORT.md) for results and limits.
