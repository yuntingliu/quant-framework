# AI disclosure

**Tool.** Claude (Anthropic, model Claude Opus 5.6), used in the Claude app in December 2026.

**What I decided.** I rejected Claude's first project, a drawdown planner called Mandate Desk, and asked for
something found in a real quant hedge fund. I chose the Pod Shop from its suggestions. When it was built I asked
what its use was inside AlphaLab. Claude pointed out that users could not run their own strategies as a fund and
proposed the **Build your own fund** tab, which I approved.

**What the AI did.** Claude suggested the ideas, designed the method, wrote the code, tests and screen, ran
the experiments, and drafted the report, figures and this log. Claude also proposed and built the test of an AI
against the desk. I chose not to run it because it needed too long on my laptop.

**What the AI did not do.** No result comes from a language model's judgement. Every reported number is
computed by the code in this pull request. The saved agent trace uses a scripted stand-in for the language
model and says so.

**GitHub contributions.** My GitHub pull requests were also written with Claude's help, including the bug fixes
#72 to #75. Their commits name it as author or co-author. I used AI assistance to test the code for my peer
reviews, and those reviews say so.

**Errors found while working with the AI**

| Problem | How it was found | Fix |
| --- | --- | --- |
| The first rule search rewarded extra risk when no pod had skill | Its winner "gained" in funds with no skill | Risk is now charged for directly. The search was repeated and the old result kept |
| Simulated copycats were usually copies of skilled pods, so copying looked harmless | The search preferred to ignore copycats | A copycat now copies any pod and shares its skill |
| The fund could overspend when a stock could not be sold | Comparison with AlphaLab's engine | Purchases shrink to the money available |
| The first explanation for the desk's failure was wrong | A simulation of fading skill did not reproduce it | The report gives the explanation the data supports and names the rejected one |

**What I checked myself**

- I ran the module myself.
- I tried it with different strategies, not only the ones that come with it.
- I read through the code, looking for possible optimisations.
- I read all the documentation included with the project.
