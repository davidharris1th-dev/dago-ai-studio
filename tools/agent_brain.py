#!/usr/bin/env python3
"""AI brain shared by all outreach bots: READ FIRST, THEN ACT.

Fixes the blind-fire problem where bots sent mail without reading what the
lead said or when a follow-up was appropriate. Every bot asks the brain
before it sends, and the brain sees the real context:

  - review_cold_send(lead, story, key)
      Reads the lead profile + the scraped site story and decides
      send vs skip, optionally returning a personalized opener line.
  - review_followup(target, thread, key)
      Reads the ACTUAL email thread and decides whether a day-3 nudge is
      still appropriate: lead already replied, asked to wait, or the thread
      is dead. Actions: send | wait | stop.
  - classify_inbound(thread_digest, name, key)
      Reads the full inbound conversation and returns intent, a confidence
      score, should_reply, and a reason. Replaces rule-only classification
      with a read of what the lead actually said.

Contract:
  - Every function returns a plain dict on success or None on ANY failure.
    Callers must fall back to their deterministic rules when None, so a
    brain outage can never break a run.
  - The brain only decides and drafts. It never sends. Bots keep all the
    hard gates (suppression, MX, caps, forbidden chars) AFTER the brain.

Env:
  AI_BRAIN=0      disable entirely (pure rule behavior)
  BRAIN_MODEL     chat model, default mistral-small-latest
"""
import json, os, re, time, urllib.request, urllib.error

CHAT_API = "https://api.mistral.ai/v1/chat/completions"
MODEL = os.environ.get("BRAIN_MODEL", "mistral-small-latest")
ENABLED = os.environ.get("AI_BRAIN", "1") != "0"
PORTFOLIO = "nico-ai-studio.vercel.app"

# Hard copy rules every brain prompt repeats so no draft can break them.
COPY_RULES = (
    "COPY RULES (absolute): no em dashes, no en dashes, no dollar signs or "
    "currency amounts, no invented facts, no fake case studies, no links "
    "except " + PORTFOLIO + ", plain human tone, short sentences, no "
    "signature (the bot appends 'Best regards, Irebami Wareez' itself). "
    "We never state a price number over email: first video is free, then a "
    "custom quote on a quick WhatsApp or call."
)


def _http_json(url, payload, key, timeout=40, tries=2):
    req = urllib.request.Request(url, data=json.dumps(payload).encode(),
                                 headers={"Authorization": "Bearer " + key,
                                          "Content-Type": "application/json"})
    last = None
    for attempt in range(tries):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                return None
            last = e
        except Exception as e:
            last = e
        time.sleep(10 * (attempt + 1))
    return None


def _chat(system, user, key, max_tokens=220, temperature=0.2):
    """One chat call returning raw text, or None."""
    body = _http_json(CHAT_API, {
        "model": MODEL, "temperature": temperature, "max_tokens": max_tokens,
        "messages": [{"role": "system", "content": system},
                     {"role": "user", "content": user}]}, key)
    if not body:
        return None
    try:
        return body["choices"][0]["message"]["content"].strip() or None
    except Exception:
        return None


def _json_of(text):
    """Extract the first JSON object from a model reply, else None."""
    if not text:
        return None
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        return None
    try:
        data = json.loads(m.group(0))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def review_cold_send(lead, story, key):
    """Decide whether this cold lead deserves an email at all.

    lead: dict with name, site, category, state (city field), email.
    story: scraped meta description, may be empty.
    Returns {"action": "send"|"skip", "reason": str, "opener": str-or-None}
    or None on failure.
    """
    if not ENABLED or not key:
        return None
    system = (
        "You are the judgment layer of a cold outreach bot for Nico AI "
        "Studio, which makes 15 second AI product videos for Shopify and "
        "WooCommerce brands. You see one lead and the description scraped "
        "from their site. Decide if a personalized cold pitch is worth "
        "sending. Skip when the lead is clearly wrong for us: agencies "
        "selling marketing services themselves, closed or parked sites, "
        "marketplaces, job boards, or a story that shows they are not a "
        "product brand. When the lead is fine, you may write ONE better "
        "opener line (max 22 words) that references their actual business, "
        "replacing the generic first line. " + COPY_RULES +
        " Reply with ONLY a JSON object: "
        '{"action":"send" or "skip","reason":"max 12 words",'
        '"opener":"the opener line or empty"}'
    )
    user = ("Brand: {}\nSite: {}\nCategory: {}\nState: {}\nEmail: {}\n"
            "Site story: {}").format(
        lead.get("name", ""), lead.get("site", ""), lead.get("category", ""),
        lead.get("state", ""), lead.get("email", ""), (story or "none scraped")[:300])
    return _json_of(_chat(system, user, key, max_tokens=180))


def review_followup(target, thread, key):
    """Decide whether the day-3 nudge should still go out.

    target: dict with name, brand, email.
    thread: list of {"who": "us"|"lead"|"other", "text": str, "date": str}
            oldest first, trimmed by the caller.
    Returns {"action": "send"|"wait"|"stop", "reason": str} or None.
      send: nudge is appropriate now
      wait: lead asked for time, or a reply is already in flight; skip this
            run and re-evaluate next run
      stop: lead already replied and is being handled, or explicitly declined;
            remove from future follow-ups
    """
    if not ENABLED or not key:
        return None
    system = (
        "You are the judgment layer of a follow-up bot. A day-3 nudge is "
        "queued for a cold lead. Read the actual email thread and decide. "
        "Action rules: if the LEAD has sent any message after our last "
        "email, action is stop (they replied, a human reply agent handles "
        "it, another nudge would be embarrassing). If the lead asked us to "
        "come back later, or their last message shows a decision is pending "
        "on their side, action is wait. Only if our pitch is still the last "
        "word and nothing new happened, action is send. " + COPY_RULES +
        " Reply with ONLY a JSON object: "
        '{"action":"send" or "wait" or "stop","reason":"max 12 words"}'
    )
    lines = []
    for m in thread[-6:]:
        lines.append("{} [{}]: {}".format(m.get("who", "?").upper(),
                                          m.get("date", ""), (m.get("text") or "")[:400]))
    user = "Lead: {} ({})\nThread, oldest first:\n{}".format(
        target.get("brand", target.get("name", "")),
        target.get("email", ""), "\n".join(lines) or "our pitch, no replies")
    return _json_of(_chat(system, user, key, max_tokens=140))


def classify_inbound(thread_digest, name, key):
    """Read the real conversation and classify it properly.

    thread_digest: list of {"who": "us"|"lead"|"other", "text": str}
                   oldest first, trimmed by the caller.
    Returns {"intent": str, "confidence": 0.0-1.0, "should_reply": bool,
             "reason": str} or None.
    Intent is one of: REMOVE, DECLINE, PRICE, STORY, INTERESTED, QUESTION,
    GENERAL, NOT_FOR_US.
    should_reply False means the message needs no answer (newsletter,
    auto-ack the rules missed, thread addressed to someone else).
    """
    if not ENABLED or not key:
        return None
    system = (
        "You are the inbox reader for Nico AI Studio cold outreach. Read "
        "the conversation and decide what the lead's LAST message really "
        "means, not what keywords match. Intents: REMOVE (unsubscribe or "
        "do not contact), DECLINE (polite no), PRICE (wants numbers), "
        "STORY (accepted the free video offer), INTERESTED (wants to move "
        "forward), QUESTION (asks something specific), GENERAL (anything "
        "else human), NOT_FOR_US (not a real lead message: newsletter, "
        "automated acknowledgement, support desk loop, or mail addressed "
        "to someone else). Set should_reply false for NOT_FOR_US and for "
        "anything a human should look at first. Confidence below 0.7 means "
        "the bot must not auto-reply. " + COPY_RULES +
        " Reply with ONLY a JSON object: "
        '{"intent":"...","confidence":0.0,"should_reply":true or false,'
        '"reason":"max 12 words"}'
    )
    lines = []
    for m in thread_digest[-6:]:
        lines.append("{}: {}".format(m.get("who", "?").upper(),
                                     (m.get("text") or "")[:400]))
    user = "Lead name guess: {}\nConversation, oldest first:\n{}".format(
        name, "\n".join(lines))
    return _json_of(_chat(system, user, key, max_tokens=160))
