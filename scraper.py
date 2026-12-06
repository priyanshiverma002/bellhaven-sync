"""Scrape every Bellhaven Senior Living community from the public website.

Output: one record per community with name, street, city, state, zip and care
offerings, plus the extras the detail page shows (phone, administrator) and
where we found the link. Matching to the CRM happens in a later step.

Usage:
    python scraper.py                      # writes data/locations.json and .csv
    python scraper.py --out-dir somewhere/
"""

from __future__ import annotations

import argparse
import csv
import json
import logging
import re
import sys
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

BASE_URL = "https://analyst-assessment-production.up.railway.app"
DIRECTORY_PATH = "/communities"
DETAIL_PREFIX = "/communities/"
MAX_DIRECTORY_PAGES = 50  # safety stop if the pager ever loops

log = logging.getLogger("scraper")

# "Findlay, OH 45840" or "Findlay, OH 45840-1234"
CITY_STATE_ZIP = re.compile(
    r"^\s*(?P<city>.+?)\s*,\s*(?P<state>[A-Za-z]{2})\.?\s+(?P<zip>\d{5})(?:-\d{4})?\s*$"
)


@dataclass
class Location:
    slug: str
    name: str
    street: str
    city: str
    state: str
    zip: str
    care_offerings: list[str]
    phone: str | None = None
    administrator: str | None = None
    source_url: str = ""
    # Where the link was found: "directory", "homepage" or both. A community
    # linked only from the homepage is live on the site but missing from the
    # directory, which is worth knowing when we compare against the CRM.
    found_via: list[str] = field(default_factory=list)
    # Card text from the directory, kept so we can flag disagreements with
    # the detail page.
    directory_city_state: str | None = None
    warnings: list[str] = field(default_factory=list)


class Fetcher:
    def __init__(self, base_url: str = BASE_URL, retries: int = 3, delay: float = 0.2):
        self.base_url = base_url
        self.retries = retries
        self.delay = delay
        self.session = requests.Session()
        self.session.headers["User-Agent"] = "bellhaven-sync/1.0"

    def get(self, path_or_url: str) -> str:
        url = urljoin(self.base_url, path_or_url)
        last_err: Exception | None = None
        for attempt in range(1, self.retries + 1):
            try:
                resp = self.session.get(url, timeout=20)
                if resp.status_code == 200:
                    time.sleep(self.delay)  # be polite
                    return resp.text
                # 4xx other than 429 will not fix itself on retry
                if 400 <= resp.status_code < 500 and resp.status_code != 429:
                    resp.raise_for_status()
                last_err = requests.HTTPError(f"{resp.status_code} for {url}")
            except requests.RequestException as err:
                last_err = err
                if isinstance(err, requests.HTTPError) and err.response is not None \
                        and 400 <= err.response.status_code < 500 \
                        and err.response.status_code != 429:
                    raise
            backoff = 2 ** attempt
            log.warning("fetch failed (%s), retry %d/%d in %ss", last_err, attempt, self.retries, backoff)
            time.sleep(backoff)
        raise RuntimeError(f"giving up on {url}: {last_err}")


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


def _slug_from_href(href: str) -> str | None:
    path = urlparse(href).path.rstrip("/")
    if not path.startswith(DETAIL_PREFIX):
        return None
    slug = path[len(DETAIL_PREFIX):]
    return slug or None


def crawl_directory(fetcher: Fetcher) -> dict[str, dict]:
    """Walk the paginated directory by following 'Next' links.

    Returns {slug: {"name": ..., "city_state": ..., "badges": [...]}}.
    Following the pager (instead of trusting 'Page 1 of 3') means a page
    count change on the site does not silently drop locations.
    """
    cards: dict[str, dict] = {}
    seen_pages: set[str] = set()
    next_path: str | None = DIRECTORY_PATH
    claimed_total: int | None = None

    while next_path and len(seen_pages) < MAX_DIRECTORY_PAGES:
        if next_path in seen_pages:
            break
        seen_pages.add(next_path)
        soup = BeautifulSoup(fetcher.get(next_path), "html.parser")

        m = re.search(r"(\d+)\s+communities listed", soup.get_text(" "))
        if m:
            claimed_total = int(m.group(1))

        for card in soup.select(".card"):
            link = card.select_one("h3 a[href]")
            if not link:
                continue
            slug = _slug_from_href(link["href"])
            if not slug:
                continue
            city_el = card.select_one(".city")
            cards.setdefault(slug, {
                "name": _clean(link.get_text()),
                "city_state": _clean(city_el.get_text()) if city_el else None,
                "badges": [_clean(b.get_text()) for b in card.select(".badge")],
            })

        nxt = None
        for a in soup.select(".pager a[href]"):
            if "next" in a.get_text().lower():
                nxt = a["href"]
        next_path = nxt

    log.info("directory: %d pages, %d unique communities (site says %s)",
             len(seen_pages), len(cards), claimed_total)
    if claimed_total is not None and claimed_total != len(cards):
        log.warning("directory count mismatch: site says %d, found %d", claimed_total, len(cards))
    return cards


def crawl_homepage_links(fetcher: Fetcher) -> set[str]:
    """Community links anywhere on the homepage (e.g. 'new this year' notices)."""
    soup = BeautifulSoup(fetcher.get("/"), "html.parser")
    slugs = set()
    for a in soup.select("a[href]"):
        slug = _slug_from_href(a["href"])
        if slug:
            slugs.add(slug)
    return slugs


def parse_detail(html: str, slug: str, url: str) -> Location:
    soup = BeautifulSoup(html, "html.parser")
    warnings: list[str] = []

    h1 = soup.select_one(".wrap h1") or soup.select_one("h1")
    name = _clean(h1.get_text()) if h1 else ""
    if not name:
        warnings.append("no name on detail page")

    # Map <dt> label -> <dd> element
    fields: dict[str, object] = {}
    for dt in soup.select("dl.detail dt"):
        dd = dt.find_next_sibling("dd")
        if dd is not None:
            fields[_clean(dt.get_text()).lower()] = dd

    street = city = state = zip_code = ""
    addr_dd = fields.get("address")
    if addr_dd is not None:
        # Lines are separated by <br>; the last one is "City, ST ZIP" and
        # everything above it is street (may include a suite line).
        lines = [_clean(s) for s in addr_dd.get_text("\n").split("\n")]
        lines = [s for s in lines if s]
        parsed = False
        if lines:
            m = CITY_STATE_ZIP.match(lines[-1])
            # A comma inside the "city" means a one-line address; let the
            # fallback below split street from city.
            if m and "," not in m.group("city"):
                city, state, zip_code = m.group("city"), m.group("state").upper(), m.group("zip")
                street = ", ".join(lines[:-1])
                parsed = True
        if not parsed:
            # Fallback: single-line address "123 Main St, Town, OH 12345"
            joined = ", ".join(lines)
            m = re.match(r"^(?P<street>.+?),\s*(?P<rest>[^,]+,\s*[A-Za-z]{2}\.?\s+\d{5}(?:-\d{4})?)\s*$", joined)
            if m and (m2 := CITY_STATE_ZIP.match(m.group("rest"))):
                street = m.group("street")
                city, state, zip_code = m2.group("city"), m2.group("state").upper(), m2.group("zip")
            else:
                street = joined
                warnings.append(f"could not parse city/state/zip from address: {joined!r}")
        if not street:
            warnings.append("no street line in address")
    else:
        warnings.append("no address on detail page")

    care: list[str] = []
    care_dd = fields.get("care offerings")
    if care_dd is not None:
        badges = care_dd.select(".badge")
        if badges:
            care = [_clean(b.get_text()) for b in badges]
        else:
            care = [c for c in (_clean(x) for x in re.split(r"[,;\n]", care_dd.get_text("\n"))) if c]
    if not care:
        warnings.append("no care offerings listed")

    def text_of(key: str) -> str | None:
        el = fields.get(key)
        return _clean(el.get_text()) or None if el is not None else None

    return Location(
        slug=slug, name=name, street=street, city=city, state=state, zip=zip_code,
        care_offerings=care, phone=text_of("phone"), administrator=text_of("administrator"),
        source_url=url, warnings=warnings,
    )


def scrape(fetcher: Fetcher | None = None) -> list[Location]:
    fetcher = fetcher or Fetcher()
    directory = crawl_directory(fetcher)
    homepage = crawl_homepage_links(fetcher)

    slugs = list(directory) + sorted(s for s in homepage if s not in directory)
    extra = [s for s in homepage if s not in directory]
    if extra:
        log.warning("linked from homepage but missing from directory: %s", extra)

    locations: list[Location] = []
    for slug in slugs:
        url = urljoin(BASE_URL, DETAIL_PREFIX + slug)
        try:
            loc = parse_detail(fetcher.get(url), slug, url)
        except Exception as err:  # keep going; one bad page should not kill the run
            log.error("failed to scrape %s: %s", url, err)
            continue

        loc.found_via = [v for v, ok in (("directory", slug in directory), ("homepage", slug in homepage)) if ok]
        card = directory.get(slug)
        if card:
            loc.directory_city_state = card["city_state"]
            expected = f"{loc.city}, {loc.state}"
            if card["city_state"] and card["city_state"].lower() != expected.lower():
                loc.warnings.append(f"directory card says {card['city_state']!r}, detail page says {expected!r}")
            if card["name"] and card["name"] != loc.name:
                loc.warnings.append(f"directory card name {card['name']!r} differs from detail page")
            if sorted(card["badges"]) != sorted(loc.care_offerings):
                loc.warnings.append(f"directory badges {card['badges']} differ from detail page {loc.care_offerings}")
        if "directory" not in loc.found_via:
            loc.warnings.append("not listed in the community directory (found via homepage only)")
        locations.append(loc)

    return locations


def write_outputs(locations: list[Location], out_dir: Path) -> tuple[Path, Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    json_path = out_dir / "locations.json"
    csv_path = out_dir / "locations.csv"

    payload = {
        "scraped_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "source": BASE_URL,
        "count": len(locations),
        "locations": [asdict(l) for l in locations],
    }
    json_path.write_text(json.dumps(payload, indent=2) + "\n")

    cols = ["slug", "name", "street", "city", "state", "zip", "care_offerings",
            "phone", "administrator", "found_via", "source_url", "warnings"]
    with csv_path.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        for l in locations:
            row = asdict(l)
            w.writerow({c: "; ".join(row[c]) if isinstance(row[c], list) else row[c] for c in cols})
    return json_path, csv_path


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--out-dir", default=str(Path(__file__).parent / "data"))
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(levelname)s %(name)s: %(message)s")

    locations = scrape()
    if not locations:
        log.error("scraped zero locations; refusing to write empty output")
        return 1
    json_path, csv_path = write_outputs(locations, Path(args.out_dir))
    flagged = [l for l in locations if l.warnings]
    log.info("wrote %d locations to %s and %s (%d with warnings)",
             len(locations), json_path, csv_path, len(flagged))
    for l in flagged:
        for w in l.warnings:
            log.info("  %s: %s", l.slug, w)
    return 0


if __name__ == "__main__":
    sys.exit(main())
