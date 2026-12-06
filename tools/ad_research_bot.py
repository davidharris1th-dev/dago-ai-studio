#!/usr/bin/env python3
"""Ad-research bot (Bot 3): mines YouTube ads for hooks, scene structure, CTAs.

Pipeline per HANDOVER section 10 item 1:
  1. yt-dlp flat search  -> top videos per query
  2. youtube-transcript-api -> transcripts
  3. heuristics -> first-15s hook type, scene beats, CTAs, pacing
  4. SB7 Level B scene concepts (customer hero -> disruption -> product as
     guide -> gesture -> failure flash -> after state), camera moves per
     state/sb7_template.md (Whip Pan = chaos, Crash Zoom In = product arrives,
     slow push in = the after).

Output: tools/ad_research_report.json + stdout summary.
Campaign-copy constraints respected: no em/en dashes, no $ in any generated
concept text (sanitize() enforced on every output string).

Env:
  AD_QUERIES    optional comma-separated query list (overrides defaults)
  AD_RESULTS    optional results per query, default 10
Env-free run is fully deterministic.

Stdlib + yt-dlp + youtube-transcript-api (pinned <1.0 for get_transcript API).
"""
import json, os, re, subprocess, sys, tempfile
from datetime import datetime, timezone

BASE = os.path.dirname(__file__)
OUT = os.path.join(BASE, "ad_research_report.json")
RESULTS_PER_QUERY = int(os.environ.get("AD_RESULTS", "10"))
MAX_ADS_ANALYZED = 5          # transcripts fetched per query (rate kindness)
MAX_DURATION = 240            # ignore long-form uploads
DEFAULT_QUERIES = [
    "skincare product ad",
    "supplement brand ad",
    "activewear brand ad",
    "jewelry brand ad",
    "15 second product ad",
]

CTA_PATTERNS = [
    ("shop_now", r"shop (now|the|our|at)|available (now|at)|in store"),
    ("link_in_bio", r"link in (the )?bio|bio link"),
    ("try_free", r"try (it |for )?free|free (trial|sample|shipping)|risk free"),
    ("get_started", r"get started|start (your|today|now)|sign up"),
    ("discount", r"(percent|%|dollar|buck)s? off|discount|coupon|promo"),
    ("follow_subscribe", r"subscribe|follow (us|for)|hit (the )?(like|bell)"),
    ("comment_reply", r"comment (below|with|your)|tell us|reply with"),
    ("visit_site", r"visit (our|us|the)|head (over|to)|check (out )?(our|the) (site|website)"),
]

HOOK_PATTERNS = [
    ("bold_claim", r"\b(never|always|best|#1|number one|most|only|stop doing)\b"),
    ("question", r"\b(how (do|to|come)|why (do|is|are)|what (if|does)|do you)\b|\?"),
    ("problem_agitate", r"\b(tired|struggle|hate|frustrat|pain|ach|embarrass|stuck|annoying)\b"),
    ("curiosity_gap", r"\b(secret|nobody|no one|you won'?t|wish i knew|found out)\b"),
    ("social_proof", r"\b(thousands|everyone|customers?|reviews?|over [0-9]+|viral)\b"),
    ("direct_callout", r"\b(if you|are you|you know|calling all|for (every|all))\b"),
]

PROBLEM_WORDS = r"\b(tired|struggle|hate|frustrat|pain|ach|embarrass|stuck|annoying|waste|hard|difficult|slow)\b"
PRODUCT_WORDS = r"\b(this|our|the) ([a-z]+ )?(product|formula|system|kit|blend|fabric|material|design|tool)\b|\bit (works|does)\b"
AFTER_WORDS = r"\b(now|finally|since|ever since|feel|feels|love|obsessed|never going back|game changer|changed)\b"

# SB7 Level B beats. Camera language from state/sb7_template.md.
BEATS = [
    ("customer_hero", "Open on the customer mid-action in their real world, one glance read, no logo yet"),
    ("disruption", "Whip Pan: the problem intrudes and breaks the rhythm (chaos beat)"),
    ("product_guide", "Crash Zoom In: the product arrives as the guide that hands the customer the win"),
    ("gesture", "One physical gesture of use, close and tactile, product does the work"),
    ("failure_flash", "Half-second flash of the old failing way, cut before it settles"),
    ("after_state", "Slow push in on the customer in the after, product visible in frame, hold one beat"),
]

def sanitize(text):
    """No em/en dashes, no $, collapsed whitespace (constraint section 2)."""
    for a, b in (("\u2014", ", "), ("\u2013", " "), ("\u2212", "-"), ("$", ""),
                 ("\u201c", '"'), ("\u201d", '"'), ("\u2019", "'"), ("\xa0", " ")):
        text = text.replace(a, b)
    return re.sub(r"\s+", " ", text).strip()

def yt_search(query, n):
    """yt-dlp flat search, returns compact video dicts."""
    cmd = [sys.executable, "-m", "yt_dlp", f"ytsearch{n}:{query}",
           "--dump-json", "--flat-playlist", "--no-warnings", "--quiet"]
    out = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
    vids = []
    for line in out.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            e = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not e.get("id"):
            continue
        vids.append({"video_id": e["id"], "title": sanitize(e.get("title") or ""),
                     "channel": sanitize(e.get("channel") or e.get("uploader") or ""),
                     "duration": e.get("duration") or 0,
                     "views": e.get("view_count") or 0, "query": query})
    return [v for v in vids if v["duration"] and v["duration"] <= MAX_DURATION]

def get_transcript(video_id):
    from youtube_transcript_api import YouTubeTranscriptApi
    try:
        data = YouTubeTranscriptApi.get_transcript(video_id, languages=["en", "en-US", "en-GB"])
        return [(seg["text"], float(seg["start"])) for seg in data]
    except Exception:
        return yt_dlp_transcript(video_id)

def yt_dlp_transcript(video_id):
    """Fallback: yt-dlp auto-subs (json3), needs curl_cffi installed for impersonation."""
    with tempfile.TemporaryDirectory() as tmp:
        cmd = [sys.executable, "-m", "yt_dlp", "--skip-download", "--write-auto-subs",
               "--write-subs", "--sub-langs", "en.*", "--sub-format", "json3/vtt",
               "--sleep-requests", "2", "--no-warnings", "--quiet",
               "-o", os.path.join(tmp, "%(id)s"),
               f"https://www.youtube.com/watch?v={video_id}"]
        subprocess.run(cmd, capture_output=True, text=True, timeout=180)
        files = [f for f in os.listdir(tmp) if f.endswith((".json3", ".vtt"))]
        if not files:
            return ("ERROR", "no transcript via youtube-transcript-api or yt-dlp")
        path = os.path.join(tmp, files[0])
        segs = []
        if path.endswith(".json3"):
            data = json.load(open(path, encoding="utf-8"))
            for ev in data.get("events", []):
                text = " ".join(s.get("utf8", "") for s in ev.get("segs", []) if s.get("utf8")).strip()
                if text and text != "\n" and "tStartMs" in ev:
                    segs.append((text, ev["tStartMs"] / 1000.0))
        else:
            for line in open(path, encoding="utf-8"):
                m = re.match(r"(\d+):(\d+):(\d+[.,]\d+) --> ", line.strip())
                if m:
                    start = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3).replace(",", "."))
                    segs.append([None, start])
                elif segs and segs[-1][0] is None and line.strip() and "-->" not in line:
                    segs[-1][0] = line.strip()
            segs = [(t, s) for t, s in segs if t]
        if not segs:
            return ("ERROR", "empty subtitle track")
        return sorted(segs, key=lambda x: x[1])

def analyze(segments):
    """Hook type, scene beats, CTAs, pacing from timed transcript segments."""
    first15 = " ".join(t for t, s in segments if s < 15).lower()
    full = " ".join(t for t, _ in segments).lower()
    words = len(full.split())
    total = segments[-1][1] + 5 if segments else 1
    hooks = [name for name, pat in HOOK_PATTERNS if re.search(pat, first15)]
    ctas = [name for name, pat in CTA_PATTERNS if re.search(pat, full)]
    problem_at = next((s for t, s in segments if re.search(PROBLEM_WORDS, t.lower())), None)
    product_at = next((s for t, s in segments if re.search(PRODUCT_WORDS, t.lower())), None)
    after_at = next((s for t, s in segments if re.search(AFTER_WORDS, t.lower())), None)
    structure = []
    if problem_at is not None:
        structure.append(("problem", round(problem_at)))
    if product_at is not None:
        structure.append(("product_as_guide", round(product_at)))
    if after_at is not None:
        structure.append(("after", round(after_at)))
    return {"hook_text_15s": sanitize(first15)[:280], "hook_types": hooks,
            "ctas": ctas, "structure_seconds": structure,
            "words_per_second": round(words / max(total, 1), 2),
            "transcript_segments": len(segments)}

def build_concept(query, videos):
    """SB7 Level B six-beat concept seeded by observed hooks and CTAs."""
    hooks = [v["analysis"]["hook_types"] for v in videos if "analysis" in v]
    flat = [h for hs in hooks for h in hs]
    top_hook = max(set(flat), key=flat.count) if flat else "bold_claim"
    ctas = [c for v in videos if "analysis" in v for c in v["analysis"]["ctas"]]
    top_cta = max(set(ctas), key=ctas.count) if ctas else "shop_now"
    niche = query.replace(" ad", "").replace(" commercial", "").strip()
    guide_noun = niche if niche.endswith("product") else f"{niche} product"
    hero = {"skincare product": "a customer with visibly stressed skin catching themselves in a mirror",
            "supplement brand": "a customer dragging through their afternoon slump",
            "activewear brand": "a customer mid workout in worn out old gear",
            "jewelry brand": "a customer dressing for a moment that matters"}.get(niche,
            f"a loyal {niche} customer mid routine")
    disrupt = {"bold_claim": "the old way flat out fails them on camera",
               "question": "the question every buyer asks lands as on screen text",
               "problem_agitate": "the exact frustration they complained about yesterday hits",
               "curiosity_gap": "a detail about the category nobody talks about surfaces",
               "social_proof": "a wall of other customers' reactions floods the frame",
               "direct_callout": "the ad calls them out by situation, not by name"}.get(
               top_hook, "the old way flat out fails them on camera")
    cta_txt = top_cta.replace("_", " ")
    concept = {"query": query, "modeled_on": [v["title"] for v in videos[:3]],
               "dominant_hook": top_hook, "dominant_cta": top_cta,
               "beats": [{"beat": b, "action": sanitize(a)} for b, a in BEATS],
               "concept_line": sanitize(
                   f"{hero.capitalize()}; {disrupt}; the {guide_noun} enters as the "
                   f"guide with one gesture of use; failure flash on the old way; "
                   f"slow push in on the after; close on {cta_txt}.")}
    return concept

def main():
    queries = [q.strip() for q in os.environ.get("AD_QUERIES", "").split(",") if q.strip()] or DEFAULT_QUERIES
    print(f"AD RESEARCH BOT {datetime.now(timezone.utc):%Y-%m-%d %H:%M UTC} | queries: {queries}")
    report = {"generated_utc": datetime.now(timezone.utc).isoformat(), "queries": [],
              "videos": [], "concepts": []}
    for q in queries:
        vids = yt_search(q, RESULTS_PER_QUERY)
        print(f"  [{q}] {len(vids)} results")
        ranked = sorted(vids, key=lambda v: v["views"], reverse=True)[:MAX_ADS_ANALYZED]
        for v in ranked:
            segs = get_transcript(v["video_id"])
            if segs and segs[0] == "ERROR":
                v["transcript_status"] = segs[1]
                print(f"    {v['video_id']} NO TRANSCRIPT ({segs[1][:60]})")
                continue
            v["transcript_status"] = "OK"
            v["analysis"] = analyze(segs)
            print(f"    {v['video_id']} hook={','.join(v['analysis']['hook_types']) or 'none'} "
                  f"ctas={','.join(v['analysis']['ctas']) or 'none'}")
        report["videos"].extend(ranked)
        if any("analysis" in v for v in ranked):
            report["concepts"].append(build_concept(q, ranked))
    with open(OUT, "w") as f:
        json.dump(report, f, indent=1)
    ok = sum(1 for v in report["videos"] if v.get("transcript_status") == "OK")
    print(f"report saved: {OUT} | videos {len(report['videos'])} | transcripts ok {ok} | concepts {len(report['concepts'])}")

if __name__ == "__main__":
    main()
