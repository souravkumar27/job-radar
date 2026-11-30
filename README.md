# Job Radar

A dashboard of fresh MBA-level openings that updates itself every hour and pings your phone on
Telegram when a strong match appears.

- **Sources:** LinkedIn's public job feed (8 role searches + a daily sweep of your 60 Track 2
  companies), company career sites (Workday, SuccessFactors, Greenhouse, Lever, Ashby,
  SmartRecruiters), and job-alert emails from Naukri, IIMJobs, Instahyre, Indeed and Foundit.
- **Filtering:** drops tech roles, internships, senior roles, agencies' spam, known
  commission-only "management trainee" firms, posts older than 30 days and roles asking 5+ years.
- **Dedupe:** the same company + role + city from two sources becomes one row listing both
  sources. A role that disappears and comes back with a new ID after 14+ days is flagged "repost".
- **Score (1-10):** role family match, city (Bengaluru/Kolkata first), watchlist or known
  employer, MBA signals, years asked, stated pay vs your 15 LPA floor, freshness; minus points
  for "executive"-level, senior, regional, walk-in and agency postings. Every card shows why.
- **Alerts:** instant Telegram message for jobs scoring 7+ posted in the last 3 hours; a digest
  every morning at 08:11 IST.

Everything you'd want to tune (roles, cities, companies, thresholds) is in `config.yaml`.

---

## Setup (about 30 minutes, free, no coding)

### 1. Put the code on GitHub
1. Create a free account at github.com if you don't have one.
2. Click **+ → New repository**. Name it `job-radar`, choose **Public** (needed for the free
   dashboard page; nothing personal is in these files), tick nothing else, click **Create**.
3. On the new repo page click **uploading an existing file**, then drag in **everything inside
   this folder**, including the `.github`, `data`, `docs`, `seed` and `tests` folders (use
   Chrome or Edge on a laptop; phones can't upload folders). Click **Commit changes**.
4. Check that `.github/workflows/radar.yml` appears in the repo; some computers hide folders
   whose names start with a dot, so they don't get uploaded. If it's missing, click
   **Add file → Create new file**, type `.github/workflows/radar.yml` as the name, paste in the
   contents of that file from this folder, and commit.

### 2. Make a Telegram bot for alerts
1. In Telegram, open **@BotFather**, send `/newbot`, give it any name. Copy the **token** it
   gives you (looks like `123456:ABC-...`).
2. Open your new bot and press **Start** (otherwise it can't message you).
3. Open **@userinfobot** and press **Start**. Copy your numeric **Id**.

### 3. Add the secrets
In the repo: **Settings → Secrets and variables → Actions → New repository secret**. Add:

| Name | Value |
| --- | --- |
| `TELEGRAM_BOT_TOKEN` | the token from BotFather |
| `TELEGRAM_CHAT_ID` | your Id from userinfobot |

Secrets are encrypted; they never appear in the code or the dashboard.

### 4. Turn on the schedule and the dashboard
1. **Actions** tab → click **I understand my workflows, go ahead and enable them**.
2. Click **job-radar → Run workflow → Run workflow**. Wait about 5 minutes for the green tick.
3. **Settings → Pages** → Source: **Deploy from a branch** → Branch: `main`, folder `/docs` →
   **Save**. After a minute your dashboard is live at
   `https://<your-username>.github.io/job-radar/`. Add it to your phone's home screen.

From now on it runs every hour on its own.

### 5. (Optional) Add Naukri / IIMJobs / Instahyre via your alert emails
These sites block automated readers, so the radar reads the job-alert emails they already send you.
1. Turn on job alerts on each site (Naukri, IIMJobs, Instahyre, Indeed, Foundit).
2. In Gmail, search `from:(naukri.com OR iimjobs.com OR instahyre.com OR indeed.com OR foundit.in)`,
   click **Show search options → Create filter → Apply the label** `JobAlerts` (create it).
3. Turn on 2-Step Verification on your Google account, then create an **App password** at
   myaccount.google.com/apppasswords.
4. Add two more secrets: `GMAIL_USER` (your Gmail address) and `GMAIL_APP_PASSWORD` (the
   16-letter app password).
5. In `config.yaml`, change `email_alerts: enabled: false` to `true` (edit the file on GitHub
   with the pencil icon and commit).

The app password can only read mail; you can revoke it any time at the same page. Parsing these
emails is best-effort: if a site changes its email layout, some alerts may be missed.

---

## Using it
- **Dashboard:** filter by freshness (3h / 24h / 3d / 7d), score, city, source and status. Each
  card has **Apply** (the company's own page when the radar found one), **Find hiring manager**
  (a LinkedIn people search at that company for the right function), status and follow-up date.
  Choosing **Applied** sets a follow-up date 5 days out.
- **Status is saved in that browser only.** Use **Export CSV** to move it into your tracker sheet.
- **Change what it looks for:** edit `config.yaml` on GitHub. Add companies to `watchlist`
  (with an `ats` entry if their career site is on Workday, Greenhouse, Lever, Ashby,
  SmartRecruiters or SuccessFactors), add roles to `role_families`, block a company in
  `blocked_companies`.
- **Run it by hand:** Actions → job-radar → Run workflow (choose `full` for the company sweep).
- **Check which sources work:** run `python radar.py --check` on your laptop.

## Run on your laptop instead (optional)
```
pip install -r requirements.txt
python radar.py --mode full        # then open docs/index.html
```
Set `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` as environment variables for alerts.
Windows Task Scheduler or macOS `launchd` can run it hourly.

## Limits to know
- **LinkedIn** may slow down or block requests from GitHub's servers. The radar pauses between
  requests and backs off when refused; if LinkedIn returns nothing for several runs, the other
  sources keep working. Reading LinkedIn this way is against LinkedIn's terms of use, so keep the
  volume low (the defaults are about 15 requests an hour, 7-12 seconds apart, plus about 60 for the daily company sweep) and don't log in from the script.
- **GitHub's hourly schedule** can start 5-20 minutes late at busy times. Public repos get
  Actions minutes free.
- **Workday and SuccessFactors** sites differ per company; to add one, find its career site URL
  and copy the pattern of the Salesforce or Colgate entries in `config.yaml`.
- **Indian corporate portals** that use Darwinbox, Taleo or custom sites aren't read directly;
  those companies are covered by the daily LinkedIn sweep instead.
- **The dashboard is public** if the repo is public. Change `dashboard.title` in `config.yaml` if
  you'd rather it didn't show your name.

## Tests
`python tests/test_offline.py` runs every parser, filter, the scoring, dedupe, repost detection
and the dashboard on sample responses shaped like the real APIs. No internet needed.
