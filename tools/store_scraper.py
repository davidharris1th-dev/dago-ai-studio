#!/usr/bin/env python3
"""Shopify + WooCommerce leads scraper (free Apify replacement).

Phase A - INDEX: scrape the full eachspy directory (~400 Shopify category
pages x top-30 stores + the WooCommerce home) into tools/store_index.json,
a growing database of stores tagged {domain, desc, country, platform}.
Refreshed when older than INDEX_MAX_AGE_HOURS (or REFRESH_INDEX=1).

Phase B - PROBE: work through unprobed index stores (US only), fetch site +
contact pages for emails and state, MX-verify, and queue every store whose
state matches the focus state (STATE_FOCUS env, default = the fresh state
with zero sends today). Already-probed stores with a matching state are
re-harvested from the index without refetching, so daily runs compound.

All standing rules enforced: fresh states only, suppression + sent + master +
archive dedupe, BAD-inbox filter, MX gate, one dedupe key per email.
Reports: tools/scraper_report.json. Stdlib only.
"""
import json, os, re, sys, time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone, timedelta

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from lead_harvest_bot import (TOOLS, QUEUE_F, LOG_F, SUPP_F, FRESH_STATES,
                              get, rows_from, site_probe, mx_ok, state_focus,
                              STATE_NAMES)
from process_pool import clean_email

STATE = os.path.join(os.path.dirname(TOOLS), "state")
INDEX_F = os.path.join(TOOLS, "store_index.json")
REPORT_F = os.path.join(TOOLS, "scraper_report.json")
MASTER_F = os.path.join(STATE, "all_leads_master.csv")
ARCH_F = os.path.join(TOOLS, "archived_old_queue.json")
PROBE_PER_RUN = int(os.environ.get("PROBE_PER_RUN", "120"))
MAX_QUEUE = int(os.environ.get("MAX_QUEUE", "300"))
INDEX_MAX_AGE_H = int(os.environ.get("INDEX_MAX_AGE_H", "20"))
REFRESH_INDEX = os.environ.get("REFRESH_INDEX", "") == "1"
WOO_URL = "https://www.eachspy.com/woocommerce/stores"


def build_index():
    existing = {}
    if os.path.exists(INDEX_F):
        try:
            existing = json.load(open(INDEX_F)).get("probed", {})
        except Exception:
            existing = {}
    home = get("https://www.eachspy.com/shopify/stores")
    cats = sorted(set(re.findall(r'href="(/shopify/[a-z0-9-]+-stores/)"', home)))
    stores, seen = [], set()

    def add(dom, desc, platform, country):
        dom = dom.lower().lstrip("www.")
        if dom and dom not in seen:
            seen.add(dom)
            stores.append({"domain": dom, "desc": desc, "platform": platform,
                           "country": country})

    for c in cats:
        try:
            for dom, desc, country in rows_from(get(f"https://www.eachspy.com{c}")):
                add(dom, desc, "shopify", country)
        except Exception:
            continue
        time.sleep(0.35)
    try:
        for dom, desc, country in rows_from(get(WOO_URL)):
            add(dom, desc, "woocommerce", country)
    except Exception:
        pass
    idx = {"built_utc": datetime.now(timezone.utc).isoformat(),
           "categories": len(cats), "stores": stores, "probed": existing}
    json.dump(idx, open(INDEX_F, "w"))
    print(f"INDEX built: {len(stores)} stores from {len(cats)} categories "
          f"({sum(1 for s in stores if s['country'] == 'US')} US) | kept {len(existing)} probe records")
    return idx


def load_index():
    if not os.path.exists(INDEX_F):
        return build_index()
    idx = json.load(open(INDEX_F))
    built = datetime.fromisoformat(idx["built_utc"])
    if REFRESH_INDEX or datetime.now(timezone.utc) - built > timedelta(hours=INDEX_MAX_AGE_H):
        return build_index()
    print(f"INDEX fresh ({len(idx['stores'])} stores, built {idx['built_utc'][:16]})")
    return idx


def seen_universe():
    queue = json.load(open(QUEUE_F))
    emails = {l.get("email", "").lower() for l in queue if l.get("email")}
    doms = {(l.get("site") or "").split("//")[-1].split("/")[0].lstrip("www.").lower() for l in queue}
    sent = set()
    if os.path.exists(LOG_F):
        import csv
        for row in csv.reader(open(LOG_F)):
            if len(row) >= 2 and row[1]:
                sent.add(row[1].lower())
    supp = json.load(open(SUPP_F))
    emails |= {e.lower() for e in supp.get("emails", [])}
    doms |= {d.lower() for d in supp.get("domains", [])}
    if os.path.exists(MASTER_F):
        import csv
        for row in csv.reader(open(MASTER_F)):
            for cell in row:
                if "@" in cell:
                    emails.add(cell.strip().lower())
    if os.path.exists(ARCH_F):
        for l in json.load(open(ARCH_F)).get("leads", []):
            if l.get("email"):
                emails.add(l["email"].lower())
    return queue, emails, doms, sent


def probe_store(dom):
    try:
        emails, state = site_probe(dom)
    except Exception:
        emails, state = [], None
    return dom, emails, state


def main():
    print(f"STORE SCRAPER {datetime.now(timezone.utc):%Y-%m-%d %H:%M UTC} "
          f"| probe {PROBE_PER_RUN} | max_queue {MAX_QUEUE}")
    focus = state_focus()
    print(f"focus state: {focus}")
    idx = load_index()
    queue, seen_emails, seen_doms, sent = seen_universe()
    probed = idx.setdefault("probed", {})

    added = []
    queue_len = len(queue)

    def try_add(dom, email, state, platform, desc):
        nonlocal queue_len
        email = clean_email(email)
        if not email or email in seen_emails or not mx_ok(email):
            return None
        name = (desc or dom.split(".")[0].replace("-", " ")).strip()[:60]
        lead = {"name": name, "site": f"https://{dom}/", "email": email,
                "category": f"{platform} store", "city": state}
        queue.insert(0, lead)
        queue_len += 1
        seen_emails.add(email)
        added.append(lead)
        return lead

    for st in FRESH_STATES:
        if queue_len >= MAX_QUEUE:
            break
        for s in idx["stores"]:
            if queue_len >= MAX_QUEUE:
                break
            d = s["domain"]
            p = probed.get(d)
            if p and p.get("state") == st and d not in seen_doms:
                for e in p.get("emails", []):
                    if try_add(d, e, st, s["platform"], s["desc"]):
                        break
                seen_doms.add(d)

    us_stores = [s for s in idx["stores"]
                 if s.get("country") == "US"
                 and s["domain"] not in probed and s["domain"] not in seen_doms]
    batch = us_stores[:PROBE_PER_RUN]
    print(f"unprobed US stores: {len(us_stores)} | probing {len(batch)}")

    state_counts = {}
    with ThreadPoolExecutor(max_workers=8) as ex:
        futs = [ex.submit(probe_store, s["domain"]) for s in batch]
        for i, f in enumerate(as_completed(futs)):
            dom, emails, state = f.result()
            src = next((s for s in batch if s["domain"] == dom), {})
            probed[dom] = {"state": state, "emails": emails[:3],
                           "platform": src.get("platform")}
            if state:
                state_counts[state] = state_counts.get(state, 0) + 1
            if state == focus and queue_len < MAX_QUEUE and dom not in seen_doms:
                for e in emails:
                    if try_add(dom, e, state, src.get("platform", "shopify"), src.get("desc", "")):
                        break
                seen_doms.add(dom)
            if (i + 1) % 40 == 0:
                print(f"  probed {i + 1}/{len(batch)} | focus hits {len(added)}")

    idx["probed"] = probed
    idx["last_probe_utc"] = datetime.now(timezone.utc).isoformat()
    json.dump(idx, open(INDEX_F, "w"))

    unsent_queue = [l for l in queue if l.get("email", "").lower() not in sent]
    json.dump(unsent_queue, open(QUEUE_F, "w"), indent=1)
    json.dump({"run_utc": datetime.now(timezone.utc).isoformat(), "focus": focus,
               "added": added, "states_seen_in_batch": state_counts,
               "index_stores": len(idx["stores"]), "probed_total": len(probed),
               "unprobed_left": len(idx["stores"]) - len(probed),
               "queue_total": len(unsent_queue)},
              open(REPORT_F, "w"), indent=1)
    print(f"SCRAPER DONE | added {len(added)} ({focus}) | queue {len(unsent_queue)} "
          f"| index {len(idx['stores'])} | probed {len(probed)} | left {len(idx['stores']) - len(probed)}")


if __name__ == "__main__":
    main()
