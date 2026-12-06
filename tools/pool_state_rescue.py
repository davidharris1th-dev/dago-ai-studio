"""Rescue pass: deep-probe pool rows dropped as 'state unknown'.

These rows already passed platform + email hygiene in process_pool.py; they
only lacked a detectable address on the homepage. This probe digs through
about / faq / shipping / store-locator pages, keeps rows whose state matches
the focus state (STATE_FOCUS env, default NV), MX-verifies, and prepends
survivors to the queue. Report: tools/pool_rescue_report.json
"""
import csv, json, os, re, sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from process_pool import (TOOLS, QUEUE_F, LOG_F, SUPP_F, FRESH_STATES, clean_email,
                          detect_state, get, mx_ok)

POOL_REPORT = os.path.join(TOOLS, "pool_processed.json")
OUT = os.path.join(TOOLS, "pool_rescue_report.json")
FOCUS = os.environ.get("STATE_FOCUS", "").strip().upper() or "NV"
PATHS = ["/pages/about", "/pages/about-us", "/about", "/pages/faq",
         "/pages/shipping", "/pages/store-locator", "/pages/locations", "/about-us"]
WORKERS = int(os.environ.get("RESCUE_WORKERS", "12"))


def deep_state(dom):
    text = ""
    for path in PATHS[:6]:
        try:
            text += get(f"https://{dom}{path}", timeout=8, limit=250000)
        except Exception:
            continue
    return detect_state(text)


def main():
    rep = json.load(open(POOL_REPORT))
    unknown = [d for d, w in rep.get("dropped_detail", []) if w == "state unknown"]
    print(f"RESCUE {datetime.now(timezone.utc):%Y-%m-%d %H:%M UTC} | focus {FOCUS} | rows {len(unknown)}")
    pool_emails = {}
    with open(os.path.join(TOOLS, "us_business_pool_1500.csv"), newline="") as f:
        for r in csv.DictReader(f):
            dom = (r.get("domain") or "").strip().lower().lstrip("www.").strip("/")
            pool_emails[dom] = (r.get("company") or "", r.get("email") or "")

    queue = json.load(open(QUEUE_F))
    sent = set()
    if os.path.exists(LOG_F):
        for row in csv.reader(open(LOG_F)):
            if len(row) >= 2 and row[1]:
                sent.add(row[1].lower())
    supp = json.load(open(SUPP_F))
    s_emails = {e.lower() for e in supp.get("emails", [])}
    s_doms = {d.lower() for d in supp.get("domains", [])}
    q_doms = {(l.get("site") or "").split("//")[-1].split("/")[0].lstrip("www.").lower() for l in queue}

    found, kept, dropped = [], [], []
    with ThreadPoolExecutor(max_workers=WORKERS) as ex:
        futs = {ex.submit(deep_state, d): d for d in unknown}
        for i, fu in enumerate(as_completed(futs)):
            dom = futs[fu]
            try:
                st = fu.result()
            except Exception:
                st = None
            if st:
                found.append((dom, st))
                if st == FOCUS:
                    kept.append(dom)
            if (i + 1) % 100 == 0:
                print(f"  probed {i + 1}/{len(unknown)} | focus hits {len(kept)}")

    new_leads = []
    for dom in kept:
        if dom in q_doms or dom in s_doms:
            dropped.append((dom, "already queued/suppressed")); continue
        name_raw, email_raw = pool_emails.get(dom, ("", ""))
        email = clean_email(email_raw)
        if not email or email in sent or email in s_emails:
            dropped.append((dom, "no usable email")); continue
        if not mx_ok(email):
            dropped.append((dom, "MX dead")); continue
        new_leads.append({"name": (name_raw or dom.split(".")[0].replace("-", " ")).strip()[:60],
                          "site": f"https://{dom}/", "email": email,
                          "category": "woocommerce store", "city": FOCUS})
    if new_leads:
        json.dump(new_leads + queue, open(QUEUE_F, "w"), indent=1)
    json.dump({"rescue_utc": datetime.now(timezone.utc).isoformat(), "focus": FOCUS,
               "rows": len(unknown), "states_recovered": found,
               "added": new_leads, "dropped": dropped},
              open(OUT, "w"), indent=1)
    print(f"RESCUE DONE | states recovered {len(found)} | {FOCUS} added {len(new_leads)} | dropped {len(dropped)}")
    for l in new_leads:
        print("  +", l["name"], "|", l["email"])


if __name__ == "__main__":
    main()
