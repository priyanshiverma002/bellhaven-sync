"""Match scraped Bellhaven locations to CRM accounts and propose fixes.

Pure logic: takes the scraped locations plus a CRM snapshot (accounts and
contacts) and returns

  * matches   - locations that line up with one CRM account and need nothing
  * proposals - changes a reviewer must approve before anything is written

Every proposal is one of these kinds:

  update     matched account that needs a fix (name, address, care type, and/or
             a direct re-parent to Bellhaven when the CHOW rule allows it)
  chow       matched account under the wrong parent that has revenue history
             AND outstanding AR: keep it untouched, create a new account under
             Bellhaven, point the old one at it with chow_current_account
  duplicate  a second live CRM account for the same facility: mark it
             Inactive with duplicate_of_account = survivor
  create     location on the website with no CRM account
  stale      account under the Bellhaven parent that is no longer on the site

Nothing in here talks to the network.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import re
from dataclasses import dataclass, field

BELLHAVEN_PARENT_NAME = "Bellhaven Senior Living (Parent Account)"

# Website care offering -> CRM care_type picklist value.
CARE_MAP = {
    "assisted living": "Assisted Living",
    "memory support": "Memory Care",
    "memory care": "Memory Care",
    "short-term rehabilitation & nursing": "Skilled Nursing",
    "short-term rehabilitation and nursing": "Skilled Nursing",
    "skilled nursing": "Skilled Nursing",
    "independent living": "Independent Living",
}

# --------------------------------------------------------------------------
# normalisation
# --------------------------------------------------------------------------
_SUFFIX = {
    "street": "st", "st": "st", "avenue": "ave", "av": "ave", "ave": "ave",
    "road": "rd", "rd": "rd", "drive": "dr", "dr": "dr", "boulevard": "blvd",
    "blvd": "blvd", "lane": "ln", "ln": "ln", "pike": "pike", "pk": "pike",
    "court": "ct", "ct": "ct", "place": "pl", "pl": "pl", "parkway": "pkwy",
    "pkwy": "pkwy", "highway": "hwy", "hwy": "hwy", "circle": "cir", "cir": "cir",
    "terrace": "ter", "ter": "ter", "way": "way", "trail": "trl", "trl": "trl",
    "saint": "st",
}
_DIR = {
    "north": "n", "south": "s", "east": "e", "west": "w", "northwest": "nw",
    "northeast": "ne", "southwest": "sw", "southeast": "se",
}


def norm_street(street: str) -> str:
    s = re.sub(r"[^\w\s]", " ", (street or "").lower())
    toks = [_DIR.get(t, _SUFFIX.get(t, t)) for t in s.split()]
    return " ".join(toks)


def street_number(street: str) -> str | None:
    m = re.match(r"\s*(\d+)\b", street or "")
    return m.group(1) if m else None


def is_po_box(street: str) -> bool:
    return bool(re.match(r"\s*p\.?\s*o\.?\s*box\b", (street or "").lower()))


_NAME_STOP = {"the", "of", "at", "and", "bellhaven", "senior", "living", "care",
              "center", "centre", "health", "healthcare", "nursing", "rehab",
              "rehabilitation", "a"}


def norm_name(name: str) -> str:
    s = (name or "").lower().replace("&", " and ")
    s = re.sub(r"[^\w\s]", " ", s)
    return " ".join(s.split())


def name_core(name: str) -> str:
    return " ".join(t for t in norm_name(name).split() if t not in _NAME_STOP)


def name_similarity(a: str, b: str) -> float:
    full = difflib.SequenceMatcher(None, norm_name(a), norm_name(b)).ratio()
    ca, cb = name_core(a), name_core(b)
    core = difflib.SequenceMatcher(None, ca, cb).ratio() if ca and cb else 0.0
    return max(full, core)


def digits(phone: str) -> str:
    return re.sub(r"\D", "", phone or "")[-10:]


def map_care(offerings: list[str]) -> list[str]:
    out = []
    for o in offerings or []:
        v = CARE_MAP.get(o.strip().lower())
        if v and v not in out:
            out.append(v)
    return out


# --------------------------------------------------------------------------
# data structures
# --------------------------------------------------------------------------
@dataclass
class Proposal:
    kind: str
    title: str
    summary: str
    actions: list[dict]
    evidence: dict
    confidence: str  # high | medium | low
    location_slug: str | None = None
    account_ids: list[str] = field(default_factory=list)
    caveats: list[str] = field(default_factory=list)

    @property
    def key(self) -> str:
        """Stable id: same intended change -> same key, so a decided proposal
        is never re-proposed, but a new change on the same account is."""
        core = []
        for a in self.actions:
            c = {k: v for k, v in a.items() if k not in ("before", "note")}
            if "fields" in c:  # notes carry the run date; keep them out of the key
                c["fields"] = {k: v for k, v in c["fields"].items() if k != "note"}
            core.append(c)
        raw = json.dumps([self.kind, core], sort_keys=True)
        return f"{self.kind}-" + hashlib.sha1(raw.encode()).hexdigest()[:12]

    def to_dict(self) -> dict:
        return {
            "key": self.key, "kind": self.kind, "title": self.title,
            "summary": self.summary, "actions": self.actions,
            "evidence": self.evidence, "confidence": self.confidence,
            "location_slug": self.location_slug, "account_ids": self.account_ids,
            "caveats": self.caveats,
        }


def _acct_view(a: dict, parents: dict) -> dict:
    return {
        "account_id": a["account_id"], "name": a["name"],
        "street": a.get("billing_street"), "city": a.get("billing_city"),
        "state": a.get("billing_state"), "zip": a.get("billing_zip"),
        "care_type": a.get("care_type"), "phone": a.get("phone"),
        "parent": parents.get(a.get("parent_id") or "", "(none)"),
        "status": a.get("status"),
        "lifetime_revenue": a.get("lifetime_revenue"),
        "outstanding_ar": a.get("outstanding_ar"),
    }


def _loc_view(l: dict) -> dict:
    return {
        "name": l["name"], "street": l["street"], "city": l["city"],
        "state": l["state"], "zip": l["zip"],
        "care_offerings": ", ".join(l.get("care_offerings") or []),
        "phone": l.get("phone"), "administrator": l.get("administrator"),
        "source_url": l.get("source_url"),
        "found_via": ", ".join(l.get("found_via") or []),
    }


def _cap(s: str) -> str:
    return s[:1].upper() + s[1:]


def chow_required(acct: dict) -> bool:
    """SOP: revenue history AND outstanding AR > 0 means billing needs the
    old account preserved, so we must not re-parent it."""
    return (acct.get("lifetime_revenue") or 0) > 0 and (acct.get("outstanding_ar") or 0) > 0


def is_live(a: dict) -> bool:
    """Accounts we treat as the current record for a facility. Inactive rows,
    rows already marked as duplicates and rows already handed over via CHOW
    are history and must not be matched or re-flagged."""
    return (
        a.get("status") != "Inactive"
        and not a.get("duplicate_of_account")
        and not a.get("chow_current_account")
        and bool(a.get("billing_street") or a.get("billing_city"))
    )


# --------------------------------------------------------------------------
# scoring
# --------------------------------------------------------------------------
def score(loc: dict, acct: dict, admin_accounts: set[str]) -> tuple[int, list[str]]:
    pts, why = 0, []
    same_state = (acct.get("billing_state") or "").upper() == loc["state"].upper()
    same_city = (acct.get("billing_city") or "").lower() == loc["city"].lower()
    num_l, num_a = street_number(loc["street"]), street_number(acct.get("billing_street"))
    if same_state and norm_street(loc["street"]) == norm_street(acct.get("billing_street")):
        pts += 50; why.append("street address matches after normalising")
    elif same_state and same_city and num_l and num_l == num_a:
        pts += 30; why.append("same street number in same city")
    if same_city and same_state:
        pts += 10; why.append("same city/state")
    if (acct.get("billing_zip") or "") == loc["zip"]:
        pts += 10; why.append("same zip")
    if loc.get("phone") and digits(loc["phone"]) == digits(acct.get("phone")):
        pts += 15; why.append("same phone number")
    if acct["account_id"] in admin_accounts:
        pts += 25; why.append(f"site administrator {loc.get('administrator')} is a contact on this account")
    sim = name_similarity(loc["name"], acct["name"])
    if sim >= 0.6:
        pts += int(20 * sim); why.append(f"name similarity {sim:.2f}")
    return pts, why


def _strong(why: list[str]) -> bool:
    """A candidate must be tied to the location by something physical or by
    a person, never by name alone (several unrelated 'Amberly Manor's exist)."""
    return any(
        w.startswith(("street address", "same street number", "same phone", "site administrator"))
        for w in why
    )


MATCH_THRESHOLD = 50


# --------------------------------------------------------------------------
# main entry point
# --------------------------------------------------------------------------
def build(locations: list[dict], accounts: list[dict], contacts: list[dict],
          run_date: str) -> tuple[list[dict], list[Proposal]]:
    by_id = {a["account_id"]: a for a in accounts}
    parents = {a["account_id"]: a["name"] for a in accounts if "(Parent Account)" in a["name"]}
    bh = next((i for i, n in parents.items() if n == BELLHAVEN_PARENT_NAME), None)
    if not bh:
        raise ValueError("Bellhaven parent account not found in CRM")

    live = [a for a in accounts if is_live(a) and a["account_id"] not in parents]
    contacts_by_acct: dict[str, list[dict]] = {}
    for c in contacts:
        if c.get("is_active", True):
            contacts_by_acct.setdefault(c["account_id"], []).append(c)

    tag = f"[bellhaven-sync {run_date}]"
    matches: list[dict] = []
    proposals: list[Proposal] = []
    claimed: set[str] = set()

    for loc in locations:
        admin = (loc.get("administrator") or "").strip().lower()
        admin_accts = {
            aid for aid, cs in contacts_by_acct.items()
            if admin and any(c["name"].strip().lower() == admin for c in cs)
        }
        scored = []
        for a in live:
            pts, why = score(loc, a, admin_accts)
            if pts >= MATCH_THRESHOLD and _strong(why):
                scored.append((pts, why, a))
        scored.sort(key=lambda t: -t[0])

        if not scored:
            proposals.append(_create(loc, bh, accounts, live, parents, tag))
            continue

        # Survivor: the record billing and sales actually use. Prefer revenue
        # history, then the account the site administrator is attached to,
        # then any contacts, then already under Bellhaven, then match score.
        def rank(t):
            pts, why, a = t
            return (
                (a.get("lifetime_revenue") or 0) > 0,
                a["account_id"] in admin_accts,
                len(contacts_by_acct.get(a["account_id"], [])),
                a.get("parent_id") == bh,
                pts,
            )
        cluster = sorted(scored, key=rank, reverse=True)
        s_pts, s_why, survivor = cluster[0]
        claimed.update(a["account_id"] for _, _, a in cluster)

        survivor_guess = len(cluster) > 1 and rank(cluster[0])[:4] == rank(cluster[1])[:4]
        fix = _fix_for_match(loc, survivor, s_pts, s_why, bh, parents, tag, run_date)
        if fix:
            if survivor_guess:
                fix.caveats.append(
                    "GUESS: several CRM accounts tie for this facility with no revenue, "
                    "contacts or parent to break the tie; survivor picked by match score."
                )
            proposals.append(fix)
        else:
            matches.append({
                "location": _loc_view(loc), "account": _acct_view(survivor, parents),
                "score": s_pts, "why": s_why,
            })

        for pts, why, dup in cluster[1:]:
            proposals.append(_duplicate(loc, dup, survivor, pts, why, bh, parents, tag, survivor_guess))

    # Accounts under the Bellhaven parent that no location claimed.
    for a in live:
        if a.get("parent_id") != bh or a["account_id"] in claimed:
            continue
        proposals.append(_stale(a, live, parents, tag))

    return matches, proposals


# --------------------------------------------------------------------------
# proposal builders
# --------------------------------------------------------------------------
def _site_fields(loc: dict, bh: str) -> dict:
    care = map_care(loc.get("care_offerings"))
    return {
        "name": loc["name"], "parent_id": bh,
        "billing_street": loc["street"], "billing_city": loc["city"],
        "billing_state": loc["state"], "billing_zip": loc["zip"],
        "care_type": care[0] if care else "", "phone": loc.get("phone") or "",
        "status": "Active",
    }


def _fix_for_match(loc, acct, pts, why, bh, parents, tag, run_date) -> Proposal | None:
    changes: dict = {}
    reasons: list[str] = []

    if acct["name"].strip() != loc["name"].strip():
        changes["name"] = loc["name"]
        reasons.append(f"name on website is \"{loc['name']}\"")

    addr_differs = (
        is_po_box(acct.get("billing_street"))
        or norm_street(acct.get("billing_street")) != norm_street(loc["street"])
        or (acct.get("billing_city") or "").lower() != loc["city"].lower()
        or (acct.get("billing_state") or "").upper() != loc["state"].upper()
        or (acct.get("billing_zip") or "") != loc["zip"]
    )
    if addr_differs:
        for f, v in (("billing_street", loc["street"]), ("billing_city", loc["city"]),
                     ("billing_state", loc["state"]), ("billing_zip", loc["zip"])):
            if (acct.get(f) or "") != v:
                changes[f] = v
        reasons.append("address on website differs (not just abbreviations)")

    care = map_care(loc.get("care_offerings"))
    if care and acct.get("care_type") not in care:
        changes["care_type"] = care[0]
        reasons.append(f"website lists {', '.join(loc.get('care_offerings'))}")

    wrong_parent = acct.get("parent_id") != bh
    if not changes and not wrong_parent:
        return None

    evidence = {
        "website": _loc_view(loc), "crm": _acct_view(acct, parents),
        "match_score": pts, "match_signals": why,
    }
    conf = "high" if pts >= 85 else "medium" if pts >= 65 else "low"

    if wrong_parent and chow_required(acct):
        new_fields = _site_fields(loc, bh)
        new_fields["note"] = (
            f"{tag} Created for change of ownership. Previous account "
            f"{acct['account_id']} ({acct['name']}, parent {parents.get(acct.get('parent_id') or '', 'none')}) "
            f"kept unchanged for billing (revenue {acct.get('lifetime_revenue')}, AR {acct.get('outstanding_ar')})."
        )
        return Proposal(
            kind="chow",
            title=f"CHOW: {loc['name']}",
            summary=(
                f"{acct['name']} is under {parents.get(acct.get('parent_id') or '', 'no parent')} but the "
                f"Bellhaven website lists it. It has revenue ${acct.get('lifetime_revenue'):,} and open AR "
                f"${acct.get('outstanding_ar'):,}, so per the CHOW SOP the old account stays exactly as it "
                f"is. A new account is created under Bellhaven and the old one points to it."
            ),
            actions=[
                {"op": "create", "ref": "new", "fields": new_fields},
                {"op": "patch", "account_id": acct["account_id"],
                 "before": {"parent_id": acct.get("parent_id"), "chow_current_account": acct.get("chow_current_account") or ""},
                 "fields": {"chow_current_account": "$new"}},
            ],
            evidence={**evidence, "sop": "lifetime_revenue > 0 AND outstanding_ar > 0 -> preserve old account, create new, link via chow_current_account"},
            confidence=conf, location_slug=loc["slug"], account_ids=[acct["account_id"]],
        )

    if wrong_parent:
        changes["parent_id"] = bh
        old = parents.get(acct.get("parent_id") or "", "no parent")
        reasons.append(
            f"parent is {old}; website shows it is a Bellhaven community. CHOW rule does not apply "
            f"(revenue {acct.get('lifetime_revenue')}, AR {acct.get('outstanding_ar')}), so re-parent directly"
        )

    note = f"{tag} Updated from Bellhaven website: {'; '.join(reasons)}."
    before = {k: acct.get(k) for k in changes}
    title_bits = []
    if "name" in changes: title_bits.append("rename")
    if "parent_id" in changes: title_bits.append("re-parent")
    if any(k.startswith("billing_") for k in changes): title_bits.append("address")
    if "care_type" in changes: title_bits.append("care type")
    return Proposal(
        kind="update",
        title=f"Fix {', '.join(title_bits)}: {loc['name']}",
        summary=f"Matched {acct['name']} ({acct['account_id']}). " + _cap("; ".join(reasons)) + ".",
        actions=[{"op": "patch", "account_id": acct["account_id"], "before": before,
                  "fields": changes, "note": note}],
        evidence=evidence, confidence=conf, location_slug=loc["slug"],
        account_ids=[acct["account_id"]],
    )


def _duplicate(loc, dup, survivor, pts, why, bh, parents, tag, survivor_guess) -> Proposal:
    evidence = {
        "website": _loc_view(loc), "crm": _acct_view(dup, parents),
        "survivor": _acct_view(survivor, parents),
        "match_score": pts, "match_signals": why,
    }
    caveats = []
    if survivor_guess:
        caveats.append("GUESS: survivor choice was a tie-break on match score; check the survivor before approving.")
    # A losing copy under another operator that still carries billing history
    # is really an ownership-history record: link it via CHOW instead of
    # killing it, so billing keeps it intact.
    if dup.get("parent_id") not in (bh, None, "") and chow_required(dup):
        return Proposal(
            kind="chow",
            title=f"CHOW link: {dup['name']} -> {survivor['name']}",
            summary=(f"{dup['name']} sits at the same address as {survivor['name']} under "
                     f"{parents.get(dup['parent_id'], '?')} and has revenue and open AR, so it is preserved "
                     f"and linked to the current account instead of being marked duplicate."),
            actions=[{"op": "patch", "account_id": dup["account_id"],
                      "before": {"chow_current_account": dup.get("chow_current_account") or ""},
                      "fields": {"chow_current_account": survivor["account_id"]}}],
            evidence=evidence, confidence="medium", location_slug=loc["slug"],
            account_ids=[dup["account_id"], survivor["account_id"]], caveats=caveats,
        )
    note = (f"{tag} Duplicate of {survivor['account_id']} ({survivor['name']}): same facility as "
            f"Bellhaven website location \"{loc['name']}\" ({'; '.join(why)}).")
    return Proposal(
        kind="duplicate",
        title=f"Duplicate: {dup['name']} -> {survivor['name']}",
        summary=(f"{dup['name']} ({dup['account_id']}, parent {parents.get(dup.get('parent_id') or '', 'none')}) "
                 f"is a second record for {loc['name']}. Mark it Inactive and point duplicate_of_account at "
                 f"{survivor['account_id']}."),
        actions=[{"op": "patch", "account_id": dup["account_id"],
                  "before": {"status": dup.get("status"), "duplicate_of_account": dup.get("duplicate_of_account") or ""},
                  "fields": {"status": "Inactive", "duplicate_of_account": survivor["account_id"]},
                  "note": note}],
        evidence=evidence, confidence="high" if pts >= 70 else "medium",
        location_slug=loc["slug"], account_ids=[dup["account_id"], survivor["account_id"]],
        caveats=caveats,
    )


def _create(loc, bh, accounts, live, parents, tag) -> Proposal:
    # Near misses: shown so the reviewer can see why we did not match them.
    near = []
    for a in accounts:
        if "(Parent Account)" in a["name"]:
            continue
        sim = name_similarity(loc["name"], a["name"])
        same_city = (a.get("billing_city") or "").lower() == loc["city"].lower() and \
            (a.get("billing_state") or "").upper() == loc["state"].upper()
        if sim >= 0.75 or same_city:
            v = _acct_view(a, parents)
            v["why_not"] = (
                "different address" if same_city else "similar name but different city/state"
            )
            near.append(v)
    fields = _site_fields(loc, bh)
    fields["note"] = f"{tag} Created from Bellhaven website listing {loc.get('source_url')}."
    caveats = []
    if any(n["why_not"] == "different address" for n in near):
        caveats.append(
            "GUESS: an account exists in the same city under a different address/parent; "
            "treated as a different facility."
        )
    if "homepage" in (loc.get("found_via") or []) and "directory" not in (loc.get("found_via") or []):
        caveats.append("Location is linked from the homepage but missing from the site directory.")
    return Proposal(
        kind="create",
        title=f"Create: {loc['name']}",
        summary=f"No CRM account matches {loc['name']} at {loc['street']}, {loc['city']} {loc['state']}. "
                f"Create it under Bellhaven.",
        actions=[{"op": "create", "ref": "new", "fields": fields}],
        evidence={"website": _loc_view(loc), "near_misses": near},
        confidence="high" if not caveats else "medium",
        location_slug=loc["slug"], caveats=caveats,
    )


def _stale(a, live, parents, tag) -> Proposal:
    # Is another operator's account already sitting at this address? Then the
    # facility changed hands and that account is where it lives now.
    successor = next(
        (o for o in live
         if o["account_id"] != a["account_id"] and o.get("parent_id") != a.get("parent_id")
         and norm_street(o.get("billing_street")) == norm_street(a.get("billing_street"))
         and (o.get("billing_state") or "") == (a.get("billing_state") or "")),
        None,
    )
    evidence = {"crm": _acct_view(a, parents), "website": "not listed on the Bellhaven website"}
    if successor:
        evidence["successor"] = _acct_view(successor, parents)
        if chow_required(a):
            return Proposal(
                kind="chow",
                title=f"CHOW link: {a['name']} -> {successor['name']}",
                summary=(f"{a['name']} is no longer on the Bellhaven website, and {successor['name']} "
                         f"({parents.get(successor.get('parent_id') or '', 'no parent')}) is at the same address. "
                         f"It has revenue ${a.get('lifetime_revenue'):,} and open AR ${a.get('outstanding_ar'):,}, "
                         f"so per the CHOW SOP it stays as is and chow_current_account points to the existing "
                         f"successor account (no new account needed)."),
                actions=[{"op": "patch", "account_id": a["account_id"],
                          "before": {"parent_id": a.get("parent_id"), "chow_current_account": ""},
                          "fields": {"chow_current_account": successor["account_id"]}}],
                evidence=evidence, confidence="medium", account_ids=[a["account_id"], successor["account_id"]],
                caveats=["GUESS: the SOP says create a new account under the new parent, but one already exists "
                         "at this address, so we link to it instead of creating a duplicate."],
            )
        note = (f"{tag} No longer on Bellhaven website; facility now recorded as {successor['account_id']} "
                f"({successor['name']}) at the same address.")
        return Proposal(
            kind="duplicate",
            title=f"Sold: {a['name']} -> {successor['name']}",
            summary=(f"{a['name']} is no longer on the Bellhaven website and {successor['name']} is at the same "
                     f"address under another parent. No billing history to preserve, so mark it Inactive as a "
                     f"duplicate of the current record."),
            actions=[{"op": "patch", "account_id": a["account_id"],
                      "before": {"status": a.get("status"), "duplicate_of_account": ""},
                      "fields": {"status": "Inactive", "duplicate_of_account": successor["account_id"]},
                      "note": note}],
            evidence=evidence, confidence="medium", account_ids=[a["account_id"], successor["account_id"]],
        )
    note = (f"{tag} Not listed on the Bellhaven website; ownership unknown. Flagged for sales ops to "
            f"confirm new operator or closure.")
    return Proposal(
        kind="stale",
        title=f"Not on website: {a['name']}",
        summary=(f"{a['name']} is under the Bellhaven parent but not on the Bellhaven website, and no other "
                 f"account exists at its address. Set status Needs Review with a note; parent left as is "
                 f"until the new owner is known."),
        actions=[{"op": "patch", "account_id": a["account_id"], "before": {"status": a.get("status")},
                  "fields": {"status": "Needs Review"}, "note": note}],
        evidence=evidence, confidence="medium", account_ids=[a["account_id"]],
        caveats=["GUESS: chose Needs Review over Inactive because we cannot tell a sale from a closure."],
    )
