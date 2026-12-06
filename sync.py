"""Daily pipeline: scrape -> pull CRM -> match -> queue proposals.

Never writes to the CRM. Writes only happen from the review app after a
reviewer approves a proposal.

Usage:
    BELLHAVEN_TOKEN=... python sync.py               # scrape fresh, then match
    BELLHAVEN_TOKEN=... python sync.py --no-scrape   # reuse data/locations.json
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from datetime import date
from pathlib import Path

import matcher
from crm_client import CRM
from store import Store

ROOT = Path(__file__).parent
log = logging.getLogger("sync")


def load_locations(scrape: bool) -> list[dict]:
    if scrape:
        import scraper
        locs = scraper.scrape()
        if not locs:
            raise SystemExit("scraper returned zero locations; refusing to continue (would flag every account as stale)")
        scraper.write_outputs(locs, ROOT / "data")
    return json.loads((ROOT / "data" / "locations.json").read_text())["locations"]


def run(scrape: bool = True, crm: CRM | None = None, store: Store | None = None) -> dict:
    crm = crm or CRM()
    store = store or Store()
    locations = load_locations(scrape)
    accounts, contacts = crm.accounts(), crm.contacts()
    matches, proposals = matcher.build(locations, accounts, contacts, date.today().isoformat())
    counts = store.sync_proposals([p.to_dict() for p in proposals])
    summary = {
        "locations": len(locations), "accounts": len(accounts),
        "confident_matches": len(matches), "proposals": len(proposals),
        "queue": counts, "matches": matches,
        "parent_names": {a["account_id"]: a["name"] for a in accounts if "(Parent Account)" in a["name"]},
    }
    store.log_run(summary)
    return summary


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Bellhaven CRM sync pipeline")
    ap.add_argument("--no-scrape", action="store_true", help="reuse data/locations.json")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    s = run(scrape=not args.no_scrape)
    log.info("%d locations, %d CRM accounts: %d confident matches, %d proposals",
             s["locations"], s["accounts"], s["confident_matches"], s["proposals"])
    log.info("queue: %s", s["queue"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
