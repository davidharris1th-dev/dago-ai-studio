#!/usr/bin/env python3
"""Auto-reply agent: reads inbound mail, thinks, and answers warm leads.

Runs after the replies sweep. Per mailbox:
  1. BOUNCE SWEEP - permanent bounces go straight into suppression
     (bounce-fix-before-new-lists rule); temp delays are logged.
  2. REPLY SWEEP  - inbound threads, tagged HUMAN vs AUTO-REPLY.
     Only HUMAN threads get answers. Intent classification is rule-first
     (REMOVE, DECLINE, PRICE, STORY, INTERESTED, QUESTION), then the reply
     body is drafted by the Mistral chat API using tools/reply_playbook.md
     as the knowledge base, with deterministic templates as fallback.
     Every send passes the hard gates: suppression check, one-reply-per-
     thread log, forbidden-char scan (em/en dash, $), standard wrapper,
     verbatim signature card, replyToMessageId threading.

Stdout report + tools/auto_reply_report.json + tools/auto_reply_log.csv.
Stdlib only.

Env:
  MISTRAL_API_KEY    required (gateway + chat completions)
  GMAIL_CREDENTIALS  comma separated, default the connected mailbox
  REPLY_CAP          max replies per run, default 12
  REPLY_DRY_RUN      set to 1 to classify and draft but not send
"""
import csv, json, os, random, re, sys, time, urllib.request, urllib.error
from datetime import datetime, timezone
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import agent_brain as brain  # read-before-reply layer; failures fall back to rules

TOOLS = os.path.dirname(os.path.abspath(__file__))
GATEWAY = "https://api.mistral.ai/v1/connectors/gmail/tools"
CHAT_API = "https://api.mistral.ai/v1/chat/completions"
PLAYBOOK_F = os.path.join(TOOLS, "reply_playbook.md")
SUPP_F = os.path.join(TOOLS, "suppression_list.json")
LOG_F = os.path.join(TOOLS, "auto_reply_log.csv")
REPORT_F = os.path.join(TOOLS, "auto_reply_report.json")
MAILBOXES = [m.strip() for m in os.environ.get(
    "GMAIL_CREDENTIALS", "gmail_cred48522689").split(",") if m.strip()]
REPLY_CAP = int(os.environ.get("REPLY_CAP", "12"))
DRY_RUN = os.environ.get("REPLY_DRY_RUN", "") == "1"
OUR_MARKERS = ("nicostudioglobal.ai@gmail.com", "irebamiwaree", "shopify", "noreply")
PORTFOLIO = "nico-ai-studio.vercel.app"
MODEL = os.environ.get("REPLY_MODEL", "mistral-small-latest")

EMAIL_RE = re.compile(r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}")
WRAP_OPEN = ('<div style="font-family:Tahoma,Verdana,sans-serif;font-size:14px;'
             'line-height:22px;color:#000000">')
MARKETING_PAT = re.compile(
    r"sale|discount|% off|ends tonight|newsletter|webinar|welcome to your|"
    r"free plan|use code|workshops|leaderboard", re.I)
NOISE_DOMAINS = ("base44.com", "descript.com", "producthunt.com", "calendly.com",
                 "skool.com", "framer", "mailchimp", "cloudflare.com", "pinterest.com")


def get_key():
    key = (os.environ.get("MISTRAL_API_KEY") or "").strip().strip('"').strip("'")
    if not key:
        sys.exit("FATAL: MISTRAL_API_KEY is empty.")
    return key


def http_json(url, payload, key, timeout=40):
    req = urllib.request.Request(url, data=json.dumps(payload).encode(),
                                 headers={"Authorization": "Bearer " + key,
                                          "Content-Type": "application/json"})
    last = None
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                raise
            last = e
            time.sleep(15 * (attempt + 1))
        except Exception as e:
            last = e
            time.sleep(15 * (attempt + 1))
    print(f"  call failed after retries: {last}")
    return None


def gw(tool, arguments, key, credential):
    body = http_json(f"{GATEWAY}/{tool}/call",
                     {"credentialsName": credential, "arguments": arguments}, key)
    if not body:
        return None
    try:
        return json.loads(body["content"][0]["text"])
    except Exception:
        return body


def is_us(m):
    """True when a message was sent by us. Gmail marks everything this account
    sent with the SENT label, which works no matter which mailbox credential
    is active; the address markers are only a fallback."""
    if "SENT" in (m.get("labelIds") or []):
        return True
    sender = (m.get("sender") or "").lower()
    return any(mk in sender for mk in OUR_MARKERS)

def threads(query, key, credential):
    out, token = [], None
    while True:
        args = {"query": query, "pageSize": 50}
        if token:
            args["pageToken"] = token
        res = gw("search_threads", args, key, credential)
        if not res:
            return out
        out.extend(res.get("threads", []))
        token = res.get("nextPageToken")
        if not token:
            return out


def classify_bounce(msg):
    snip = msg.get("snippet") or ""
    m = (re.search(r"delivered to ([\w.+-]+@[\w.-]+\.[A-Za-z]{2,})", snip)
         or re.search(r"delivering your message to ([\w.+-]+@[\w.-]+\.[A-Za-z]{2,})", snip))
    addr = m.group(1).lower() if m else "?"
    if "550 5.1.1" in snip or "couldn't be found" in snip or "(Failure)" in (msg.get("subject") or ""):
        return {"addr": addr, "kind": "PERMANENT", "detail": snip[:120]}
    hours = re.search(r"retry for (\d+) more hours", snip)
    if hours:
        return {"addr": addr, "kind": "TEMP", "detail": f"retrying, {hours.group(1)}h left"}
    if "554 5.7.1" in snip:
        return {"addr": addr, "kind": "DOMAIN BLOCK", "detail": "554 5.7.1"}
    return {"addr": addr, "kind": "OTHER", "detail": snip[:120]}


def classify_intent(text):
    t = (text or "").lower()
    if re.search(r"\b(unsubscribe|remove me|take me off|stop emailing|do not contact|don't contact|no more emails)\b", t):
        return "REMOVE"
    if re.search(r"\b(not interested|no thanks|no thank you|not a fit|pass on this)\b", t):
        return "DECLINE"
    if re.search(r"\b(price|pricing|cost|how much|quote|rates?|charge)\b", t):
        return "PRICE"
    if re.search(r"\bstory\b", t):
        return "STORY"
    if re.search(r"\b(interested|sounds good|send (the |me )?link|tell me more|let's (do|talk)|count me in|yes please|sure)\b", t):
        return "INTERESTED"
    if "?" in t:
        return "QUESTION"
    return "GENERAL"


TEMPLATES = {
    "INTERESTED": ("Great to hear from you. Which product should we feature? "
                   "The first 15 second video is free, so pick the one you most want "
                   "customers to feel. If WhatsApp is faster for you, just send the "
                   "product link there and we get started."),
    "STORY": ("Perfect. Here is the flow: name the product and the win you want the "
              "customer to feel, and we build the 15 second cut around it and send it "
              "back free. No filming needed on your side. Which product first?"),
    "PRICE": ("The first video is free, so you can judge the quality with zero risk. "
              "After that it depends on the package, single video, 3-pack or monthly, "
              "and I quote it on a quick WhatsApp or call so it fits what you need. "
              "Want me to send the product shortlist to start with?"),
    "QUESTION": ("Good question. I will confirm the exact detail in my next message. "
                 "Meanwhile, the fastest way to see fit is the free first video: you "
                 "pick the product, we build the 15 second cut and you keep it either way."),
    "GENERAL": ("Thanks for getting back to me. The short version: we build 15 second "
                "AI product videos where your customer is the hero and the product is "
                "the guide. The first one is free. Which product should we feature?"),
    "DECLINE": ("Totally understood, and thanks for telling me straight. If the timing "
                "changes, the free first video offer stands. Wishing you a great season."),
    "REMOVE": ("Done. You are removed from our contact list and will not be emailed again."),
}


def llm_draft(intent, lead_text, name, playbook, key):
    """Draft a reply body with the chat API; None on any failure."""
    system = (
        "You are the inbox agent for Nico AI Studio. Reply to the lead message. "
        "STRICT RULES: maximum 90 words, plain friendly human tone, no em dashes, "
        "no en dashes, no dollar signs or currency amounts, no invented facts, no "
        "links except " + PORTFOLIO + ", do not sign a name (a signature card is "
        "appended automatically). Removal requests get one short confirmation line. "
        "Declines get a polite one-liner, no pitch. Knowledge base follows.\n\n"
        + playbook)
    user = f"Lead name: {name}\nDetected intent: {intent}\nLead message:\n{lead_text[:1500]}"
    try:
        body = http_json(CHAT_API, {
            "model": MODEL, "temperature": 0.4, "max_tokens": 300,
            "messages": [{"role": "system", "content": system},
                         {"role": "user", "content": user}]}, key)
        if not body:
            return None
        txt = body["choices"][0]["message"]["content"].strip()
        if txt.startswith('"') and txt.endswith('"'):
            txt = txt[1:-1]
        return txt or None
    except Exception as e:
        print(f"  llm draft failed: {e}")
        return None


def clean_draft(txt):
    txt = txt.strip().strip('"')
    txt = txt.replace("\u2014", ", ").replace("\u2013", " ").replace("$", "")
    txt = re.sub(r"https?://(?!nico-ai-studio\.vercel\.app)\S+", "", txt)
    txt = re.sub(r"\n{3,}", "\n\n", txt)
    return txt


def load_log():
    answered = set()
    if os.path.exists(LOG_F):
        for row in csv.reader(open(LOG_F)):
            if len(row) >= 3 and row[2]:
                answered.add(row[2])
    return answered


def load_supp():
    supp = json.load(open(SUPP_F))
    return supp, {e.lower() for e in supp.get("emails", [])}, {d.lower() for d in supp.get("domains", [])}


def add_supp(supp, emails):
    existing = {x.lower() for x in supp.get("emails", [])}
    changed = False
    for e in emails:
        if e and e not in existing:
            supp.setdefault("emails", []).append(e)
            existing.add(e)
            changed = True
    if changed:
        supp["updated"] = datetime.now(timezone.utc).date().isoformat()
        json.dump(supp, open(SUPP_F, "w"), indent=1)
    return changed


def msg_text(msg):
    for f in ("body", "text", "plainBody"):
        if msg.get(f):
            return msg[f]
    return msg.get("snippet") or ""


def main():
    key = get_key()
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    try:
        playbook = open(PLAYBOOK_F, encoding="utf-8").read()
    except OSError as e:
        sys.exit(f"FATAL: cannot read {PLAYBOOK_F}: {e}")
    answered = load_log()
    supp, s_emails, s_doms = load_supp()
    report = {"run": now, "dry_run": DRY_RUN, "bounces": {}, "replied": [],
              "suppressed": [], "skipped": []}
    log_rows = []
    replies_sent = 0

    for mailbox in MAILBOXES:
        print(f"== mailbox {mailbox} ==")
        try:
            bthreads = threads("from:mailer-daemon newer_than:2d", key, mailbox)
            rthreads = threads("in:inbox newer_than:2d -from:mailer-daemon", key, mailbox)
        except urllib.error.HTTPError as e:
            sys.exit(f"FATAL: gateway returned {e.code} on mailbox {mailbox}. "
                     f"Check the MISTRAL_API_KEY secret and the credential name. Detail: {e}")
        perm = []
        for t in bthreads:
            for msg in (t.get("messages") or []):
                if "mailer-daemon" not in (msg.get("sender") or ""):
                    continue
                c = classify_bounce(msg)
                dk = (c["addr"], c["kind"])
                if dk in {(b["addr"], b["kind"]) for b in report["bounces"].get(c["kind"], [])}:
                    continue
                report["bounces"].setdefault(c["kind"], []).append(c)
                if c["kind"] == "PERMANENT" and EMAIL_RE.fullmatch(c["addr"]):
                    perm.append(c["addr"])
        if perm and add_supp(supp, perm):
            report["suppressed"].extend(perm)
            print(f"  suppressed {len(perm)} permanent bounces")

        for t in rthreads:
            msgs = [m for m in (t.get("messages") or []) if not is_us(m)]
            if not msgs:
                continue
            last = msgs[-1]
            sender = (last.get("sender") or "").lower()
            if t["id"] in answered:
                continue
            if any(d in sender for d in NOISE_DOMAINS) or MARKETING_PAT.search(last.get("subject") or ""):
                continue
            if "automated response" in msg_text(last).lower() or "auto-generated" in msg_text(last).lower():
                report["skipped"].append({"thread": t["id"], "from": sender, "why": "auto-ack"})
                continue
            m = EMAIL_RE.search(sender)
            sender_addr = m.group(0) if m else ""
            if not sender_addr:
                continue
            if sender_addr in s_emails or any(sender_addr.endswith("@" + d) for d in s_doms):
                report["skipped"].append({"thread": t["id"], "from": sender_addr, "why": "suppressed"})
                continue
            if replies_sent >= REPLY_CAP:
                report["skipped"].append({"thread": t["id"], "from": sender_addr, "why": "reply cap"})
                continue

            lead_text = msg_text(last)
            intent = classify_intent(lead_text)
            name = sender_addr.split("@")[0].replace(".", " ").replace("_", " ").title()
            # AI BRAIN: read the WHOLE conversation before deciding anything.
            # The rules above only saw keywords; the brain sees what the lead
            # actually said and catches support-desk loops, auto-acks the
            # regex missed, and threads addressed to someone else.
            digest = []
            for m2 in (t.get("messages") or [])[-6:]:
                snd = (m2.get("sender") or "").lower()
                if "mailer-daemon" in snd:
                    who = "other"
                elif is_us(m2):
                    who = "us"
                else:
                    who = "lead"
                digest.append({"who": who, "text": msg_text(m2)[:400]})
            try:
                verdict = brain.classify_inbound(digest, name, key)
            except Exception:
                verdict = None
            if verdict:
                if verdict.get("intent") == "NOT_FOR_US" or verdict.get("should_reply") is False:
                    report["skipped"].append({"thread": t["id"], "from": sender_addr,
                                              "why": "ai_skip: " + str(verdict.get("reason", ""))[:40]})
                    continue
                conf = verdict.get("confidence")
                if isinstance(conf, (int, float)) and conf < 0.7:
                    report["skipped"].append({"thread": t["id"], "from": sender_addr,
                                              "why": "ai_low_confidence: " + str(verdict.get("reason", ""))[:40]})
                    continue
                if verdict.get("intent") in ("REMOVE", "DECLINE", "PRICE", "STORY",
                                             "INTERESTED", "QUESTION", "GENERAL"):
                    intent = verdict["intent"]
            if intent == "REMOVE":
                # Playbook rule: removal requests are suppressed immediately.
                if add_supp(supp, [sender_addr]):
                    report["suppressed"].append({"mailbox": mailbox, "thread": t["id"],
                                                 "from": sender_addr, "intent": "REMOVE",
                                                 "status": "SUPPRESSED"})
                    print(f"  suppressed removal request {sender_addr}")
            draft = llm_draft(intent, lead_text, name, playbook, key) if intent != "REMOVE" else None
            if draft:
                draft = clean_draft(draft)
                if not draft or len(draft.split()) > 130:
                    draft = None
            body_text = draft or TEMPLATES.get(intent, TEMPLATES["GENERAL"])
            action = "REMOVE_CONFIRM" if intent == "REMOVE" else "REPLY"
            html = WRAP_OPEN + body_text.replace("\n", "<br>") + "<br><br>Best regards,<br>David Harris</div>"

            status = "DRY_RUN"
            if not DRY_RUN:
                args = {"to": [sender_addr],
                        "subject": "Re: " + (last.get("subject") or "your message"),
                        "htmlBody": html,
                        "body": re.sub(r"<br\s*/?>", "\n",
                                       re.sub(r"<[^>]+>", "", WRAP_OPEN + body_text))}
                if last.get("id"):
                    args["replyToMessageId"] = last["id"]
                try:
                    res = gw("send_email", args, key, mailbox)
                except urllib.error.HTTPError as e:
                    print(f"  send 401/403: {e}")
                    res = None
                status = "SENT" if res else "SEND_FAILED"
            log_rows.append([datetime.now(timezone.utc).isoformat(), mailbox, t["id"],
                             last.get("id") or "", sender_addr, intent, action, status,
                             lead_text[:120]])
            if status in ("SENT", "DRY_RUN"):
                answered.add(t["id"])
                replies_sent += 1 if status == "SENT" else 0
                target = report["suppressed"] if intent == "REMOVE" else report["replied"]
                target.append({"mailbox": mailbox, "thread": t["id"], "from": sender_addr,
                               "intent": intent, "status": status, "draft": body_text[:200]})
                print(f"  [{intent}] {sender_addr} -> {status}")
            else:
                report["skipped"].append({"thread": t["id"], "from": sender_addr, "why": "send failed"})
            time.sleep(random.uniform(3, 6))

    newfile = not os.path.exists(LOG_F)
    with open(LOG_F, "a", newline="") as f:
        w = csv.writer(f)
        if newfile:
            w.writerow(["utc_time", "mailbox", "thread", "msg", "from", "intent", "action", "status", "inbound"])
        w.writerows(log_rows)
    json.dump(report, open(REPORT_F, "w"), indent=1)
    replied = sum(1 for r in log_rows if r[6] == "REPLY" and r[7] in ("SENT", "DRY_RUN"))
    print(f"AUTO-REPLY AGENT {now} | replied {replied} | suppressed {len(report['suppressed'])} "
          f"| skipped {len(report['skipped'])}")


if __name__ == "__main__":
    main()
