# updated on 12/14/2026 (v2)
#  - Searches LinkedIn, Indeed, Glassdoor, ZipRecruiter and Google Jobs
#  - Performance searches run FIRST (before LinkedIn starts rate-limiting) and that table has no row cap
#  - LinkedIn 429 "blocked" responses are retried with a back-off
#  - Added Forward Deployed Engineer table (separate from Frontier Engineer)
#  - Added role categories: AI Engineer, Frontier Engineer, Performance / Inference Engineer
#  - One email, one table per role category (Remote/Onsite shown as a column)
#  - Exits non-zero if the email can't be sent, so GitHub notifies you instead of failing silently
import html
import os
import re
import smtplib
import sys
import time
import logging
from email.message import EmailMessage
from datetime import datetime, timezone

import pandas as pd
from jobspy import scrape_jobs

# ---------------- LOGGING --------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s"
)

# ---------------- CONFIG ----------------

SITES = ["linkedin", "indeed", "glassdoor", "zip_recruiter", "google"]
LOCATION = "United States"
REMOTE_ONLY = False
HOURS_OLD = 48
# Row cap per table (None = no cap). Performance is uncapped; the others are capped so the
# email stays readable. Gmail may still show "[Message clipped] View entire message" on big days.
MAX_ROWS = {"performance": None, "inference": 75, "ai": 75, "frontier": 75, "fde": 75}

# LinkedIn rate-limits anonymous searches from cloud IPs (HTTP 429). Back off and retry.
LINKEDIN_RETRY_WAITS = [60, 120]   # seconds
LINKEDIN_GAP_SECONDS = 8           # pause between LinkedIn searches

# Order matters: a job goes into the FIRST category whose title pattern matches.
# Specific categories first, broad "Performance Engineering" last.
CATEGORIES = [
    {
        # First, so "Forward Deployed AI/Inference Engineer" lands here, not in AI/Inference
        "key": "fde",
        "label": "\U0001F6E0\uFE0F Forward Deployed Engineer",
        "search_terms": [
            "Forward Deployed Engineer",
            "Forward Deployed Software Engineer",
            "Forward Deployed AI Engineer",
        ],
        "results_wanted": 50,
        "include": [
            r"\bforward[\s-]*deployed\b",
        ],
        "exclude": [],
    },
    {
        "key": "inference",
        "label": "⚡ Performance / Inference Engineer",
        "search_terms": [
            "Inference Engineer",
            "LLM Inference Engineer",
            "ML Performance Engineer",
            "AI Performance Engineer",
            "GPU Performance Engineer",
            "Inference Optimization Engineer",
        ],
        "results_wanted": 50,
        "include": [
            r"\binference\b",
            r"\b(ml|ai|gpu|llm|model|cuda|kernel|accelerator|hpc)\b.*\bperformance\b",
            r"\bperformance\b.*\b(ml|ai|gpu|llm|cuda|kernel|accelerator|hpc)\b",
        ],
        "exclude": [],
    },
    {
        "key": "frontier",
        "label": "🚀 Frontier Engineer",
        "search_terms": [
            "Frontier Engineer",
            "Frontier AI Engineer",
            "Frontier Agents Engineer",
        ],
        "results_wanted": 50,
        "include": [
            r"\bfrontier\b.*\b(engineer|developer|architect)\b",
        ],
        # Forward Deployed Engineer is a different (customer-facing) role — keep it out
        "exclude": [r"\bforward[\s-]*deployed\b"],
    },
    {
        "key": "ai",
        "label": "🤖 AI Engineer",
        "search_terms": [
            "AI Engineer",
            "Generative AI Engineer",
            "LLM Engineer",
            "Applied AI Engineer",
            "AI/ML Engineer",
        ],
        "results_wanted": 50,
        "include": [
            r"\b(ai|genai|gen ai|generative ai|llm|agentic|applied ai)\b.*\b(engineer|developer|architect)\b",
            r"\b(engineer|developer|architect)\b.*\b(ai|genai|generative ai|llm|agentic)\b",
            r"\bmachine learning engineer\b",
            r"\bml engineer\b",
        ],
        # Filters out the flood of "AI Trainer / data annotation" gigs
        "exclude": [r"\btrainer\b", r"annotat", r"\btutor\b", r"\brater\b", r"data label",
                    r"\bforward[\s-]*deployed\b"],
    },
    {
        "key": "performance",
        "label": "📈 Performance Engineering",
        "search_terms": [
            "Performance Test Engineer",
            "Performance Engineer",
            "Performance Architect",
            "Performance Test Lead",
            "Performance",
        ],
        "results_wanted": 200,
        "include": [
            r"performance test engineer",
            r"performance engineer",
            r"sr\.?\s*performance test engineer",
            r"senior performance test engineer",
            r"performance architect",
            r"lead\s*-?\s*performance test engineer",
            r"lead performance test engineer",
            r"performance test lead",
            r"performance.*engineer",
            r".*performance.*",
        ],
        "exclude": [],
    },
]

# Searches run in this order (performance first, so it gets LinkedIn before any rate-limit).
# Emails also show tables in this order.
DISPLAY_ORDER = ["performance", "inference", "ai", "frontier", "fde"]
CAT_BY_KEY = {c["key"]: c for c in CATEGORIES}

# Email Secrets
RECIPIENT = os.getenv("RECIPIENT_EMAIL")
SENDER = os.getenv("SENDER_EMAIL")
SMTP_HOST = os.getenv("SMTP_HOST") or "smtp.gmail.com"
SMTP_PORT = int(os.getenv("SMTP_PORT") or "587")
SMTP_USER = os.getenv("SMTP_USER")
SMTP_PASS = os.getenv("SMTP_PASS")

# ---------------------------------------


def compute_posted_ago(dt):
    if pd.isna(dt):
        return "Unknown"
    now = datetime.now(timezone.utc)
    hours = max(0, int((now - dt).total_seconds() // 3600))
    if hours < 24:
        return f"{hours} hours ago"
    return f"{hours // 24} days ago"


def _scrape_once(site, term, results_wanted):
    df = scrape_jobs(
        site_name=[site],
        search_term=term,
        google_search_term=f"{term} jobs near {LOCATION} since yesterday",
        location=LOCATION,
        results_wanted=results_wanted,
        hours_old=HOURS_OLD,
    )
    errors = (getattr(df, "attrs", {}) or {}).get("errors") if df is not None else None
    return (df if df is not None else pd.DataFrame()), errors


def safe_scrape(site, term, results_wanted):
    """Scrape a single site/term. Failure here NEVER crashes the job."""
    frames = []
    try:
        logging.info(f"Scraping {site} for '{term}'")
        df, errors = _scrape_once(site, term, results_wanted)
        frames.append(df)
        # LinkedIn 429 = temporarily blocked. Keep partial results, wait, try again.
        if site == "linkedin":
            for wait in LINKEDIN_RETRY_WAITS:
                if not (errors and "429" in str(errors)):
                    break
                logging.warning(f"LinkedIn blocked (429) on '{term}' after {len(df)} jobs; retrying in {wait}s")
                time.sleep(wait)
                df, errors = _scrape_once(site, term, results_wanted)
                frames.append(df)
            time.sleep(LINKEDIN_GAP_SECONDS)
        if errors:
            logging.warning(f"{site} reported errors for '{term}': {errors}")
    except Exception as e:
        logging.error(f"{site.upper()} failed for '{term}': {e}")

    frames = [f for f in frames if f is not None and not f.empty]
    if not frames:
        logging.warning(f"No results from {site} for '{term}'")
        return pd.DataFrame()
    out = pd.concat(frames, ignore_index=True)
    logging.info(f"  -> {site} '{term}': {len(out)} jobs")
    return out


def classify_title(title):
    t = str(title).lower()
    for cat in CATEGORIES:
        if any(re.search(p, t) for p in cat["exclude"]):
            continue
        if any(re.search(p, t) for p in cat["include"]):
            return cat["key"]
    return None


def tag_source(url, site):
    if "workdayjobs" in str(url).lower():
        return "Workday"
    return {"indeed": "Indeed", "linkedin": "LinkedIn", "glassdoor": "Glassdoor",
            "zip_recruiter": "ZipRecruiter"}.get(site, "Google Jobs")


def gather_jobs():
    all_results = []
    for key in DISPLAY_ORDER:
        cat = CAT_BY_KEY[key]
        for term in cat["search_terms"]:
            for site in SITES:
                df = safe_scrape(site, term, cat["results_wanted"])
                if not df.empty:
                    df = df.copy()
                    df.columns = [c.lower() for c in df.columns]
                    df["site"] = site
                    all_results.append(df)

    if not all_results:
        logging.error("All sources failed. Returning empty DataFrame.")
        return pd.DataFrame()

    df = pd.concat(all_results, ignore_index=True)

    if REMOTE_ONLY and "is_remote" in df.columns:
        df = df[df["is_remote"] == True]

    # -------- Categorise by title (drops anything that matches no category) --------
    df["category"] = df["title"].apply(classify_title)
    df = df[df["category"].notna()].copy()

    df["source"] = df.apply(lambda r: tag_source(r.get("job_url"), r.get("site")), axis=1)

    # -------- Deduplicate (same job found by several search terms / sites) --------
    df["_k"] = (df["title"].astype(str).str.lower().str.strip() + "|" +
                df["company"].astype(str).str.lower().str.strip() + "|" +
                df["location"].astype(str).str.lower().str.strip())
    df.drop_duplicates(subset=["job_url"], inplace=True)
    df.drop_duplicates(subset=["_k"], inplace=True)

    # -------- Normalize date --------
    df["posted_dt"] = pd.NaT
    for col in ["date_posted", "posted_date", "posted_at"]:
        if col in df.columns:
            df["posted_dt"] = pd.to_datetime(df[col], errors="coerce", utc=True)
            break

    df.sort_values(by="posted_dt", ascending=False, inplace=True, na_position="last")
    df["posted"] = df["posted_dt"].apply(compute_posted_ago)
    df.reset_index(drop=True, inplace=True)
    logging.info("Jobs by category: " + str(df["category"].value_counts().to_dict()))
    logging.info("Jobs by source:   " + str(df["source"].value_counts().to_dict()))
    return df


# ---------------- EMAIL ----------------

CSS = ("<style>table{border-collapse:collapse;width:100%}"
       "th{background:#1f2937;color:#fff;padding:6px;text-align:left;font-size:13px}"
       "td{padding:5px 6px;border-bottom:1px solid #e5e7eb;font-size:13px;vertical-align:top}"
       ".m{color:#6b7280;font-size:12px}</style>")


def esc(v):
    if v is None or (isinstance(v, float) and pd.isna(v)):
        return ""
    return html.escape(str(v))


def fmt_salary(r):
    lo, hi = r.get("min_amount"), r.get("max_amount")
    lo = None if lo is None or pd.isna(lo) else lo
    hi = None if hi is None or pd.isna(hi) else hi
    if lo is None and hi is None:
        return ""
    k = lambda x: f"${x/1000:.0f}K" if x >= 1000 else f"${x:.0f}"
    interval = r.get("interval") or ""
    suffix = "/hr" if str(interval).lower() == "hourly" else ""
    if lo is not None and hi is not None:
        return f"{k(lo)}–{k(hi)}{suffix}"
    return f"{k(lo if lo is not None else hi)}{suffix}"


def build_table(label, data, max_rows=None):
    if data.empty:
        return f'<h3 style="margin:18px 0 6px">{label} (0)</h3><p class="m">No jobs found.</p>'

    total = len(data)
    if max_rows:
        data = data.head(max_rows)
    rows = []
    for _, r in data.iterrows():
        url = r.get("job_url")
        direct = r.get("job_url_direct")
        apply_url = direct if isinstance(direct, str) and direct.startswith("http") else url
        mode = "Remote" if r.get("is_remote") == True else "Onsite/Hybrid"
        links = f'<a href="{esc(apply_url)}"><b>Apply</b></a>'
        rows.append(
            f"<tr><td>{esc(r['posted'])}</td><td>{esc(r.get('company'))}</td>"
            f"<td>{esc(r.get('title'))}</td><td>{esc(r.get('location'))}</td>"
            f"<td>{mode}</td><td>{esc(fmt_salary(r))}</td>"
            f"<td>{esc(r['source'])}</td><td>{links}</td></tr>"
        )
    more = (f'<p class="m">Showing newest {max_rows} of {total}.</p>'
            if max_rows and total > max_rows else "")
    return (
        f'<h3 style="margin:18px 0 6px">{label} ({total})</h3>'
        "<table>"
        f"<tr><th>Posted</th><th>Company</th><th>Title</th><th>Location</th>"
        f"<th>Mode</th><th>Salary</th><th>Source</th><th>Link</th></tr>"
        + "".join(rows) + f"</table>{more}"
    )


def build_html_email(df):
    run_time = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    if df.empty:
        body = f"<h3>No matching jobs found in the last {HOURS_OLD} hours.</h3>"
    else:
        cats = [CAT_BY_KEY[k] for k in DISPLAY_ORDER]
        summary = " | ".join(
            f"{c['label']}: <b>{(df['category'] == c['key']).sum()}</b>" for c in cats
        )
        tables = "".join(
            build_table(c["label"], df[df["category"] == c["key"]], MAX_ROWS.get(c["key"]))
            for c in cats
        )
        body = (f"<p style='font-size:13px'>{summary}</p>{tables}"
                f"<p><b>Total jobs:</b> {len(df)}</p>")
    return (
        f"<html><head>{CSS}</head><body style='font-family:Arial,Helvetica,sans-serif'>"
        f"<h2 style='margin-bottom:4px'>Job Alerts (Last {HOURS_OLD} Hours)</h2>"
        f"<p style='color:#6b7280;font-size:12px;margin-top:0'>Run: {run_time}</p>"
        f"{body}</body></html>"
    )


def build_subject(df):
    if df.empty:
        return "Job Alerts (0)"
    parts = []
    short = {"performance": "Perf", "ai": "AI", "frontier": "Frontier", "inference": "Inference",
             "fde": "FDE"}
    for c in (CAT_BY_KEY[k] for k in DISPLAY_ORDER):
        parts.append(f"{short[c['key']]} {(df['category'] == c['key']).sum()}")
    return f"Job Alerts ({len(df)}): " + " · ".join(parts)


def send_email(subject, html_body):
    missing = [n for n, v in [("RECIPIENT_EMAIL", RECIPIENT), ("SENDER_EMAIL", SENDER),
                              ("SMTP_USER", SMTP_USER), ("SMTP_PASS", SMTP_PASS)] if not v]
    if missing:
        raise RuntimeError(f"Missing GitHub secrets: {', '.join(missing)}")

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = SENDER
    msg["To"] = RECIPIENT
    msg.set_content("This alert is HTML-only. Open it in an HTML-capable mail client.")
    msg.add_alternative(html_body, subtype="html")

    with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=60) as s:
        s.starttls()
        s.login(SMTP_USER, SMTP_PASS)
        s.send_message(msg)


def main():
    try:
        df = gather_jobs()
    except Exception as e:
        logging.exception(f"Scraping crashed: {e}")
        df = pd.DataFrame()

    try:
        send_email(build_subject(df), build_html_email(df))
        logging.info(f"Email sent with {len(df)} jobs.")
    except Exception as e:
        # Email is the whole point — fail loudly so GitHub Actions marks the run red
        # and emails you a failure notice, instead of 'succeeding' silently.
        logging.critical(f"EMAIL NOT SENT: {e}")
        sys.exit(1)


if __name__ == "__main__":
    main()
