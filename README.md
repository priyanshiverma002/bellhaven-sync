<div align="center">

# bellhaven-sync

**Keep a CRM's Bellhaven Senior Living records in line with the Bellhaven website, with a person approving every change.**

[![Python](https://img.shields.io/badge/python-3.11%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![Flask](https://img.shields.io/badge/review%20app-Flask-000000?logo=flask&logoColor=white)](https://flask.palletsprojects.com/)
[![Tests](https://img.shields.io/badge/tests-23%20passing-2ea44f?logo=pytest&logoColor=white)](tests/)
[![SQLite](https://img.shields.io/badge/state-SQLite-003B57?logo=sqlite&logoColor=white)](store.py)
[![Schedule](https://img.shields.io/badge/schedule-daily-2088FF?logo=githubactions&logoColor=white)](.github/workflows/daily-sync.yml)

</div>

A daily pipeline that scrapes every community from the Bellhaven public
website, matches each one to a CRM account, and turns every difference into a
proposed change. A reviewer approves or rejects each proposal in a small local
web app. Nothing is written to the CRM until someone clicks Approve.

Built for the Clipboard Health analyst take-home.

> [!IMPORTANT]
> The pipeline is read-only on the CRM. The only code path that writes is the
> Approve button in the review app, and it re-checks the CRM before every write.

## Contents

- [Requirements covered](#requirements-covered)
- [How it fits together](#how-it-fits-together)
- [Setup](#setup)
- [Running it](#running-it)
- [Results on the sandbox CRM](#results-on-the-sandbox-crm)
- [Matching](#matching)
- [Proposal kinds](#proposal-kinds)
- [Safety and idempotency](#safety-and-idempotency)
- [Scheduling](#scheduling)
- [Judgment calls](#judgment-calls)
- [Assumptions and trade-offs](#assumptions-and-trade-offs)
- [What I would do next](#what-i-would-do-next)

## Requirements covered

| Brief asks for | Where it lives |
| --- | --- |
| Scrape every location (name, address, city, state, zip, care offerings) | `scraper.py`, output in `data/locations.json` and `data/locations.csv` |
| Match locations to CRM accounts through the REST API | `crm_client.py` (API), `matcher.py` (logic) |
| Classify: confident match, match needing a fix, missing from CRM, in CRM but gone from the site | `matcher.py`, proposal kinds below |
| Follow the duplicate convention (Inactive plus `duplicate_of_account`) | `matcher._duplicate` |
| Follow the change of ownership (CHOW) SOP | `matcher.chow_required`, `matcher._fix_for_match`, re-checked in `apply.py` |
| Local review app with evidence and approve/reject; only approved changes write | `review_app.py`, `apply.py` |
| Daily schedule that is safe to re-run | `.github/workflows/daily-sync.yml` or `deploy/crontab.txt`, decisions kept in `store.py` |

## How it fits together

```mermaid
flowchart TB
    W([Bellhaven website]):::src --> S[scraper.py]
    C([CRM REST API]):::src --> K[crm_client.py]
    S --> L[(data/locations.json)]
    L --> M{{matcher.py<br/>pure logic, no network}}
    K --> M
    M --> Y[sync.py]
    Y --> D[(state/sync.db<br/>one row per proposal)]
    D --> R[review_app.py<br/>Approve / Reject]:::human
    R -->|Approve| A[apply.py<br/>drift + SOP checks]
    A -->|write| C

    classDef src fill:#ddf4ff,stroke:#0969da,color:#0a3069
    classDef human fill:#dafbe1,stroke:#1a7f37,color:#044f1e
    style M fill:#fbefff,stroke:#8250df,color:#3e1f79
    style A fill:#fff8c5,stroke:#9a6700,color:#4d2d00
```

| File | What it does |
| --- | --- |
| `scraper.py` | Walks the paginated `/communities` directory and the homepage, then reads each detail page. Records name, street, city, state, zip, care offerings, phone, administrator, source URL and where the link was found. |
| `crm_client.py` | Thin REST client. Reads the token from `BELLHAVEN_TOKEN`. |
| `matcher.py` | Takes locations plus a CRM snapshot (accounts and contacts) and returns confident matches and proposals. No I/O, so it is easy to test. |
| `sync.py` | The daily job: scrape, pull the CRM, match, queue proposals. Read-only on the CRM. |
| `store.py` | SQLite decision store. Each proposal has a stable key, so decided items are never queued again. |
| `review_app.py` | Flask app at `http://127.0.0.1:5050`. Tabs for pending, applied, rejected, failed and confident matches. |
| `apply.py` | Executes one approved proposal, after drift and SOP checks. |
| `tests/` | 23 pytest tests against saved fixtures and an in-memory fake CRM. |

## Setup

Python 3.11 or newer.

```bash
git clone https://github.com/priyanshiverma002/bellhaven-sync.git
cd bellhaven-sync
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
export BELLHAVEN_TOKEN=your_crm_api_token   # personal token from the exercise page
```

> [!CAUTION]
> The token is read only from the environment. It is not stored anywhere in
> this repository; keep it out of commits.

## Running it

```bash
python -m pytest -q          # 23 tests, no network or token needed
python scraper.py            # scrape only; writes data/locations.json and .csv
python sync.py               # scrape, match and queue proposals (reads the CRM, never writes)
python sync.py --no-scrape   # same, reusing data/locations.json
python review_app.py         # open http://127.0.0.1:5050
```

> [!TIP]
> The review app also has a "Run pipeline" button that does the same thing as
> `python sync.py`. Set `BELLHAVEN_DB` to point the decision store somewhere
> other than `state/sync.db`.

Each proposal card shows the website record, the CRM record, the match score
and the signals behind it, the exact fields that will change, and any caveats.
Approve writes the change and a dated note. Reject records the decision with an
optional reviewer note.

## Results on the sandbox CRM

On the unmodified sandbox (121 accounts) the scraper finds 35 communities and
the pipeline produces 16 confident matches and 29 proposals:

| Kind | Count |
| --- | --- |
| Needs fix (`update`) | 13 |
| Duplicate | 7 |
| Not in CRM (`create`) | 4 |
| Change of ownership (`chow`) | 3 |
| Not on website (`stale`) | 2 |

```mermaid
pie showData title 29 proposals by kind
    "Needs fix" : 13
    "Duplicate" : 7
    "Not in CRM" : 4
    "Change of ownership" : 3
    "Not on website" : 2
```

## Matching

Addresses are normalised on both sides before comparing: case, punctuation,
street suffixes (Street to St, Avenue to Ave, Pike to Pk) and directions
(West to W, Northwest to NW). Every live CRM account is scored against every
website location. "Live" means not Inactive, not already marked as a
duplicate, and not already handed over through `chow_current_account`.

| Signal | Points |
| --- | --- |
| Normalised street address matches, same state | 50 |
| Same street number in the same city (fallback when the street text differs) | 30 |
| The site's administrator is an active contact on the account | 25 |
| Same phone number | 15 |
| Same city and state | 10 |
| Same zip | 10 |
| Name similarity of 0.6 or higher | up to 20 |

> [!NOTE]
> An account becomes a candidate at 50 points, and only if at least one tie is
> physical or personal (address, phone or administrator). A name match alone is
> never enough. The CRM has unrelated facilities with the same names: there is
> an Amberly Manor in Colorado Springs, while Bellhaven's is in Hudson, OH.

When several live accounts match one location, they are the same facility.
The survivor is the record billing and sales already use, ranked by: revenue
history, then whether the site administrator is attached to it, then number of
contacts, then already under the Bellhaven parent, then match score. Every
other candidate becomes a duplicate proposal.

## Proposal kinds

| Kind | When | What Approve writes |
| --- | --- | --- |
| Confident match | One account, nothing differs beyond formatting | Nothing. Listed in the app for audit. |
| Needs fix (`update`) | Name differs, address really differs (PO box, wrong zip, other street), care type not offered, or wrong parent where the CHOW rule does not apply | PATCH only the changed fields, plus a dated note |
| Change of ownership (`chow`) | Wrong parent and `lifetime_revenue > 0` and `outstanding_ar > 0` | Old account left untouched. New account created under Bellhaven from website data. Old account's `chow_current_account` set to the new id. |
| Duplicate | Extra live account for the same facility | Loser set to `Inactive` with `duplicate_of_account` pointing at the survivor, plus a note |
| Not in CRM (`create`) | No account ties to the location | New account under Bellhaven. Near misses (same city or similar name) are shown so the reviewer can see why they were rejected. |
| Not on website (`stale`) | Account under the Bellhaven parent that no location claimed | See below |

For accounts that are no longer on the website:

* If another operator's account already sits at the same address, the
  facility was sold. With revenue and open AR, the CHOW SOP applies: the old
  account is kept and `chow_current_account` points to the existing successor,
  so no second account is created. Without billing history the old account is
  marked a duplicate of the successor.
* Otherwise the account goes to `Needs Review` with a note, parent unchanged.
  From the website alone a sale and a closure look the same.

Website care offerings map to the CRM picklist. "Short-Term Rehabilitation &
Nursing" becomes Skilled Nursing and "Memory Support" becomes Memory Care. If
a community lists several offerings and the CRM value is one of them, the CRM
value is left alone.

## Safety and idempotency

Every proposal moves through these states in `state/sync.db`:

```mermaid
stateDiagram-v2
    direction LR
    [*] --> pending: new change found
    pending --> applied: Approve
    pending --> rejected: Reject
    pending --> failed: drift or error
    failed --> applied: Retry
    pending --> obsolete: no longer produced
    obsolete --> pending: produced again
    applied --> [*]
    rejected --> [*]
```

* **Writes only on approval.** `sync.py` only reads the CRM. `apply.py` runs
  only from the Approve button.
* **Stable proposal keys.** A key is a hash of the proposal kind and the exact
  intended writes, with dates and notes left out. Approved and rejected keys
  are never queued again. If the website later changes and a different fix is
  needed, that produces a new key and a new proposal.
* **Obsolete detection.** A pending proposal that the latest run no longer
  produces (for example, someone fixed it by hand in the CRM) drops out of the
  queue.
* **Drift check.** Before writing, every account the proposal touches is
  re-read. If any field the proposal was built from has changed, the write is
  refused and the proposal is marked failed.
* **SOP re-check.** A re-parent is refused at write time if the account has
  picked up revenue and AR since the proposal was built.
* **Partial failure.** If a CHOW create succeeds but the follow-up PATCH
  fails, the new account id is saved and Retry reuses it instead of creating a
  second account.
* **Empty scrape guard.** If the scraper returns zero locations, `sync.py`
  stops. Otherwise every Bellhaven account would be flagged as gone.

## Scheduling

Two options are included. Use one.

* `deploy/crontab.txt` runs `sync.py` at 6 AM local time on the reviewer's
  machine, with `flock` to stop overlapping runs. The pipeline and the review
  app share `state/sync.db` directly. This is the simplest setup.
* `.github/workflows/daily-sync.yml` runs at 11:00 UTC (6 AM Eastern), runs the
  tests first, then commits `state/sync.db` and the scrape output back to the
  repo so decisions persist between runs. The reviewer pulls before opening
  the app. It needs a `BELLHAVEN_TOKEN` repository secret
  (Settings, Secrets and variables, Actions). Without the secret the workflow
  still runs the tests and skips the CRM steps with a notice.

With the GitHub Actions option the decision store lives in the repo, so the
reviewer's decisions have to go back into it too, or the next scheduled run
will not know about local rejections:

```bash
git pull                      # get the latest queue
python review_app.py          # review, approve, reject
git add state/sync.db && git commit -m "review decisions" && git push
```

Approved items would not come back anyway, because the CRM no longer differs
from the website once they are written. Rejected items are the ones that need
the pushed store. For a single reviewer the cron option avoids this step
entirely, which is why it is listed first.

> [!NOTE]
> Either way the schedule only fills the queue. A person still approves every
> write.

## Judgment calls

> [!WARNING]
> These are flagged in the app with a "GUESS" caveat so the reviewer looks
> twice before approving.

* **Kettering.** Three CRM accounts share one address (under Harborview, under
  Cedar Trail, and with no parent), and none has revenue, contacts or a
  Bellhaven tie. The survivor is picked on match score.
* **Bellhaven at Union Square.** The CRM's "Union Square Senior Living" in New
  Albany is at a different street address under Juniper Point, so it is
  treated as a different facility and a new account is proposed.
* **Bellhaven of Sandusky.** The SOP says to create a new account under the new
  parent, but Millstone already has one at that address, so the old account is
  linked to it instead of creating a duplicate.
* **Accounts gone from the website with no successor** go to Needs Review, not
  Inactive.

## Assumptions and trade-offs

* The website is the source of truth for name, address, care type and parent.
  Phone is used only as a positive match signal. Area codes on the site often
  do not match the state, so a phone mismatch never rules a match out.
* Bellhaven Meadows of Findlay is linked only from the homepage, not from the
  directory. The scraper reads both and records where each link came from.
* The site lists Maplewood, OH with zip 44280. That is kept as published rather
  than corrected.
* The scoring weights were tuned by hand against this dataset. They are simple
  and readable, which matters more here than squeezing out the last edge case.
* The review app has no login. It binds to `127.0.0.1` and is meant to run on
  the reviewer's own machine.
* The GitHub Actions option stores state as a committed SQLite file. That is
  fine for one reviewer and a daily run, but not for a team.

## What I would do next

* Move the decision store to a shared database so several reviewers can work
  the queue and the scheduled job does not need to commit state.
* Add a bulk approve for high-confidence, low-risk fixes such as name or care
  type changes.
* Alert when the scrape count drops sharply or the site layout changes, rather
  than relying on the zero-location guard alone.
* Geocode addresses to catch matches the text normalisation misses.
* Send a daily summary of new proposals to the reviewer.
