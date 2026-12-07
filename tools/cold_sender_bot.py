#!/usr/bin/env python3
"""Cold Sender Bot v2: unattended cold outreach with ramp + mailbox rotation.

Sends via the Mistral Gmail gateway through the connected Studio mailbox
(gmail_cred48522689 until more mailboxes are connected in Studio).

Daily cap RAMP (protects deliverability, reaches 500/day):
  Ramp restarts at 40 on RAMP_START_DATE, then +90 per day, hard ceiling 500.
  Send counter: tools/cold_sent_log.csv (mailbox column added in v2).

Every send: MX-verified, SB7 compressed template, plain text sign-off,
no em/en dashes, no $, dedup vs full send history.

Env: MISTRAL_API_KEY (repo secret).
"""
import csv, json, os, random, re, ssl, sys, time, urllib.request, urllib.error
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import agent_brain as brain  # read-before-act layer; failures fall back to rules
import dns_mx

BASE = os.path.dirname(__file__)
LEADS_F = os.path.join(BASE, "apify_leads.json")
LOG_F = os.path.join(BASE, "cold_sent_log.csv")
SUPP_F = os.path.join(BASE, "suppression_list.json")
API = "https://api.mistral.ai/v1/connectors/gmail/tools/send_email/call"
MAILBOXES = ["gmail_cred48522689"]
PER_MAILBOX_CAP = 170
HARD_CEILING = 500
DAILY_OVERRIDES = {}
PER_MAILBOX_OVERRIDES = {}
RAMP_START = 40
RAMP_STEP = 90  # 500/day target: 40, 130, 220, 310, 400, 490, then ceiling
RAMP_START_DATE = "2026-12-07"  # first active sending day (Mon); ramp restarts at 40

# Recipient-local send window: weekdays 9:00-11:30 AM in the LEAD's state.
TZ_BY_STATE = {
    "CA": "America/Los_Angeles", "WA": "America/Los_Angeles",
    "OR": "America/Los_Angeles", "NV": "America/Los_Angeles",
    "CO": "America/Denver",
    "NC": "America/New_York", "TN": "America/New_York",
}
STATE_ORDER = {"NC": 0, "TN": 0, "CO": 1, "CA": 2, "WA": 2, "OR": 2, "NV": 2}

def state_of(lead):
    return (lead.get("city") or "").strip().upper()

def state_tz(state):
    return TZ_BY_STATE.get((state or "NC").strip().upper(), "America/New_York")

def in_send_window(state, now_utc=None):
    tz = ZoneInfo(state_tz(state))
    local = (now_utc or datetime.now(timezone.utc)).astimezone(tz)
    if local.weekday() >= 5:
        return False
    minutes = local.hour * 60 + local.minute
    return 9 * 60 <= minutes <= 11 * 60 + 30
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"}
CTX = ssl.create_default_context(); CTX.check_hostname = False; CTX.verify_mode = ssl.CERT_NONE
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
BAD = ["sentry", "wixpress", "example.com", "godaddy", "shopify.com", "squarespace",
       "cloudflare", "klaviyo", ".jpg", ".png", ".webp", ".gif", ".css", ".js", "mystore.com"]

def get_key():
    key = (os.environ.get("MISTRAL_API_KEY") or "").strip().strip('"').strip("'")
    if not key:
        sys.exit("FATAL: MISTRAL_API_KEY secret is empty.")
    return key

def load_suppression():
    """Emails and domains we must never contact again (removals, perm bounces, junk)."""
    emails, domains = set(), set()
    if os.path.exists(SUPP_F):
        data = json.load(open(SUPP_F))
        emails = {e.lower().strip() for e in data.get("emails", [])}
        domains = {d.lower().strip() for d in data.get("domains", [])}
    return emails, domains

def daily_cap():
    today = datetime.now(timezone.utc).date().isoformat()
    if today in DAILY_OVERRIDES:
        return DAILY_OVERRIDES[today]
    start = datetime.strptime(RAMP_START_DATE, "%Y-%m-%d").date()
    days = (datetime.now(timezone.utc).date() - start).days
    return min(HARD_CEILING, RAMP_START + RAMP_STEP * max(0, days))

def per_mailbox_cap():
    today = datetime.now(timezone.utc).date().isoformat()
    return PER_MAILBOX_OVERRIDES.get(today, PER_MAILBOX_CAP)

def ref_of(res):
    """Best-effort gateway reference from a send response, never raises."""
    try:
        return res["content"][0]["text"][:50]
    except Exception:
        return ""

def gw_send(key, credential, to, subject, html):
    payload = {"credentialsName": credential,
               "arguments": {"to": [to], "subject": subject, "htmlBody": html,
                             "body": re.sub(r"<br\s*/?>", "\n", re.sub(r"<[^>]+>", "", html.split('<div data-smartmail')[0]))}}
    req = urllib.request.Request(API, data=json.dumps(payload).encode(),
                                 headers={"Authorization": "Bearer " + key,
                                          "Content-Type": "application/json"})
    last = None
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=40) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            if e.code == 401:
                try:
                    detail = e.read().decode("utf-8", "ignore")[:500]
                except Exception:
                    detail = "(no body)"
                sys.exit(f"FATAL: 401 Unauthorized. API said: {detail}")
            last = e
            time.sleep(20 * (attempt + 1))
        except Exception as e:
            last = e
            time.sleep(20 * (attempt + 1))
    print(f"  SEND FAILED after retries: {last}")
    return None

def fetch(url):
    try:
        req = urllib.request.Request(url, headers=UA)
        with urllib.request.urlopen(req, timeout=12, context=CTX) as r:
            return r.read().decode("utf-8", "ignore")
    except Exception:
        return None

def sanitize(text):
    """Strip chars forbidden in campaign copy (em/en dash, $) plus markup noise."""
    for a, b in (("\u2014", ", "), ("\u2013", " "), ("\u2212", "-"), ("$", ""),
                 ("\u201c", '"'), ("\u201d", '"'), ("\u2019", "'"), ("\xa0", " ")):
        text = text.replace(a, b)
    return re.sub(r"\s+", " ", text).strip()

def mx_live(email):
    """MX-verify the domain: raw UDP via dns_mx, DoH fallback before declaring dead."""
    domain = email.rsplit("@", 1)[-1].strip().lower()
    if not domain or "." not in domain:
        return False
    verdict = dns_mx.verify(email)
    if verdict == "VALID":
        return True
    return mx_ok_doh(domain)

def mx_ok_doh(domain):
    for url in (f"https://dns.google/resolve?name={domain}&type=MX",
                f"https://cloudflare-dns.com/dns-query?name={domain}&type=MX"):
        try:
            req = urllib.request.Request(url, headers={"accept": "application/dns-json",
                                                       "User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=10, context=CTX) as r:
                data = json.loads(r.read().decode())
            if any(a.get("type") == 15 for a in (data.get("Answer") or [])):
                return True
        except Exception:
            continue
    return False

def site_story(site):
    html = fetch(site) or fetch(site.rstrip("/") + "/pages/contact") or fetch(site.rstrip("/") + "/contact") or ""
    story, emails = "", []
    m = re.search(r'name="description" content="([^"]+)"', html)
    if m:
        story = sanitize(m.group(1))[:160].strip()
    for e in EMAIL_RE.findall(html):
        e = e.lower().strip(".")
        if e not in emails and not any(b in e for b in BAD) and len(e) < 45:
            emails.append(e)
    return story, emails[:3]

def build_msg(name, story, category="", opener=None):
    name, story, category = sanitize(name), sanitize(story), sanitize(category)
    if opener:
        first = opener.rstrip(". ")
    elif story and len(story) > 30:
        first = f"I love how {name} {story[0].lower() + story[1:]}"
    elif category:
        first = f"I found {name}, a {category.lower()} doing real work in its community"
    else:
        first = f"I found {name} and what you are building stood out"
    para = (f"{first}. That craft puts your customer at the center, the product is just their "
            "guide. Most content stops at showing the object, so the customer never feels the "
            "after. The plan: you pick one product, we build a 15 second video where your customer "
            "wins and the product is the reason. Reply with the word STORY and yours is free.")
    body = (f"Hey {name} team,<br><br>{para}<br><br>"
            f"Happy to send the link if you're curious.<br><br>Best regards,<br>David Harris")
    for ch in ("\u2014", "\u2013", "$"):
        assert ch not in para and ch not in name, ch
    return ('<div style="font-family:Tahoma,Verdana,sans-serif;font-size:14px;line-height:22px;'
            'color:#000000">' + body + "</div>"), f"A video idea for {name}"

def load_log():
    sent = set()
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    n_today = 0
    mb_today = {m: 0 for m in MAILBOXES}
    if os.path.exists(LOG_F):
        for row in csv.reader(open(LOG_F)):
            if len(row) >= 3:
                sent.add(row[1].lower())
                if row[0][:10] == today:
                    n_today += 1
                    if len(row) >= 6 and row[5] in mb_today:
                        mb_today[row[5]] += 1
    return sent, n_today, mb_today

def test_send(key):
    """One-off dispatch test: send exactly one template email to TEST_SEND_TO,
    bypassing the lead queue and the timezone window (own address, not a lead).
    Logged with status TEST_SEND so counters and dedupe stay honest."""
    to = os.environ.get("TEST_SEND_TO", "").strip()
    if not to:
        return False
    html, subject = build_msg("Sand + Fog", "turns home fragrance into an everyday luxury with candles made for every room", "shopify store")
    try:
        res = gw_send(key, MAILBOXES[0], to, subject, html)
    except Exception as e:
        res = None
        print(f"  test send error: {e}")
    status = "SENT" if res else "SEND_FAILED"
    with open(LOG_F, "a", newline="") as f:
        w = csv.writer(f)
        w.writerow([datetime.now(timezone.utc).isoformat(), to, "TEST SEND", status,
                    ref_of(res), MAILBOXES[0], "TEST"])
    print(f"TEST SEND -> {to}: {status}")
    return True

def main():
    key = get_key()
    if test_send(key):
        return
    sent, n_today, mb_today = load_log()
    cap = daily_cap()
    quota = cap - n_today
    if quota <= 0:
        print(f"Daily cap {cap} reached ({n_today} sent today). Done.")
        return
    leads = json.load(open(LEADS_F))
    supp_emails, supp_domains = load_suppression()
    # Timezone gate: only leads whose LOCAL morning window is open right now.
    # Outside-window leads are picked up by a later hourly run, not logged.
    eligible_leads = [l for l in leads if in_send_window(state_of(l))]
    eligible_leads.sort(key=lambda l: STATE_ORDER.get(state_of(l), 0))
    per_mb = per_mailbox_cap()
    print(f"COLD SENDER v2 {datetime.now(timezone.utc):%Y-%m-%d %H:%M UTC} | cap {cap} | today {n_today} | quota {quota} | per-mailbox {per_mb} | queue {len(leads)} | in-window now {len(eligible_leads)} | suppressed {len(supp_emails)} emails / {len(supp_domains)} domains")
    rows = []
    for lead in eligible_leads:
        if quota <= 0:
            break
        state = state_of(lead)
        name = sanitize((lead.get("name") or "")).split("|")[0].strip()
        site = (lead.get("site") or "").strip()
        email = (lead.get("email") or "").strip().lower()
        if not name or not site or email in sent or not site.startswith("http"):
            continue
        if email in supp_emails or any(email.endswith("@" + d) or email.endswith("." + d) for d in supp_domains):
            rows.append([datetime.now(timezone.utc).isoformat(), email, name, "SUPPRESSED", "", "", state])
            continue
        eligible = [m for m in MAILBOXES if mb_today[m] < per_mb]
        mailbox = min(eligible, key=lambda m: mb_today[m]) if eligible else None
        if mailbox is None:
            print("All mailboxes at per-mailbox cap."); break
        story, found = site_story(site)
        if not email:
            email = found[0] if found else ""
            if email and (email in sent or email in supp_emails or
                          any(email.endswith("@" + d) or email.endswith("." + d) for d in supp_domains)):
                continue
        if not email:
            rows.append([datetime.now(timezone.utc).isoformat(), "", name, "NO_EMAIL", "", mailbox, state])
            continue
        if not mx_live(email):
            rows.append([datetime.now(timezone.utc).isoformat(), email, name, "MX_DEAD", "", mailbox, state])
            print(f"  MX DEAD {email}")
            continue
        try:
            decision = brain.review_cold_send(
                {"name": name, "site": site, "category": lead.get("category", ""),
                 "state": state, "email": email}, story, key)
        except Exception as e:
            decision = None
            print(f"  brain error (falling back to rules): {e}")
        if decision and decision.get("action") == "skip":
            rows.append([datetime.now(timezone.utc).isoformat(), email, name, "SKIPPED_BY_AI",
                         sanitize(str(decision.get("reason", "")))[:50], mailbox, state])
            continue
        opener = None
        if decision and decision.get("opener"):
            cand = sanitize(str(decision["opener"]))
            if cand and not any(ch in cand for ch in ("\u2014", "\u2013", "$")) and len(cand.split()) <= 26:
                opener = cand
        try:
            html, subject = build_msg(name, story, lead.get("category", ""), opener)
        except AssertionError:
            rows.append([datetime.now(timezone.utc).isoformat(), email, name, "SKIPPED_BAD_CHAR", "", mailbox, state])
            continue
        except Exception as e:
            rows.append([datetime.now(timezone.utc).isoformat(), email, name, "SKIPPED_ERROR", str(e)[:50], mailbox, state])
            continue
        try:
            res = gw_send(key, mailbox, email, subject, html)
        except Exception as e:
            res = None
            print(f"  send error: {e}")
        status = "SENT" if res else "SEND_FAILED"
        rows.append([datetime.now(timezone.utc).isoformat(), email, name, status,
                     ref_of(res), mailbox, state])
        if res:
            sent.add(email); quota -= 1; mb_today[mailbox] += 1
            print(f"  [{mailbox[:14]}] SENT {name[:30]:30s} {email} [{state}]")
        time.sleep(random.uniform(4, 9))
    newfile = not os.path.exists(LOG_F)
    with open(LOG_F, "a", newline="") as f:
        w = csv.writer(f)
        if newfile:
            w.writerow(["utc_time", "email", "brand", "status", "gateway_ref", "mailbox"])
        w.writerows(rows)
    total = sum(1 for r in rows if r[3] == "SENT")
    print(f"logged {len(rows)} outcomes ({total} sent) | today total {n_today + total} / cap {cap}")

if __name__ == "__main__":
    main()
