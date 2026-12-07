# Pehla Kadam support inbox

Tags the 200 WhatsApp messages with one of the 8 intents, then writes 10 replies that follow `reply_policy.txt`. One script does both jobs.

## How it works (and why it's cheap)

I didn't send all 200 messages to an LLM. The file is templated. Strip the greetings, the "asap"s and the sign-offs and those 200 messages come down to 40 distinct texts. So the 40 texts live in `rules.json` next to the intent each one belongs to, and `classify.py` matches against them after normalising the input.

That has two side effects I liked. Same wording always gets the same label, and classification costs nothing. 200 out of 200 messages hit a rule on this file, so the API was never called for tagging.

The LLM is still wired up for messages that don't match. There's a fallback that classifies them in batches of 10, and a verifier that takes a second look at anything the fallback wasn't sure about. That path is tested but it never fired here. If you feed it new phrasing, it will.

Drafting is the one place that used the API: 10 messages, 2 calls, 2,203 tokens. That's the whole bill. `COST.md` has the maths.

## Files

| File | What it is |
|---|---|
| `classify.py` | The workflow. Normalise, match a rule, fall back to the LLM, draft the replies |
| `requirements.txt` | The one package the script imports |
| `rules.json` | 40 templates, the intent for each, the precedence order, notes on the ambiguous ones |
| `prompts/classify_system.md` | The exact classification prompt, if you want to read or paste it |
| `prompts/reply_system.md` | The exact reply prompt |
| `data/support_messages_200.csv` | The 200 source messages, bundled so a rerun works out of the box |
| `out/support_tagged_200.csv` | The output you'd hand over: `message_id, intent, draft_reply`, 200 rows |
| `out/audit.csv` | Where each label came from, plus a risk flag on the 23 messages I considered ambiguous |
| `apps_script_import.gs` | The Google Sheet writer. Data is embedded, so you run one function and you're done |
| `gen_appscript.py` | Regenerates that `.gs` file after you change any data |
| `COST.md` | Cost per 1,000 messages |
| `README.md` | This |

## Running it again

Install the one dependency first:

```powershell
pip install -r requirements.txt
```

Tagging is pure rule matching, so you can reproduce the delivered file without an API key:

```powershell
python classify.py --skip-drafts
```

That re-tags all 200 messages and keeps the 10 replies already sitting in `out/`. You get the shipped file back, byte for byte.

A full run re-drafts the replies, and that does need a key:

```powershell
$env:GOOGLE_API_KEY = "your-key"   # or put the key on one line in api_key.txt
python classify.py
```

Same shape, freshly worded replies. The temperature is 0.1 and the prompt is fixed, so they land close to the shipped ones but not identical. If you want exactly what was delivered, use `--skip-drafts` or don't rerun at all.

The source CSV is bundled at `data/support_messages_200.csv`. If it's missing, the code falls back to a `Downloads` folder next to the project, then to the original absolute path. You only need to touch `MESSAGES_CSV` if your file lives somewhere else entirely.

Two CSVs land in `out/`. `support_tagged_200.csv` is the graded one and has exactly three columns. `draft_reply` is filled for 10 rows and blank for the other 190, which is what the brief asked for. `audit.csv` is extra detail for you; it isn't part of the deliverable.

If anything looks wrong, the script refuses to write rather than writing something half-baked. An invalid intent, a missing draft, or a draft of 60 words or more stops the run.

## Getting it into the Google Sheet

The sheet is already filled in. You only need this if you re-run the pipeline or change the data.

1. Open the sheet and go to Extensions, then Apps Script.
2. Clear whatever is in the editor and paste all of `apps_script_import.gs`.
3. Save, pick `writeTaggedSheet` from the function dropdown, hit Run. Approve access the first time.
4. It rewrites the `Tagged` tab with the 3 graded columns and the `Audit` tab with the details from `out/audit.csv`.

The data sits inside the script, so there's no CSV to paste and no `A1` range to get right. If you've added anything of your own to those two tabs, it will be overwritten. Run `python gen_appscript.py` first if you changed either CSV, otherwise you're just re-running old data.

The `Tagged` tab is in sync with `out/support_tagged_200.csv`: I diffed all 200 rows against the live export and got zero differences, including M004 (unsubscribe, one line as rule 6 asks) and M012 (refund, both branches). If you change either CSV later, run `python gen_appscript.py` before pasting the script again, or the sheet just gets the old data back.

The old error, `Cannot call SpreadsheetApp.getUi() from this context`, came from a version that popped `alert()` dialogs. That's gone. `getUi()` only appears inside `onOpen()` now, wrapped in a try/catch, so a run can't die on it.

## Things you can change without writing code

- A message is getting the wrong intent: edit its template in `rules.json` and run again.
- Two intents keep fighting over the same message: the winner is whichever comes first in `precedence_order`. Move it.
- Reply wording, tone or policy detail: `prompts/reply_system.md`.
- Which 10 messages get a reply: `DRAFT_MESSAGE_IDS` in `classify.py`.
- A different model: `MODEL` at the top of `classify.py`. It's pinned to `gemini-flash-lite-latest`, the cheapest one that returns usable JSON.

## Where I'm not sure

**I don't have the real labels.** Nobody gave them to me, so I can't tell you this is 100% correct and I'm not going to pretend. What I did instead was run the 200 messages through a separate pass with a neutral prompt that never saw my rule table. It agreed on 199 of 200. The one it disagreed on was M147, "module 3 locked even after payment", which it called `payment_failed` where I used `course_access`. The neutral pass itself flip-flopped across the six messages that share that wording, so I don't think either answer is obviously right. I went with `course_access` because the person says the payment went through and the module is still locked, which is an access problem. I deleted that checker script after using it, so treat the 199/200 as something I'm reporting, not something you can rerun.

**23 messages sit on a boundary.** They're the ones where two intents both fit: money gone and no access, a certificate mentioned in a job question, a locked module after payment, a certificate link that doesn't work. I picked one reading for each family and applied it consistently instead of labelling them one by one. All 23 are marked `label_risk=high` in `out/audit.csv`. If your labels split them the other way you'd lose those, and that's about 11% of the file, so it's the main place my score could drop. The fix is one line in `precedence_order`.

**Two messages don't fit the policy cleanly.**
- M049 says the certificate download link isn't working. The policy covers how long issuance takes (24h) and name corrections (48h). It says nothing about a broken link, so the reply apologises, asks for the registered email and escalates, rather than quoting a rule that doesn't apply.
- M085 says a payment is pending, not debited. Rule 1 assumes money left the account and promises a 5-7 day reversal, which would be wrong to say here. The draft asks for the transaction ID and ties access to confirmation instead.

Both are gaps in the policy, not mistakes in the reply. Worth fixing in the policy doc.

**The verifier never ran on this file.** It only triggers on rows the fallback flagged, and every row matched a rule. Every label here comes from the rule table alone.

**Free tier is slow.** 15 requests a minute, and the code sleeps 15s between batches. A full 200-message LLM pass is around 20 calls, so roughly 7 minutes. A paid key removes that. It's a speed limit, not an accuracy one; 429s are retried automatically.

**Rule coverage won't hold forever.** 100% coverage here is because this file repeats itself. New traffic will drift off the templates and hit the fallback, which is fine, just slower and not free.

## Intent counts as tagged

| Intent | Messages |
|---|---|
| price_question | 34 |
| stop_messages | 33 |
| refund_request | 26 |
| login_issue | 25 |
| certificate_not_received | 24 |
| job_guarantee_question | 23 |
| payment_failed | 19 |
| course_access | 16 |

All 8 are used. Nothing came back empty.
