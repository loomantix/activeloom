# Run-to-run variance in grill chains

An `hgrill` chain runs `grill` or `product-grill` on each configured engine in turn, then a driver reconciles the disputed calls and posts an assumptions block for the issue owner to sign off (see [Herd orchestration](herd-orchestration.md#hgrill-issue--automated-grill-chain)). This page reports what happened when the same issues were grilled more than once, and what the disagreements between passes look like. It is a small, observational study. Read every number with the sample size next to it.

## What was studied

- **Corpus.** Grill decision and reconcile comments posted since August 2026 in one consumer repository: 617 comments on 154 issues, 121 of them with a reconcile.
- **Replicates.** True same-kind replicates are rare. Two issues qualify: one grilled three times, and one grilled twice plus an aborted third chain. Nine further issues had a `product-grill` followed by a `grill`; that is a sequence, not a replicate, and is not counted as one.
- **Coded sample.** 12 reconciled chains: the replicates above plus a same-day batch of re-grills. Every disputed call in those 12 reconciles was coded by which passes held which position, and by whether the reconcile or the driver flagged a wrong premise.
- **Pass order.** Every chain used the default order: Claude ran pass 1, Codex pass 2, Gemini pass 3.
- **Coder.** One person coded every disputed call, from the 12 reconcile comments only.
- **Supplementary evidence.** Four findings below also draw on material outside those reconciles: the aborted chain's pass-1 decision comment (it never reached a reconcile), one session watched live, and a driver refusal before pass 1. Each such finding says where its evidence comes from; none of it is counted in the 62 coded disputes.

## The main confound: engine and pass position are the same thing here

Claude always ran pass 1. So every statement below about "pass 1" is equally a statement about "Claude", and the data cannot separate the two. A pass-1 position that later passes overturn could reflect that engine's priors, or simply being first: pass 1 has nothing to critique, while passes 2 and 3 read the earlier proposals and react to them. **Nothing on this page shows that one vendor's model is weaker than another's.** Separating engine effect from position effect needs chains with the pass order rotated, which this data does not have.

## Findings

### Who disagreed with whom

The 12 chains produced **62 disputed calls** (33 technical, 29 product).

| Pattern                                        | Calls | Share of 62 |
| ---------------------------------------------- | ----- | ----------- |
| Pass 1 alone: passes 2 and 3 agreed against it | 40    | 65%         |
| Pass 3 alone changed or added the call         | 12    | 19%         |
| All three passes differed                      | 9     | 15%         |
| Merged two positions                           | 1     | 2%          |

Caveat: these are disputes as the reconcile comments report them. The driver writes those comments and may under-report. Calls the passes agreed on were not sampled, so the base rate of agreement is unknown.

### Replicates returned pass 1's earlier position

On one issue's data-attribution call, pass 1 proposed the weaker option in **3 of 3** separate chains, two of them with the same position. In both chains where the later passes ran, they overturned it, and the owner kept the stricter option both times. On a prerequisite call (whether to drop a blocking dependency), pass 1 dropped it in **2 of 2** chains where it came up; the later passes restored it the first time, and the second chain was aborted before they ran. Both counts include the aborted chain's pass-1 decision comment.

So on these contested calls, re-running the chain returned pass 1's earlier position rather than a fresh one. That is a recurrence, not a measure of dependence: whether replicate chains are independent samples is unresolved. n is 3 chains on one issue, and because of the confound above, "pass 1's priors" could be "Claude's priors" or "the first pass's priors".

### Owner decisions held across replicates

- First replicated issue: the later chain reversed **0 of 5** owner calls. One call widened, and the owner had left it open at sign-off.
- Second replicated issue: across three chains, **0 of 5** owner calls were reopened. Each later chain added 1 to 4 new, peripheral disputes.

Re-runs added new calls; they did not reverse old ones. n is 2 issues.

### Briefing can lead a pass to propose reversing an owner call with no new fact

The aborted third chain's pass 1 argued for reversing an owner decision. The chain was aborted before any later pass or reconcile ran, so the owner decision stood; this is a proposed reversal, not a completed one, and it is consistent with the 0 reversals above. The argument it used had already appeared in the earlier reconcile as the "strongest case" for the option the owner then rejected. Two things in the setup left room for it, though this one case cannot show either caused it: the brief tells each pass to treat earlier passes' decisions in the chain as proposals and to reopen any call it disagrees with, and says nothing about owner sign-offs from an earlier chain, so it neither invites nor forbids reopening them; and the driver's standing reply, "accept all recommendations as given", would have turned pass 1's proposals into decisions had the chain continued. One case, taken from that pass's decision comment.

### One challenge question moved every call it touched

In the one session watched live (evidence outside the coded reconciles), the driver's "what are the most controversial calls?" question led pass 1 to re-pick **4 of 4** calls toward a narrower or conditioned option. Its first summary did not survive one probe. n is 1 session.

### The reconcile never overturned the last pass

The reconcile treats the two kinds of dispute differently: it re-decides a technical dispute, but for a product dispute it only records the options and recommends one, and the owner chooses at sign-off. The two outcomes are reported separately:

- **Technical disputes:** the reconcile changed the applied call, the last pass's, in **0 of 33**.
- **Product disputes:** the reconcile recommended an option other than the applied one in **0 of 29**. The owner's later choice is not part of this count.

The 62 disputes include the 21 calls (34%) where pass 3 stood alone or all three differed. Several explanations fit, and they can coexist: the last pass, which sees every earlier proposal, may be the best informed; the reconcile may anchor on whatever is already applied; or the driver and the last pass may apply the same decision criteria independently. This data cannot tell them apart.

### Most disputes were judgment, not fact

**7 of 62** disputes (11%) traced to a wrong factual premise: a list said not to exist that did, a column that did not exist, a constraint that conflicted with an existing deletion path, a misread of another issue's scope, and similar. **6 of the 7** came from pass 1, and one, a partial error, from pass 3. The other 55 (89%) were about scope, strictness or wording. Classifying fact against judgment is itself a judgment, made by one coder.

### Disagreements had a direction

Pass 1 tended toward shipping sooner and being more permissive: a weaker check, dropping a blocker, broader wording. On technical calls, passes 2 and 3 moved toward fail-closed, narrower positions, such as exact-scope matching, neutral error wording, and claiming no outcome when the result is uncertain. On product scope, pass 3 cut scope several times, and on one issue it changed the outcome from "settled" to "don't build". These are qualitative observations from the same 12 chains, and they carry the same confound: they describe positions, not engines.

### Re-dispatches came from queue state that outlived the sign-off

Both accidental re-runs had the same cause: the issue still looked queued after the owner had signed off.

- The chain's skip check treats an issue as waiting only while it carries the hold label, and sign-off removes that label. A `needs: grill` or `needs: product-grill` label still on the issue puts it back in the queue.
- A chain wrote its own re-entry rule ("if the prerequisite is still open, record blocked and stop"). A later chain ran in full anyway, with the prerequisite still open: nothing reads such a rule.
- On one issue the hold label had been removed but the callout was never flipped from `[!IMPORTANT]` to `[!NOTE]`, so the sign-off was only half recorded. The driver noticed and refused before pass 1.

Each chain took about 15 to 20 minutes, so an accidental re-run is cheap in time but not in owner attention.

## Caveats

- **Engine and position are fully confounded**, as described above.
- **Small n.** 12 coded chains; 2 issues with true replicates; several findings rest on a single session.
- **Reported disputes only.** Coded from reconcile comments, which the driver writes; agreed calls were not sampled.
- **One coder**, including for the fact-versus-judgment split.
- **One consumer repository** and one default engine order; the coded chains all ran within about six weeks.

## What this suggests

These are proposals, not settled practice:

1. **Treat a sign-off as final in the queue.** A newer sign-off should stop dispatch whatever labels remain, sign-off should clear the `needs:` labels and flip the callout in one step, and any re-entry rule a chain writes should run as a pre-dispatch check.
2. **Make owner calls binding inputs.** Allow a pass to reverse an owner decision only when it cites a fact that is new since the sign-off and was not already the reconcile's "strongest case".
3. **Rotate engine order on some chains**, so engine effect can be separated from position effect.
4. **Test whether the chain works as a three-engine vote.** The hypothesis: calls where passes 2 and 3 agree against pass 1 (65% here) need less owner attention, and calls where all three differ or pass 3 alone changed the call (34%) belong at the top of the sign-off. This study measured how often each pattern occurred, not how often each pattern was right, and passes 2 and 3 see earlier answers, so their agreement is not independent confirmation. Validate against owner outcomes before triaging by pattern. Re-running whole chains for more votes also looks like poor value, since in the replicates here pass 1 repeated its earlier position. **Status:** hgrill now labels each call's agreement pattern and orders each section of the assumptions block by it; nothing is shortened. Shortening converged calls waits for validation against owner outcomes, after roughly 30 signed-off labelled disputes, some from rotated chains: an exploratory count, not a power calculation.
5. **Make the reconcile blind to order.** Present positions without engine, pass or "applied" labels, then check each outcome separately: whether technical calls are still never changed (0 of 33 here), and whether product recommendations still never differ from the applied option (0 of 29 here).
6. **Record the challenge question, and repeat it.** The driver already asks it at each pass's first summary. Record the exchange and every call it re-picked in the pass's decision comment, and ask it again before each revised summary, not only the first.
7. **Have pass 1 cite a source location for each premise it relies on.** Most wrong premises were pass 1's. The grill skill already tells every pass to look facts up and to check stated behavior against the code, but no pass is required to re-check each premise it inherits from an earlier pass; a cited location makes that check cheap. The coding did not track which code later passes read.
