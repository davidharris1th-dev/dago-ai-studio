#!/usr/bin/env python3
"""Follow-Up Sender Bot: day-3 nudges for video-pitch threads with no reply.

Reads tools/followup_targets.json (leads already sent a video pitch, 2+ days
old, no reply, not suppressed, chains/platforms already filtered out).
Replies IN the original thread (replyToMessageId) so the lead sees context.

Rules carried over from the cold sender:
  - MX-verify every domain (raw UDP DNS) before sending
  - suppression list checked per lead
  - no em/en dashes, no $ (asserted)
  - plain text sign-off, no signature card
  - per-lead try/except, one bad row never kills the run
  - daily cap 100 through the connected mailbox, logged to followup_log.csv

Env: MISTRAL_API_KEY (repo secret).
"""
import csv, json, os, re, socket, ssl, struct, sys, time, urllib.request, urllib.error
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import agent_brain as brain  # read-before-act layer; failures fall back to rules

BASE = os.path.dirname(__file__)
TARGETS_F = os.path.join(BASE, "followup_targets.json")
LOG_F = os.path.join(BASE, "followup_log.csv")
SUPP_F = os.path.join(BASE, "suppression_list.json")
API = "https://api.mistral.ai/v1/connectors/gmail/tools/send_email/call"
MAILBOXES = ["gmail_cred48522689"]
DAILY_CAP = 100
CTX = ssl.create_default_context(); CTX.check_hostname = False; CTX.verify_mode = ssl.CERT_NONE
OUR_MARKERS = ("nicostudioglobal.ai@gmail.com", "irebamiwaree", "shopify", "noreply")
GW_THREAD = "https://api.mistral.ai/v1/connectors/gmail/tools/get_thread/call"

# Recipient-local send window. followup_targets.json carries no state, so the
# default zone (America/New_York) applies: weekdays 9:00-11:30 AM local.
def in_send_window(now_utc=None):
    local = (now_utc or datetime.now(timezone.utc)).astimezone(ZoneInfo("America/New_York"))
    if local.weekday() >= 5:
        return False
    minutes = local.hour * 60 + local.minute
    return 9 * 60 <= minutes <= 11 * 60 + 30


def get_key():
    key = (os.environ.get("MISTRAL_API_KEY") or "").strip().strip('"').strip("'")
    if not key:
        sys.exit("FATAL: MISTRAL_API_KEY secret is empty.")
    return key


def load_suppression():
    emails, domains = set(), set()
    if os.path.exists(SUPP_F):
        data = json.load(open(SUPP_F))
        emails = {e.lower().strip() for e in data.get("emails", [])}
        domains = {d.lower().strip() for d in data.get("domains", [])}
    return emails, domains


def mx_ok_doh(domain):
    """DNS-over-HTTPS MX fallback (works where raw UDP is blocked)."""
    for url in (f"https://dns.google/resolve?name={domain}&type=MX",
                f"https://cloudflare-dns.com/dns-query?name={domain}&type=MX"):
        try:
            req = urllib.request.Request(url, headers={"accept": "application/dns-json",
                                                       "User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=10, context=CTX) as r:
                data = json.loads(r.read().decode())
            answers = data.get("Answer") or []
            if any(a.get("type") == 15 for a in answers):
                return True
        except Exception:
            continue
    return False


def gw_thread(key, credential, thread_id):
    """Fetch a thread via the gateway so we READ it before nudging. None on failure."""
    payload = {"credentialsName": credential, "arguments": {"threadId": thread_id}}
    req = urllib.request.Request(GW_THREAD, data=json.dumps(payload).encode(),
                                 headers={"Authorization": "Bearer " + key,
                                          "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=40, context=CTX) as r:
            res = json.loads(r.read())
        return json.JSONDecoder().raw_decode(res["content"][0]["text"])[0]
    except Exception:
        return None


def is_us(m):
    """True when a message was sent by us. Label check first: Gmail marks
    every message sent by this account with the SENT label, which works no
    matter which mailbox credential is active; address markers are fallback."""
    if "SENT" in (m.get("labelIds") or []):
        return True
    sender = (m.get("sender") or "").lower()
    return any(mk in sender for mk in OUR_MARKERS)

def thread_messages(msgs):
    """Normalize gateway messages into brain digest rows (oldest first)."""
    out = []
    for m in msgs or []:
        sender = (m.get("sender") or "").lower()
        if "mailer-daemon" in sender:
            who = "other"
        elif is_us(m):
            who = "us"
        else:
            who = "lead"
        text = m.get("plaintextBody") or m.get("body") or m.get("snippet") or ""
        out.append({"who": who, "date": (m.get("date") or "")[:10], "text": text[:400]})
    return out


def mx_ok(domain, timeout=6.0):
    """Raw UDP MX lookup to public resolvers, DoH fallback; True if domain can receive mail."""
    if not domain or "." not in domain:
        return False
    qname = b"".join(bytes([len(p)]) + p.encode() for p in domain.split(".")) + b"\x00"
    q = b"\xab\xcd\x01\x00\x00\x01\x00\x00\x00\x00\x00\x00" + qname + b"\x00\x00\x0f\x00\x01"
    for srv in ("8.8.8.8", "1.1.1.1", "9.9.9.9"):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); s.settimeout(timeout)
        try:
            s.sendto(q, (srv, 53))
            data, _ = s.recvfrom(2048)
            if len(data) > 12 and struct.unpack("!H", data[6:8])[0] > 0:
                return True
        except Exception:
            continue
        finally:
            s.close()
    # UDP said no MX (or was blocked). Confirm with DoH before declaring dead,
    # because some networks run a DNS proxy that returns empty UDP answers.
    if mx_ok_doh(domain):
        return True
    return False


def sanitize(text):
    for a, b in (("\u2014", ", "), ("\u2013", " "), ("\u2212", "-"), ("$", ""),
                 ("\u201c", '"'), ("\u201d", '"'), ("\u2019", "'"), ("\xa0", " ")):
        text = text.replace(a, b)
    return re.sub(r"\s+", " ", text).strip()


def gw_send(key, credential, to, subject, html, reply_to_msg_id):
    payload = {"credentialsName": credential,
               "arguments": {"to": [to], "subject": subject, "htmlBody": html,
                             "replyToMessageId": reply_to_msg_id,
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
            time.sleep(10)
    print(f"  SEND FAILED after retries: {last}")
    return None


def build_msg(name, brand):
    """Day-3 nudge, ~55 words, references the video + the free STORY offer."""
    name, brand = sanitize(name), sanitize(brand)
    para = (f"Hi {name} team, following up on the video idea I sent over for {brand} "
            "a couple of days ago. I know the week gets busy. If the video made sense, "
            "the free STORY offer still stands: reply with the word STORY and I will "
            "build a 15 second video for one of your products, no cost, so you can see "
            "the quality first. And if it is not a fit right now, a quick no is "
            "completely fine and I will not follow up again.")
    for ch in ("\u2014", "\u2013", "$"):
        assert ch not in para and ch not in name and ch not in brand, ch
    body = para + "<br><br>Best regards,<br>David Harris"
    return ('<div style="font-family:Tahoma,Verdana,sans-serif;font-size:14px;line-height:22px;'
            'color:#000000">' + body + "</div>")


def ref_of(res):
    """Best-effort gateway reference from a send response, never raises."""
    try:
        return res["content"][0]["text"][:50]
    except Exception:
        return ""

def load_log():
    done, n_today, mb_today = set(), 0, {m: 0 for m in MAILBOXES}
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if os.path.exists(LOG_F):
        for row in csv.reader(open(LOG_F)):
            if len(row) >= 3:
                done.add(row[1].lower())
                if row[0][:10] == today:
                    n_today += 1
                    if len(row) >= 6 and row[5] in mb_today:
                        mb_today[row[5]] += 1
    return done, n_today, mb_today


def main():
    key = get_key()
    done, n_today, mb_today = load_log()
    quota = DAILY_CAP - n_today
    if quota <= 0:
        print(f"Follow-up cap {DAILY_CAP} reached ({n_today} today). Done.")
        return
    targets = json.load(open(TARGETS_F))
    supp_emails, supp_domains = load_suppression()
    if not in_send_window():
        print("Outside the 9:00-11:30 AM recipient-local weekday window. Skipping this run.")
        return
    print(f"FOLLOW-UP SENDER {datetime.now(timezone.utc):%Y-%m-%d %H:%M UTC} | cap {DAILY_CAP} | today {n_today} | quota {quota} | targets {len(targets)}")
    rows = []
    sent_count = 0
    for t in targets:
        if quota <= 0:
            print("Daily follow-up cap reached."); break
        email = (t.get("to") or "").strip().lower()
        subject = t.get("subject") or ""
        m = re.match(r".*video idea for (.+)$", subject, re.I)
        brand = sanitize(m.group(1)) if m else ""
        name = brand.split(":")[0].split(" - ")[0].strip() or brand
        if not email or email in done:
            continue
        if email in supp_emails or any(email.endswith("@" + d) or email.endswith("." + d) for d in supp_domains):
            rows.append([datetime.now(timezone.utc).isoformat(), email, brand, "SUPPRESSED", "", ""])
            continue
        domain = email.split("@")[-1]
        if not domain or "." not in domain:
            rows.append([datetime.now(timezone.utc).isoformat(), email, brand, "BAD_EMAIL", "", ""])
            continue
        if not mx_ok(domain):
            rows.append([datetime.now(timezone.utc).isoformat(), email, brand, "MX_DEAD", "", ""])
            print(f"  MX DEAD {email}")
            continue
        mailbox = next((mm for mm in MAILBOXES if mb_today[mm] < 170), None)
        if mailbox is None:
            print("All mailboxes at per-mailbox cap."); break
        # READ-BEFORE-NUDGE: pull the real thread and check what the lead said.
        tid = t.get("threadId") or t.get("msgId")
        thread = None
        if tid:
            try:
                th = gw_thread(key, mailbox, tid)
                thread = thread_messages((th or {}).get("messages")) if th else None
            except Exception as e:
                print(f"  thread read failed (proceeding carefully): {e}")
        if thread:
            last = thread[-1] if thread else None
            if last and last.get("who") == "lead":
                rows.append([datetime.now(timezone.utc).isoformat(), email, brand,
                             "ALREADY_REPLIED", "lead answered, reply agent owns it", mailbox])
                print(f"  SKIP {brand[:28]:28s} lead already replied in thread")
                continue
            try:
                dec = brain.review_followup({"name": name, "brand": brand, "email": email}, thread, key)
            except Exception:
                dec = None
            action = (dec or {}).get("action")
            if action == "stop":
                rows.append([datetime.now(timezone.utc).isoformat(), email, brand, "STOPPED_BY_AI",
                             sanitize(str(dec.get("reason", "")))[:50], mailbox])
                continue
            if action == "wait":
                rows.append([datetime.now(timezone.utc).isoformat(), email, brand, "WAIT_AI",
                             sanitize(str(dec.get("reason", "")))[:50], mailbox])
                continue
        try:
            html = build_msg(name, brand)
        except AssertionError:
            rows.append([datetime.now(timezone.utc).isoformat(), email, brand, "SKIPPED_BAD_CHAR", "", mailbox])
            continue
        except Exception as e:
            rows.append([datetime.now(timezone.utc).isoformat(), email, brand, "SKIPPED_ERROR", str(e)[:50], mailbox])
            continue
        res = gw_send(key, mailbox, email, subject, html, t.get("msgId") or t.get("threadId"))
        status = "SENT" if res else "SEND_FAILED"
        rows.append([datetime.now(timezone.utc).isoformat(), email, brand, status,
                     ref_of(res), mailbox])
        if res:
            done.add(email); quota -= 1; sent_count += 1; mb_today[mailbox] += 1
            print(f"  [{mailbox[:14]}] SENT {brand[:32]:32s} {email}")
        time.sleep(3)
    newfile = not os.path.exists(LOG_F)
    with open(LOG_F, "a", newline="") as f:
        w = csv.writer(f)
        if newfile:
            w.writerow(["utc_time", "email", "brand", "status", "gateway_ref", "mailbox"])
        w.writerows(rows)
    print(f"DONE: sent {sent_count}, logged {len(rows)} rows.")


if __name__ == "__main__":
    main()
