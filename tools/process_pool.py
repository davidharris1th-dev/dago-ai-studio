"""Process tools/us_business_pool_1500.csv through the full compliance pipeline.

Steps per row: normalize -> dedupe (queue + sent log + suppression + master +
archived) -> BAD-inbox filter -> site probe (platform detect + fresh-state
detect + email harvest) -> MX verify -> prepend survivors to the send queue.
Report: tools/pool_processed.json
"""
import csv, html, json, os, re, socket, ssl, sys, time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone

BASE = os.path.dirname(os.path.abspath(__file__))
TOOLS = BASE if os.path.basename(BASE) == "tools" else os.path.join(BASE, "tools")
STATE = os.path.join(os.path.dirname(TOOLS), "state")
POOL_F = os.path.join(TOOLS, "us_business_pool_1500.csv")
QUEUE_F = os.path.join(TOOLS, "apify_leads.json")
LOG_F = os.path.join(TOOLS, "cold_sent_log.csv")
SUPP_F = os.path.join(TOOLS, "suppression_list.json")
ARCH_F = os.path.join(TOOLS, "archived_old_queue.json")
MASTER_F = os.path.join(STATE, "all_leads_master.csv")
REPORT_F = os.path.join(TOOLS, "pool_processed.json")
WORKERS = int(os.environ.get("POOL_WORKERS", "16"))

FRESH_STATES = {"CA", "WA", "OR", "CO", "NC", "TN", "NV"}
STATE_FULL = {"california": "CA", "washington": "WA", "oregon": "OR",
              "colorado": "CO", "north carolina": "NC", "tennessee": "TN",
              "nevada": "NV"}
STATE_RE = re.compile(r",\s*(CA|WA|OR|CO|NC|TN|NV)\s+\d{5}\b")
STATE_FULL_RE = re.compile(
    r",\s*(california|washington|oregon|colorado|north carolina|tennessee|nevada)\s+\d{5}\b",
    re.IGNORECASE)
BAD = ["sentry", "wixpress", "example.com", "godaddy", "shopify.com", "squarespace",
       "cloudflare", "klaviyo", "zendesk", "freshdesk", "intercom", ".jpg", ".png",
       ".webp", ".css", ".js", "mystore.com", "booksy.com", "janeapp.com", "wix.com",
       "eachspy.com", "bootleads.com", "privacy@", "abuse@", "dpo@", "legal@",
       "careers@", "hr@", "jobs@", "press@", "media@", "dmca@", "webmaster@",
       "hostmaster@", "noreply", "no-reply"]
SHOPIFY_RE = re.compile(r"cdn\.shopify\.com|/cdn/shop/|myshopify\.com|Shopify\.theme", re.I)
WOO_RE = re.compile(r"woocommerce|wp-content/plugins/woocommerce", re.I)
COMMERCE_RE = re.compile(r"/product|/shop|/cart|add.to.cart|checkout|store", re.I)
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"}
CTX = ssl.create_default_context(); CTX.check_hostname = False; CTX.verify_mode = ssl.CERT_NONE


def get(url, timeout=12, limit=700000):
    req = urllib_request(url)
    with urllib_urlopen(req, timeout, limit) as r:
        return r.read(limit).decode("utf-8", "ignore")


def urllib_request(url):
    import urllib.request
    return urllib.request.Request(url, headers=UA)


def urllib_urlopen(req, timeout, limit):
    import urllib.request
    return urllib.request.urlopen(req, timeout=timeout, context=CTX)


def mx_ok(email):
    dom = email.split("@")[-1]
    for server in ("8.8.8.8", "1.1.1.1", "9.9.9.9"):
        try:
            q = (b"\x12\x34\x01\x00\x00\x01\x00\x00\x00\x00\x00\x00" +
                 b"".join(bytes([len(p)]) + p.encode() for p in dom.split(".")) +
                 b"\x00\x00\x0f\x00\x01")
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); s.settimeout(4)
            s.sendto(q, (server, 53))
            data, _ = s.recvfrom(2048); s.close()
            if int.from_bytes(data[6:8], "big") > 0:
                return True
        except Exception:
            continue
    return False


def clean_email(e):
    e = (e or "").strip().lower().strip(".")
    if not e or "@" not in e or len(e) > 60 or " " in e:
        return ""
    if any(b in e for b in BAD):
        return ""
    return e


def detect_state(text):
    m = STATE_RE.search(text)
    if m:
        return m.group(1)
    m = STATE_FULL_RE.search(text)
    if m:
        return STATE_FULL.get(m.group(1).lower())
    return None


def probe(row):
    """Fetch homepage (+ contact page) -> (platform, state, harvested_emails)."""
    dom, pool_email = row["domain"], row["email"]
    contact_urls = [f"https://{dom}/pages/contact", f"https://{dom}/contact",
                    f"https://{dom}/pages/contact-us", f"https://{dom}/contact-us"]
    home, platform = "", ""
    try:
        home = get(f"https://{dom}/")
    except Exception:
        pass
    if SHOPIFY_RE.search(home):
        platform = "shopify"
    elif WOO_RE.search(home):
        platform = "woocommerce" if COMMERCE_RE.search(home) else "woo non-store"
    else:
        platform = ""
    text = home
    emails = []
    if pool_email or platform:
        for u in contact_urls[:2]:
            try:
                text += get(u, timeout=8, limit=300000)
            except Exception:
                continue
            if len(text) > len(home) + 500:
                break
    import re as _re
    email_re = _re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
    for e in email_re.findall(text):
        e = clean_email(e)
        if e and e not in emails:
            emails.append(e)
    return platform, detect_state(text), emails[:5]


def main():
    print(f"POOL PROCESS {datetime.now(timezone.utc):%Y-%m-%d %H:%M UTC}")
    with open(POOL_F, newline="") as f:
        rows = [r for r in csv.DictReader(f) if (r.get("domain") or "").strip()]
    print(f"pool rows: {len(rows)}")

    queue = json.load(open(QUEUE_F))
    q_emails = {l.get("email", "").lower() for l in queue if l.get("email")}
    sent = set()
    if os.path.exists(LOG_F):
        for row in csv.reader(open(LOG_F)):
            if len(row) >= 2 and row[1]:
                sent.add(row[1].lower())
    supp = json.load(open(SUPP_F))
    s_emails = {e.lower() for e in supp.get("emails", [])}
    s_doms = {d.lower() for d in supp.get("domains", [])}
    master = set()
    if os.path.exists(MASTER_F):
        for row in csv.reader(open(MASTER_F)):
            for cell in row:
                if "@" in cell:
                    master.add(cell.strip().lower())
    archived = set()
    if os.path.exists(ARCH_F):
        arch = json.load(open(ARCH_F))
        for l in arch.get("leads", []):
            if l.get("email"):
                archived.add(l["email"].lower())
            dom = (l.get("site") or "").split("//")[-1].split("/")[0].lstrip("www.").lower()
            if dom:
                archived.add(dom)
    seen = q_emails | sent | s_emails | s_doms | master | archived

    cand, pre_dropped = [], []
    for r in rows:
        dom = (r.get("domain") or "").strip().lower().replace("https://", "").replace("http://", "").strip("/").lstrip("www.")
        name = html.unescape((r.get("company") or "").strip())
        email = clean_email(r.get("email"))
        if not dom or "." not in dom:
            pre_dropped.append((dom or name, "no domain")); continue
        if (r.get("country") or "").strip().upper() != "US":
            pre_dropped.append((dom, "not US")); continue
        if dom in seen or any(dom == d or dom.endswith("." + d) or d.endswith("." + dom) for d in s_doms):
            pre_dropped.append((dom, "dupe/suppressed domain")); continue
        if email and email in seen:
            pre_dropped.append((dom, "dupe email")); continue
        if email and any(b in email for b in BAD):
            pre_dropped.append((dom, f"bad email {email}")); continue
        cand.append({"domain": dom, "name": name, "email": email})
    print(f"after dedupe/hygiene: {len(cand)} to probe (dropped {len(pre_dropped)})")

    probed, net_dropped = [], []
    with ThreadPoolExecutor(max_workers=WORKERS) as ex:
        futs = {ex.submit(probe, c): c for c in cand}
        for i, f in enumerate(as_completed(futs)):
            c = futs[f]
            try:
                platform, state, harvested = f.result()
            except Exception as e:
                platform, state, harvested = "", None, []
            if not platform or platform == "woo non-store":
                net_dropped.append((c["domain"], "not shopify/woo"))
                continue
            c["platform"], c["state"] = platform, state
            c["harvested"] = harvested
            probed.append(c)
            if (i + 1) % 100 == 0:
                print(f"  probed {i + 1}/{len(cand)}")

    kept, dropped = [], list(pre_dropped)
    for c in probed:
        email = c["email"] or next((e for e in c.get("harvested", []) if e and e not in seen), "")
        why = ""
        if not email:
            why = "no clean email"
        elif email in seen:
            why = "dupe email"
        elif not c["state"]:
            why = "state unknown"
        elif c["state"] not in FRESH_STATES:
            why = f"state {c['state']} not fresh"
        elif not mx_ok(email):
            why = "MX dead"
        if why:
            dropped.append((c["domain"], why)); continue
        seen.add(email)
        kept.append({"name": c["name"][:60] or c["domain"].split(".")[0].replace("-", " ").title(),
                     "site": f"https://{c['domain']}/", "email": email,
                     "category": f"{c['platform']} store", "city": c["state"]})

    unsent_queue = [l for l in queue if l.get("email", "").lower() not in sent]
    if kept or len(unsent_queue) != len(queue):
        json.dump(kept + unsent_queue, open(QUEUE_F, "w"), indent=1)

    reasons = {}
    for _, w in dropped:
        key = w.split()[0] if w.startswith("state") else w
        reasons[key] = reasons.get(key, 0) + 1
    reasons["not shopify/woo"] = len(net_dropped)
    platforms = {}
    for l in kept:
        platforms[l["category"]] = platforms.get(l["category"], 0) + 1
    report = {"processed_utc": datetime.now(timezone.utc).isoformat(),
              "pool_rows": len(rows), "kept": kept, "platforms": platforms,
              "dropped_count": len(dropped) + len(net_dropped), "drop_reasons": reasons,
              "dropped_detail": [(d, w) for d, w in dropped[:400]],
              "queue_total": len(kept) + len(unsent_queue)}
    json.dump(report, open(REPORT_F, "w"), indent=1)
    print(f"QUEUE: added {len(kept)} at front ({platforms}) -> total {len(kept) + len(unsent_queue)} | dropped {len(dropped) + len(net_dropped)} (not shopify/woo: {len(net_dropped)})")
    for d, w in dropped[:20]:
        print("  DROP", d, "|", w)


if __name__ == "__main__":
    sys.exit(main())
