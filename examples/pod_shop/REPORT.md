# Pod Shop: can a hedge fund tell skill from luck?

**Albert Charles Mach.** January 2027.

## Summary

Large hedge funds such as Citadel and Millennium run many small teams, called pods. A central desk decides how much money each pod gets. Pod Shop brings this model to AlphaLab: ten strategies run as one fund, with a central desk, one shared trading book and a hiring test for pods proposed by an AI agent.

I asked two questions, locked my rules, and then opened data from January 2025 to July 2026 once.

- **Sharing one trading book works.** When one pod buys what another sells, the fund swaps the shares inside. This avoided 17% of trading and added **0.47% a year** on unseen data (95% range 0.43% to 0.53%).
- **My desk could not pick the right pods.** It found real skill in simulated tests, where I knew the answer. On real unseen data it did **8.8% a year worse** than splitting the money equally (95% range −16.2% to +0.7%).
- **The reason was a hidden shared bet.** By the end of 2024 the desk had 73% of the money in three pods with different names that were largely one bet on calm, cheap stocks. All three then fell behind the market.
- **Recommendation:** run one shared trading book and split the money equally. Even a desk as good as the one in my simulations would need about 29 years of data to prove itself.

## 1. The financial problem

**Who has it.** The manager of a fund with several strategies, or an investor choosing between fund managers. Each month they must decide who gets more money and who gets less.

**Why it is hard.** Results mix skill and luck. I measure a pod's skill as its yearly return above the market divided by the yearly swing of that gap (the information ratio). Before costs, a pod with no skill still beats the market about half the time.

**Where it fits in AlphaLab.** AlphaLab already helps a user write one strategy, test it and paper trade it. Pod Shop adds the next step: someone with several strategies can see whether they are really different, whether they are cheaper to run together, and how to split the money.

**Success measures**, built into the locked code before the unseen test:

1. The desk beats an equal split of the same pods after costs.
2. The shared book beats separate accounts after costs.
3. In tests with known skill, more money reaches the skilled pods.

An equal split is the fair rival because it needs no judgement and costs nothing.

## 2. How it works

![Components and data flow](figures/architecture.png)

**The pods.** Each is an ordinary AlphaLab SDK strategy that runs in AlphaLab's own backtest engine. Once a week it buys its 30 best stocks in equal amounts and keeps 2% in cash. Only the idea differs: momentum, reversal, low volatility, quiet (little-traded) stocks, trend, value, earnings yield, quality, growth and profit margin.

**The trading book.** Each pod has its own sub-account. Opposite orders are swapped at the same opening price, so neither pod is favoured, and only the remainder goes to the market. Three rules are checked on every trading day: pod accounts add up to the fund, every change is explained by price moves, costs or transfers, and pods are charged exactly what the fund paid. A stock with a missing price keeps its last value, and a stock that opens at its daily limit cannot be traded.

**The central desk.** It meets monthly and follows fixed arithmetic:

1. *Doubt short records.* Measured skill $s$ over $T$ years is pulled toward zero:

$$\hat{s} = s \cdot \frac{\tau^2}{\tau^2 + 1/T}, \qquad \tau = 0.5$$

2. *Lean toward skill.* Each pod's weight is $e^{4\hat{s}}$, reduced for pods that swing a lot.
3. *Make copycats share.* Pods whose results have a correlation of 0.70 or more split one seat.
4. *Cap* any pod at 40%.

The first step is a standard Bayesian estimate. It assumes most pods have little skill until a long record says otherwise.

**The AI agent.** Through AlphaLab's Conexus agent, a language model can write a new pod and send it to the hiring test. The test hides the last third of history and checks that earlier decisions do not change, then checks costs and copying. Passing earns a place on a waiting list. **The agent never controls money**, and the user must approve every step that runs code.

**Key design choices**

| Choice | Reason |
|---|---|
| Rules, not a language model, allocate money | Every decision can be repeated and explained |
| The simulated and real funds use the same desk code | A pass in the simulation says something about the real desk |
| Benched or unfunded pods keep a paper record | The desk can change its mind |
| Agent and screen read the same tool | They cannot disagree |

## 3. The lie detector: choosing rules where the truth is known

Tuning the desk on real results would invite overfitting. Instead I built thousands of simulated funds in which I decide who has skill, how long it lasts and who copies whom. I compared 270 rule sets, re-marked the best 20 on fresh funds, and confirmed the winner on a third set.

**A famous rule did not help.** Pod shops are known for cutting losing teams quickly. In my simulations this lowered the desk's risk-adjusted advantage from 0.93% to 0.66% a year, probably because it benches skilled pods after bad luck. The chosen rules never cut a pod.

I then tested the chosen desk on real 2022–2024 prices with **fake pods**. Skilled fake pods get a faint, controlled glimpse of next week's returns. That is cheating, and it is the point: I know exactly who has skill.

![200 simulated funds at each skill level. Lines show 95% ranges](figures/lie_detector.png)

With no skill present, the desk gained nothing and lost 0.16% a year moving money. With clear skill it beat an equal split in 90% of funds. The pod with the best first year was truly skilled in only 62% of funds when skill was faint. **The desk passed.**

## 4. Results on real pods

Rules, code and five predictions were locked with file hashes and committed before I opened 2025–2026.

| Way of sharing the money | 2022–2024 (seen) | 2025–2026 (unseen) | Largest fall, unseen |
|---|---|---|---|
| Desk | −9.5% | +3.8% | 17.6% |
| **Equal split, shared book** | −11.3% | **+13.1%** | **12.9%** |
| Equal split, separate accounts | −11.8% | +12.6% | 13.0% |
| Same risk for every pod | −10.9% | +11.1% | 14.0% |
| Chase last year's three winners | −3.3% | +20.8% | 16.2% |
| Average stock, no costs | −6.0% | +19.3% | 13.6% |

*Yearly return after commission, slippage and stamp duty.*

![Gains since January 2022. The shared book adds a little every month. The desk's lead vanished](figures/two_results.png)

**The shared book is reliable.** It saved 0.53% a year in the first period and 0.47% in the second. For a fund of ¥1 billion that is about ¥4.7 million a year, before market impact. The gain comes from arithmetic, not from a forecast.

**The desk failed.** Its lead at the end of 2024 lasted until mid-2025. It then lost ground in the second half of 2025 and again in 2026.

**The surprise was chasing winners.** I included it as an example of bad behaviour, and it did best in both periods. Its lead over an equal split on unseen data ranges from −5.5% to +27.8% a year, so it is not proven. Over both periods together the range is +2.4% to +15.8%, but I noticed it after seeing the results. It needs a fresh test.

**The pods themselves were weak.** Seven of the ten trailed the average stock in the seen period after costs. Pod Shop is a way to run and judge strategies, not a claim that these ones make money.

## 5. Why the desk failed

*This section was done after the unseen data was opened. It explains the result and does not test anything new. I changed no rule.*

![Pod skill before and after January 2025](figures/reversal.png)

**The ranking flipped.** The order of pods in 2025–2026 was closer to the reverse of the earlier order than to a repeat (rank correlation −0.54).

**The favourites were one bet.** Quiet stocks, Value and Low volatility held 73% of the money. Their correlation was 0.40 before 2025, below my copycat limit of 0.70, and rose to 0.68 after. The desk's money was spread over the equivalent of only two separate bets in the unseen period, against about eleven for the equal split.

**One explanation I rejected.** I first thought that skill which comes and goes would explain the failure. I simulated it, and the desk still gained. The cause was not fading skill alone, but a reversal that hit several related pods together. My simulated funds did not contain that case, so they could not warn me.

**Proof would take decades.** The gap between the desk and an equal split swings by 4.1% a year. Confirming a true gain of 1.5% a year at that noise level takes about 29 years.

## 6. Checks

| Check | Result |
|---|---|
| Second trading book, rebuilt from share counts, 1,093 days | Largest difference under one ten-billionth of the fund |
| Second desk calculation sharing no code, 55 meetings | Identical |
| Future prices rewritten at 12 random dates | No earlier result moved; every later one did |
| Pod decisions with and without the 2025–2026 data | All 1,510 earlier decisions identical |
| All ten pods in AlphaLab's own engine, stocks with complete data | Identical daily returns |
| Five locked predictions | All five correct |
| Trading book for strategies on different schedules, 24 random markets | Matches a separate share-count book; identical to the locked book when schedules match |
| Automated tests for this feature | 196 in Python, plus screen and agent-permission tests |

One prediction was that the desk's gain would be *too uncertain to prove*. It was correct, but the result was far worse than I expected.

**Would other choices change the verdict?** I repeated the unseen test 17 ways: half and double costs, no price limits, other desk settings, and leaving out each pod in turn. The shared book helped every time. The desk lost to an equal split in 16 of 17. The exception was a desk that remembers only one year, which again suggests that recent results matter more than long records.

**A fault found in AlphaLab.** My book and AlphaLab's engine agree exactly on complete data but differ on the full data by up to 0.66% in one day. The bundled data has 240 missing daily prices, and the engine loses a held stock's price move across such a gap. I opened a fix for it in pull request [#74](https://github.com/yuntingliu/quant-framework/pull/74).

## 7. Costs, risks and limits

- **One unseen period.** Eighteen months contain one change of market mood. Another period could favour the desk.
- **Not perfectly unseen.** The data file that ships with AlphaLab lists full-period results for similar strategies, and I had run AlphaLab's default momentum strategy on the full period while looking for bugs. No rule or pod was chosen using them.
- **A limited market.** The data covers 300 heavily traded, non-financial Chinese stocks picked by trading volume before July 2021. All of them still traded in July 2026, so companies that were delisted may be missing and returns may look better than reality. Every method uses the same stocks.
- **Approximate trading.** The data has no suspension flags or official price limits, so I infer limits from price moves. Costs are assumed at 0.125% per trade plus stamp duty on sales. I ignore market impact, which would matter for a large fund in quiet stocks.
- **Long only.** All pods fall when the market falls. Real pod shops hedge this away.
- **No live AI model was tested.** The agent demonstration uses a fixed script in place of a language model. I also built and locked a test of whether an AI could do the desk's job: 300 questions about invented funds where the skilled pods are known. I did not run it. On my laptop the first practice question was still unfinished after six minutes, so the full test would have needed 30 hours or more. This report therefore makes no claim about how well an AI would share out the money.
- **My first rule search was flawed.** It rewarded extra risk and made copycats look harmless. I corrected both before scoring any real pod, and the discarded result is saved.

**What the evidence supports.** Sharing a trading book saves money. A few years of results are not enough to choose between strategies, even for a careful method that passes its own tests.

**What to try next.** Run the locked AI test, which is included and ready. Limit hidden shared bets directly instead of only pairs of copies, and test a one-year memory. These two ideas come from this data, so they need new data to be judged. The screen already shows how many separate bets the desk really holds.

## 8. Using it

![Trading floor in the AlphaLab workstation, July 2025](figures/workstation_floor.png)

Pod Shop is a new **Fund** page in the AlphaLab workstation, in English and Chinese. The trading floor replays every decision day by day. In **Skill or luck?** the viewer sees the first year of eight fake pods, funds one, and then learns who had skill. `README.md` gives the run commands.

**Build your own fund** runs any 2 to 10 saved AlphaLab strategies, or my ready-made pods, as one fund. It shows which strategies are near copies, how much trading the shared book avoids, and an equal split next to the desk. Strategies keep their own daily, weekly or monthly schedule. The agent can do the same with `fund.build`, after the user approves.

![A user's own fund: AlphaLab's default strategy with four ready-made pods](figures/build_your_own_fund.png)

In this example Value and Earnings yield are near copies (correlation 0.79), and sharing one book saves only 0.10% a year because just 2.5% of trading is avoided. The saving in section 4 came from ten pods that trade weekly. I added this tool after the study. It uses the same desk rules but changes none of the locked files, and its results are past data, not new evidence.
