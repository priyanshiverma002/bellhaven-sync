"""Write an approved proposal to the CRM.

Only the review app calls this, and only after a reviewer clicks Approve.
Before writing, every account the proposal touches is re-read and compared
with the values the proposal was built from. If anything drifted (someone
edited the CRM since the run) the write is refused and the proposal is marked
failed, so we never overwrite a change we have not looked at.
"""

from __future__ import annotations

from crm_client import CRM, CRMError
from matcher import chow_required


class Drift(CRMError):
    pass


class PartialApply(CRMError):
    """Some writes landed before an error. `result` records them so a retry
    reuses created accounts instead of creating them twice."""

    def __init__(self, msg: str, result: dict):
        super().__init__(msg)
        self.result = result


def _check_before(crm: CRM, action: dict) -> dict:
    cur = crm.get_account(action["account_id"])
    for f, expected in (action.get("before") or {}).items():
        if (cur.get(f) or "") != (expected or ""):
            raise Drift(
                f"{action['account_id']}.{f} is now {cur.get(f)!r}, proposal expected {expected!r}. "
                f"Re-run the pipeline to rebuild this proposal."
            )
    return cur


def _with_note(cur: dict, fields: dict, note: str | None) -> dict:
    if not note:
        return fields
    old = (cur.get("note") or "").strip()
    return {**fields, "note": f"{old}\n{note}".strip() if old else note}


def apply_proposal(crm: CRM, proposal: dict, prior: dict | None = None) -> dict:
    actions = proposal["actions"]
    result: dict = {"writes": [w for w in (prior or {}).get("writes", []) if w["op"] == "patch"]}
    prior_creates = {w["ref"]: w["account_id"] for w in (prior or {}).get("writes", []) if w["op"] == "create"}
    done_patches = {w["account_id"] for w in (prior or {}).get("writes", []) if w["op"] == "patch"}

    # 1. Validate everything first so a half-applied proposal is unlikely.
    current = {}
    for a in actions:
        if a["op"] == "patch" and a["account_id"] not in done_patches:
            cur = _check_before(crm, a)
            current[a["account_id"]] = cur
            # Re-check the CHOW SOP on fresh numbers for any parent change.
            if "parent_id" in a["fields"] and a["fields"]["parent_id"] != cur.get("parent_id") and chow_required(cur):
                raise Drift(
                    f"{a['account_id']} now has revenue and open AR; the CHOW SOP forbids re-parenting it. "
                    f"Re-run the pipeline to get a CHOW proposal instead."
                )

    # 2. Creates, then patches (patches may reference "$new").
    refs: dict[str, str] = {}
    try:
        for a in actions:
            if a["op"] == "create":
                ref = "$" + a.get("ref", "new")
                if ref in prior_creates:
                    refs[ref] = prior_creates[ref]
                    result["writes"].append({"op": "create", "ref": ref, "account_id": refs[ref], "reused": True})
                    continue
                created = crm.create_account(a["fields"])
                refs[ref] = created["account_id"]
                result["writes"].append({"op": "create", "ref": ref, "account_id": created["account_id"],
                                         "name": created.get("name")})
        for a in actions:
            if a["op"] == "patch":
                if a["account_id"] in done_patches:
                    continue
                fields = {k: refs.get(v, v) if isinstance(v, str) else v for k, v in a["fields"].items()}
                fields = _with_note(current[a["account_id"]], fields, a.get("note"))
                crm.update_account(a["account_id"], fields)
                result["writes"].append({"op": "patch", "account_id": a["account_id"], "fields": fields})
    except CRMError as e:
        raise PartialApply(str(e), result) from e
    return result
