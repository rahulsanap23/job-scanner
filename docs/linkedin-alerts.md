# LinkedIn job alert emails (free, runs in the background)

## Why

LinkedIn's public job search and Workday careers sites both refuse GitHub's servers. GitHub
Actions runs in Microsoft Azure data centres, and those addresses are on their bot lists. In
the 1 Dec 2026 scan, most Workday sites answered "429 Too Many Requests" to the very first
request, and in 10 of 13 hourly LinkedIn refreshes LinkedIn stopped the run after 0–3 searches.
Changing timing or batch size can't fix that, and every free cloud server has the same
kind of address.

Job alert emails work the other way round: LinkedIn sends the jobs to you, and GitHub reads
them from a Gmail inbox. Gmail doesn't block GitHub, so this source keeps working. Most
companies whose Workday site is blocked (Citi, Barclays, Mastercard, BlackRock and others)
also post their India roles on LinkedIn, so the alerts cover those companies too.

`scanner/linkedin_alerts.py` reads the LinkedIn emails of the last 14 days every hour (in the
linkedin-refresh workflow) and before each scan. It keeps only roles at the target companies
in `config/companies.yaml`, and the scan uses them like any other LinkedIn result: as the source
for companies whose careers site failed, and as a cross-check for the rest. Roles stay on the
list for 21 days after the email that brought them. The inbox is opened read-only; nothing is
deleted or marked as read.

## Setup (about 15 minutes, once)

### 1. A Gmail inbox that receives the alerts

You can use your own Gmail, or create a new one just for this (safer, because the app password
then only opens that inbox).

- If your LinkedIn account uses this Gmail address, the alerts arrive there directly.
- If LinkedIn uses another address, either add the Gmail address in LinkedIn
  (**Settings → Sign in & security → Email addresses**) and make it primary, or forward the
  alerts: in your main mailbox, create a filter for mail from `jobalerts-noreply@linkedin.com`
  that forwards to the Gmail address.

### 2. A Gmail app password

1. Turn on 2-Step Verification for that Google account (<https://myaccount.google.com/security>).
2. Open <https://myaccount.google.com/apppasswords>, name it `job-scanner` and create it.
3. Copy the 16-letter password. Google shows it only once.

The app password can only read and send mail for that one account, and you can revoke it on
the same page at any time.

### 3. Two repository secrets

GitHub → `rahulsanap23/job-scanner` → **Settings** → **Secrets and variables** → **Actions** →
**New repository secret**:

| Name | Value |
|---|---|
| `GMAIL_USER` | the Gmail address, e.g. `you.jobs@gmail.com` |
| `GMAIL_APP_PASSWORD` | the 16-letter app password (spaces are fine) |

Secrets are encrypted, never shown in logs, and not readable by anyone viewing the public repo.

### 4. The LinkedIn alerts

On LinkedIn (signed in), search **Jobs**, set the filters, then switch on **Set alert**. In
**Settings → Job seeking preferences → Job alerts**, set each alert to **Daily** and **Email**.
Suggested alerts:

| Keywords | Location | Extra filter |
|---|---|---|
| data engineer | Pune, Maharashtra, India | — |
| data engineer | Mumbai, Maharashtra, India | — |
| data engineer | Navi Mumbai, Maharashtra, India | — |
| data engineer | India | Remote |
| big data engineer | Maharashtra, India | — |
| spark OR pyspark OR databricks | Maharashtra, India | — |

You can also add an alert with a **Company** filter for the companies that matter most and
are usually blocked (for example Citi, Barclays, Mastercard, BlackRock, Deutsche Bank). Keep
the total within what LinkedIn lets you save.

## Checking it works

- **Actions → linkedin-refresh → latest run → "Read LinkedIn job alert emails"** shows, for
  example, `alert emails: 37 roles in 6 emails; 9 at target companies`.
- If it says `GMAIL_USER / GMAIL_APP_PASSWORD not set`, the secrets are missing or misspelled.
- If it says `Gmail refused the login`, create a new app password and update the secret.
- If it finds emails but 0 roles, LinkedIn has changed its email layout. Run
  `python -m scanner.linkedin_alerts --dry-run` locally with the two variables set and check
  the parser in `scanner/linkedin_alerts.py`.
