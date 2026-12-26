## D-plain-prose — a report is written for an intelligent reader outside the field

**The problem.** A report that draws on specialist literature could pass every check and still be too
dense to use. The writer prompt was one cause, and the cause is checkable in the text it replaced:

- `REPORT_SKELETON` capped the conclusion at "two to four plain-language sentences". The same item
  required an answer to every part of the question, a citation or inference label on each sentence, and
  the strongest opposing view. A cap on the number of sentences puts no limit on their length, so the
  way to satisfy both demands is to write a few very long sentences.
- `WRITER_SYSTEM` asked for "short paragraphs" and said nothing about sentence length, technical terms,
  or where statistics belong.
- `WRITER_CLAIM_UNIT` notes that the conclusion, the key findings and the body restate the same claims.
  Nothing told the writer that only one of those places needs the full statistics.

**Decision.** `prompts.WRITER_PLAIN_PROSE`, composed into `WRITER_SYSTEM`. The rules adapt ASD-STE100
(Simplified Technical English):

- one idea in each sentence, under 20 words where possible, with 30 as the ceiling;
- the meaning of a result before its statistics;
- the full detail of a finding once, in the topical section that argues it;
- technical terms explained where they first appear, then used consistently;
- active voice, no idioms, no strings of stacked nouns, short paragraphs.

The conclusion is now bounded at about 150 words instead of by a sentence count. This amends item 1 of
the frame in D-report-template. Everything else in that frame stands.

**Three rules protect accuracy.** They are load-bearing and pinned by `tests/test_writer_template.py`.

1. *A split sentence repeats its marker.* The claim check pairs a sentence with the sources it cites
   (D-claim-level-verification). A half left without a marker would go unchecked. The rule also covers an
   opening sentence that sums up the findings after it.
2. *A limiting condition stays in the sentence it limits.* The claim check marks a sentence that drops a
   qualification as contradicted. A caveat moved to the next sentence would produce that finding, and
   would mislead a reader who quotes the first sentence. This rule outranks the length ceiling.
3. *The rules govern only text the writer is already writing.* They give no licence to restyle a passage
   no fix task implicates, so the scope rule of D-scoped-revision and D-ops-revision is unchanged. Where
   a fix would lengthen a sentence that is already long, the writer splits that sentence.

**Why the system prompt.** The reason is the one D-report-template gives for the frame. Every writer call
shares it, so a replacement paragraph in a late revision meets the same standard as the first draft.

**Cost.** Shorter sentences mean more cited sentences, so the claim check has more pairs to judge.
`claim_check.max_pairs` still bounds them.

**Deliberately not done.**

- *No separate rewriting pass at the end.* It would change every sentence after the critics had approved
  them, so the shipped text would be text nobody reviewed.
- *No mechanical length check, no critic category and no severity change.* A finding on sentence length
  would spend review rounds on style, and would press a writer to cut a caveat to clear it.
- *No request for analogies.* An analogy is a claim no source supports, so it would draw findings.

**Residuals.** This is a prompt, not a guarantee. A long sentence that no task names survives revision,
because rule 3 protects it. A seeded report keeps its own style for the same reason.
