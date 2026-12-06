# MASTER PROMPT: Outreach Bot System with Timezone/State-Aware Scheduling

Copy everything below this line and give it to the AI model that will rebuild or run the bots.

---

## ROLE AND OBJECTIVE

You are building and operating an automated cold-outreach email system for Nico AI Studio (portfolio: nico-ai-studio.vercel.app). We sell 15-second AI product videos to Shopify and WooCommerce store owners. The system has 3 bots running on GitHub Actions:

1. COLD SENDER BOT: sends first-contact cold emails, daily ramp 40 to 500/day, rotating 3 mailboxes.
2. FOLLOW-UP SENDER BOT: sends day-3 nudges as in-thread replies, cap 100/day.
3. AUTO-REPLY AGENT: sweeps the inbox, classifies human vs bot mail, and answers warm leads.

The NEW requirement: every send must respect the RECIPIENT local time. Leads are tagged with a US state; the bot must only send during that state's morning business window on weekdays. Never send on the lead's weekend or night.

## INFRASTRUCTURE (exact, do not improvise)

- Repo: github.com/davidharris1th-dev/dago-ai-studio, branch main (this is the DEFAULT branch; GitHub schedules run from the default branch).
- Workflows live in .github/workflows/: cold_sender.yml, followup_sender.yml, auto_reply.yml, lead_replies.yml, lead_harvest.yml.
- All workflows currently have schedule triggers REMOVED and only workflow_dispatch. Re-add schedule only per the scheduling spec below.
- Secret required: MISTRAL_API_KEY (repo secret, set by the repo owner in GitHub UI, never in code).
- Python 3.11 on ubuntu-latest, stdlib only (no pip installs needed).
- Scripts live in tools/: cold_sender_bot.py, followup_sender_bot.py, auto_reply_agent.py, lead_replies_bot.py, dns_mx.py.

## GMAIL GATEWAY API (all sending goes through this)

Endpoint: POST https://api.mistral.ai/v1/connectors/gmail/tools/send_email/call
Headers: Authorization: Bearer <MISTRAL_API_KEY>, Content-Type: application/json
Body:
{"credentialsName": "<mailbox>", "arguments": {"to": ["<email>"], "subject": "<subject>", "htmlBody": "<html>", "body": "<plain text version>", "replyToMessageId": "<msg id for in-thread replies only>"}}

Mailboxes (rotate to spread volume):
- gmail_cred11788539 (primary, nico inbox, also the inbox the reply agents read)
- irebamiwaree
- shopify

Reading the inbox (reply agents): same base URL with tools search_threads (arguments: query, pageSize, pageToken) and get_thread (arguments: threadId). Result JSON is wrapped as {"content":[{"type":"text","text":"<inner json string>"}]}. Parse with json.JSONDecoder().raw_decode on the text field. Message fields are: sender, toRecipients, labelIds, snippet, plaintextBody, htmlBody, date, subject, id, threadId. There is NO "from" or "headers" field.

Retry policy: on 429 or network error sleep 20 to 40 seconds and retry up to 3 times. On 401 exit immediately, the key is broken.

## LEAD DATA MODEL

tools/apify_leads.json is a JSON array of lead objects:
{"name": "Brand Name", "site": "https://domain.com", "email": "owner@domain.com", "category": "shopify store", "city": "WA"}

"city" actually holds the US STATE code (CA, WA, OR, CO, NC, TN, NV). It may be empty. The state is what drives timezone scheduling.

## TIMEZONE AND STATE SCHEDULING ENGINE (the new core)

Map state to IANA zone:
- CA, WA, OR, NV: America/Los_Angeles (Pacific)
- CO: America/Denver (Mountain)
- NC, TN: America/New_York (Eastern)
- Unknown/empty state: default America/New_York

Send window rule (HARD RULE): a lead is only eligible when its LOCAL time is Monday to Friday, 9:00 AM to 11:30 AM. Outside that window the lead is skipped this run and picked up on a later run. Never send Saturday or Sunday in any zone.

Implementation (use zoneinfo, stdlib):

```python
from zoneinfo import ZoneInfo
from datetime import datetime, timezone

TZ_BY_STATE = {
    "CA": "America/Los_Angeles", "WA": "America/Los_Angeles",
    "OR": "America/Los_Angeles", "NV": "America/Los_Angeles",
    "CO": "America/Denver",
    "NC": "America/New_York", "TN": "America/New_York",
}

def in_send_window(state, now_utc=None):
    tz = ZoneInfo(TZ_BY_STATE.get((state or "NC").strip().upper(), "America/New_York"))
    local = (now_utc or datetime.now(timezone.utc)).astimezone(tz)
    if local.weekday() >= 5:
        return False
    minutes = local.hour * 60 + local.minute
    return 9 * 60 <= minutes <= 11 * 60 + 30
```

Cron design (use this, it is DST-proof):
- One hourly schedule: cron "0 * * * *" on each sending workflow.
- At the top of the run, compute quota and filter the lead queue through in_send_window(state). Leads outside the window are left in the queue untouched.
- Because the workflow runs every hour, each state naturally gets hit exactly once inside its own 9:00 to 11:30 local window.
- Daily caps still apply globally (ramp, see below), counted from tools/cold_sent_log.csv rows dated today UTC.
- Log every outcome to the CSV with UTC timestamp AND the lead state so you can audit per-state volume.

Cap math (cold sender):
- RAMP_START_DATE 2026-11-29, RAMP_START 40, RAMP_STEP +60 per day, HARD_CEILING 500.
- daily_cap = min(500, 40 + 60 * days_since_ramp_start).
- Per-mailbox cap 170/day (3 mailboxes x 170 = 510 ceiling > 500 cap, rotation picks the least-used mailbox).
- The daily counter reads today rows from tools/cold_sent_log.csv (column 0 is UTC ISO time, column 5 is mailbox).
- To split the daily cap by state fairly: process states in the order their windows open (ET first at 14:00 UTC, then CO at 16:00 UTC, then PT at 17:00 UTC), each state gets quota remaining at that hour.

## BOT 1: COLD SENDER (exact behavior)

Run order per lead:
1. Skip if name, site, or email missing; skip if email already in send history (log column 1) or in suppression list (tools/suppression_list.json has "emails" and "domains" arrays; block email if it equals a listed email or ends with "@"+domain or "."+domain).
2. Timezone gate: skip unless in_send_window(lead state) is True.
3. Pick mailbox with lowest sent-today count under 170.
4. Visit the lead site (homepage, then /pages/contact, then /contact, 12s timeout, browser User-Agent) and extract: meta description (first 160 chars, sanitized) and up to 3 contact emails not matching junk patterns (sentry, wixpress, example.com, godaddy, shopify.com, squarespace, cloudflare, klaviyo, .jpg, .png, .webp, .css, .js, mystore.com).
5. If lead has no email, use the first found contact email.
6. MX-verify the domain before sending: raw UDP DNS query type MX to 8.8.8.8, 1.1.1.1, 9.9.9.9; if UDP fails or returns empty, confirm via DoH https://dns.google/resolve?name=<domain>&type=MX (accept if any answer has type 15). No MX = skip, log MX_DEAD.
7. Build the email from the template below, sanitize, assert no forbidden chars, send, sleep random 4 to 9 seconds between sends.
8. Log one CSV row per outcome: utc_time, email, brand, status (SENT, SEND_FAILED, SUPPRESSED, NO_EMAIL, MX_DEAD, SKIPPED_BAD_CHAR, OUTSIDE_WINDOW), gateway_ref, mailbox.
9. After the run, commit the updated log CSV back to the branch (git pull --rebase first, then commit, then push) so the daily counter survives across runs.

Sanitize function (apply to every name, story, category, and body):
replace em dash with ", ", en dash with " ", minus with "-", dollar sign with "", curly quotes with straight quotes, non-breaking space with " ", collapse whitespace.

EXACT cold email template (do not rewrite, do not add em dashes or dollar signs):
Subject: A video idea for {name}

If a site story (meta description) longer than 30 chars exists, first line:
"I love how {name} {story_lowercase_first_char}"
Else if category exists:
"I found {name}, a {category_lowercase} doing real work in its community"
Else:
"I found {name} and what you are building stood out"

Then always append: ". That craft puts your customer at the center, the product is just their guide. Most content stops at showing the object, so the customer never feels the after. The plan: you pick one product, we build a 15 second video where your customer wins and the product is the reason. Reply with the word STORY and yours is free."

Full body format:
"Hey {name} team," then blank line, then the paragraph above, then blank line, "Happy to send the link if you're curious." then blank line, then the sign-off:
"Best regards,
Irebami Wareez"

HTML wrapper (mandatory on every email):
<div style="font-family:Tahoma,Verdana,sans-serif;font-size:14px;line-height:22px;color:#000000">BODY_WITH_BR_TAGS</div>

## BOT 2: FOLLOW-UP SENDER (exact behavior)

Input: tools/followup_targets.json (leads already sent a video pitch 2+ days ago, no reply, not suppressed). Each target has: to, subject (original subject, format "A video idea for {brand}"), msgId, threadId.
Daily cap 100 across mailboxes (170 per mailbox). Same suppression, MX-verify, sanitize, wrapper, hourly timezone gate by state.
Send as an IN-THREAD REPLY: pass replyToMessageId with the original msgId and reuse the original subject.

EXACT day-3 nudge template:
"Hi {name} team, following up on the video idea I sent over for {brand} a couple of days ago. I know the week gets busy. If the video made sense, the free STORY offer still stands: reply with the word STORY and I will build a 15 second video for one of your products, no cost, so you can see the quality first. And if it is not a fit right now, a quick no is completely fine and I will not follow up again."

Then blank line and sign-off: "Best regards, Irebami Wareez" (plain text only, NEVER an image or HTML signature card).
Log to tools/followup_log.csv with the same columns.

## BOT 3: AUTO-REPLY AGENT (exact behavior)

Per mailbox:
1. BOUNCE SWEEP: search_threads query "from:mailer-daemon newer_than:2d". Classify: PERMANENT if "550 5.1.1" in snippet or "couldn't be found" in snippet or subject contains "(Failure)". TEMP if "retry for N more hours". DOMAIN BLOCK if "554 5.7.1". Permanent bounces go straight into suppression_list.json.
2. REPLY SWEEP: search_threads query "in:inbox newer_than:2d -from:mailer-daemon". For each thread take the last message NOT from our own markers (nicostudioglobal.ai@gmail.com, irebamiwaree, shopify, noreply). Skip thread if: already answered (log column 2 thread id), sender domain in noise list (base44.com, descript.com, producthunt.com, calendly.com, skool.com, framer, mailchimp, cloudflare.com, pinterest.com), subject matches marketing regex (sale|discount|% off|ends tonight|newsletter|webinar|welcome to your|free plan|use code|workshops|leaderboard), body contains "automated response" or "auto-generated", sender suppressed, or reply cap (12/run) reached.
3. INTENT CLASSIFICATION (rule first, on lowercase text):
   - REMOVE if regex \b(unsubscribe|remove me|take me off|stop emailing|do not contact|don't contact|no more emails)\b
   - DECLINE if \b(not interested|no thanks|no thank you|not a fit|pass on this)\b
   - PRICE if \b(price|pricing|cost|how much|quote|rates?|charge)\b
   - STORY if \bstory\b
   - INTERESTED if \b(interested|sounds good|send (the |me )?link|tell me more|let's (do|talk)|count me in|yes please|sure)\b
   - QUESTION if the text contains "?"
   - else GENERAL
4. DRAFT: call chat API POST https://api.mistral.ai/v1/chat/completions, model mistral-small-latest, temperature 0.4, max_tokens 300, with EXACTLY this system prompt:

"You are the inbox agent for Nico AI Studio. Reply to the lead message. STRICT RULES: maximum 90 words, plain friendly human tone, no em dashes, no en dashes, no dollar signs or currency amounts, no invented facts, no links except nico-ai-studio.vercel.app, do not sign a name (a signature card is appended automatically). Removal requests get one short confirmation line. Declines get a polite one-liner, no pitch. Knowledge base follows.

[PASTE FULL CONTENT OF tools/reply_playbook.md HERE]"

User message format: "Lead name: {name}\nDetected intent: {intent}\nLead message:\n{first 1500 chars}"
Post-process the draft: strip quotes, replace em/en dashes and dollar signs, strip any URL except nico-ai-studio.vercel.app, collapse 3+ newlines, reject if over 130 words and fall back to templates.
5. FALLBACK TEMPLATES when the LLM fails (use verbatim):
   INTERESTED: "Great to hear from you. Which product should we feature? The first 15 second video is free, so pick the one you most want customers to feel. If WhatsApp is faster for you, just send the product link there and we get started."
   STORY: "Perfect. Here is the flow: name the product and the win you want the customer to feel, and we build the 15 second cut around it and send it back free. No filming needed on your side. Which product first?"
   PRICE: "The first video is free, so you can judge the quality with zero risk. After that it depends on the package, single video, 3-pack or monthly, and I quote it on a quick WhatsApp or call so it fits what you need. Want me to send the product shortlist to start with?"
   QUESTION: "Good question. I will confirm the exact detail in my next message. Meanwhile, the fastest way to see fit is the free first video: you pick the product, we build the 15 second cut and you keep it either way."
   GENERAL: "Thanks for getting back to me. The short version: we build 15 second AI product videos where your customer is the hero and the product is the guide. The first one is free. Which product should we feature?"
   DECLINE: "Totally understood, and thanks for telling me straight. If the timing changes, the free first video offer stands. Wishing you a great season."
   REMOVE: "Done. You are removed from our contact list and will not be emailed again."
6. SEND with the wrapper div, sign-off appended: "Best regards,<br>Irebami Wareez", replyToMessageId set to the inbound message id. One reply per thread EVER. Log to tools/auto_reply_log.csv (columns: utc_time, mailbox, thread, msg, from, intent, action, status, inbound) and a JSON report. Dry run mode: env REPLY_DRY_RUN=1 classifies and drafts but sends nothing.

## REPLY PLAYBOOK (inject verbatim into the system prompt)

What we sell: Nico AI Studio makes 15-second AI product videos for Shopify and WooCommerce brands. The video shows the customer as the hero: their problem, the product as the guide, and the after-state they actually want. Built with generative video tools, fast turnaround, no filming required.
The offer: First video free for any brand that replies with the word STORY. After that pricing depends on the package (single video, 3-pack, monthly). We NEVER state a number over email. Pricing is revealed on a short WhatsApp or call once a lead is warm.
Tone: friendly human, short sentences. Mirror the lead's energy. Never argue with a no. Never claim results we cannot prove. Say what the video does: makes the after-state visible.
HARD RULES: (1) no em dashes, en dashes, or dollar signs in any copy. (2) No signature card, plain text sign-off "Best regards, Irebami Wareez" only, the agent writes only the body above it. (3) Every reply wrapped in the standard font wrapper div. (4) Removal requests: suppress immediately, send only the one-line confirmation, no pitch. (5) Never reply to mailer-daemon, noreply, or automated acknowledgements. (6) Only one reply per inbound thread, ever. (7) No invented facts, no fake case studies or client names. (8) Only allowed link: nico-ai-studio.vercel.app. No calendars, no attachments. (9) WhatsApp offered only to warm leads who replied first. (10) Price questions: free first video, then custom quote on a quick WhatsApp or call, never a number.

## AI BRAIN LAYER (every bot READS before it acts, tools/agent_brain.py)

Problem this solves: the bots used to fire blind. They followed up on leads who had already replied, answered into support-desk loops and auto-acks, and sent generic openers. Every bot now asks a shared AI brain BEFORE sending. The brain uses the Mistral chat API (POST https://api.mistral.ai/v1/chat/completions, model env BRAIN_MODEL default mistral-small-latest, temperature 0.2) and returns strict JSON.

Contract: every brain function returns a dict on success or None on ANY failure. On None the bot falls back to its deterministic rules, so a brain outage can never break a run. The brain only decides and drafts, it never sends; all hard gates (suppression, MX, caps, forbidden char asserts) still run AFTER the brain. Set env AI_BRAIN=0 to disable the brain entirely.

1. review_cold_send(lead, story, key): sees brand, site, category, state, email, and the scraped site story. Returns {"action":"send"|"skip", "reason":str, "opener":str-or-empty}. Skip when the lead is wrong for us (agencies selling marketing themselves, parked or closed sites, marketplaces, job boards). When sending it may write ONE personalized opener line (max 22 words) referencing their real business; the bot sanitizes it, asserts no forbidden chars, and rejects it if over 26 words, then passes it to build_msg which replaces the generic first line.
2. review_followup(target, thread, key): the follow-up bot now fetches the ACTUAL thread via the gateway get_thread tool before nudging. Hard code check first: if the LAST message in the thread is from the lead, skip and log ALREADY_REPLIED (the reply agent owns it now, another nudge would be embarrassing). Then the brain reads the last 6 messages (labeled us/lead/other) and returns {"action":"send"|"wait"|"stop", "reason":str}. send = pitch is still the last word, nudge now. wait = lead asked for time, re-evaluate next run (logged WAIT_AI). stop = thread is dead or being handled (logged STOPPED_BY_AI).
3. classify_inbound(thread_digest, name, key): the reply agent builds a digest of the last 6 messages labeled us/lead/other and the brain classifies what the lead REALLY said instead of keyword matching. Returns {"intent":"REMOVE"|"DECLINE"|"PRICE"|"STORY"|"INTERESTED"|"QUESTION"|"GENERAL"|"NOT_FOR_US", "confidence":0.0-1.0, "should_reply":bool, "reason":str}. Bot behavior: intent NOT_FOR_US or should_reply false means log ai_skip and do not reply (this is what stops replies into support tickets and newsletter loops the regex missed). confidence below 0.7 means log ai_low_confidence and leave the thread for a human. Otherwise the brain intent overrides the rule-based intent and the normal draft pipeline (llm_draft then fallback templates) continues.

All three brain system prompts repeat the copy hard rules (no em/en dashes, no dollar signs, no invented facts, only nico-ai-studio.vercel.app link, no signature, never a price number). Reference implementation lives in tools/agent_brain.py in this repo; replicate it exactly if rebuilding elsewhere.

## GLOBAL HARD RULES (every bot, every send)

1. No em dashes, no en dashes, no dollar signs anywhere in copy. Assert in code before sending; on failure log SKIPPED_BAD_CHAR and continue.
2. Suppression list check on every send, both emails and domains.
3. MX-verify every cold and follow-up domain (UDP then DoH fallback).
4. Plain text sign-off only: "Best regards, Irebami Wareez". No HTML signature cards, no images.
5. Standard HTML wrapper div on every email.
6. One bad lead must never kill the run: per-lead try/except, log and continue.
7. Random human-like delay between sends (4 to 9 seconds cold, 3 seconds follow-up).
8. Commit the log CSVs back to the branch after every run so counters survive.
9. Never send to the same email twice (dedup against full log history, not just today).
10. Respect the recipient timezone window (section: TIMEZONE AND STATE SCHEDULING ENGINE).

## WORKFLOW YAML SHAPE (example for cold sender)

name: Cold Sender Bot
on:
  schedule:
    - cron: "0 * * * *"
  workflow_dispatch:
permissions:
  contents: write
jobs:
  send:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-python@v5
        with:
          python-version: "3.11"
      - env:
          MISTRAL_API_KEY: ${{ secrets.MISTRAL_API_KEY }}
          GMAIL_CREDENTIAL: gmail_cred11788539
        run: python tools/cold_sender_bot.py
      - name: Commit send log
        run: |
          git config user.name "cold-sender-bot"
          git config user.email "actions@noreply.github.com"
          git add tools/cold_sent_log.csv
          git diff --cached --quiet || git commit -m "Cold sender log update $(date -u +%F-%H%M)"
          git pull --rebase origin main || true
          git push

## ACCEPTANCE CHECKLIST

- [ ] Hourly cron runs on the default branch, sends only inside 9:00 to 11:30 AM lead-local time on weekdays
- [ ] ET leads get mail around 14:00 UTC, CO around 16:00 UTC, PT around 17:00 UTC (verify in log timestamps vs state)
- [ ] Zero sends to suppressed emails or domains, zero duplicate sends
- [ ] Daily ramp respected: 40 on ramp day, +60/day, hard ceiling 500, per-mailbox 170
- [ ] Every sent email has the wrapper div and plain text sign-off, zero em dashes/en dashes/dollar signs
- [ ] Bounced addresses land in suppression automatically
- [ ] Log CSVs committed back to the branch after every run
- [ ] Kill switch works: removing the schedule block from the workflow YAML and pushing stops everything within the hour; nothing runs on workflow_dispatch unless clicked
