#!/usr/bin/env python3
"""Lead harvest bot: daily $0 lead generation from eachspy.com directories.

Sources (no API, no credits):
  - eachspy Shopify category pages (/shopify/<cat>-stores/), traffic-ranked
    top ~20 rows each, country column per row. Categories rotate by day so
    the daily cron always sees fresh slices of the 400+ category list.
  - eachspy WooCommerce stores home page.

Pipeline per HANDOVER section 6 (proven in state/process_pnnda.py):
  harvest US rows -> dedupe (queue + sent log + suppression + master)
  -> fetch each candidate site -> extract contact email + US state
  -> keep fresh states only (CA WA OR CO NC TN NV, section 1 rule)
  -> MX-verify every email (section 2 rule 3) -> prepend to send queue.

Output: tools/apify_leads.json (queue, new leads at front) +
tools/harvest_report.json + stdout summary.

Env: HARVEST_MAX_SITES (default 60), HARVEST_CATEGORIES (optional comma list).
"""
import csv, html, json, os, re, socket, ssl, sys, time, urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone

BASE = os.path.dirname(os.path.abspath(__file__))
TOOLS = os.path.join(BASE, "tools") if os.path.basename(BASE) != "tools" else BASE
if not os.path.exists(os.path.join(TOOLS, "apify_leads.json")):
    TOOLS = os.path.join(BASE)
STATE = os.path.join(os.path.dirname(TOOLS), "state")
QUEUE_F = os.path.join(TOOLS, "apify_leads.json")
LOG_F = os.path.join(TOOLS, "cold_sent_log.csv")
SUPP_F = os.path.join(TOOLS, "suppression_list.json")
MASTER_F = os.path.join(STATE, "all_leads_master.csv")
REPORT_F = os.path.join(TOOLS, "harvest_report.json")
MAX_SITES = int(os.environ.get("HARVEST_MAX_SITES", "150"))

FRESH_STATES = {"CA", "WA", "OR", "CO", "NC", "TN", "NV"}
STATE_ROTATION = ["CA", "WA", "OR", "CO", "NC", "TN", "NV"]


def state_email_map():
    """email -> state code, assembled from every lead source that records one."""
    m = {}
    def eat(email, state):
        if email and state:
            m[email.strip().lower()] = state
    try:
        for l in json.load(open(QUEUE_F)):
            eat(l.get("email"), l.get("city"))
    except Exception:
        pass
    for path, key in ((os.path.join(TOOLS, "pool_processed.json"), "kept"),
                      (os.path.join(TOOLS, "harvest_report.json"), "new_leads"),
                      (os.path.join(TOOLS, "archived_old_queue.json"), "leads")):
        try:
            data = json.load(open(path))
            for l in (data.get(key) or []):
                eat(l.get("email"), l.get("city"))
        except Exception:
            continue
    return m


def state_focus():
    """Fresh state with zero sends today; fewest if none are clean. STATE_FOCUS env overrides."""
    env = os.environ.get("STATE_FOCUS", "").strip().upper()
    if env in FRESH_STATES:
        return env
    emap = state_email_map()
    counts = {s: 0 for s in STATE_ROTATION}
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    try:
        for row in csv.reader(open(LOG_F)):
            if len(row) >= 2 and row[0][:10] == today:
                st = emap.get(row[1].lower())
                if st in counts:
                    counts[st] += 1
    except FileNotFoundError:
        pass
    clean = [s for s in STATE_ROTATION if counts[s] == 0]
    if clean:
        return clean[0]
    return min(STATE_ROTATION, key=lambda s: counts[s])

STATE_NAMES = {"CA": ["california", "ca"], "WA": ["washington", "wa"], "OR": ["oregon", "or"],
               "CO": ["colorado", "co"], "NC": ["north carolina", "n.c.", "nc"],
               "TN": ["tennessee", "tn"], "NV": ["nevada", "nv"]}
STATE_RE = re.compile(r"[,\n\r]\s*(CA|WA|OR|CO|NC|TN|NV)[\s,]+\d{5}(?:-\d{4})?\b", re.I)
BAD = ["sentry", "wixpress", "example.com", "godaddy", "shopify.com", "squarespace",
       "cloudflare", "klaviyo", "zendesk", "freshdesk", "intercom", ".jpg", ".png",
       ".webp", ".gif", ".css", ".js", "mystore.com",
       "booksy.com", "janeapp.com", "wix.com", "eachspy.com", "bootleads.com",
       "privacy@", "abuse@", "dpo@", "legal@", "careers@", "hr@", "jobs@", "press@",
       "media@", "dmca@", "webmaster@", "hostmaster@", "noreply", "no-reply"]
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
DOM_RE = re.compile(r"font-medium text-base-content\">((?:[a-z0-9-]+\.)+[a-z]{2,})<")
DESC_RE = re.compile(r'<td class="text-base-content/70">([^<]+)</td>')
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"}
CTX = ssl.create_default_context(); CTX.check_hostname = False; CTX.verify_mode = ssl.CERT_NONE

def strip_www(dom):
    """Drop a leading www. WITHOUT lstrip, which eats any leading w/. chars
    (woodwick.com became oodwick.com)."""
    return dom[4:] if dom.startswith("www.") else dom

def get(url, timeout=20, limit=900000):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout, context=CTX) as r:
        return r.read(limit).decode("utf-8", "ignore")

def mx_ok_doh(domain):
    """DNS-over-HTTPS MX fallback for networks where UDP:53 is blocked."""
    for url in (f"https://dns.google/resolve?name={domain}&type=MX",
                f"https://cloudflare-dns.com/dns-query?name={domain}&type=MX"):
        try:
            req = urllib.request.Request(url, headers={"accept": "application/dns-json",
                                                       "User-Agent": UA["User-Agent"]})
            with urllib.request.urlopen(req, timeout=10, context=CTX) as r:
                data = json.loads(r.read().decode())
            if any(a.get("type") == 15 for a in (data.get("Answer") or [])):
                return True
        except Exception:
            continue
    return False

def mx_ok(email):
    dom = email.split("@")[-1].strip().lower()
    if not dom or "." not in dom:
        return False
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
    return mx_ok_doh(dom)

# User-selected core niche: candles and home, first in every rotation.
# Expanded with verified-live product niches to feed the 500/day send
# target. All slugs validated against eachspy (410s removed).
CURATED = ["candles", "home-decor", "pillows", "blankets", "wall-art",
           "posters", "string-lights", "holiday-decor", "plants",
           "soap", "stickers", "greeting-cards", "bedding", "essential-oils",
           "perfume", "jewelry", "hats", "shoes", "baby", "pet-supplies"]


def pick_categories():
    """Curated small-brand niches, rotated by day-of-year; HARVEST_CATEGORIES overrides."""
    custom = [c for c in os.environ.get("HARVEST_CATEGORIES", "").split(",") if c.strip()]
    if custom:
        return custom
    doy = datetime.now(timezone.utc).timetuple().tm_yday
    rot = CURATED[doy % len(CURATED):] + CURATED[:doy % len(CURATED)]
    return [f"/shopify/{s}-stores/" for s in rot]

DIR_CACHE_F = os.path.join(TOOLS, "directory_cache.json")
REVALIDATE_DAYS = 7

def load_dir_cache():
    try:
        c = json.load(open(DIR_CACHE_F))
        if isinstance(c, dict) and "dead" in c:
            return c
    except Exception:
        pass
    return {"dead": {}}

def validate_sources(sources):
    """DIRECTORY-FIRST: probe every directory page BEFORE scraping it.
    Only sources that actually yield US store rows right now get scraped,
    so the queue is fed from proven-live directories. Dead or empty
    directories are remembered in tools/directory_cache.json and skipped
    for REVALIDATE_DAYS before being retested."""
    cache = load_dir_cache()
    dead = dict(cache.get("dead") or {})
    today = datetime.now(timezone.utc).date().isoformat()
    live = []
    for url, platform in sources:
        memo = dead.get(url)
        if memo:
            try:
                if (datetime.strptime(memo[:10], "%Y-%m-%d").date() - datetime.strptime(today, "%Y-%m-%d").date()).days > -REVALIDATE_DAYS:
                    continue
            except Exception:
                pass
        try:
            rows = rows_from(get(url, timeout=15))
        except Exception:
            dead[url] = today
            continue
        us = [r for r in rows if r[2] == "US"]
        if us:
            live.append({"url": url, "platform": platform, "us_rows": len(us), "rows": us})
            print(f"  LIVE {len(us):3d} US rows  {url}")
        else:
            dead[url] = today
            print(f"  DEAD (0 US rows)  {url}")
        time.sleep(0.4)
    cache["dead"], cache["checked"] = dead, today
    json.dump(cache, open(DIR_CACHE_F, "w"), indent=1)
    return live

def clean_brand(desc, domain):
    """Brand name for greeting/subject. Prefer the directory's first name
    segment when short and clean, else fall back to the domain titlecased.
    Never let marketing descriptions leak into 'Hey {name} team,'."""
    base = domain.split("//")[-1].split("/")[0].split(".")[0]
    if base.lower() in ("shop", "store", "www", "buy", "online", "go"):
        labels = domain.split("//")[-1].split("/")[0].split(".")
        base = labels[1] if len(labels) > 2 else base
    dom_name = base.replace("-", " ").strip().title()
    first = re.split(r"\s+[-|\u2013]\s+", (desc or "").strip())[0].strip()
    if not first or len(first) > 30 or re.search(r"\b(largest|official|shop|store|buy|online|best)\b", first, re.I):
        return dom_name
    return first

def rows_from(page):
    """Extract (domain, description, country) triples from a directory page."""
    out = []
    for tr in re.split(r"<tr", page):
        dom = DOM_RE.search(tr)
        if not dom:
            continue
        m = re.search(r'<td class="whitespace-nowrap text-base-content/70">([A-Z]{2})</td>', tr)
        country = m.group(1) if m else ""
        d = DESC_RE.search(tr)
        out.append((strip_www(dom.group(1).lower()), (html.unescape(d.group(1).strip()) if d else ""), country))
    return out

def site_probe(domain):
    """Fetch site + contact page; return (emails, state_code_or_None)."""
    urls = [f"https://{domain}/", f"https://{domain}/pages/contact",
            f"https://{domain}/contact", f"https://{domain}/pages/contact-us",
            f"https://{domain}/pages/about-us", f"https://{domain}/policies/shipping-policy"]
    text, emails = "", []
    for u in urls[:5]:
        try:
            text += get(u, timeout=12)
        except Exception:
            continue
        if emails:
            break
    for e in EMAIL_RE.findall(text):
        e = e.lower().strip(".")
        if e not in emails and not any(b in e for b in BAD) and len(e) < 45:
            emails.append(e)
    state = STATE_RE.search(text)
    if state:
        return emails[:3], state.group(1)
    return emails[:3], None

def main():
    print(f"LEAD HARVEST {datetime.now(timezone.utc):%Y-%m-%d %H:%M UTC} | max sites {MAX_SITES}")
    queue = json.load(open(QUEUE_F))
    q_emails = {l.get("email", "").lower() for l in queue if l.get("email")}
    q_doms = {strip_www((l.get("site") or "").split("//")[-1].split("/")[0].lower()) for l in queue}
    sent = set()
    if os.path.exists(LOG_F):
        for row in csv_reader():
            sent.add(row[1].lower())
    sent_doms = {e.split("@")[-1] for e in sent if "@" in e}
    supp = json.load(open(SUPP_F))
    s_emails = {e.lower() for e in supp.get("emails", [])}
    s_doms = {d.lower() for d in supp.get("domains", [])}
    master = set()
    if os.path.exists(MASTER_F):
        for row in _csv_rows(MASTER_F):
            for cell in row:
                if "@" in cell:
                    master.add(cell.strip().lower())
    seen = q_emails | sent | s_emails | master

    sources = [("https://www.eachspy.com/woocommerce/stores/", "woocommerce")]
    for c in pick_categories()[:24]:
        sources.append((f"https://www.eachspy.com{c}", "shopify"))
    focus = state_focus()
    print(f"weekly state focus: {focus}")
    live = validate_sources(sources)
    print(f"directory check: {len(live)}/{len(sources)} sources yield US rows")
    candidates, seen_dom = [], set()
    for src in live:
        for dom, desc, country in src["rows"]:
            if country != "US" or not dom or dom in seen_dom:
                continue
            seen_dom.add(dom)
            if dom in q_doms or any(dom == d or dom.endswith("." + d) for d in s_doms):
                continue
            base = dom.split("//")[-1].split("/")[0]
            if base in sent_doms or base in q_doms or dom in sent_doms:
                continue
            candidates.append({"domain": base, "desc": desc, "platform": src["platform"]})
    print(f"directory US candidates: {len(candidates)}")

    probed, dropped = [], []
    with ThreadPoolExecutor(max_workers=8) as ex:
        futs = {ex.submit(site_probe, c["domain"]): c for c in candidates[:MAX_SITES]}
        for i, f in enumerate(as_completed(futs)):
            c = futs[f]
            try:
                emails, state = f.result()
            except Exception as e:
                emails, state = [], None
            c["emails"], c["state"] = emails, state
            probed.append(c)
    new_leads = []
    for c in probed:
        email = c["emails"][0] if c["emails"] else ""
        why = ""
        if c["state"] and c["state"] not in FRESH_STATES:
            why = f"state {c['state']} not fresh"
        elif c["state"] and c["state"] != focus:
            why = f"state {c['state']} not this week's focus ({focus})"
        elif not email:
            why = "no email found"
        elif email.lower() in seen or any(b in email for b in BAD):
            why = "dupe/bad email"
        elif not mx_ok(email):
            why = "MX dead"
        if why:
            dropped.append((c["domain"], why))
            continue
        seen.add(email.lower())
        new_leads.append({"name": clean_brand(c["desc"], c["domain"]),
                          "site": f"https://{c['domain']}/", "email": email,
                          "category": f"{c['platform']} store", "city": c["state"] or ""})
    unsent_queue = [l for l in queue if l.get("email", "").lower() not in sent]
    if new_leads or len(unsent_queue) != len(queue):
        json.dump(new_leads + unsent_queue, open(QUEUE_F, "w"), indent=1)
    json.dump({"harvested_utc": datetime.now(timezone.utc).isoformat(),
               "sources": [{"url": s["url"], "platform": s["platform"], "us_rows": s["us_rows"]} for s in live],
               "new_leads": new_leads, "dropped": [(d, w) for d, w in dropped],
               "queue_total": len(new_leads) + len(unsent_queue)},
              open(REPORT_F, "w"), indent=1)
    print(f"QUEUE: added {len(new_leads)} at front -> total {len(new_leads) + len(unsent_queue)} | dropped {len(dropped)}")
    for d, w in dropped[:15]:
        print("  DROP", d, "|", w)

def _csv_rows(path):
    import csv
    return list(csv.reader(open(path)))

def csv_reader():
    import csv
    return csv.reader(open(LOG_F))

if __name__ == "__main__":
    main()
