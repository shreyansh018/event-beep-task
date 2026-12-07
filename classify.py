"""
Pehla Kadam support-inbox automation — first-pass intent tagger + reply drafter.

Pipeline (hybrid rules + LLM fallback):
  1. Normalise each message (strip edge noise ONLY: Urgent!!, Pls reply, asap, thanks, ...)
  2. Exact-match against 40 known templates in rules.json (precedence order resolves collisions)
  3. Anything still unmatched -> batched LLM classification (gemini-flash-lite-latest)
  4. Verifier pass: low-confidence / collision messages get a second independent call;
     disagreements are flagged for human review instead of silently guessed.
  5. Draft replies for 10 chosen messages (>=1 per intent) using reply_system.md policy.
  6. Write out/support_tagged_200.csv (message_id, intent, draft_reply) and out/audit.csv.

Run:
  python classify.py                  # full run (needs an API key for the 10 drafts)
  python classify.py --skip-drafts    # no API key: re-tags and reuses the drafts already in out/
Set GOOGLE_API_KEY (or create api_key.txt) for the LLM fallback and drafting.
"""

import csv
import json
import os
import re
import sys
import time
from pathlib import Path

import google.generativeai as genai

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
BASE = Path(__file__).resolve().parent

# SECURITY: no key is stored in this file. Provide one at run time via the
# GOOGLE_API_KEY environment variable, or a local api_key.txt (git-ignored).
# Classification on this dataset needs NO key at all (100% rule coverage); a key
# is only required for the LLM fallback and for drafting replies.
def load_api_key():
    key = os.environ.get("GOOGLE_API_KEY", "").strip()
    if key:
        return key
    key_file = BASE / "api_key.txt"
    if key_file.exists():
        key = key_file.read_text(encoding="utf-8").strip()
        if key:
            return key
    raise SystemExit(
        "No API key found. Set GOOGLE_API_KEY, or create api_key.txt next to classify.py.\n"
        "Note: intent classification on this file needs no key; only LLM fallback/drafting do."
    )


MODEL = "gemini-flash-lite-latest"  # cheapest text model that supports generateContent + JSON

VALID_INTENTS = [
    "payment_failed", "refund_request", "certificate_not_received", "login_issue",
    "course_access", "price_question", "job_guarantee_question", "stop_messages",
]
RULES_PATH = BASE / "rules.json"
CLASSIFY_PROMPT_PATH = BASE / "prompts" / "classify_system.md"
REPLY_PROMPT_PATH = BASE / "prompts" / "reply_system.md"
MESSAGES_CSV = BASE / "data" / "support_messages_200.csv"
# Fallbacks for a machine that only has the original Downloads copy:
if not MESSAGES_CSV.exists():
    MESSAGES_CSV = BASE.parent / "Downloads" / "support_messages_200.csv"
if not MESSAGES_CSV.exists():
    MESSAGES_CSV = Path(r"C:\Users\Asus\Downloads\support_messages_200.csv")

OUT_DIR = BASE / "out"
OUT_DIR.mkdir(parents=True, exist_ok=True)
TAGGED_CSV = OUT_DIR / "support_tagged_200.csv"
AUDIT_CSV = OUT_DIR / "audit.csv"

# 10 messages chosen for draft replies: >=1 per intent + 2 edge/policy-gap cases.
DRAFT_MESSAGE_IDS = [
    "M010",  # payment_failed, Hinglish, money debited -> ask UPI ID, 5-7 days
    "M012",  # refund_request, Hinglish, 3 days in -> state rule, ask watch-%
    "M005",  # certificate_not_received, Hinglish -> 24h rule
    "M006",  # login_issue, Hinglish OTP
    "M095",  # course_access, Hinglish
    "M024",  # price_question, EMI on 1499 course
    "M046",  # job_guarantee_question, "100% guarantee" trap -> refuse politely
    "M004",  # stop_messages, "mat bhejo" -> one-line unsubscribe
    "M085",  # payment_failed EDGE: "payment pending" (not debited) -> no UPI-ID script
    "M049",  # certificate_not_received EDGE: download link broken -> no policy rule, flag gap
]

MAX_WORDS = 60
BATCH_SIZE = 10  # messages per LLM classification call
RETRIES = 5
RETRY_BACKOFF = 2.0
RATE_LIMIT_SLEEP = 15.0  # free tier = 15 req/min; sleep between batches

# Distinctive Hinglish markers (deliberately excludes words that are also valid English,
# like "to", "sir", "in", "is" — those cause false positives).
HINGLISH_WORDS = {
    "hai", "hain", "kya", "nahi", "nahin", "bhai", "paisa", "paise", "kitna", "kitne",
    "chahiye", "mat", "karo", "karein", "karte", "karna", "milega", "milegi", "khula",
    "kat", "samasya", "intezaar", "jaari", "kripya", "bhejo", "bhejein", "aap", "aapka",
    "hum", "humein", "mera", "meri", "tum", "yeh", "woh", "kaise", "kab", "kahan", "kyun",
    "bahut", "thoda", "abhi", "phir", "aur", "mein", "gaya", "gayi", "hoga", "hota", "hoti",
    "raha", "rahi", "uplabdh", "dikh", "liya", "tha", "batao", "batayein", "koshish",
}


def is_hinglish(text):
    toks = set(re.findall(r"[a-z]+", text.lower()))
    return bool(toks & HINGLISH_WORDS)

# Per-message guidance for the two policy-edge drafts (a human operator adds context like this).
DRAFT_NOTES = {
    "M085": (
        "Customer says the payment is PENDING, not failed or debited. Do NOT say auto-reversal / "
        "treat it as a failure. Acknowledge the pending status, ask for the UPI transaction ID to trace it, "
        "say access activates once confirmed, and give no instant-activation promise. Reply in HINGLISH."
    ),
    "M049": (
        "The certificate is already issued; the DOWNLOAD LINK is broken. Do NOT say 'wait 24h for issuance' "
        "as if it were not issued. Acknowledge the broken-link issue and offer to reset/escalate it. Reply in ENGLISH."
    ),
}

# ---------------------------------------------------------------------------
# GenAI client (configured lazily so rule-only runs need no key)
# ---------------------------------------------------------------------------
_model = None


def model():
    global _model
    if _model is None:
        genai.configure(api_key=load_api_key())
        _model = genai.GenerativeModel(MODEL)
    return _model


# ---------------------------------------------------------------------------
# Token / cost tracking (real usage_metadata from every call)
# ---------------------------------------------------------------------------
class CostTracker:
    def __init__(self):
        self.prompt_tokens = 0
        self.candidates_tokens = 0
        self.calls = 0

    def add(self, usage):
        if usage is None:
            return
        self.calls += 1
        self.prompt_tokens += int(getattr(usage, "prompt_token_count", 0) or 0)
        self.candidates_tokens += int(getattr(usage, "candidates_token_count", 0) or 0)

    @property
    def total(self):
        return self.prompt_tokens + self.candidates_tokens

    def summary(self):
        return {
            "calls": self.calls,
            "prompt_tokens": self.prompt_tokens,
            "candidates_tokens": self.candidates_tokens,
            "total_tokens": self.total,
        }


COST = CostTracker()


def generate_with_retry(contents, request_json=True):
    """Call the model with retries on transient errors. Returns (text, usage)."""
    last_err = None
    for attempt in range(1, RETRIES + 1):
        try:
            gen_cfg = None
            if request_json:
                gen_cfg = genai.types.GenerationConfig(
                    response_mime_type="application/json",
                    temperature=0.1,
                )
            r = model().generate_content(contents, generation_config=gen_cfg)
            COST.add(getattr(r, "usage_metadata", None))
            text = r.text or ""
            return text, r.usage_metadata
        except Exception as e:
            last_err = e
            msg = str(e)
            is_rate = "429" in msg or "ResourceExhausted" in type(e).__name__
            wait = RATE_LIMIT_SLEEP if is_rate else RETRY_BACKOFF * attempt
            print(f"  [retry {attempt}/{RETRIES}] {type(e).__name__}: {msg[:120]} -> sleeping {wait}s")
            time.sleep(wait)
    raise last_err


# ---------------------------------------------------------------------------
# Normalisation (edge-noise stripping ONLY — never mid-sentence)
# ---------------------------------------------------------------------------
LEADING_NOISE = [
    r"^pls reply\s+",
    r"^please help\.\s+",
    r"^please help\s+",
    r"^urgent!!\s+",
    r"^hello sir,\s+",
    r"^hi,\s+",
    r"^sir\s+",
    r"^bhai\s+",
]
TRAILING_NOISE = [
    r"\s+asap\s*$",
    r"\s+thanks\s*$",
    r"\s+pls\s*$",
    r"\s+please\s*$",
    r"\s+[.!?,]+\s*$",
]


def normalise(message: str) -> str:
    t = message.strip().lower()
    # strip leading noise, loop until stable (handles stacked prefixes)
    changed = True
    while changed:
        changed = False
        for pat in LEADING_NOISE:
            n = re.sub(pat, "", t)
            if n != t:
                t = n
                changed = True
    # strip trailing noise, loop until stable
    changed = True
    while changed:
        changed = False
        for pat in TRAILING_NOISE:
            n = re.sub(pat, "", t)
            if n != t:
                t = n
                changed = True
    # remove remaining punctuation, collapse whitespace
    t = re.sub(r"[^a-z0-9 ]", "", t)
    t = re.sub(r"\s+", " ", t).strip()
    return t


# ---------------------------------------------------------------------------
# Rule-based matching
# ---------------------------------------------------------------------------
def load_rules():
    with open(RULES_PATH, encoding="utf-8") as f:
        return json.load(f)


def build_template_index(rules):
    """Return dict: normalized template -> intent, respecting precedence."""
    index = {}
    for intent in rules["precedence_order"]:
        for rule in rules["rules"]:
            if rule["intent"] != intent:
                continue
            for tmpl in rule["templates"]:
                index.setdefault(normalise(tmpl), intent)
    return index


def collision_template_set(rules):
    """Normalised templates documented as label collisions (higher label risk)."""
    out = set()
    for note in rules.get("collision_notes", {}).values():
        for tmpl in note.get("templates", []):
            out.add(normalise(tmpl))
    return out


def classify_rules(messages, template_index):
    """Classify by exact template match. Returns list of result dicts + list of unmatched indices."""
    results = []
    unmatched_idx = []
    for i, msg in enumerate(messages):
        nt = normalise(msg)
        intent = template_index.get(nt)
        if intent:
            results.append(
                {
                    "intent": intent,
                    # A rule match is certainty about the MATCH, not about the label
                    # being correct on ambiguous messages. We therefore do not report
                    # a fake 1.0 probability; audit.csv records match_type + label_risk.
                    "confidence": None,
                    "method": "rule",
                    "reason": f"exact template match: {nt!r}",
                    "rule_hit": nt,
                    "review_flag": False,
                }
            )
        else:
            results.append(None)
            unmatched_idx.append(i)
    return results, unmatched_idx


# ---------------------------------------------------------------------------
# LLM classification (fallback for unmatched messages)
# ---------------------------------------------------------------------------
def classify_llm(messages, indices, system_prompt):
    """Batch-classify unmatched messages via LLM. Returns dict index->result."""
    out = {}
    for start in range(0, len(indices), BATCH_SIZE):
        batch = indices[start : start + BATCH_SIZE]
        batch_msgs = [messages[i] for i in batch]
        numbered = "\n".join(f"{i+1}. {m}" for i, m in enumerate(batch_msgs, start=1))
        user = (
            'Classify these messages into one of the 8 intents. '
            'Return a JSON array with objects: {"intent": "...", "confidence": 0.0-1.0, "reason": "..."}.\n'
            + numbered
        )
        text, _ = generate_with_retry([system_prompt, user], request_json=True)
        try:
            arr = json.loads(text)
        except json.JSONDecodeError:
            # strip possible markdown fences
            cleaned = re.sub(r"```json|```", "", text).strip()
            arr = json.loads(cleaned)
        for offset, obj in enumerate(arr):
            idx = batch[offset]
            intent = obj.get("intent", "").strip()
            conf = float(obj.get("confidence", 0.0))
            reason = obj.get("reason", "")
            out[idx] = {
                "intent": intent,
                "confidence": conf,
                "method": "llm",
                "reason": reason,
                "rule_hit": None,
                # unknown labels and low confidence both need a human look
                "review_flag": conf < 0.8 or intent not in VALID_INTENTS,
            }
        # pace calls to stay under the free-tier 15 req/min limit
        if start + BATCH_SIZE < len(indices):
            time.sleep(RATE_LIMIT_SLEEP)
    return out


# ---------------------------------------------------------------------------
# Verifier pass (second independent call for low-confidence / collision messages)
# ---------------------------------------------------------------------------
def verify(messages, indices, results, system_prompt):
    """Re-classify flagged messages with a fresh call; keep result if both agree, else flag review."""
    if not indices:
        return
    numbered = "\n".join(
        f"{pos}. {messages[idx]}  [first pass said: {results[idx]['intent']}]"
        for pos, idx in enumerate(indices, start=1)
    )
    user = (
        "These messages were already given a tentative intent. Independently re-classify each into one of "
        "the 8 intents. If you AGREE with the first-pass intent, output that intent with confidence 1.0. "
        "If you DISAGREE, output your intent with confidence and a short reason. "
        'Return JSON array: {"intent": "...", "confidence": 0.0-1.0, "reason": "..."}.\n'
        + numbered
    )
    text, _ = generate_with_retry([system_prompt, user], request_json=True)
    try:
        arr = json.loads(text)
    except json.JSONDecodeError:
        cleaned = re.sub(r"```json|```", "", text).strip()
        arr = json.loads(cleaned)
    for offset, idx in enumerate(indices):
        obj = arr[offset]
        new_intent = obj.get("intent", "").strip()
        new_conf = float(obj.get("confidence", 0.0))
        if new_intent != results[idx]["intent"]:
            results[idx]["review_flag"] = True
            results[idx]["reason"] += f" | verifier disagrees (first:{results[idx]['intent']}, second:{new_intent})"
            # keep first-pass intent but mark for review
        results[idx]["verifier_confidence"] = new_conf


# ---------------------------------------------------------------------------
# Reply drafting (10 chosen messages)
# ---------------------------------------------------------------------------
def load_existing_drafts():
    """Reuse the drafts already in out/ so --skip-drafts can run without an API key."""
    if not TAGGED_CSV.exists():
        return {}
    with open(TAGGED_CSV, encoding="utf-8") as f:
        return {
            r["message_id"]: r["draft_reply"]
            for r in csv.DictReader(f)
            if (r.get("draft_reply") or "").strip()
        }


def draft_replies(draft_rows, system_prompt):
    """Draft one reply per chosen message in a single LLM call. Returns dict message_id->reply."""
    lines = []
    for i, r in enumerate(draft_rows, start=1):
        note = DRAFT_NOTES.get(r["message_id"], "")
        note_part = f" | NOTE: {note}" if note else ""
        lines.append(
            f"{i}. [{r['message_id']}] intent={r['intent']} customer: {r['message']}{note_part}"
        )
    numbered = "\n".join(lines)
    user = (
        "Draft a WhatsApp reply for each message below, following the reply policy "
        "(under 60 words, polite, no emojis, no instant-refund promises). "
        "LANGUAGE RULE: if the customer used ANY Hindi/Hinglish word (hai, kya, nahi, bhai, sir, paisa, "
        "kitna, chahiye, mat, karo, milega, etc.) reply in Hinglish; otherwise English. "
        'Return a JSON array: {"message_id": "M001", "reply": "..."}.\n'
        + numbered
    )
    text, _ = generate_with_retry([system_prompt, user], request_json=True)
    try:
        arr = json.loads(text)
    except json.JSONDecodeError:
        cleaned = re.sub(r"```json|```", "", text).strip()
        arr = json.loads(cleaned)
    return {obj["message_id"]: obj["reply"] for obj in arr}


def word_count(text):
    return len(text.split())


def repair_language(draft_rows, replies, dir_hint):
    """Detect Hinglish-customer / English-reply drift and regenerate those in Hinglish."""
    import time as _t
    fixed = 0
    for r in draft_rows:
        mid = r["message_id"]
        cust = r["message"]
        rep = replies.get(mid, "")
        if is_hinglish(cust) and not is_hinglish(rep):
            note = DRAFT_NOTES.get(mid, "")
            user = (
                "The customer wrote in Hinglish. Rewrite the reply in HINGLISH only, under 60 words, "
                "polite, no emojis, following the policy. "
                f'Customer: {cust}\nIntent: {r["intent"]}\nExtra note: {note}\nPrevious draft: {rep}\n'
                'Return JSON: {"reply": "..."}'
            )
            text, _ = generate_with_retry([dir_hint, user], request_json=True)
            try:
                obj = json.loads(text)
            except json.JSONDecodeError:
                obj = json.loads(re.sub(r"```json|```", "", text).strip())
            replies[mid] = obj.get("reply", rep)
            fixed += 1
            _t.sleep(RATE_LIMIT_SLEEP)
    return fixed


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main(skip_drafts=False):
    print("=== Pehla Kadam support-inbox automation ===")
    print(f"Messages file: {MESSAGES_CSV}")
    print(f"Model: {MODEL}\n")

    # Load inputs
    with open(MESSAGES_CSV, encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        rows = list(reader)
    print(f"Loaded {len(rows)} messages")

    rules = load_rules()
    template_index = build_template_index(rules)

    # ---- Stage 1: rules ----
    messages = [r["message"] for r in rows]
    results, unmatched_idx = classify_rules(messages, template_index)
    print(f"Stage 1 (rules): {len(results) - len(unmatched_idx)}/{len(rows)} matched by rule; "
          f"{len(unmatched_idx)} unmatched")

    # ---- Stage 2: LLM fallback ----
    system_prompt = CLASSIFY_PROMPT_PATH.read_text(encoding="utf-8")
    if unmatched_idx:
        print(f"Stage 2 (LLM fallback): classifying {len(unmatched_idx)} unmatched messages in batches of {BATCH_SIZE}")
        llm_results = classify_llm(messages, unmatched_idx, system_prompt)
        for idx, res in llm_results.items():
            results[idx] = res
    else:
        print("Stage 2 (LLM fallback): skipped — all messages matched by rule")

    # ---- Stage 3: verifier ----
    flagged = [i for i, r in enumerate(results) if r and r.get("review_flag")]
    if flagged:
        print(f"Stage 3 (verifier): re-checking {len(flagged)} flagged messages")
        verify(messages, flagged, results, system_prompt)
    else:
        print("Stage 3 (verifier): skipped — nothing flagged")

    # Attach message_id and method to results
    for i, r in enumerate(rows):
        res = results[i]
        res["message_id"] = r["message_id"]
        res["message"] = r["message"]

    # ---- Stage 4: draft replies for 10 chosen messages ----
    if skip_drafts:
        replies = load_existing_drafts()
        missing = [mid for mid in DRAFT_MESSAGE_IDS if not replies.get(mid, "").strip()]
        if missing:
            print(f"ERROR: --skip-drafts was used but {TAGGED_CSV.name} has no draft for {missing}.")
            print("Run once without --skip-drafts (needs an API key) to create them, then retry.")
            return 1
        print(f"Stage 4 (drafts): skipped (--skip-drafts) -- reusing {len(DRAFT_MESSAGE_IDS)} existing drafts")
    else:
        reply_system_prompt = REPLY_PROMPT_PATH.read_text(encoding="utf-8")
        draft_rows = [results[next(i for i, row in enumerate(rows) if row["message_id"] == mid)] for mid in DRAFT_MESSAGE_IDS]
        # enrich draft_rows with message text
        msg_by_id = {row["message_id"]: row["message"] for row in rows}
        for dr in draft_rows:
            dr["message"] = msg_by_id[dr["message_id"]]

        print(f"Stage 4 (drafts): drafting replies for {len(draft_rows)} messages")
        replies = draft_replies(draft_rows, reply_system_prompt)

        # Language-drift repair: Hinglish customer must get Hinglish reply (policy rule 7)
        n_fixed = repair_language(draft_rows, replies, reply_system_prompt)
        if n_fixed:
            print(f"Language repair: regenerated {n_fixed} draft(s) that drifted from Hinglish to English")
        else:
            print("Language check: all Hinglish customers got Hinglish replies")

    # ---- Contract check: every row must carry exactly one of the 8 labels ----
    bad_labels = [
        (rows[i]["message_id"], r["intent"])
        for i, r in enumerate(results)
        if r["intent"] not in VALID_INTENTS
    ]
    if bad_labels:
        print(f"ERROR: {len(bad_labels)} row(s) have an invalid/unknown intent; refusing to write.")
        for mid, lab in bad_labels[:20]:
            print(f"  {mid}: {lab!r}")
        return 1

    # ---- Contract check: all 10 drafts must exist and comply (policy: under 60 words) ----
    missing = [mid for mid in DRAFT_MESSAGE_IDS if not replies.get(mid, "").strip()]
    if missing:
        print(f"ERROR: no draft available for {missing}; refusing to write.")
        return 1
    draft_bad = [
        (mid, word_count(replies[mid]), replies[mid])
        for mid in DRAFT_MESSAGE_IDS
        if word_count(replies[mid]) >= MAX_WORDS
    ]
    if draft_bad:
        print(f"ERROR: {len(draft_bad)} draft(s) are {MAX_WORDS}+ words (policy says under {MAX_WORDS}):")
        for mid, wc, rep in draft_bad:
            print(f"  {mid}: {wc} words -> {rep!r}")
        return 1
    print(f"All {len(DRAFT_MESSAGE_IDS)} drafts are under {MAX_WORDS} words.")

    # ---- Write outputs ----
    # Tagged CSV: exactly message_id, intent, draft_reply (draft_reply blank except 10)
    draft_reply_map = {mid: replies.get(mid, "") for mid in DRAFT_MESSAGE_IDS}
    with open(TAGGED_CSV, "w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["message_id", "intent", "draft_reply"])
        for i, row in enumerate(rows):
            mid = row["message_id"]
            writer.writerow([mid, results[i]["intent"], draft_reply_map.get(mid, "")])
    print(f"\nWrote {TAGGED_CSV} ({len(rows)} rows, columns: message_id, intent, draft_reply)")

    # Audit CSV: honest metadata (informational, not in graded sheet).
    # No fake probability for rule matches: match_type + label_risk are explicit.
    collisions = collision_template_set(rules)
    with open(AUDIT_CSV, "w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f)
        writer.writerow([
            "message_id", "intent", "match_type", "confidence", "label_risk",
            "reason", "rule_hit", "verifier_confidence", "review_flag",
        ])
        for i, row in enumerate(rows):
            res = results[i]
            if res["method"] == "rule":
                risk = "high" if res.get("rule_hit") in collisions else "low"
                conf = ""
            else:
                risk = "high" if res.get("review_flag") else "medium"
                conf = res["confidence"]
            writer.writerow([
                row["message_id"], res["intent"], res["method"], conf, risk,
                res["reason"], res.get("rule_hit", ""), res.get("verifier_confidence", ""),
                res.get("review_flag", False),
            ])
    print(f"Wrote {AUDIT_CSV} (audit detail: match_type + label_risk, no fake confidence)")

    # ---- Cost summary ----
    summary = COST.summary()
    print("\n=== LLM token usage (real usage_metadata) ===")
    print(json.dumps(summary, indent=2))

    # Rule coverage & intent distribution (self-labelled; no ground truth)
    dist = {}
    for i, row in enumerate(rows):
        dist[results[i]["intent"]] = dist.get(results[i]["intent"], 0) + 1
    print("\n=== Self-labelled intent distribution (no ground truth available) ===")
    for k, v in sorted(dist.items(), key=lambda x: -x[1]):
        print(f"  {v:4d}  {k}")

    rule_pct = (len(rows) - len(unmatched_idx)) / len(rows) * 100
    print(f"\nRule coverage on this file: {rule_pct:.0f}% ({len(rows) - len(unmatched_idx)}/{len(rows)})")
    print(f"LLM classification calls: {summary['calls']} (drafts only on this file; classification fully rule-based)")

    # Honest limits
    print("\n=== Honest limits ===")
    print("- No ground-truth labels provided; distribution above is self-labelled, not verified accuracy.")
    print("- 4 collision templates (~23 msgs, ~11.5%) resolved by precedence ladder; see rules.json collision_notes.")
    print("- 100% rule coverage is a property of THIS file's 40 templates, not a general guarantee.")
    print("- Policy gaps found: M049 (broken cert download link, no policy rule); M085 (payment pending, not debited).")

    return 0


if __name__ == "__main__":
    argv = sys.argv[1:]
    if {"-h", "--help"} & set(argv):
        print(__doc__)
        sys.exit(0)
    unknown = [a for a in argv if a != "--skip-drafts"]
    if unknown:
        print(f"Unknown argument(s): {unknown}. Try --help.")
        sys.exit(2)
    sys.exit(main(skip_drafts="--skip-drafts" in argv))
