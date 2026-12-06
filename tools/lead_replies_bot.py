#!/usr/bin/env python3
"""Lead-replies bot: watches the outreach inbox via the Mistral Gmail gateway.

Two sweeps per run:
  1. BOUNCE SWEEP  - mailer-daemon notifications, classified permanent / temp /
     domain-block / nxdomain, with hours-left for temp delays.
  2. REPLY SWEEP   - inbox messages from humans (marketing noise filtered),
     i.e. warm leads that answered a cold send.

Stdout report + tools/lead_replies_report.json. Stdlib only, no pip installs.

Env:
  MISTRAL_API_KEY   required
  GMAIL_CREDENTIAL  optional, default gmail_cred48522689 (connected mailbox)
"""
import json, os, re, sys, time, urllib.request, urllib.error
from datetime import datetime, timezone

API = "https://api.mistral.ai/v1/connectors/gmail/tools/search_threads/call"
CREDENTIAL = os.environ.get("GMAIL_CREDENTIAL", "gmail_cred48522689")
OUT = os.path.join(os.path.dirname(__file__), "lead_replies_report.json")

MARKETING_PAT = re.compile(
    r"sale|discount|% off|ends tonight|ends soon|black friday|cyber monday|"
    r"new notifications|leaderboard|demo|webinar|newsletter|welcome to your|"
    r"free plan|did the math|code ends|get one free|use code|workshops|"
    r"happy hours|impeccable", re.I)
NOISE_DOMAINS = ("base44.com", "descript.com", "producthunt.com", "calendly.com",
                 "skool.com", "biosil.beauty", "leablack.com", "framer", "mailchimp",
                 "cloudflare.com", "pinterest.com", "tropicalfruitbox.com",
                 "mail.base44", "discover.pinterest")

def get_key():
    key = (os.environ.get("MISTRAL_API_KEY") or "").strip().strip('"').strip("'")
    if not key:
        sys.exit("FATAL: MISTRAL_API_KEY is empty. Add it in repo Settings -> Secrets and "
                 "variables -> Actions -> Repository secrets, name exactly MISTRAL_API_KEY, "
                 "value = the mstrl_ key, no quotes, no extra spaces.")
    if not key.startswith("mstrl") and len(key) < 20:
        print(f"WARNING: MISTRAL_API_KEY looks malformed (len={len(key)}, prefix={key[:3]}...)")
    return key

def gw(tool, arguments, key):
    payload = {"credentialsName": CREDENTIAL, "arguments": arguments}
    req = urllib.request.Request(
        API.replace("/search_threads/call", f"/{tool}/call"),
        data=json.dumps(payload).encode(),
        headers={"Authorization": "Bearer " + key,
                 "Content-Type": "application/json"})
    last = None
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=40) as r:
                body = json.loads(r.read())
            break
        except urllib.error.HTTPError as e:
            if e.code == 401:
                sys.exit("FATAL: gateway returned 401 Unauthorized. The key Actions received is "
                         "empty, revoked, or mangled. Re-paste the raw mstrl_ key into the "
                         "MISTRAL_API_KEY repository secret and run again.")
            last = e
            time.sleep(20 * (attempt + 1))
    else:
        sys.exit(f"FATAL: gateway kept failing after 3 tries: {last}")
    # gateway wraps result in {"content":[{"type":"text","text":"<json str>"}]}
    txt = body["content"][0]["text"]
    return json.loads(txt)

def threads(query, key):
    out, token = [], None
    while True:
        args = {"query": query, "pageSize": 50}
        if token:
            args["pageToken"] = token
        res = gw("search_threads", args, key)
        out.extend(res.get("threads", []))
        token = res.get("nextPageToken")
        if not token:
            return out

def classify_bounce(msg):
    snip = (msg.get("snippet") or "")
    subj = msg.get("subject") or ""
    m = (re.search(r"delivered to ([\w.+-]+@[\w.-]+\.[A-Za-z]{2,})", snip)
         or re.search(r"delivering your message to ([\w.+-]+@[\w.-]+\.[A-Za-z]{2,})", snip))
    addr = m.group(1) if m else "?"
    hours = re.search(r"retry for (\d+) more hours", snip)
    if hours:
        return {"addr": addr, "kind": "TEMP", "detail": f"retrying, {hours.group(1)}h left"}
    if "550 5.1.1" in snip or "couldn't be found" in snip or "couldn&#39;t be found" in snip:
        return {"addr": addr, "kind": "PERMANENT", "detail": "550 5.1.1 address not found"}
    if "554 5.7.1" in snip:
        return {"addr": addr, "kind": "DOMAIN BLOCK", "detail": "554 5.7.1"}
    if "(Failure)" in subj:
        return {"addr": addr, "kind": "PERMANENT", "detail": snip[:120]}
    return {"addr": addr, "kind": "OTHER", "detail": snip[:120]}

def main():
    key = get_key()
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    report = {"run": now, "bounces": {}, "replies": []}

    # 1. bounces
    bthreads = threads("from:mailer-daemon newer_than:2d", key)
    seen = {}
    for t in bthreads:
        for msg in (t.get("messages") or []):
            if "mailer-daemon" not in (msg.get("sender") or ""):
                continue
            c = classify_bounce(msg)
            dedupe = (c["addr"], c["kind"])
            if dedupe not in seen:
                seen[dedupe] = c
    for c in seen.values():
        report["bounces"].setdefault(c["kind"], []).append(c)

    # 2. human replies
    rthreads = threads("in:inbox newer_than:2d -from:mailer-daemon", key)
    for t in rthreads:
        for msg in (t.get("messages") or []):
            sender = msg.get("sender") or ""
            subj = msg.get("subject") or ""
            if any(d in sender for d in NOISE_DOMAINS):
                continue
            if MARKETING_PAT.search(subj):
                continue
            if msg.get("sender") == "nicostudioglobal.ai@gmail.com":
                continue
            if "SENT" in (msg.get("labelIds") or []):
                continue
            snip = msg.get("snippet") or ""
            tag = "AUTO-REPLY" if "automated response" in snip.lower() else "HUMAN"
            report["replies"].append({
                "thread": t.get("id"), "msg": msg.get("id"), "from": sender,
                "tag": tag,
                "subject": subj, "date": msg.get("date"),
                "snippet": snip[:160]})

    with open(OUT, "w") as f:
        json.dump(report, f, indent=1)

    print(f"LEAD-REPLIES BOT  {now}")
    print("=" * 60)
    for kind in ("PERMANENT", "TEMP", "DOMAIN BLOCK", "OTHER"):
        items = report["bounces"].get(kind, [])
        if items:
            print(f"[{kind}] ({len(items)})")
            for c in items:
                print(f"  {c['addr']:45s} {c['detail']}")
    print(f"[REPLIES] ({len(report['replies'])})")
    for r in report["replies"]:
        print(f"  [{r['tag']}] {r['from']:40s} | {r['subject'][:44]}")
        print(f"    {r['snippet']}")
    if not report["replies"] and not any(report["bounces"].values()):
        print("  inbox clean, no bounces, no replies")
    print("=" * 60)
    print("report saved:", OUT)

if __name__ == "__main__":
    main()
