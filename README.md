# SEO watchdog

Automated crawl, indexation, schema and Search Console monitoring, with alerts.
Runs every week with nobody checking by hand, and only speaks up when
something **changed**.

Running live on [psychologus.net](https://psychologus.net), a 160-article
psychology site I co-founded.

## What it catches

| Check | Source | Alert when |
|---|---|---|
| Status codes and redirects | Live crawl of every sitemap URL | A page starts erroring, or a sitemap URL starts redirecting |
| Indexability | `meta robots` and `X-Robots-Tag` | A page becomes noindex (the classic post-release accident) |
| Canonicals | Live crawl | Canonical missing, pointing elsewhere, or changed since last run |
| Schema | JSON-LD on every page, incl. `@graph` | Required types missing or removed (e.g. a theme update drops `BlogPosting`), or JSON-LD that doesn't parse |
| Index status | Search Console URL Inspection API | A page drops out of Google's index, or Google picks a different canonical |
| Traffic | Search Console Search Analytics API | A page loses ≥40% of its weekly clicks (configurable) |
| Keyword positions | Search Console Search Analytics API (query × page) | A keyword in the top 20 falls 3+ places week on week; critical if it falls off page one. Biggest gains are listed in the report |

The first run saves a baseline. Every run after that compares with the last
snapshot, so you get **"3 new issues"**, not the same 100 known issues every
week. A Markdown report of everything still open is saved each run.

Position data is Search Console's average position, so it is weighted by
where you actually appeared, not a single daily rank check. Keywords need
enough impressions in both weeks to count, which filters out noise.

## How it works

```
sitemap index ──► crawl every URL ──► schema rules ──┐
                                                     ├──► compare with last run ──► email / Slack alert
Search Console ──► index status + clicks ────────────┘                         └──► report + new baseline
```

- **Change detection, not noise.** Findings are marked NEW only if they
  weren't broken last run.
- **Schema rules by page type.** Rules match on URL path or on the sitemap a
  URL came from, so posts and pages can require different schema.
- **Quota-aware.** URL Inspection is capped (2,000/day per property); the
  script inspects up to `inspect_max` URLs and paces itself.
- **Least privilege.** The service account has read-only (Restricted) access
  in Search Console and the read-only API scope.
- **CI-friendly.** Exits with code 1 when there are new critical issues, so it
  can also run as a post-deploy check that fails a release.

## Run it locally

```bash
pip install -r requirements.txt
export GSC_KEY_FILE=/path/to/service-account.json
export WATCHDOG_SMTP_PASSWORD=<gmail app password>
python watchdog.py --config config.yaml            # full run
python watchdog.py --config config.yaml --no-gsc   # crawl + schema only
python watchdog.py --config config.yaml --dry-run  # report only, no alerts
```

## Run it every week on GitHub Actions

`.github/workflows/watchdog.yml` runs the **full** check every Monday and saves
the snapshot and report back to the repo. The **Run workflow** button also
offers a **quick** check (crawl, noindex, canonicals, schema; about a minute),
made for running straight after a release. It keeps the last full run's
Search Console data as the baseline. Add two repository secrets
(Settings → Secrets and variables → Actions):

- `GSC_KEY_JSON`: the full contents of the service-account JSON key
- `WATCHDOG_SMTP_PASSWORD`: a Gmail App Password for the alert email

Secrets are encrypted and never appear in logs or the repo. The key file is
written to a temp folder for the run and deleted afterwards.

## Setup: Search Console access

1. Google Cloud: create a project, enable the **Search Console API**.
2. Create a service account and download a JSON key.
3. Search Console → Settings → Users and permissions → add the service
   account's email with **Restricted** permission.
4. Set `gsc.property` in `config.yaml` to the exact property name
   (`sc-domain:example.com` or `https://example.com/`).

## Extending it

Point `sitemap` and `schema_rules` at any site. The same comparison works as a
post-migration check: run it before a launch for a baseline, then right after
to catch every URL that broke.
