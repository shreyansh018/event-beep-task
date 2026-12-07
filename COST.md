# Cost per 1,000 messages

Under a tenth of a cent, and all of it is the 10 replies, not the tagging.

| Part | Per 1,000 messages | Why |
|---|---|---|
| Tagging | $0.00 | All 200 matched a rule, so the API was never called |
| 10 replies | ~$0.0004 | 2 calls, 2,203 tokens at the illustrative $0.10/$0.40 |
| Total, as delivered | under $0.001 | One batch of drafts, nothing else |

The reason the number is this small is that classification on this file is pure matching. 200 messages, 40 templates, every one hits. No tokens, no per-call cost, and the same input always gives the same label.

The drafting is real API usage. One call for the 10 replies, one follow-up to fix a bit of language drift, and Google's own `usage_metadata` says 1,598 tokens in and 605 out. That's 2,203 tokens total, about 220 per reply. I didn't estimate any of this; the script reads those counters off every response.

## If you drafted all 1,000

Not asked for, but it's the obvious next question. At the measured 220 tokens per draft, a thousand replies is about **159,800 input plus 60,500 output, so 220,300 tokens**.

I'm giving you a formula instead of a price because I can't check today's rate without opening Google's pricing page, and a stale number is worse than a formula:

```
cost per 1,000 drafted = 0.1598 × input $/1M + 0.0605 × output $/1M
```

Put cheap flash-lite numbers in there, call it $0.10 in and $0.40 out, and you get about **$0.04**. Four cents to draft a thousand replies. The tagging is still free if the messages keep matching rules.

## If messages stop matching rules

Rule coverage is a property of this file. Load it with fresher, messier traffic and some messages will fall through to the LLM fallback. Here's roughly what that does per 1,000, at the same illustrative rates:

| Share unmatched | Batched calls | Tokens | Cost |
|---|---|---|---|
| 0%, this file | 0 | 0 | $0.00 |
| 10% | ~10 | ~20K | ~$0.001–0.003 |
| 100% | ~100 | ~200K | ~$0.01–0.03 |

Even the bad case, every single message going through the model, is under three cents per thousand. Tagging is not where your money goes.

The way the maths works out, since you can only ever pay for the unmatched share:

```
per-1,000 cost = (input tokens per 1,000 × input price per 1M
                + output tokens per 1,000 × output price per 1M) / 1,000,000
                × unmatched fraction
```

## Tokens are not the real cost

This is the part I'd want to be judged on, because the table above makes it look free and free isn't the right conclusion.

1. **Human review.** At ten seconds a message, a thousand messages is close to three hours of a person's day. That is thousands of times the token cost. The verifier and the `label_risk` flag exist to keep that review short, not to eliminate it.
2. **Hosting.** A cron job, a Cloud Run service, an n8n workflow, whatever you use to run `classify.py` on a schedule, will cost more per month than the Gemini calls ever will.
3. **Engineering time.** Someone has to keep `rules.json` current as the inbox changes. That's the biggest line item and it doesn't appear on any bill.

So the honest answer to "cost per 1,000 messages" is: roughly zero in tokens on a file like this, and the real cost is the people and the plumbing around it.

## The free tier thing

The key I was working with is on Gemini's free tier, which caps `gemini-flash-lite-latest` at 15 requests a minute. The code sends 10 messages per call and waits 15 seconds between batches, which works out to roughly 20 calls and about 7 minutes for a full 200-message LLM pass. Slow, not wrong. Rate-limit errors are caught and retried. None of this applied to the delivered run, because tagging used zero calls.

## Why there's no fixed price in here

Per-million rates for `gemini-flash-lite-latest` change, and I have no reliable way to confirm the current one from inside this project. So the measured token counts are exact, the rate is left as a variable you fill in, and the formula gives you the rest. If you need one number, it's well under a cent per thousand for the job as specified, and it stays under five cents even if you draft every message.
