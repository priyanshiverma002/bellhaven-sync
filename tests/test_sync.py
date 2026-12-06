"""Matching, decision-store and write-back tests against an in-memory CRM
built from a snapshot of the sandbox (tests/fixtures). Nothing here calls the
real API."""

import copy
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import matcher  # noqa: E402
import sync  # noqa: E402
from apply import Drift, apply_proposal  # noqa: E402
from crm_client import CRMError  # noqa: E402
from store import Store  # noqa: E402

FIX = ROOT / "tests" / "fixtures"
SNAP = json.loads((FIX / "crm_snapshot.json").read_text())
LOCS = json.loads((FIX / "locations.json").read_text())["locations"]
BH = "0015QAPLGS3FVYEEEM"


class FakeCRM:
    def __init__(self):
        self.acc = {a["account_id"]: copy.deepcopy(a) for a in SNAP["accounts"]}
        self.contacts_ = copy.deepcopy(SNAP["contacts"])
        self.writes = []
        self.n = 0

    def accounts(self): return [copy.deepcopy(a) for a in self.acc.values()]
    def contacts(self): return copy.deepcopy(self.contacts_)
    def get_account(self, i): return copy.deepcopy(self.acc[i])

    def update_account(self, i, fields):
        self.writes.append(("patch", i, fields))
        self.acc[i].update(fields)
        return self.acc[i]

    def create_account(self, fields):
        self.n += 1
        i = f"001NEW{self.n:012d}"
        row = {k: "" for k in SNAP["accounts"][0]}
        row.update(lifetime_revenue=0, outstanding_ar=0, **fields, account_id=i)
        self.acc[i] = row
        self.writes.append(("create", i, fields))
        return row

    def browser_url(self, i=None): return "#"


def build(crm=None):
    crm = crm or FakeCRM()
    return matcher.build(LOCS, crm.accounts(), crm.contacts(), "2026-12-04")


def by_title(props, needle):
    hits = [p for p in props if needle in p.title]
    assert hits, needle
    return hits


# --- normalisation ---------------------------------------------------------
@pytest.mark.parametrize("a,b", [
    ("4850 NW Sylvania Ave", "4850 Northwest Sylvania Avenue"),
    ("3313 Wilmington Pike", "3313 Wilmington Pk"),
    ("199 Barks Rd W", "199 Barks Road West"),
    ("1125 Logan Blvd", "1125 Logan Boulevard"),
])
def test_street_normalisation(a, b):
    assert matcher.norm_street(a) == matcher.norm_street(b)


def test_care_mapping():
    assert matcher.map_care(["Short-Term Rehabilitation & Nursing"]) == ["Skilled Nursing"]
    assert matcher.map_care(["Assisted Living", "Memory Support"]) == ["Assisted Living", "Memory Care"]


# --- the four cases ----------------------------------------------------------
def test_every_location_is_accounted_for():
    matches, props = build()
    matched = {m["location"]["name"] for m in matches}
    proposed = {p.location_slug for p in props if p.kind in ("update", "chow", "create")}
    for l in LOCS:
        assert l["name"] in matched or l["slug"] in proposed, l["name"]


def test_confident_match_needs_nothing():
    matches, props = build()
    names = {m["location"]["name"] for m in matches}
    assert "Bellhaven of Maplewood" in names
    # Street-suffix differences alone are not a fix.
    assert "Bellhaven Woods of Toledo" in names


def test_missing_locations_are_created_not_matched_by_name():
    _, props = build()
    creates = {p.title for p in props if p.kind == "create"}
    assert "Create: Amberly Manor" in creates  # the CRM Amberly Manor is in Colorado
    assert "Create: Bellhaven of Batavia" in creates
    p = by_title(props, "Create: Amberly Manor")[0]
    assert p.actions[0]["fields"]["parent_id"] == BH


def test_stale_accounts_flagged():
    _, props = build()
    stale = {p.title for p in props if p.kind == "stale"}
    assert "Not on website: Bellhaven of Coldwater" in stale


# --- CHOW SOP ----------------------------------------------------------------
def test_chow_when_revenue_and_ar():
    _, props = build()
    p = by_title(props, "CHOW: Bellhaven of Tiffin")[0]
    assert [a["op"] for a in p.actions] == ["create", "patch"]
    old_patch = p.actions[1]
    assert old_patch["fields"] == {"chow_current_account": "$new"}  # nothing else changes on the old row
    assert p.actions[0]["fields"]["parent_id"] == BH


def test_direct_reparent_when_no_ar():
    _, props = build()
    p = by_title(props, "Bellhaven Crossings of Lima")[0]  # revenue 47k, AR 0
    assert p.kind == "update"
    assert p.actions[0]["fields"]["parent_id"] == BH


def test_never_reparent_an_account_with_revenue_and_ar():
    _, props = build()
    accts = {a["account_id"]: a for a in SNAP["accounts"]}
    for p in props:
        for a in p.actions:
            if a["op"] == "patch" and "parent_id" in a["fields"]:
                assert not matcher.chow_required(accts[a["account_id"]]), p.title


# --- duplicates -------------------------------------------------------------
def test_duplicates_point_at_survivor_and_go_inactive():
    _, props = build()
    p = by_title(props, "Duplicate: Bellhaven of Owosso")[0]
    f = p.actions[0]["fields"]
    assert f["status"] == "Inactive"
    assert f["duplicate_of_account"] == "001EGU7BMJ942ZTRE6"  # the one with the site administrator
    assert p.actions[0]["account_id"] == "001QU150PM4Z15UA71"


# --- write-back and re-runs ---------------------------------------------------
def test_full_cycle_rerun_never_reproposes(tmp_path, monkeypatch):
    monkeypatch.setattr(sync, "load_locations", lambda scrape: LOCS)
    crm, store = FakeCRM(), Store(tmp_path / "s.db")
    first = sync.run(scrape=False, crm=crm, store=store)
    assert first["queue"]["new"] == first["proposals"] > 0

    pending = store.list("pending")
    approve, reject = pending[:-1], pending[-1]
    for p in approve:
        res = apply_proposal(crm, p["payload"])
        store.decide(p["key"], "applied", "", res)
    store.decide(reject["key"], "rejected", "test")

    second = sync.run(scrape=False, crm=crm, store=store)
    assert second["queue"]["new"] == 0, [p["title"] for p in store.list("pending")]
    assert store.list("pending") == []
    # the rejected item is still produced but stays rejected
    assert store.get(reject["key"])["status"] == "rejected"


def test_rejected_items_never_write(tmp_path, monkeypatch):
    monkeypatch.setattr(sync, "load_locations", lambda scrape: LOCS)
    crm, store = FakeCRM(), Store(tmp_path / "s.db")
    sync.run(scrape=False, crm=crm, store=store)
    for p in store.list("pending"):
        store.decide(p["key"], "rejected")
    sync.run(scrape=False, crm=crm, store=store)
    assert crm.writes == []


def test_chow_apply_links_old_to_new_and_leaves_old_untouched():
    crm = FakeCRM()
    _, props = build(crm)
    p = by_title(props, "CHOW: Bellhaven of Tiffin")[0]
    before = copy.deepcopy(crm.acc["001U6RW32TY0WSXZZB"])
    res = apply_proposal(crm, p.to_dict())
    new_id = res["writes"][0]["account_id"]
    after = crm.acc["001U6RW32TY0WSXZZB"]
    assert after["chow_current_account"] == new_id
    assert {k: v for k, v in after.items() if k != "chow_current_account"} == \
           {k: v for k, v in before.items() if k != "chow_current_account"}
    assert crm.acc[new_id]["parent_id"] == BH


def test_apply_refuses_when_crm_drifted():
    crm = FakeCRM()
    _, props = build(crm)
    p = by_title(props, "Bellhaven Crossings of Lima")[0]
    crm.acc["001LGFPBJY4N9MB6KL"]["outstanding_ar"] = 500  # billing changed since the run
    with pytest.raises(Drift):
        apply_proposal(crm, p.to_dict())
    assert crm.writes == []


def test_partial_failure_retry_does_not_create_twice():
    crm = FakeCRM()
    _, props = build(crm)
    p = by_title(props, "CHOW: Bellhaven of Marietta")[0].to_dict()
    real = crm.update_account
    crm.update_account = lambda *a: (_ for _ in ()).throw(CRMError("boom"))
    from apply import PartialApply
    with pytest.raises(PartialApply) as e:
        apply_proposal(crm, p)
    crm.update_account = real
    apply_proposal(crm, p, prior=e.value.result)
    assert sum(1 for w in crm.writes if w[0] == "create") == 1


def test_keys_stable_across_days():
    crm = FakeCRM()
    a = {p.key for p in matcher.build(LOCS, crm.accounts(), crm.contacts(), "2026-12-04")[1]}
    b = {p.key for p in matcher.build(LOCS, crm.accounts(), crm.contacts(), "2026-12-05")[1]}
    assert a == b
