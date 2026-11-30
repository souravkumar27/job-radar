"""Offline tests: feed each source a response shaped like the real API (field names checked
against live responses on 30 Nov 2026) and check parsing, filtering, scoring, dedupe,
reposts and the dashboard. Run:  python -m pytest -q tests  (or python tests/test_offline.py)"""
import json
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import radar  # noqa: E402
import yaml  # noqa: E402

CFG = yaml.safe_load((ROOT / "config.yaml").read_text())
NOW = datetime.now(timezone.utc)


class FakeResp:
    def __init__(self, status=200, text="", data=None, content=None):
        self.status_code, self.text, self._data = status, text, data
        self.content = content if content is not None else text.encode()

    def json(self):
        return self._data


class FakeHttp(radar.Http):
    def __init__(self, routes):
        super().__init__()
        self.routes = routes

    def request(self, method, url, **kw):
        for frag, resp in self.routes.items():
            if frag in url:
                return resp
        return FakeResp(404)


LI_HTML = """
<li><div class="base-card" data-entity-urn="urn:li:jobPosting:4495001111">
 <a class="base-card__full-link" href="https://in.linkedin.com/jobs/view/key-account-manager-at-schneider-electric-4495001111?refId=x"></a>
 <h3 class="base-search-card__title">Key Account Manager - Industrial</h3>
 <h4 class="base-search-card__subtitle"><a>Schneider Electric</a></h4>
 <span class="job-search-card__location">Bengaluru, Karnataka, India</span>
 <time class="job-search-card__listdate--new" datetime="2026-11-30">57 minutes ago</time></div></li>
<li><div class="base-card" data-entity-urn="urn:li:jobPosting:4495356528">
 <a class="base-card__full-link" href="https://in.linkedin.com/jobs/view/graduate-management-trainee-at-reign-sales-group-4495356528"></a>
 <h3>Graduate Management Trainee</h3><h4>Reign Sales Group</h4>
 <span class="job-search-card__location">Bengaluru, Karnataka, India</span><time datetime="2026-11-30">10 hours ago</time></div></li>
<li><div class="base-card" data-entity-urn="urn:li:jobPosting:4495002222">
 <a class="base-card__full-link" href="https://in.linkedin.com/jobs/view/x-4495002222"></a>
 <h3>Senior Software Engineer</h3><h4>Flipkart</h4>
 <span class="job-search-card__location">Bengaluru</span><time datetime="2026-11-30">2 hours ago</time></div></li>
<li><div class="base-card" data-entity-urn="urn:li:jobPosting:4495003333">
 <a class="base-card__full-link" href="https://in.linkedin.com/jobs/view/x-4495003333"></a>
 <h3>Management Trainee - Sales &amp; Marketing</h3><h4>Asian Paints Limited</h4>
 <span class="job-search-card__location">Kolkata, West Bengal, India</span><time datetime="2026-11-29">1 day ago</time>
 <span class="job-search-card__salary-info">₹15L - ₹18L</span></div></li>
<li><div class="base-card" data-entity-urn="urn:li:jobPosting:4495004444">
 <a class="base-card__full-link" href="https://in.linkedin.com/jobs/view/x-4495004444"></a>
 <h3>Head - Business Development</h3><h4>Some Co</h4>
 <span class="job-search-card__location">Mumbai</span><time datetime="2026-11-30">3 hours ago</time></div></li>
"""

GH = {"jobs": [
    {"id": 7001, "title": "Business Finance Associate", "absolute_url": "https://job-boards.greenhouse.io/groww/jobs/7001",
     "location": {"name": "Bengaluru, Karnataka, India"}, "updated_at": (NOW - timedelta(hours=1)).isoformat(),
     "first_published": (NOW - timedelta(hours=2)).isoformat(),
     "content": "&lt;p&gt;MBA from a Tier 1 institute with 1-3 years of experience&lt;/p&gt;"},
    {"id": 7002, "title": "Backend Engineer", "absolute_url": "https://x", "location": {"name": "Bengaluru"},
     "updated_at": NOW.isoformat(), "content": ""}]}

LEVER = [
    {"id": "abc", "text": "Strategy & Growth Associate", "hostedUrl": "https://jobs.lever.co/cred/abc",
     "applyUrl": "https://jobs.lever.co/cred/abc/apply", "createdAt": int((NOW - timedelta(hours=5)).timestamp() * 1000),
     "categories": {"location": "Bangalore", "team": "Strategy"}, "descriptionPlain": "2+ years experience. MBA preferred."},
    {"id": "old", "text": "Category Manager", "hostedUrl": "https://jobs.lever.co/cred/old",
     "createdAt": int((NOW - timedelta(days=45)).timestamp() * 1000), "categories": {"location": "Bangalore"},
     "descriptionPlain": ""}]

ASHBY = {"jobs": [{"id": "z1", "title": "Founder's Office Associate", "jobUrl": "https://jobs.ashbyhq.com/atlan/z1",
                   "applyUrl": "https://jobs.ashbyhq.com/atlan/z1/application", "location": "Bengaluru",
                   "publishedAt": (NOW - timedelta(days=2)).isoformat(), "isListed": True,
                   "descriptionPlain": "We want someone with 6+ years in consulting."}]}

WORKDAY = {"total": 2, "jobPostings": [
    {"title": "Associate Account Executive", "externalPath": "/job/India---Bangalore/Associate-AE_JR311111",
     "locationsText": "India - Bangalore", "postedOn": "Posted Today"},
    {"title": "Solution Engineer", "externalPath": "/job/India---Mumbai/SE_JR322222", "locationsText": "India - Mumbai",
     "postedOn": "Posted 30+ Days Ago"}]}

SF_RSS = f"""<?xml version="1.0"?><rss version="2.0"><channel><title>Jobs</title>
<item><title><![CDATA[Brand Manager (Mumbai, MH, IN, 400001)]]></title>
<link>https://jobs.colgate.com/job/Mumbai-Brand-Manager-MH/1222558000/</link>
<pubDate>{(NOW - timedelta(hours=20)).strftime('%a, %d %b %Y %H:%M:%S GMT')}</pubDate>
<description><![CDATA[<p>MBA with 2-4 years of experience in brand management.</p>]]></description></item>
</channel></rss>"""

EMAIL = """<table><tr><td><a href="https://www.naukri.com/job-listings-key-account-manager-havells-kolkata-2-to-5-years-301125000123?src=alert">Key Account Manager</a><br>
Havells India<br>Kolkata<br>2-5 Yrs</td></tr>
<tr><td><a href="https://www.iimjobs.com/j/marico-management-trainee-1234567.html">Management Trainee - Sales</a><br>Marico<br>Mumbai</td></tr>
<tr><td><a href="https://www.naukri.com/job-listings-abc">Apply</a></td></tr></table>"""


def test_end_to_end():
    tmp = Path(tempfile.mkdtemp())
    radar.DB_PATH = tmp / "jobs.db"
    radar.DOCS = tmp / "docs"
    http = FakeHttp({
        "seeMoreJobPostings": FakeResp(text=LI_HTML),
        "boards-api.greenhouse.io": FakeResp(data=GH),
        "api.lever.co": FakeResp(data=LEVER),
        "api.ashbyhq.com": FakeResp(data=ASHBY),
        "myworkdayjobs.com": FakeResp(data=WORKDAY),
        "services/rss/job": FakeResp(text=SF_RSS),
    })
    found = radar.linkedin_search(http, "x", "India", 6, "2,3", 1)
    assert len(found) == 5 and found[0]["source_id"] == "li-4495001111"
    assert found[0]["url"] == "https://www.linkedin.com/jobs/view/4495001111/"
    found += radar.src_greenhouse(http, {"name": "Groww", "slug": "groww"})
    found += radar.src_lever(http, {"name": "CRED", "slug": "cred"})
    found += radar.src_ashby(http, {"name": "Atlan", "slug": "atlan"})
    found += radar.src_workday(http, {"name": "Salesforce", "base": "https://salesforce.wd12.myworkdayjobs.com",
                                      "tenant": "salesforce", "site": "External_Career_Site"})
    found += radar.src_successfactors(http, {"name": "Colgate-Palmolive", "base": "https://jobs.colgate.com"})
    found += radar.parse_alert_email(EMAIL, "Jobs for you", NOW - timedelta(hours=4))
    srcs = {j["source"] for j in found}
    assert srcs == {"LinkedIn", "Greenhouse", "Lever", "Ashby", "Workday", "SuccessFactors", "Naukri", "IIMJobs"}, srcs
    # a duplicate of the Asian Paints MT job from another source
    found.append(radar.job(source="Naukri", source_id="em-dup", company="Asian Paints Ltd",
                           title="Management Trainee - Sales & Marketing", location="Kolkata",
                           url="https://www.naukri.com/job-listings-dup", posted_at=radar.iso(NOW - timedelta(hours=30))))

    con = radar.db()
    kept, new = radar.process(con, CFG, found, None, "fast")
    rows = {r["title"]: r for r in con.execute("SELECT * FROM jobs")}
    dropped = dict(con.execute("SELECT source_id, reason FROM dropped").fetchall())
    print("\nKEPT:")
    for r in sorted(rows.values(), key=lambda r: -r["score"]):
        print(f"  {r['score']:>4} {r['title']} | {r['company']} | {json.loads(r['sources'])} | {json.loads(r['reasons'])}")
    print("DROPPED:", json.dumps(dropped, indent=1))

    assert "Senior Software Engineer" not in rows and "Head - Business Development" not in rows
    assert "Graduate Management Trainee" not in rows          # blocked company
    assert "Backend Engineer" not in rows and "Solution Engineer" not in rows
    assert "Category Manager" not in rows                     # 45 days old
    assert "Founder's Office Associate" not in rows           # asks 6+ years
    mt = rows["Management Trainee - Sales & Marketing"]
    assert set(json.loads(mt["sources"])) == {"LinkedIn", "Naukri"}, "dedupe across sources failed"
    assert rows["Key Account Manager - Industrial"]["score"] >= 7
    assert any("pay 15-18 LPA" in w for w in json.loads(mt["reasons"])), mt["reasons"]
    assert rows["Business Finance Associate"]["score"] >= 7
    assert "Key Account Manager" in rows and "Management Trainee - Sales" in rows   # from email
    assert "Apply" not in rows

    # repost detection: same company/title/city, new posting id, first seen 20 days ago
    con.execute("UPDATE jobs SET first_seen=? WHERE title='Brand Manager'", (radar.iso(NOW - timedelta(days=20)),))
    again = radar.src_successfactors(http, {"name": "Colgate-Palmolive", "base": "https://jobs.colgate.com"})[0]
    again["source_id"] = "sf-newid"
    s, why = radar.score_job(again, CFG, set())
    radar.upsert(con, again, s, why)
    assert con.execute("SELECT repost FROM jobs WHERE title='Brand Manager'").fetchone()[0] == 1

    radar.render(con, CFG)
    page = (radar.DOCS / "index.html").read_text()
    assert "Key Account Manager - Industrial" in page and "/*__DATA__*/" not in page
    assert (radar.DOCS / "jobs.csv").read_text().count("\n") == len(rows) + 1
    print(f"\nOK: {kept} kept, {new} new, {len(dropped)} dropped, dashboard at {radar.DOCS / 'index.html'}")


def test_helpers():
    assert radar.salary_lpa("₹15L - ₹18L") == (15.0, 18.0)
    assert radar.salary_lpa("₹1,500,000.00/yr - ₹1,800,000.00/yr") == (15.0, 18.0)
    assert radar.salary_lpa("CTC 15-20 LPA") == (15.0, 20.0)
    assert radar.salary_lpa("INR 12,00,000 - 16,00,000 per annum") == (12.0, 16.0)
    assert radar.min_experience("Company with 100 years of history; needs 2-4 years") == 2
    assert radar.min_experience("no numbers") is None
    assert radar.parse_relative("Posted 3 Days Ago") < NOW - timedelta(days=2)
    assert radar.has_term(radar.norm("EY - Associate Consultant"), "associate consultant")
    assert not radar.has_term(radar.norm("Honeywell Sales"), "ey")
    assert radar.city_of("Bangalore Urban, Karnataka") == "bengaluru"


if __name__ == "__main__":
    test_helpers()
    test_end_to_end()
