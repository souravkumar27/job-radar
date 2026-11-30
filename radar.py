#!/usr/bin/env python3
"""
Job Radar: pulls fresh MBA-level openings from LinkedIn's public job feed, company career
sites (Greenhouse, Lever, Ashby, Workday, SmartRecruiters, SuccessFactors) and job-alert
emails (Naukri, IIMJobs, Instahyre, Indeed, Foundit); removes duplicates, reposts and
off-target roles; scores each job 1-10; writes a dashboard (docs/index.html); and sends
Telegram alerts.

Usage:
  python radar.py --mode fast     # hourly: role searches + company career sites
  python radar.py --mode full     # daily: adds the watchlist sweep + sends the digest
  python radar.py --check         # test every source once and report which respond
  python radar.py --render-only   # rebuild the dashboard from the database
"""
from __future__ import annotations

import argparse
import csv
import email
import email.header
import hashlib
import html
import imaplib
import json
import os
import random
import re
import sqlite3
import sys
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import parse_qs, quote, urlencode, urlparse

import requests
import yaml
from bs4 import BeautifulSoup

ROOT = Path(__file__).resolve().parent
DB_PATH = ROOT / "data" / "jobs.db"
DOCS = ROOT / "docs"
IST = timezone(timedelta(hours=5, minutes=30))
UTC = timezone.utc
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")

LOG: list[str] = []


def log(msg: str) -> None:
    line = f"[{datetime.now(IST):%H:%M:%S}] {msg}"
    LOG.append(line)
    print(line, flush=True)


def now_utc() -> datetime:
    return datetime.now(UTC)


# ----------------------------------------------------------------------------- HTTP
class Http:
    """requests wrapper with a browser user agent, timeouts and polite back-off on 429."""

    def __init__(self, delay=(0.0, 0.0)):
        self.s = requests.Session()
        self.s.headers.update({"User-Agent": UA, "Accept-Language": "en-IN,en;q=0.9"})
        self.delay = delay
        self.blocked_hosts: set[str] = set()
        self.refusals: dict[str, int] = {}   # consecutive refused requests per host

    def _pause(self):
        lo, hi = self.delay
        if hi > 0:
            time.sleep(random.uniform(lo, hi))

    def request(self, method, url, **kw):
        host = urlparse(url).netloc
        if host in self.blocked_hosts:
            return None
        kw.setdefault("timeout", 25)
        for attempt in range(2):
            try:
                r = self.s.request(method, url, **kw)
            except requests.RequestException as e:
                log(f"  ! {host}: {e.__class__.__name__}")
                time.sleep(3 + attempt * 5)
                continue
            if r.status_code in (429, 999):
                wait = 30 * (attempt + 1)
                log(f"  ! {host} rate-limited ({r.status_code}); waiting {wait}s")
                time.sleep(wait)
                continue
            self.refusals[host] = 0
            return r
        # one refused request is skipped; only several in a row stop this host for the run
        self.refusals[host] = self.refusals.get(host, 0) + 1
        if self.refusals[host] >= 3:
            self.blocked_hosts.add(host)
            log(f"  ! {host} refused 3 requests in a row; skipping it for the rest of this run")
        return None

    def get(self, url, **kw):
        return self.request("GET", url, **kw)

    def post(self, url, **kw):
        return self.request("POST", url, **kw)


# ----------------------------------------------------------------------------- text helpers
def norm(text: str) -> str:
    text = (text or "").lower().replace("&", " and ")
    text = re.sub(r"[^a-z0-9+#]+", " ", text)
    return f" {text.strip()} "


def has_term(haystack_norm: str, term: str) -> bool:
    t = norm(term).strip()
    return bool(t) and f" {t} " in haystack_norm


def norm_company(name: str) -> str:
    n = norm(name)
    for w in (" private ", " pvt ", " limited ", " ltd ", " inc ", " llp ", " india ",
              " the ", " co ", " corporation ", " group ", " international "):
        n = n.replace(w, " ")
    return re.sub(r"\s+", " ", n).strip()


def city_of(location: str) -> str:
    loc = norm(location)
    for c in ("bengaluru", "bangalore", "kolkata", "mumbai", "gurugram", "gurgaon", "delhi",
              "noida", "hyderabad", "pune", "chennai", "ahmedabad", "remote"):
        if f" {c} " in loc:
            return {"bangalore": "bengaluru", "gurgaon": "gurugram"}.get(c, c)
    return loc.strip().split(" ")[0] if loc.strip() else ""


def parse_relative(label: str, ref: datetime | None = None) -> datetime | None:
    """'57 minutes ago', '2 hours ago', '3 days ago', 'Posted Today', 'Posted 30+ Days Ago'."""
    ref = ref or now_utc()
    s = (label or "").lower()
    if not s:
        return None
    if "just now" in s or "today" in s:
        return ref
    if "yesterday" in s:
        return ref - timedelta(days=1)
    m = re.search(r"(\d+)\+?\s*(minute|min|hour|hr|day|week|month)", s)
    if not m:
        return None
    n, unit = int(m.group(1)), m.group(2)
    delta = {"minute": timedelta(minutes=n), "min": timedelta(minutes=n),
             "hour": timedelta(hours=n), "hr": timedelta(hours=n),
             "day": timedelta(days=n), "week": timedelta(weeks=n),
             "month": timedelta(days=30 * n)}[unit]
    return ref - delta


def iso(dt: datetime | None) -> str | None:
    return dt.astimezone(UTC).isoformat(timespec="seconds") if dt else None


def from_iso(s: str | None) -> datetime | None:
    if not s:
        return None
    try:
        d = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=UTC)
    except ValueError:
        return None


def clean_html(text: str) -> str:
    if not text:
        return ""
    return re.sub(r"\s+", " ", BeautifulSoup(text, "html.parser").get_text(" ")).strip()


def job(**kw) -> dict:
    base = dict(source="", source_id="", company="", title="", location="", url="",
                apply_url="", posted_at=None, posted_label="", description="",
                salary_text="", reposted=False, applicants="")
    base.update(kw)
    base["title"] = re.sub(r"\s+", " ", base["title"] or "").strip()
    base["company"] = re.sub(r"\s+", " ", base["company"] or "").strip()
    base["location"] = re.sub(r"\s+", " ", base["location"] or "").strip()
    base["apply_url"] = base["apply_url"] or base["url"]
    return base


# ----------------------------------------------------------------------------- sources
def linkedin_search(http: Http, keywords: str, location: str, hours: int, levels: str,
                    pages: int, company_filter: str | None = None) -> list[dict]:
    out = []
    for page in range(pages):
        params = {"keywords": keywords, "location": location, "f_TPR": f"r{hours * 3600}",
                  "sortBy": "DD", "start": page * 10}
        if levels:
            params["f_E"] = levels
        url = ("https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search?"
               + urlencode(params))
        if "www.linkedin.com" in http.blocked_hosts:
            break
        r = http.get(url)
        http._pause()
        if r is None or r.status_code != 200 or not r.text.strip():
            break
        cards = parse_linkedin_cards(r.text)
        if company_filter:
            want = norm_company(company_filter)
            cards = [c for c in cards if want and f" {want} " in f" {norm_company(c['company'])} "]
        out.extend(cards)
        if len(cards) < 10 and not company_filter:
            break
    return out


def parse_linkedin_cards(html_text: str) -> list[dict]:
    soup = BeautifulSoup(html_text, "html.parser")
    jobs = []
    for card in soup.select("li"):
        root = card.select_one("[data-entity-urn]") or card
        urn = root.get("data-entity-urn", "") if hasattr(root, "get") else ""
        jid = urn.rsplit(":", 1)[-1] if urn else ""
        a = card.select_one("a.base-card__full-link") or card.select_one("a[href*='/jobs/view/']")
        title_el = card.select_one("h3")
        if not (a and title_el):
            continue
        href = a.get("href", "").split("?")[0]
        if not jid:
            m = re.search(r"-(\d{8,})", href)
            jid = m.group(1) if m else hashlib.md5(href.encode()).hexdigest()[:12]
        company_el = card.select_one("h4")
        loc_el = card.select_one(".job-search-card__location")
        t = card.select_one("time")
        label = t.get_text(strip=True) if t else ""
        posted = parse_relative(label)
        if posted is None and t and t.get("datetime"):
            posted = from_iso(t["datetime"] + "T06:00:00+00:00")
        sal = card.select_one(".job-search-card__salary-info")
        text = card.get_text(" ", strip=True).lower()
        jobs.append(job(
            source="LinkedIn", source_id=f"li-{jid}",
            title=title_el.get_text(strip=True),
            company=company_el.get_text(strip=True) if company_el else "",
            location=loc_el.get_text(strip=True) if loc_el else "",
            url=f"https://www.linkedin.com/jobs/view/{jid}/" if jid.isdigit() else href,
            posted_at=iso(posted), posted_label=label,
            salary_text=sal.get_text(" ", strip=True) if sal else "",
            reposted="reposted" in text,
        ))
    return jobs


def linkedin_details(http: Http, j: dict) -> None:
    """Open the public posting to read the description and the external apply link."""
    jid = j["source_id"].replace("li-", "")
    if not jid.isdigit() or "www.linkedin.com" in http.blocked_hosts:
        return
    if getattr(http, "details_refused", False):
        return
    try:  # one try only: this endpoint is throttled hard, so a refusal stops detail fetching for the run
        r = http.s.get(f"https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/{jid}", timeout=20)
    except requests.RequestException:
        return
    http._pause()
    if r.status_code in (429, 999):
        http.details_refused = True
        log("  LinkedIn refused job details this run; scoring from titles only")
        return
    if r.status_code != 200:
        return
    soup = BeautifulSoup(r.text, "html.parser")
    desc = soup.select_one(".show-more-less-html__markup") or soup.select_one(".description__text")
    if desc:
        j["description"] = desc.get_text(" ", strip=True)[:6000]
    crit = " ".join(x.get_text(" ", strip=True) for x in soup.select(".description__job-criteria-item"))
    if crit:
        j["description"] = (j["description"] + " | " + crit).strip(" |")
    code = soup.select_one("code#applyUrl")
    if code:
        m = re.search(r'https?://[^"<>\s]+', code.decode_contents())
        if m:
            ext = html.unescape(m.group(0))
            if "/externalApply/" in ext:
                ext = (parse_qs(urlparse(ext).query).get("url") or [""])[0]
            if ext.startswith("http"):
                j["apply_url"] = ext
    n = soup.select_one(".num-applicants__caption")
    if n:
        j["applicants"] = n.get_text(strip=True)


def src_greenhouse(http: Http, c: dict) -> list[dict]:
    r = http.get(f"https://boards-api.greenhouse.io/v1/boards/{c['slug']}/jobs?content=true")
    if r is None or r.status_code != 200:
        return []
    out = []
    for p in r.json().get("jobs", []):
        posted = from_iso(p.get("first_published") or p.get("updated_at"))
        out.append(job(source="Greenhouse", source_id=f"gh-{c['slug']}-{p['id']}", company=c["name"],
                       title=p.get("title", ""), location=(p.get("location") or {}).get("name", ""),
                       url=p.get("absolute_url", ""), posted_at=iso(posted),
                       description=clean_html(html.unescape(p.get("content", "")))[:6000]))
    return out


def src_lever(http: Http, c: dict) -> list[dict]:
    r = http.get(f"https://api.lever.co/v0/postings/{c['slug']}?mode=json")
    if r is None or r.status_code != 200:
        return []
    out = []
    for p in r.json():
        cats = p.get("categories") or {}
        posted = datetime.fromtimestamp(p["createdAt"] / 1000, UTC) if p.get("createdAt") else None
        sal = p.get("salaryRange") or {}
        sal_text = ""
        if sal.get("min"):
            sal_text = f"{sal.get('currency', '')} {sal.get('min')}-{sal.get('max')} {sal.get('interval', '')}"
        out.append(job(source="Lever", source_id=f"lv-{p['id']}", company=c["name"],
                       title=p.get("text", ""), location=cats.get("location", "") or ", ".join(cats.get("allLocations") or []),
                       url=p.get("hostedUrl", ""), apply_url=p.get("applyUrl", ""),
                       posted_at=iso(posted), salary_text=sal_text,
                       description=(p.get("descriptionPlain") or "")[:6000]))
    return out


def src_ashby(http: Http, c: dict) -> list[dict]:
    r = http.get(f"https://api.ashbyhq.com/posting-api/job-board/{c['slug']}?includeCompensation=true")
    if r is None or r.status_code != 200:
        return []
    out = []
    for p in r.json().get("jobs", []):
        if p.get("isListed") is False:
            continue
        locs = [p.get("location", "")] + [x.get("location", "") for x in p.get("secondaryLocations") or []]
        comp = (p.get("compensation") or {}).get("compensationTierSummary", "")
        out.append(job(source="Ashby", source_id=f"ab-{p.get('id')}", company=c["name"],
                       title=p.get("title", ""), location=", ".join(x for x in locs if x),
                       url=p.get("jobUrl", ""), apply_url=p.get("applyUrl", ""),
                       posted_at=iso(from_iso(p.get("publishedAt"))), salary_text=comp or "",
                       description=(p.get("descriptionPlain") or "")[:6000]))
    return out


def src_workday(http: Http, c: dict) -> list[dict]:
    base, tenant, site = c["base"].rstrip("/"), c["tenant"], c["site"]
    api = f"{base}/wday/cxs/{tenant}/{site}/jobs"
    out = []
    for offset in (0, 20, 40):
        r = http.post(api, json={"appliedFacets": {}, "limit": 20, "offset": offset,
                                 "searchText": c.get("keywords", "India")},
                      headers={"Accept": "application/json", "Content-Type": "application/json"})
        if r is None or r.status_code != 200:
            break
        posts = r.json().get("jobPostings", [])
        for p in posts:
            label = p.get("postedOn", "")
            if "30+" in label:
                continue
            path = p.get("externalPath", "")
            out.append(job(source="Workday", source_id=f"wd-{tenant}-{path.rsplit('_', 1)[-1]}",
                           company=c["name"], title=p.get("title", ""),
                           location=p.get("locationsText", ""), url=f"{base}/{site}{path}",
                           posted_at=iso(parse_relative(label)), posted_label=label))
        if len(posts) < 20:
            break
    return out


def src_smartrecruiters(http: Http, c: dict) -> list[dict]:
    r = http.get(f"https://api.smartrecruiters.com/v1/companies/{c['slug']}/postings?country=in&limit=100")
    if r is None or r.status_code != 200:
        return []
    out = []
    for p in r.json().get("content", []):
        loc = p.get("location") or {}
        out.append(job(source="SmartRecruiters", source_id=f"sr-{p.get('id')}", company=c["name"],
                       title=p.get("name", ""), location=f"{loc.get('city', '')}, {loc.get('country', '')}",
                       url=f"https://jobs.smartrecruiters.com/{c['slug']}/{p.get('id')}",
                       posted_at=iso(from_iso(p.get("releasedDate")))))
    return out


def src_successfactors(http: Http, c: dict) -> list[dict]:
    url = f"{c['base'].rstrip('/')}/services/rss/job/?locale=en_US&keywords={quote(c.get('keywords', 'India'))}"
    r = http.get(url)
    if r is None or r.status_code != 200:
        return []
    try:
        root = ET.fromstring(r.content)
    except ET.ParseError:
        return []
    out = []
    for it in root.iter("item"):
        raw_title = (it.findtext("title") or "").strip()
        m = re.match(r"^(.*)\s+\(([^()]*)\)\s*$", raw_title)
        title, loc = (m.group(1), m.group(2)) if m else (raw_title, "")
        link = (it.findtext("link") or "").strip()
        pub = it.findtext("pubDate")
        try:
            posted = parsedate_to_datetime(pub) if pub else None
        except (TypeError, ValueError):
            posted = None
        out.append(job(source="SuccessFactors", source_id="sf-" + hashlib.md5(link.encode()).hexdigest()[:12],
                       company=c["name"], title=title, location=loc, url=link, posted_at=iso(posted),
                       description=clean_html(it.findtext("description") or "")[:4000]))
    return out


ATS = {"greenhouse": src_greenhouse, "lever": src_lever, "ashby": src_ashby,
       "workday": src_workday, "smartrecruiters": src_smartrecruiters,
       "successfactors": src_successfactors}

BOARD_PATTERNS = {
    "Naukri": r"naukri\.com/(job-listings|.*-jobs?-)",
    "IIMJobs": r"iimjobs\.com/j/",
    "Instahyre": r"instahyre\.com/job-",
    "Indeed": r"indeed\.com/(viewjob|rc/clk|pagead/clk)",
    "Foundit": r"foundit\.in/job/",
    "Hirist": r"hirist\.(com|tech)/j/",
}


def src_email_alerts(cfg: dict) -> list[dict]:
    user, pwd = os.environ.get("GMAIL_USER"), os.environ.get("GMAIL_APP_PASSWORD")
    if not (user and pwd):
        log("  email alerts: GMAIL_USER / GMAIL_APP_PASSWORD not set, skipped")
        return []
    ec = cfg["email_alerts"]
    out = []
    try:
        M = imaplib.IMAP4_SSL(ec["imap_host"])
        M.login(user, pwd)
        M.select(f'"{ec["label"]}"', readonly=True)
        since = (datetime.now() - timedelta(days=ec.get("lookback_days", 2))).strftime("%d-%b-%Y")
        _, ids = M.search(None, f"(SINCE {since})")
        for num in ids[0].split()[-80:]:
            _, data = M.fetch(num, "(RFC822)")
            msg = email.message_from_bytes(data[0][1])
            subject = str(email.header.make_header(email.header.decode_header(msg.get("Subject", ""))))
            try:
                sent = parsedate_to_datetime(msg.get("Date"))
            except (TypeError, ValueError):
                sent = now_utc()
            body = ""
            for part in msg.walk():
                if part.get_content_type() == "text/html":
                    body = part.get_payload(decode=True).decode(part.get_content_charset() or "utf-8", "ignore")
                    break
            out.extend(parse_alert_email(body, subject, sent))
        M.logout()
    except Exception as e:  # noqa: BLE001 - never let email break the run
        log(f"  email alerts failed: {e}")
    return out


def parse_alert_email(body: str, subject: str, sent: datetime) -> list[dict]:
    soup = BeautifulSoup(body or "", "html.parser")
    out, seen = [], set()
    for a in soup.find_all("a", href=True):
        href = a["href"]
        board = next((b for b, pat in BOARD_PATTERNS.items() if re.search(pat, href)), None)
        title = a.get_text(" ", strip=True)
        if not board or not (5 <= len(title) <= 120) or title.lower() in ("apply", "view job", "view", "apply now"):
            continue
        clean = href.split("?")[0]
        if clean in seen:
            continue
        seen.add(clean)
        # company and location usually sit in the next lines of the same table cell
        nxt = a.find_parent(["td", "div"])
        lines = [x.strip() for x in (nxt.get_text("\n") if nxt else "").split("\n") if x.strip()]
        after = lines[lines.index(title) + 1:] if title in lines else []
        company = after[0] if after else ""
        loc = next((x for x in after[1:4] if city_of(x) and len(x) < 60), "")
        out.append(job(source=board, source_id=f"em-{hashlib.md5(clean.encode()).hexdigest()[:12]}",
                       title=title, company=company[:80], location=loc, url=href,
                       posted_at=iso(sent), posted_label=f"alert email: {subject[:60]}"))
    return out


# ----------------------------------------------------------------------------- scoring
EXP_RE = re.compile(r"(?<![\d.])(\d{1,2})\s*(?:\+|-|–|to)?\s*(\d{1,2})?\s*\+?\s*(?:years|yrs|year)", re.I)
LPA_RE = re.compile(r"(\d{1,2}(?:\.\d+)?)\s*(?:-|–|to)\s*(\d{1,3}(?:\.\d+)?)\s*(?:lpa|lakhs?|lacs?|l\b)", re.I)
INR_RE = re.compile(r"(?:₹|inr|rs\.?)\s*([\d,]{7,})(?:\.\d+)?(?:/yr)?\s*(?:-|–|to)\s*(?:₹|inr|rs\.?)?\s*([\d,]{7,})", re.I)
LSHORT_RE = re.compile(r"₹\s*(\d{1,2}(?:\.\d+)?)\s*L\b\s*(?:-|–|to)\s*₹?\s*(\d{1,3}(?:\.\d+)?)\s*L\b", re.I)


def salary_lpa(text: str) -> tuple[float, float] | None:
    m = LPA_RE.search(text or "") or LSHORT_RE.search(text or "")
    if m:
        return float(m.group(1)), float(m.group(2))
    m = INR_RE.search(text or "")
    if m:
        lo, hi = (int(x.replace(",", "")) / 1e5 for x in m.groups())
        if 1 <= lo <= 200:
            return lo, hi
    return None


def min_experience(text: str) -> int | None:
    vals = []
    for m in EXP_RE.finditer(text or ""):
        lo = int(m.group(1))
        if lo <= 25:
            vals.append(lo)
    return min(vals) if vals else None


def score_job(j: dict, cfg: dict, watch_names: set[str]) -> tuple[float | None, list[str]]:
    """Returns (score 1-10, reasons). score None = dropped, reasons[0] says why."""
    title_n = norm(j["title"])
    full_n = norm(j["title"] + " " + j["description"] + " " + j["salary_text"])
    comp_n = norm_company(j["company"])

    for bad in cfg["blocked_companies"]:
        if norm_company(bad) and f" {norm_company(bad)} " in f" {comp_n} ":
            return None, [f"blocked company ({bad})"]
    for phrase in cfg["blocked_phrases"]:
        if has_term(full_n, phrase):
            return None, [f"red-flag phrase ({phrase})"]
    for term in cfg["exclude_title"]:
        if has_term(title_n, term):
            return None, [f"excluded title word ({term.strip()})"]

    best_family, best_w = None, 0.0
    for fam, spec in cfg["role_families"].items():
        if any(has_term(title_n, t) for t in spec["title_terms"]):
            if spec["weight"] > best_w:
                best_family, best_w = fam, spec["weight"]
    if not best_family:
        return None, ["title matches no target role family"]

    posted = from_iso(j["posted_at"])
    if posted and posted < now_utc() - timedelta(days=30):
        return None, ["older than 30 days (likely stale or ghost)"]

    exp = min_experience(j["description"])
    if exp is not None and exp > cfg["profile"]["max_experience_asked"]:
        return None, [f"asks {exp}+ years"]

    score, why = 1.0 + best_w, [cfg["role_families"][best_family].get("label", best_family.replace("_", " "))]
    raw_title = j["title"].lower()
    for pen in cfg.get("title_penalties", []):
        if re.search(pen["pattern"], raw_title):
            score += pen["points"]
            why.append(pen["why"])
    if cfg.get("agency_pattern") and re.search(cfg["agency_pattern"], j["company"].lower()):
        score -= 1.5
        why.append("posted by an agency")
    loc_n = norm(j["location"])
    if any(has_term(loc_n, c) for c in cfg["locations"]["priority"]):
        score += 1.5
        why.append("priority city")
    elif any(has_term(loc_n, c) for c in cfg["locations"]["ok"]):
        score += 0.5
    elif j["location"] and not has_term(loc_n, "india"):
        score -= 2
        why.append("outside India?")

    if comp_n and any(w and f" {w} " in f" {comp_n} " for w in watch_names):
        score += 1.5
        why.append("watchlist company")
    elif comp_n and any(f" {norm_company(w)} " in f" {comp_n} " for w in cfg.get("known_employers", [])
                        if norm_company(w)):
        score += 1
        why.append("known employer")
    if any(has_term(full_n, s) for s in cfg["mba_signals"]):
        score += 1
        why.append("MBA / early-career signal")
    if exp is not None:
        if 1 <= exp <= 3:
            score += 1
            why.append(f"asks {exp} yrs (fits)")
        elif exp == 0:
            score += 0.5
    sal = salary_lpa(j["salary_text"] + " " + j["description"])
    if sal:
        if sal[1] >= cfg["profile"]["min_salary_lpa"]:
            score += 1
            why.append(f"pay {sal[0]:g}-{sal[1]:g} LPA")
        elif sal[1] < cfg["profile"]["min_salary_lpa"] - 3:
            score -= 3
            why.append(f"pay only {sal[0]:g}-{sal[1]:g} LPA")
    if posted and posted > now_utc() - timedelta(hours=3):
        score += 0.5
        why.append("posted <3h ago")
    if j.get("reposted"):
        score -= 1
        why.append("reposted")
    if j.get("applicants") and re.search(r"over 200|200\+", j["applicants"].lower()):
        score -= 0.5
        why.append("200+ applicants")
    return max(1.0, min(10.0, round(score, 1))), why


# ----------------------------------------------------------------------------- storage
SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
  key TEXT PRIMARY KEY, source_ids TEXT, sources TEXT, company TEXT, title TEXT, location TEXT,
  url TEXT, apply_url TEXT, posted_at TEXT, posted_label TEXT, first_seen TEXT, last_seen TEXT,
  score REAL, reasons TEXT, salary_text TEXT, applicants TEXT, repost INTEGER DEFAULT 0,
  alerted INTEGER DEFAULT 0, has_desc INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS dropped (source_id TEXT PRIMARY KEY, reason TEXT, seen TEXT);
CREATE TABLE IF NOT EXISTS runs (ts TEXT, mode TEXT, fetched INTEGER, kept INTEGER, new INTEGER, log TEXT);
"""


def db() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    con.executescript(SCHEMA)
    return con


def dedupe_key(j: dict) -> str:
    title = re.sub(r"\b(i|ii|iii|1|2|3)\b|\(.*?\)|-\s*[a-z ]+$", "", j["title"].lower())
    return hashlib.md5(f"{norm_company(j['company'])}|{norm(title).strip()}|{city_of(j['location'])}"
                       .encode()).hexdigest()[:16]


def upsert(con: sqlite3.Connection, j: dict, score: float, reasons: list[str]) -> bool:
    """Insert or merge one job. Returns True if it's new."""
    k = dedupe_key(j)
    row = con.execute("SELECT * FROM jobs WHERE key=?", (k,)).fetchone()
    ts = iso(now_utc())
    if row:
        ids = set(json.loads(row["source_ids"]))
        srcs = set(json.loads(row["sources"]))
        repost = row["repost"]
        first = from_iso(row["first_seen"])
        if j["source_id"] not in ids and first and first < now_utc() - timedelta(days=14):
            repost = 1  # same company + title + city came back with a new posting id
        ids.add(j["source_id"])
        srcs.add(j["source"])
        better_apply = row["apply_url"]
        if j["apply_url"] and "linkedin.com" not in j["apply_url"]:
            better_apply = j["apply_url"]
        posted = min(filter(None, [row["posted_at"], j["posted_at"]]), default=None)
        con.execute("""UPDATE jobs SET source_ids=?, sources=?, last_seen=?, apply_url=?, posted_at=?,
                       reasons=CASE WHEN ? >= score THEN ? ELSE reasons END, score=MAX(score, ?), repost=?, applicants=COALESCE(NULLIF(?, ''), applicants),
                       has_desc=MAX(has_desc, ?) WHERE key=?""",
                    (json.dumps(sorted(ids)), json.dumps(sorted(srcs)), ts, better_apply, posted,
                     score, json.dumps(reasons), score, repost, j.get("applicants", ""),
                     int(bool(j["description"])), k))
        return False
    con.execute("""INSERT INTO jobs (key, source_ids, sources, company, title, location, url, apply_url,
                   posted_at, posted_label, first_seen, last_seen, score, reasons, salary_text, applicants,
                   repost, has_desc) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (k, json.dumps([j["source_id"]]), json.dumps([j["source"]]), j["company"], j["title"],
                 j["location"], j["url"], j["apply_url"], j["posted_at"], j["posted_label"], ts, ts,
                 score, json.dumps(reasons), j["salary_text"], j.get("applicants", ""),
                 int(bool(j.get("reposted"))), int(bool(j["description"]))))
    return True


# ----------------------------------------------------------------------------- alerts
def telegram(text: str) -> bool:
    tok, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if not (tok and chat):
        log("  telegram: TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID not set, alert printed only")
        print(text)
        return False
    try:
        r = requests.post(f"https://api.telegram.org/bot{tok}/sendMessage", timeout=20,
                          data={"chat_id": chat, "text": text[:4000], "parse_mode": "HTML",
                                "disable_web_page_preview": "true"})
        return r.status_code == 200
    except requests.RequestException as e:
        log(f"  telegram failed: {e}")
        return False


def age_text(posted: str | None) -> str:
    d = from_iso(posted)
    if not d:
        return "time unknown"
    mins = int((now_utc() - d).total_seconds() // 60)
    if mins < 60:
        return f"{max(mins, 1)} min ago"
    if mins < 48 * 60:
        return f"{mins // 60} h ago"
    return f"{mins // 1440} d ago"


def fmt_alert(r: sqlite3.Row) -> str:
    e = html.escape
    why = ", ".join(json.loads(r["reasons"])[:3])
    return (f"<b>{r['score']:.0f}/10</b> · {e(r['title'])}\n{e(r['company'])} · {e(r['location'] or '-')} · "
            f"{age_text(r['posted_at'])}\n{e(why)}\n<a href=\"{e(r['apply_url'] or r['url'])}\">Apply</a>"
            f" · <a href=\"{e(people_search(r['company'], r['title']))}\">Find hiring manager</a>")


def send_alerts(con: sqlite3.Connection, cfg: dict, digest: bool) -> None:
    a = cfg["alerts"]
    if not a.get("telegram"):
        return
    cutoff = iso(now_utc() - timedelta(hours=a["instant_max_age_hours"]))
    rows = con.execute("""SELECT * FROM jobs WHERE alerted=0 AND score>=? AND posted_at>=?
                          ORDER BY score DESC LIMIT ?""",
                       (a["instant_min_score"], cutoff, a["max_instant_per_run"])).fetchall()
    for r in rows:
        if telegram("🔔 New match\n" + fmt_alert(r)):
            con.execute("UPDATE jobs SET alerted=1 WHERE key=?", (r["key"],))
    if digest:
        since = iso(now_utc() - timedelta(hours=24))
        rows = con.execute("""SELECT * FROM jobs WHERE score>=? AND first_seen>=?
                              ORDER BY score DESC LIMIT 15""", (a["digest_min_score"], since)).fetchall()
        if rows:
            telegram(f"☀️ Daily digest: {len(rows)} matches in the last 24 h\n\n"
                     + "\n\n".join(fmt_alert(r) for r in rows))


# ----------------------------------------------------------------------------- dashboard
def people_search(company: str, title: str) -> str:
    fn = "sales" if re.search(r"sales|account|business development|pre.?sales", title, re.I) else \
         "marketing" if re.search(r"brand|marketing|category", title, re.I) else \
         "strategy" if re.search(r"strateg|consult|analyst|operations", title, re.I) else ""
    q = f"{company} {fn} manager".strip()
    return "https://www.linkedin.com/search/results/people/?" + urlencode({"keywords": q})


def render(con: sqlite3.Connection, cfg: dict) -> None:
    keep = iso(now_utc() - timedelta(days=cfg["dashboard"]["keep_days"]))
    rows = con.execute("""SELECT * FROM jobs WHERE COALESCE(posted_at, first_seen)>=?
                          ORDER BY score DESC, posted_at DESC""", (keep,)).fetchall()
    data = [{
        "k": r["key"], "company": r["company"], "title": r["title"], "location": r["location"],
        "sources": json.loads(r["sources"]), "posted": r["posted_at"], "first_seen": r["first_seen"],
        "score": r["score"], "why": json.loads(r["reasons"]), "apply": r["apply_url"] or r["url"],
        "url": r["url"], "hm": people_search(r["company"], r["title"]), "repost": r["repost"],
        "salary": r["salary_text"], "applicants": r["applicants"],
    } for r in rows]
    DOCS.mkdir(exist_ok=True)
    last = con.execute("SELECT * FROM runs ORDER BY ts DESC LIMIT 1").fetchone()
    meta = {"title": cfg["dashboard"]["title"], "updated": iso(now_utc()),
            "last_run": dict(last) if last else None}
    meta.get("last_run", {}) and meta["last_run"].pop("log", None)
    tpl = (ROOT / "dashboard_template.html").read_text(encoding="utf-8")
    page = (tpl.replace("/*__DATA__*/[]", json.dumps(data, ensure_ascii=False))
               .replace("/*__META__*/{}", json.dumps(meta, ensure_ascii=False)))
    (DOCS / "index.html").write_text(page, encoding="utf-8")
    with open(DOCS / "jobs.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["Score", "Company", "Role", "Location", "Sources", "Posted (IST)", "Apply link",
                    "Find hiring manager", "Why it scored", "Repost"])
        for d in data:
            p = from_iso(d["posted"])
            w.writerow([d["score"], d["company"], d["title"], d["location"], " + ".join(d["sources"]),
                        p.astimezone(IST).strftime("%d %b %H:%M") if p else "", d["apply"], d["hm"],
                        "; ".join(d["why"]), "yes" if d["repost"] else ""])
    log(f"dashboard: {len(data)} jobs -> docs/index.html, docs/jobs.csv")


# ----------------------------------------------------------------------------- main
def collect(cfg: dict, mode: str, http_li: Http, http_ats: Http) -> list[dict]:
    found: list[dict] = []
    li = cfg["linkedin"]
    if li.get("enabled"):
        hours = li["window_hours_full"] if mode == "full" else li["window_hours_fast"]
        for q in li["queries"]:
            got = linkedin_search(http_li, q, li["location"], hours, li["experience_levels"], li["pages_per_query"])
            log(f"LinkedIn '{q[:50]}...': {len(got)}")
            found += got
        for city, q in (li.get("city_queries") or {}).items():
            got = linkedin_search(http_li, q, city, hours, li["experience_levels"], 1)
            log(f"LinkedIn {city}: {len(got)}")
            found += got
    for c in cfg["watchlist"]:
        if c.get("ats") in ATS:
            try:
                got = ATS[c["ats"]](http_ats, c)
            except Exception as e:  # noqa: BLE001
                log(f"{c['name']} ({c['ats']}) failed: {e}")
                continue
            log(f"{c['name']} ({c['ats']}): {len(got)} postings")
            found += got
        elif mode == "full" and li.get("enabled"):
            got = linkedin_search(http_li, f'"{c["name"]}"', li["location"], 24 * 7, "", 1, company_filter=c["name"])
            log(f"{c['name']} (LinkedIn sweep): {len(got)}")
            found += got
    if cfg["email_alerts"].get("enabled"):
        got = src_email_alerts(cfg)
        log(f"job-alert emails: {len(got)}")
        found += got
    return found


def process(con, cfg, found: list[dict], http_li: Http | None, mode: str) -> tuple[int, int]:
    watch = {norm_company(c["name"]) for c in cfg["watchlist"]}
    scored, kept, new = [], 0, 0
    for j in found:
        s, why = score_job(j, cfg, watch)
        if s is None:
            con.execute("INSERT OR REPLACE INTO dropped VALUES (?,?,?)", (j["source_id"], why[0], iso(now_utc())))
            continue
        scored.append((s, j, why))
    # open full postings for the best new LinkedIn jobs, then re-score with the description
    if http_li is not None:
        known = {r["key"] for r in con.execute("SELECT key FROM jobs WHERE has_desc=1")}
        todo = [x for x in sorted(scored, key=lambda x: -x[0])
                if x[1]["source"] == "LinkedIn" and dedupe_key(x[1]) not in known]
        for s, j, _ in todo[: cfg["linkedin"]["fetch_descriptions_top_n"]]:
            linkedin_details(http_li, j)
    for s, j, why in scored:
        if j["description"]:
            s, why = score_job(j, cfg, watch)
            if s is None:
                con.execute("INSERT OR REPLACE INTO dropped VALUES (?,?,?)", (j["source_id"], why[0], iso(now_utc())))
                continue
        kept += 1
        new += upsert(con, j, s, why)
    con.commit()
    return kept, new


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=["fast", "full"], default="fast")
    ap.add_argument("--check", action="store_true", help="test each source once")
    ap.add_argument("--render-only", action="store_true")
    ap.add_argument("--import-json", help="load jobs from a JSON file (list of job dicts) instead of fetching")
    ap.add_argument("--no-alerts", action="store_true")
    args = ap.parse_args()

    cfg = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))
    con = db()
    if args.render_only:
        render(con, cfg)
        return
    http_li = Http(delay=tuple(cfg["linkedin"]["delay_seconds"]))
    http_ats = Http(delay=(0.3, 0.8))

    if args.check:
        ok = linkedin_search(http_li, '"management trainee"', "India", 24, "2,3", 1)
        print(f"LinkedIn public feed: {'OK' if ok else 'NO RESULTS / BLOCKED'} ({len(ok)})")
        for c in cfg["watchlist"]:
            if c.get("ats") in ATS:
                got = ATS[c["ats"]](http_ats, c)
                print(f"{c['name']:<20} {c['ats']:<15} {'OK' if got else 'EMPTY/FAILED'} ({len(got)})")
        return

    log(f"run started, mode={args.mode}")
    if args.import_json:
        found = [job(**{k: v for k, v in d.items() if k in job()}) for d in
                 json.loads(Path(args.import_json).read_text(encoding="utf-8"))]
        kept, new = process(con, cfg, found, None, args.mode)
    else:
        found = collect(cfg, args.mode, http_li, http_ats)
        kept, new = process(con, cfg, found, http_li, args.mode)
    log(f"fetched {len(found)}, kept {kept}, new {new}")
    con.execute("INSERT INTO runs VALUES (?,?,?,?,?,?)",
                (iso(now_utc()), args.mode, len(found), kept, new, "\n".join(LOG[-200:])))
    con.commit()
    if not args.no_alerts:
        send_alerts(con, cfg, digest=(args.mode == "full"))
        con.commit()
    render(con, cfg)


if __name__ == "__main__":
    sys.exit(main())
