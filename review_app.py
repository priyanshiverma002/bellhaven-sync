"""Local review app. Each proposed change with its evidence; Approve writes it
to the CRM, Reject records the decision so it is never proposed again.

    BELLHAVEN_TOKEN=... python review_app.py      # http://127.0.0.1:5050
"""

from __future__ import annotations

import os

from flask import Flask, redirect, render_template_string, request, url_for

import sync
from apply import PartialApply, apply_proposal
from crm_client import BASE_URL, CRM, CRMError
from store import Store

app = Flask(__name__)
store = Store()
_crm: CRM | None = None


def crm() -> CRM:
    global _crm
    if _crm is None:
        _crm = CRM()
    return _crm


KIND_LABEL = {
    "update": "Needs fix", "chow": "Change of ownership", "duplicate": "Duplicate",
    "create": "Not in CRM", "stale": "Not on website",
}

PAGE = """
<!doctype html><html><head><meta charset="utf-8"><title>Bellhaven sync review</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
 :root{--ink:#1f2328;--mute:#656d76;--line:#d0d7de;--bg:#f6f8fa;--ok:#1a7f37;--bad:#cf222e;--warn:#9a6700;--acc:#0969da}
 body{font:14px/1.45 -apple-system,Segoe UI,Helvetica,Arial,sans-serif;color:var(--ink);background:var(--bg);margin:0}
 header{background:#fff;border-bottom:1px solid var(--line);padding:12px 20px;display:flex;gap:16px;align-items:center;flex-wrap:wrap}
 header h1{font-size:17px;margin:0 12px 0 0}
 nav a{margin-right:12px;color:var(--acc);text-decoration:none} nav a.on{font-weight:600;color:var(--ink)}
 main{max-width:1100px;margin:0 auto;padding:16px}
 .card{background:#fff;border:1px solid var(--line);border-radius:6px;padding:14px 16px;margin-bottom:14px}
 .row{display:flex;gap:8px;align-items:center;flex-wrap:wrap}
 .badge{font-size:11px;padding:2px 8px;border-radius:10px;background:#eaeef2;white-space:nowrap}
 .k-update{background:#ddf4ff}.k-chow{background:#fbefff}.k-duplicate{background:#fff8c5}.k-create{background:#dafbe1}.k-stale{background:#ffebe9}
 .c-high{color:var(--ok)}.c-medium{color:var(--warn)}.c-low{color:var(--bad)}
 h2{font-size:15px;margin:6px 0}
 .caveat{background:#fff8c5;border-left:3px solid var(--warn);padding:6px 10px;margin:8px 0}
 table{border-collapse:collapse;width:100%;margin:8px 0;font-size:13px}
 th,td{border:1px solid var(--line);padding:4px 8px;text-align:left;vertical-align:top}
 th{background:var(--bg);font-weight:600}
 .before{color:var(--bad);text-decoration:line-through}.after{color:var(--ok);font-weight:600}
 .diff{background:#fff8c5}
 details{margin-top:6px} summary{cursor:pointer;color:var(--acc)}
 form.inline{display:inline-flex;gap:6px;align-items:center}
 input[type=text]{padding:5px 8px;border:1px solid var(--line);border-radius:4px;width:260px}
 button{padding:6px 14px;border-radius:5px;border:1px solid var(--line);cursor:pointer;font-weight:600}
 .approve{background:var(--ok);color:#fff;border-color:var(--ok)} .reject{background:#fff;color:var(--bad)}
 .flash{padding:10px 14px;border-radius:6px;margin-bottom:12px;background:#ddf4ff}
 .flash.err{background:#ffebe9}
 .mute{color:var(--mute)} a{color:var(--acc)}
 code{font-size:12px}
</style></head><body>
<header>
 <h1>Bellhaven sync review</h1>
 <nav>
  {% for s,label in tabs %}<a href="{{ url_for('index', tab=s) }}" class="{{ 'on' if tab==s }}">{{label}} ({{counts.get(s,0) if s!='matches' else (last_run.confident_matches if last_run else 0)}})</a>{% endfor %}
 </nav>
 <form method="post" action="{{ url_for('run_pipeline') }}" style="margin-left:auto" class="inline">
  <label class="mute"><input type="checkbox" name="scrape" checked> re-scrape site</label>
  <button>Run pipeline</button>
 </form>
</header>
<main>
 {% if msg %}<div class="flash {{ 'err' if err }}">{{ msg }}</div>{% endif %}
 {% if last_run %}<p class="mute">Last run {{ last_run.started_at }}: {{ last_run.locations }} website locations, {{ last_run.accounts }} CRM accounts,
   {{ last_run.confident_matches }} confident matches, {{ last_run.proposals }} proposals (new {{ last_run.queue.new }}, already decided {{ last_run.queue.already_decided }}).</p>
 {% else %}<p>No run yet. Click <b>Run pipeline</b>.</p>{% endif %}

 {% if tab == 'matches' %}
  <div class="card"><h2>Confident matches (no change needed)</h2>
  <table><tr><th>Website</th><th>CRM account</th><th>Parent</th><th>Signals</th></tr>
  {% for m in matches %}<tr><td>{{m.location.name}}<br><span class="mute">{{m.location.street}}, {{m.location.city}} {{m.location.state}}</span></td>
   <td><a href="{{ browser(m.account.account_id) }}" target="_blank">{{m.account.name}}</a><br><code>{{m.account.account_id}}</code></td>
   <td>{{m.account.parent}}</td><td class="mute">{{ m.why|join('; ') }}</td></tr>{% endfor %}
  </table></div>
 {% endif %}

 {% for p in items %}{% set d = p.payload %}
 <div class="card" id="{{p.key}}">
  <div class="row">
   <span class="badge k-{{d.kind}}">{{ kind_label[d.kind] }}</span>
   <span class="badge c-{{d.confidence}}">{{ d.confidence }} confidence</span>
   <span class="mute"><code>{{p.key}}</code> · first seen {{p.first_seen[:10]}}</span>
  </div>
  <h2>{{ d.title }}</h2>
  <div>{{ d.summary }}</div>
  {% for c in d.caveats %}<div class="caveat">{{ c }}</div>{% endfor %}

  {% for a in d.actions %}
   {% if a.op == 'create' %}
    <table><tr><th colspan="2">Create new account</th></tr>
    {% for f,v in a.fields.items() %}<tr><td>{{f}}</td><td class="after">{{ parent_name(v) if f=='parent_id' else v }}</td></tr>{% endfor %}</table>
   {% else %}
    <table><tr><th>Field on <a href="{{ browser(a.account_id) }}" target="_blank">{{a.account_id}}</a></th><th>Now</th><th>After approval</th></tr>
    {% for f,v in a.fields.items() %}<tr><td>{{f}}</td>
      <td class="before">{{ parent_name(a.before.get(f)) if f=='parent_id' else (a.before.get(f) or '(empty)') }}</td>
      <td class="after">{{ parent_name(v) if f=='parent_id' else ('the new account created above' if v=='$new' else v) }}</td></tr>{% endfor %}
    {% if a.note %}<tr><td>note (appended)</td><td></td><td class="mute">{{a.note}}</td></tr>{% endif %}
    </table>
   {% endif %}
  {% endfor %}

  <details {{ 'open' if tab=='pending' }}><summary>Evidence</summary>
   {% set ev = d.evidence %}
   {% if ev.website is mapping and ev.crm is mapping %}
    <table><tr><th></th><th>Website</th><th>CRM {{ ev.crm.account_id }}</th>{% if ev.survivor %}<th>Survivor {{ev.survivor.account_id}}</th>{% endif %}</tr>
    {% for f,wf in [('name','name'),('street','street'),('city','city'),('state','state'),('zip','zip'),('care','care_offerings'),('phone','phone')] %}
     {% set cf = 'care_type' if f=='care' else f %}
     <tr class="{{ 'diff' if (ev.website[wf]|string|lower) != (ev.crm[cf]|string|lower) }}"><td>{{f}}</td><td>{{ ev.website[wf] }}</td><td>{{ ev.crm[cf] }}</td>{% if ev.survivor %}<td>{{ ev.survivor[cf] }}</td>{% endif %}</tr>
    {% endfor %}
     <tr><td>parent</td><td>Bellhaven (listed on site)</td><td>{{ ev.crm.parent }}</td>{% if ev.survivor %}<td>{{ ev.survivor.parent }}</td>{% endif %}</tr>
     <tr><td>revenue / AR</td><td></td><td>${{ ev.crm.lifetime_revenue }} / ${{ ev.crm.outstanding_ar }}</td>{% if ev.survivor %}<td>${{ ev.survivor.lifetime_revenue }} / ${{ ev.survivor.outstanding_ar }}</td>{% endif %}</tr>
     <tr><td>administrator</td><td>{{ ev.website.administrator }}</td><td></td>{% if ev.survivor %}<td></td>{% endif %}</tr>
    </table>
    <div class="mute">Match score {{ ev.match_score }}: {{ ev.match_signals|join('; ') }}</div>
    <div><a href="{{ ev.website.source_url }}" target="_blank">Website page</a></div>
   {% elif ev.website is mapping %}
    <table><tr><th colspan="2">Website listing</th></tr>{% for f,v in ev.website.items() %}<tr><td>{{f}}</td><td>{{v}}</td></tr>{% endfor %}</table>
    <div><a href="{{ ev.website.source_url }}" target="_blank">Website page</a></div>
    {% if ev.near_misses %}<table><tr><th colspan="5">CRM accounts considered and not matched</th></tr>
     {% for n in ev.near_misses %}<tr><td><a href="{{ browser(n.account_id) }}" target="_blank">{{n.name}}</a></td><td>{{n.street}}, {{n.city}} {{n.state}} {{n.zip}}</td><td>{{n.parent}}</td><td>{{n.care_type}}</td><td>{{n.why_not}}</td></tr>{% endfor %}</table>
    {% else %}<div class="mute">No CRM account shares this address, phone, administrator, city, or a similar name.</div>{% endif %}
   {% else %}
    <table><tr><th></th><th>CRM {{ ev.crm.account_id }}</th>{% if ev.successor %}<th>Same address, other parent</th>{% endif %}</tr>
     {% for f in ['name','street','city','state','zip','care_type','parent','status','lifetime_revenue','outstanding_ar'] %}
     <tr><td>{{f}}</td><td>{{ ev.crm[f] }}</td>{% if ev.successor %}<td>{{ ev.successor[f] }}</td>{% endif %}</tr>{% endfor %}
    </table>
    <div class="mute">Website: {{ ev.website }}. <a href="{{ base }}/communities" target="_blank">Check directory</a></div>
   {% endif %}
  </details>

  <div class="row" style="margin-top:10px">
  {% if p.status in ('pending','failed') %}
   <form class="inline" method="post" action="{{ url_for('decide', key=p.key) }}">
    <input type="text" name="note" placeholder="Reviewer comment (optional)">
    <button name="action" value="approve" class="approve">{{ 'Retry write' if p.status=='failed' else 'Approve and write' }}</button>
    <button name="action" value="reject" class="reject">Reject</button>
   </form>
  {% elif p.status == 'rejected' %}
   <span class="mute">Rejected {{p.decided_at}} {{ '· ' ~ p.reviewer_note if p.reviewer_note }}</span>
   <form class="inline" method="post" action="{{ url_for('decide', key=p.key) }}"><button name="action" value="reopen">Reopen</button></form>
  {% elif p.status == 'applied' %}
   <span class="c-high">Written to CRM {{p.decided_at}} {{ '· ' ~ p.reviewer_note if p.reviewer_note }}</span>
   {% for w in (p.result or {}).get('writes', []) %}<a href="{{ browser(w.account_id) }}" target="_blank">{{ w.op }} {{ w.account_id }}</a>{% endfor %}
  {% elif p.status == 'obsolete' %}<span class="mute">No longer produced by the latest run.</span>{% endif %}
  {% if p.status == 'failed' and p.result %}<div class="flash err">{{ p.result.error }}</div>{% endif %}
  </div>
 </div>
 {% else %}{% if tab != 'matches' %}<p class="mute">Nothing here.</p>{% endif %}{% endfor %}
</main>
<script>document.querySelectorAll('input[name=note]').forEach(function(i){i.addEventListener('keydown',function(e){if(e.key==='Enter')e.preventDefault();});});</script>
</body></html>
"""

TABS = [("pending", "Pending"), ("applied", "Applied"), ("rejected", "Rejected"),
        ("failed", "Failed"), ("matches", "Confident matches")]


def _parents() -> dict:
    run = store.last_run() or {}
    return run.get("parent_names", {})


@app.get("/")
def index():
    tab = request.args.get("tab", "pending")
    last_run = store.last_run()
    items = [] if tab == "matches" else store.list(tab)
    order = {"chow": 0, "update": 1, "duplicate": 2, "create": 3, "stale": 4}
    items.sort(key=lambda p: (order.get(p["kind"], 9), p["title"]))
    parents = _parents()
    try:
        c = crm()
        browser = c.browser_url
    except CRMError:
        browser = lambda _id=None: "#"  # noqa: E731
    return render_template_string(
        PAGE, tab=tab, tabs=TABS, items=items, counts=store.counts(), last_run=_obj(last_run) if last_run else None,
        matches=[_obj(m) for m in (last_run or {}).get("matches", [])],
        kind_label=KIND_LABEL, browser=browser, base=BASE_URL,
        parent_name=lambda v: parents.get(v, v) if v else "(none)",
        msg=request.args.get("msg"), err=request.args.get("err"),
    )


@app.post("/run")
def run_pipeline():
    try:
        s = sync.run(scrape=bool(request.form.get("scrape")), crm=crm(), store=store)
        q = s["queue"]
        msg = (f"Pipeline finished: {s['proposals']} proposals ({q['new']} new, {q['still_pending']} still pending, "
               f"{q['already_decided']} already decided and skipped).")
        return redirect(url_for("index", msg=msg))
    except Exception as e:  # show any failure in the page rather than a stack trace
        return redirect(url_for("index", msg=f"Pipeline failed: {e}", err=1))


@app.post("/decide/<key>")
def decide(key):
    p = store.get(key)
    if not p:
        return redirect(url_for("index", msg="Unknown proposal", err=1))
    action, note = request.form.get("action"), request.form.get("note", "").strip()
    if action == "reject":
        store.decide(key, "rejected", note)
        return redirect(url_for("index", msg=f"Rejected: {p['title']}"))
    if action == "reopen":
        store.decide(key, "pending", "")
        return redirect(url_for("index", tab="pending", msg=f"Reopened: {p['title']}"))
    if action == "approve":
        prior = p["result"] if p["status"] == "failed" else None
        try:
            result = apply_proposal(crm(), p["payload"], prior=prior)
            store.decide(key, "applied", note, result)
            return redirect(url_for("index", msg=f"Written to CRM: {p['title']}"))
        except PartialApply as e:
            store.decide(key, "failed", note, {**e.result, "error": str(e)})
        except CRMError as e:
            store.decide(key, "failed", note, {**(prior or {}), "error": str(e)})
        return redirect(url_for("index", tab="failed", msg=f"Write failed: {p['title']}", err=1))
    return redirect(url_for("index"))


class _obj(dict):
    """dict with attribute access for templates."""
    def __init__(self, d=None):
        super().__init__(d or {})

    def __getattr__(self, k):
        v = self.get(k)
        return _obj(v) if isinstance(v, dict) else v


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=int(os.environ.get("PORT", 5050)), debug=False)
