#!/usr/bin/env python3
"""
SEO watchdog: crawl, indexation, schema and Search Console monitoring with alerts.

Each run:
  1. Reads every URL in the sitemap (sitemap indexes are followed).
  2. Crawls each URL: status code, redirects, meta robots, X-Robots-Tag,
     canonical, title, and JSON-LD schema types.
  3. Checks schema against the rules in config (e.g. posts must have BlogPosting).
  4. Asks Google Search Console, per URL, whether it is indexed (URL Inspection
     API) and compares clicks and average position per query for the last 7
     days with the 7 days before (Search Analytics API).
  5. Compares everything with the previous run's snapshot and alerts ONLY on
     what changed: new errors, new noindex, canonical changes, lost schema,
     pages dropping out of the index, sharp traffic drops, keyword position drops.

Alerts go to email (SMTP) and/or Slack. A Markdown report is always written.

Usage:
  python watchdog.py --config config.yaml            # full run
  python watchdog.py --config config.yaml --no-gsc   # crawl + schema only
  python watchdog.py --config config.yaml --dry-run  # report only, no alerts
"""
from __future__ import annotations

import argparse, datetime as dt, fnmatch, json, os, re, smtplib, sys, time
from concurrent.futures import ThreadPoolExecutor
from email.message import EmailMessage
from urllib.parse import urljoin, urlparse
import xml.etree.ElementTree as ET

import requests, yaml
from bs4 import BeautifulSoup

UA = "SEO-Watchdog/1.0 (+site owner monitoring)"
SM_NS = {"sm": "http://www.sitemaps.org/schemas/sitemap/0.9"}


# --------------------------------------------------------------------------- config

def load_config(path):
    with open(path, encoding="utf-8") as fh:
        cfg = yaml.safe_load(fh)
    cfg.setdefault("crawl", {})
    cfg["crawl"].setdefault("workers", 4)
    cfg["crawl"].setdefault("timeout", 20)
    cfg["crawl"].setdefault("max_urls", 2000)
    cfg["crawl"].setdefault("exclude", [])
    cfg.setdefault("schema_rules", [])
    cfg.setdefault("gsc", {})
    cfg["gsc"].setdefault("enabled", True)
    cfg["gsc"].setdefault("inspect_max", 500)          # API quota: 2,000/day per property
    cfg["gsc"].setdefault("click_drop_pct", 40)
    cfg["gsc"].setdefault("click_drop_min_clicks", 20)
    cfg["gsc"].setdefault("positions", True)
    cfg["gsc"].setdefault("position_drop", 3)          # alert when a query falls this many places...
    cfg["gsc"].setdefault("position_min_impressions", 30)  # ...with this many impressions in BOTH weeks
    cfg["gsc"].setdefault("position_watch_top", 20)    # ...and was ranking in the top N
    cfg.setdefault("alerts", {})
    cfg.setdefault("state_dir", "state")
    cfg.setdefault("report_dir", "reports")
    return cfg


# --------------------------------------------------------------------------- sitemap

def fetch_sitemap_urls(session, sitemap_url, timeout, seen=None):
    """Return (page URL, child sitemap URL) pairs from a sitemap or index (recursive)."""
    seen = seen if seen is not None else set()
    if sitemap_url in seen:
        return []
    seen.add(sitemap_url)
    r = session.get(sitemap_url, timeout=timeout)
    r.raise_for_status()
    root = ET.fromstring(r.content)
    tag = root.tag.split("}")[-1]
    if tag == "sitemapindex":
        urls = []
        for loc in root.findall("sm:sitemap/sm:loc", SM_NS):
            urls += fetch_sitemap_urls(session, loc.text.strip(), timeout, seen)
        return urls
    return [(loc.text.strip(), sitemap_url) for loc in root.findall("sm:url/sm:loc", SM_NS)]


# --------------------------------------------------------------------------- crawl

def schema_types(soup):
    """All @type values in JSON-LD blocks, including inside @graph."""
    types, invalid = set(), 0
    for tag in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(tag.string or "")
        except (json.JSONDecodeError, TypeError):
            invalid += 1
            continue
        stack = [data]
        while stack:
            node = stack.pop()
            if isinstance(node, list):
                stack.extend(node)
            elif isinstance(node, dict):
                t = node.get("@type")
                if isinstance(t, str):
                    types.add(t)
                elif isinstance(t, list):
                    types.update(x for x in t if isinstance(x, str))
                stack.extend(v for v in node.values() if isinstance(v, (dict, list)))
    return sorted(types), invalid


def crawl_url(session, url, timeout):
    rec = {"url": url, "status": None, "final_url": url, "redirects": 0,
           "noindex": False, "robots": "", "x_robots": "", "canonical": "",
           "canonical_self": None, "title": "", "schema": [], "schema_invalid": 0,
           "error": ""}
    try:
        r = session.get(url, timeout=timeout, allow_redirects=True)
    except requests.RequestException as e:
        rec["error"] = type(e).__name__
        return rec
    rec["status"] = r.status_code
    rec["final_url"] = r.url
    rec["redirects"] = len(r.history)
    rec["x_robots"] = r.headers.get("X-Robots-Tag", "")
    if "text/html" not in r.headers.get("Content-Type", "") or r.status_code >= 400:
        rec["noindex"] = "noindex" in rec["x_robots"].lower()
        return rec
    soup = BeautifulSoup(r.text, "html.parser")
    m = soup.find("meta", attrs={"name": re.compile(r"^(robots|googlebot)$", re.I)})
    rec["robots"] = (m.get("content") or "") if m else ""
    rec["noindex"] = "noindex" in (rec["robots"] + " " + rec["x_robots"]).lower()
    link = soup.find("link", rel=lambda v: v and "canonical" in (v if isinstance(v, list) else [v]))
    if link and link.get("href"):
        rec["canonical"] = urljoin(r.url, link["href"].strip())
        rec["canonical_self"] = norm(rec["canonical"]) == norm(r.url)
    rec["title"] = soup.title.get_text(strip=True) if soup.title else ""
    rec["schema"], rec["schema_invalid"] = schema_types(soup)
    return rec


def norm(u):
    p = urlparse(u or "")
    return f"{p.scheme}://{p.netloc.lower()}{p.path.rstrip('/') or '/'}"


def check_schema(rec, rules):
    """Return the schema types a URL should have but doesn't.

    A rule matches on URL path ("path") and/or the sitemap the URL came from
    ("sitemap"), both as wildcards. Both given = both must match.
    """
    missing = []
    path = urlparse(rec["url"]).path or "/"
    for rule in rules:
        if fnmatch.fnmatch(path, rule.get("path", "*")) and \
                fnmatch.fnmatch(rec.get("sitemap", ""), rule.get("sitemap", "*")):
            for t in rule.get("require", []):
                if t not in rec["schema"]:
                    missing.append(t)
    return sorted(set(missing))


# --------------------------------------------------------------------------- Search Console

def gsc_service(key_path):
    from google.oauth2 import service_account
    from googleapiclient.discovery import build
    creds = service_account.Credentials.from_service_account_file(
        key_path, scopes=["https://www.googleapis.com/auth/webmasters.readonly"])
    return build("searchconsole", "v1", credentials=creds, cache_discovery=False)


def gsc_inspect(svc, prop, urls, limit):
    """Index status per URL via the URL Inspection API (quota-aware)."""
    out = {}
    for i, url in enumerate(urls[:limit]):
        try:
            res = svc.urlInspection().index().inspect(
                body={"inspectionUrl": url, "siteUrl": prop}).execute()
            idx = res.get("inspectionResult", {}).get("indexStatusResult", {})
            out[url] = {"verdict": idx.get("verdict", ""),
                        "coverage": idx.get("coverageState", ""),
                        "google_canonical": idx.get("googleCanonical", ""),
                        "last_crawl": idx.get("lastCrawlTime", "")}
        except Exception as e:  # keep going; one bad URL shouldn't stop the run
            out[url] = {"verdict": "ERROR", "coverage": str(e)[:120]}
        if i and i % 500 == 0:
            time.sleep(60)  # stay under 600 requests/minute
    return out


def gsc_clicks(svc, prop, start, end):
    body = {"startDate": start.isoformat(), "endDate": end.isoformat(),
            "dimensions": ["page"], "rowLimit": 25000}
    rows = svc.searchanalytics().query(siteUrl=prop, body=body).execute().get("rows", [])
    return {r["keys"][0]: {"clicks": r["clicks"], "impressions": r["impressions"]} for r in rows}


def gsc_positions(svc, prop, start, end):
    """Average position per (query, page) pair, as Search Console reports it."""
    body = {"startDate": start.isoformat(), "endDate": end.isoformat(),
            "dimensions": ["query", "page"], "rowLimit": 25000}
    rows = svc.searchanalytics().query(siteUrl=prop, body=body).execute().get("rows", [])
    return {f"{r['keys'][0]}\t{r['keys'][1]}": {"position": round(r["position"], 1),
                                                "impressions": r["impressions"],
                                                "clicks": r["clicks"]} for r in rows}


def gsc_traffic(svc, prop, positions=True):
    """Last 7 days vs the 7 before. GSC data lags ~2-3 days, so end 3 days ago."""
    end = dt.date.today() - dt.timedelta(days=3)
    cur_s, cur_e = end - dt.timedelta(days=6), end
    prev_s, prev_e = end - dt.timedelta(days=13), end - dt.timedelta(days=7)
    out = {"period_end": end.isoformat(),
           "current": gsc_clicks(svc, prop, cur_s, cur_e),
           "previous": gsc_clicks(svc, prop, prev_s, prev_e)}
    if positions:
        out["pos_current"] = gsc_positions(svc, prop, cur_s, cur_e)
        out["pos_previous"] = gsc_positions(svc, prop, prev_s, prev_e)
    return out


def position_moves(t, g):
    """(drops, gains) for queries with enough impressions in both weeks."""
    drops, gains = [], []
    for key, p in t.get("pos_previous", {}).items():
        c = t.get("pos_current", {}).get(key)
        if not c or min(p["impressions"], c["impressions"]) < g["position_min_impressions"]:
            continue
        if p["position"] > g["position_watch_top"] and c["position"] > g["position_watch_top"]:
            continue
        query, page = key.split("\t", 1)
        delta = round(c["position"] - p["position"], 1)   # positive = got worse
        move = {"query": query, "page": page, "from": p["position"], "to": c["position"],
                "delta": delta, "impressions": c["impressions"]}
        if delta >= g["position_drop"]:
            drops.append(move)
        elif delta <= -g["position_drop"]:
            gains.append(move)
    drops.sort(key=lambda m: -m["delta"] * m["impressions"])
    gains.sort(key=lambda m: m["delta"] * m["impressions"])
    return drops, gains


# --------------------------------------------------------------------------- compare

SEV = {"critical": 0, "warning": 1, "info": 2}


def compare(prev, cur, cfg):
    """Findings for what is broken now, flagged NEW if it wasn't broken last run."""
    findings = []
    pp = prev.get("pages", {}) if prev else {}
    first_run = not prev

    def add(sev, url, kind, detail, was_ok):
        findings.append({"severity": sev, "url": url, "type": kind,
                         "detail": detail, "new": bool(was_ok) and not first_run})

    for url, r in cur["pages"].items():
        o = pp.get(url, {})
        if r["error"] or (r["status"] or 0) >= 400:
            add("critical", url, "Page error", r["error"] or f"HTTP {r['status']}",
                not (o.get("error") or (o.get("status") or 0) >= 400))
        if r["noindex"]:
            add("critical", url, "Noindex", r["robots"] or r["x_robots"], not o.get("noindex"))
        if r["redirects"]:
            add("warning", url, "Redirect in sitemap", f"→ {r['final_url']}", not o.get("redirects"))
        if r["canonical_self"] is False:
            add("warning", url, "Canonical points elsewhere", r["canonical"],
                o.get("canonical_self") is not False)
        if r["status"] == 200 and not r["canonical"]:
            add("warning", url, "Missing canonical", "", bool(o.get("canonical")))
        if o and o.get("canonical") and r["canonical"] and norm(o["canonical"]) != norm(r["canonical"]):
            add("warning", url, "Canonical changed", f"{o['canonical']} → {r['canonical']}", True)
        if r["missing_schema"]:
            add("warning", url, "Missing schema", ", ".join(r["missing_schema"]),
                not o.get("missing_schema"))
        lost = sorted(set(o.get("schema", [])) - set(r["schema"])) if o and r["status"] == 200 else []
        if lost:
            add("warning", url, "Schema removed", ", ".join(lost), True)
        if r["schema_invalid"]:
            add("warning", url, "Invalid JSON-LD", f"{r['schema_invalid']} block(s) don't parse",
                not o.get("schema_invalid"))
        g, og = r.get("gsc"), o.get("gsc") or {}
        if g and g.get("verdict") not in ("PASS", "", None):
            add("critical" if og.get("verdict") == "PASS" else "warning", url,
                "Not indexed", g.get("coverage", ""), og.get("verdict") == "PASS")
        if g and g.get("google_canonical") and r["canonical"] and \
                norm(g["google_canonical"]) != norm(r["canonical"]):
            was_diff = og.get("google_canonical") and o.get("canonical") and \
                norm(og["google_canonical"]) != norm(o["canonical"])
            add("warning", url, "Google chose a different canonical", g["google_canonical"],
                not was_diff)

        if r.get("in_sitemap") is False:
            add("warning", url, "Removed from sitemap",
                "still checked so noindex/errors are caught", o.get("in_sitemap", True))

    t = cur.get("traffic")
    if t:
        g = cfg["gsc"]
        for url, p in t["previous"].items():
            if p["clicks"] < g["click_drop_min_clicks"]:
                continue
            c = t["current"].get(url, {}).get("clicks", 0)
            drop = 100 * (p["clicks"] - c) / p["clicks"]
            if drop >= g["click_drop_pct"]:
                add("warning", url, "Click drop",
                    f"{p['clicks']:.0f} → {c:.0f} clicks/week (−{drop:.0f}%)", True)
        drops, _ = position_moves(t, g)
        for m in drops:
            sev = "critical" if m["from"] <= 10 < m["to"] else "warning"   # fell off page 1
            add(sev, m["page"], "Position drop",
                f"\"{m['query']}\" {m['from']} → {m['to']} ({m['impressions']} impressions)", True)

    findings.sort(key=lambda f: (not f["new"], SEV[f["severity"]], f["type"], f["url"]))
    return findings


# --------------------------------------------------------------------------- report + alerts

def summarise(snap, findings):
    pages = snap["pages"].values()
    ok = sum(1 for p in pages if p["status"] == 200 and not p["noindex"])
    idx = [p.get("gsc", {}).get("verdict") for p in pages if p.get("gsc")]
    s = {"urls": len(snap["pages"]), "ok_indexable": ok,
         "new": sum(f["new"] for f in findings),
         "critical": sum(f["severity"] == "critical" for f in findings),
         "warning": sum(f["severity"] == "warning" for f in findings)}
    if idx:
        s["indexed"] = f"{idx.count('PASS')}/{len(idx)}"
    if snap.get("traffic"):
        s["clicks_7d"] = round(sum(v["clicks"] for v in snap["traffic"]["current"].values()))
        s["clicks_prev_7d"] = round(sum(v["clicks"] for v in snap["traffic"]["previous"].values()))
    return s


def report_md(cfg, snap, findings, summary):
    icon = {"critical": "🔴", "warning": "🟡", "info": "⚪"}
    lines = [f"# SEO watchdog: {cfg['site']}", "",
             f"Run: {snap['run_at']}  ", f"URLs checked: {summary['urls']} · "
             f"indexable 200s: {summary['ok_indexable']}" +
             (f" · indexed (GSC): {summary['indexed']}" if "indexed" in summary else ""),
             ""]
    if "clicks_7d" in summary:
        lines += [f"Clicks, last 7 days: {summary['clicks_7d']} "
                  f"(previous 7: {summary['clicks_prev_7d']}, data to {snap['traffic']['period_end']})", ""]
    new = [f for f in findings if f["new"]]
    old = [f for f in findings if not f["new"]]
    lines += [f"## New since last run ({len(new)})", ""]
    lines += [f"- {icon[f['severity']]} **{f['type']}** {f['url']} {f['detail']}" for f in new] or ["Nothing new."]
    lines += ["", f"## Still open ({len(old)})", ""]
    by_type = {}
    for f in old:
        by_type.setdefault((f["severity"], f["type"]), []).append(f)
    for (sev, kind), items in sorted(by_type.items(), key=lambda k: (SEV[k[0][0]], k[0][1])):
        lines.append(f"- {icon[sev]} **{kind}**: {len(items)} URL(s)")
        for f in items[:10]:
            lines.append(f"  - {f['url']} {f['detail']}")
        if len(items) > 10:
            lines.append(f"  - …and {len(items) - 10} more")
    if not old:
        lines.append("None.")
    t = snap.get("traffic")
    if t and t.get("pos_current"):
        _, gains = position_moves(t, cfg["gsc"])
        lines += ["", f"## Biggest position gains ({len(gains)})", ""]
        lines += [f"- 🟢 \"{m['query']}\" {m['from']} → {m['to']} {m['page']}" for m in gains[:15]] or ["None this week."]
    return "\n".join(lines) + "\n"


def send_alerts(cfg, summary, findings, report):
    new = [f for f in findings if f["new"]]
    a = cfg["alerts"]
    if not new and not a.get("always_send"):
        print("No new issues: no alert sent.")
        return
    subject = (f"[SEO watchdog] {cfg['site']}: {len(new)} new issue(s)"
               if new else f"[SEO watchdog] {cfg['site']}: all clear")
    if a.get("email", {}).get("to"):
        e = a["email"]
        msg = EmailMessage()
        msg["Subject"], msg["From"], msg["To"] = subject, e.get("from", e["username"]), e["to"]
        msg.set_content(report)
        with smtplib.SMTP(e.get("host", "smtp.gmail.com"), e.get("port", 587)) as s:
            s.starttls()
            s.login(e["username"], os.environ[e.get("password_env", "WATCHDOG_SMTP_PASSWORD")])
            s.send_message(msg)
        print(f"Email sent to {e['to']}")
    if a.get("slack_webhook_env") and os.environ.get(a["slack_webhook_env"]):
        top = "\n".join(f"• {f['type']}: {f['url']} {f['detail']}" for f in new[:15])
        requests.post(os.environ[a["slack_webhook_env"]],
                      json={"text": f"*{subject}*\n{top}"}, timeout=20)
        print("Slack alert sent")


# --------------------------------------------------------------------------- main

def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--config", default="config.yaml")
    ap.add_argument("--no-gsc", action="store_true", help="skip Search Console")
    ap.add_argument("--dry-run", action="store_true", help="write report, send no alerts")
    args = ap.parse_args()
    cfg = load_config(args.config)
    c = cfg["crawl"]

    session = requests.Session()
    session.headers["User-Agent"] = UA

    source = {}
    for u, sm in fetch_sitemap_urls(session, cfg["sitemap"], c["timeout"]):
        if not any(fnmatch.fnmatch(urlparse(u).path, p) for p in c["exclude"]):
            source.setdefault(u, sm)
    urls = list(source)[: c["max_urls"]]
    print(f"{len(urls)} URLs in sitemap")

    os.makedirs(cfg["state_dir"], exist_ok=True)
    os.makedirs(cfg["report_dir"], exist_ok=True)
    state = os.path.join(cfg["state_dir"], "latest.json")
    prev = json.load(open(state, encoding="utf-8")) if os.path.exists(state) else None

    # Keep watching URLs that vanished from the sitemap: SEO plugins drop a
    # page from the sitemap the moment it is noindexed, which is exactly the
    # kind of accident this tool exists to catch.
    dropped = [u for u in (prev or {}).get("pages", {}) if u not in source]
    for u in dropped:
        source[u] = ""
    urls += dropped
    if dropped:
        print(f"{len(dropped)} URL(s) no longer in sitemap: still checking them")

    with ThreadPoolExecutor(max_workers=c["workers"]) as ex:
        pages = list(ex.map(lambda u: crawl_url(session, u, c["timeout"]), urls))
    for p in pages:
        p["sitemap"] = source[p["url"]]
        p["in_sitemap"] = bool(p["sitemap"])
        p["missing_schema"] = check_schema(p, cfg["schema_rules"]) if p["status"] == 200 else []

    snap = {"run_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
            "pages": {p["url"]: p for p in pages}}

    g = cfg["gsc"]
    quick = args.no_gsc or not g["enabled"]
    if quick and prev:
        # Quick check: keep last full run's Search Console data so the baseline
        # isn't lost; it is carried forward unchanged and raises no new alerts.
        for u, p in snap["pages"].items():
            if prev["pages"].get(u, {}).get("gsc"):
                p["gsc"] = prev["pages"][u]["gsc"]
    if not quick:
        key = os.environ.get(g.get("key_env", "GSC_KEY_FILE"), g.get("key_file", ""))
        if not key or not os.path.exists(key):
            sys.exit("Search Console key not found: set GSC_KEY_FILE to the JSON key path, or run with --no-gsc")
        svc = gsc_service(key)
        insp = gsc_inspect(svc, g["property"], urls, g["inspect_max"])
        for u, r in insp.items():
            snap["pages"][u]["gsc"] = r
        snap["traffic"] = gsc_traffic(svc, g["property"], g["positions"])
        print(f"Search Console: inspected {len(insp)} URLs")

    findings = compare(prev, snap, cfg)
    summary = summarise(snap, findings)
    report = report_md(cfg, snap, findings, summary)

    stamp = snap["run_at"][:10]
    with open(os.path.join(cfg["report_dir"], f"report-{stamp}{'-quick' if quick else ''}.md"), "w", encoding="utf-8") as fh:
        fh.write(report)
    if quick and prev and prev.get("traffic") and "traffic" not in snap:
        snap["traffic"] = prev["traffic"]   # carried forward for the next full run
    with open(state, "w", encoding="utf-8") as fh:
        json.dump(snap, fh, indent=1)

    print(f"Mode: {'quick (crawl, indexability, canonicals, schema)' if quick else 'full (incl. Search Console)'}")
    print(json.dumps(summary, indent=2))
    if not prev:
        print("First run: saved as the baseline. Alerts start from the next run.")
    elif not args.dry_run:
        send_alerts(cfg, summary, findings, report)
    return 1 if any(f["new"] and f["severity"] == "critical" for f in findings) else 0


if __name__ == "__main__":
    sys.exit(main())
