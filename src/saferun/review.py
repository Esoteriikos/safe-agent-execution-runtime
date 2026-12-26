"""The review web app: one screen per run, served by `saferun review`.

The screen shows the run's steps in order with every file, database and
network action, the time each step took and whether it can be undone; the
before and after of the selected action; the actions the policy refused and
why; what has been undone; and the forks of the run side by side with the
one that was kept. Undo and apply call the same functions as the CLI, and
apply asks for confirmation first.

Standard library only, no outside requests, listens on 127.0.0.1 by default.
Everything shown comes from the journal, which never holds a credential, and
every value from it is escaped before it reaches the page.

Routes:

- `/`                                   the newest run (or an empty state)
- `/runs`                               every run, newest first
- `/run/<id>[?action=seq|step=n][&q=text][&kinds=file,db,network,refused]`
- `/run/<id>/detail?action=seq|step=n[&fragment=1]`   the selected action
- `/run/<id>/file?path=p&step=k`        one file after step k
- `/run/<id>/apply`                      confirmation page; `POST` with `confirm=1` applies
- `POST /run/<id>/undo[?step=k]`         undo the run or one step
- `/go?run=<id>`                         redirect, for the run selector
"""

from __future__ import annotations

import difflib
import html
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit

from saferun.journal import (
    DbAction,
    Entry,
    FileAction,
    Journal,
    NetworkAction,
    RunRecord,
    StepRecord,
)
from saferun.report import format_diff
from saferun.runtime import apply_run, final_file_state, undo_run

MAX_SHOWN_BYTES = 200_000

STYLE = """
:root{--bg:#fff;--fg:#1b1b1f;--mute:#5f6368;--line:#dadce0;--panel:#f6f7f9;--sel:#e8f0fe;
--accent:#0b57d0;--ok:#146c2e;--warn:#8a4b00;--bad:#a8071a;--diffa:#e6f4ea;--diffb:#fce8e6;
--focus:#0b57d0}
[data-theme=dark]{--bg:#141518;--fg:#e3e3e6;--mute:#a0a4ab;--line:#3a3d44;--panel:#1c1e23;
--sel:#1f2d4a;--accent:#8ab4f8;--ok:#7fd49a;--warn:#f0b35c;--bad:#f28b9a;--diffa:#1b3a26;
--diffb:#4a1f22;--focus:#8ab4f8}
@media(prefers-color-scheme:dark){:root:not([data-theme=light]){--bg:#141518;--fg:#e3e3e6;
--mute:#a0a4ab;--line:#3a3d44;--panel:#1c1e23;--sel:#1f2d4a;--accent:#8ab4f8;--ok:#7fd49a;
--warn:#f0b35c;--bad:#f28b9a;--diffa:#1b3a26;--diffb:#4a1f22;--focus:#8ab4f8}}
*{box-sizing:border-box}html{color-scheme:light dark}
body{margin:0;font:13px/1.4 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;color:var(--fg);
background:var(--bg)}
a{color:var(--accent)}:focus-visible{outline:2px solid var(--focus);outline-offset:1px}
header{display:flex;flex-wrap:wrap;gap:8px 16px;align-items:center;padding:6px 14px;
border-bottom:1px solid var(--line);background:var(--panel)}
header .brand{font-weight:600;text-decoration:none;color:var(--fg)}
header form{display:flex;gap:6px;align-items:center;margin:0}
header .home{color:var(--mute);font-size:12px;margin-left:auto;overflow:hidden;
text-overflow:ellipsis;white-space:nowrap;max-width:40vw}
main{padding:10px 14px 24px}
h1{font-size:16px;margin:0}h2{font-size:12px;text-transform:uppercase;letter-spacing:.04em;
color:var(--mute);margin:0 0 6px}
.summary{display:flex;flex-wrap:wrap;gap:6px 14px;align-items:center;margin-bottom:8px}
.summary .task{color:var(--mute)}
.badge{display:inline-block;padding:0 6px;border:1px solid var(--line);border-radius:3px;
font-size:12px;line-height:18px}
.badge.ok{color:var(--ok);border-color:var(--ok)}.badge.warn{color:var(--warn);
border-color:var(--warn)}.badge.bad{color:var(--bad);border-color:var(--bad)}
.badge.kept{color:var(--accent);border-color:var(--accent);font-weight:600}
.counts{display:flex;flex-wrap:wrap;gap:4px 12px;color:var(--mute);font-size:12px}
.counts b{color:var(--fg);font-weight:600}
.actions{margin-left:auto;display:flex;gap:6px}
button,.btn{font:inherit;padding:3px 10px;border:1px solid var(--line);border-radius:3px;
background:var(--panel);color:var(--fg);cursor:pointer;text-decoration:none;line-height:18px}
button.primary,.btn.primary{background:var(--accent);border-color:var(--accent);color:var(--bg)}
.notice{border:1px solid var(--line);border-left:3px solid var(--accent);background:var(--panel);
padding:6px 10px;margin:0 0 8px;white-space:pre-wrap;font-family:ui-monospace,Menlo,Consolas,
monospace;font-size:12px;max-height:200px;overflow:auto}
.grid{display:grid;grid-template-columns:minmax(0,1.35fr) minmax(0,1fr);gap:10px;align-items:start}
.panel{border:1px solid var(--line);border-radius:4px;padding:8px;min-width:0;background:var(--bg)}
.toolbar{display:flex;flex-wrap:wrap;gap:6px 10px;align-items:center;margin-bottom:6px;
font-size:12px}
.toolbar input[type=search]{font:inherit;padding:2px 6px;border:1px solid var(--line);
border-radius:3px;background:var(--bg);color:var(--fg);min-width:140px}
.toolbar label{display:inline-flex;gap:3px;align-items:center}
table{border-collapse:collapse;width:100%;font-size:12px}
th,td{padding:2px 6px;text-align:left;vertical-align:top;border-bottom:1px solid var(--line)}
th{color:var(--mute);font-weight:500;white-space:nowrap}
td.num,th.num{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}
tr.step td{background:var(--panel);font-weight:500}
tr.row{cursor:pointer}tr.row:hover td{background:var(--sel)}
tr[aria-selected=true] td{background:var(--sel);box-shadow:inset 3px 0 var(--accent)}
tr.hidden{display:none}
.k{display:inline-block;min-width:16px;text-align:center;border:1px solid var(--line);
border-radius:3px;font-size:10px;line-height:14px;color:var(--mute);margin-right:4px}
.ok{color:var(--ok)}.warn{color:var(--warn)}.bad{color:var(--bad)}.undone{color:var(--mute);
text-decoration:line-through}.mute{color:var(--mute)}
.hid{position:absolute;left:-10000px}
pre{margin:0;font:12px/1.4 ui-monospace,Menlo,Consolas,monospace;white-space:pre-wrap;
word-break:break-word;background:var(--panel);border:1px solid var(--line);padding:6px;
max-height:320px;overflow:auto}
.diff .a{background:var(--diffa)}.diff .d{background:var(--diffb)}.diff .h{color:var(--mute)}
.twocol{display:grid;grid-template-columns:1fr 1fr;gap:6px}.twocol h3{font-size:12px;margin:4px 0}
dl{display:grid;grid-template-columns:max-content 1fr;gap:2px 10px;margin:4px 0 8px;font-size:12px}
dt{color:var(--mute)}dd{margin:0;word-break:break-word}
details{margin-top:8px}summary{cursor:pointer;color:var(--accent)}
.forks td.cur,.forks th.cur{background:var(--sel)}.forks .kept{color:var(--accent);
font-weight:600}
dialog{border:1px solid var(--line);border-radius:6px;background:var(--bg);color:var(--fg);
max-width:640px;padding:14px}dialog::backdrop{background:rgba(0,0,0,.4)}
dialog h2{color:var(--fg);text-transform:none;font-size:15px;letter-spacing:0}
dialog .buttons{display:flex;gap:8px;justify-content:flex-end;margin-top:12px}
.empty{color:var(--mute);padding:20px 0}
@media(max-width:1000px){.grid{grid-template-columns:1fr}.twocol{grid-template-columns:1fr}
header .home{display:none}}
"""

SCRIPT = r"""
(function(){
'use strict';
var root=document.documentElement;
var toggle=document.getElementById('theme');
if(toggle){toggle.addEventListener('click',function(){
  var dark=root.getAttribute('data-theme')==='dark'||(!root.getAttribute('data-theme')&&
    matchMedia('(prefers-color-scheme: dark)').matches);
  root.setAttribute('data-theme',dark?'light':'dark');
  try{localStorage.setItem('saferun-theme',dark?'light':'dark');}catch(e){}
});}
var sel=document.getElementById('runsel');
if(sel){sel.addEventListener('change',function(){location.href='/run/'+encodeURIComponent(sel.value);});
  var go=document.getElementById('runsel-go');if(go)go.classList.add('hid');}
var table=document.getElementById('steps');
var detail=document.getElementById('detail');
var runId=table?table.getAttribute('data-run'):null;
function setUrl(){
  if(!table)return;
  var p=new URLSearchParams(location.search);
  var cur=table.querySelector('tr[aria-selected=true]');
  p.delete('action');p.delete('step');
  if(cur){if(cur.dataset.seq)p.set('action',cur.dataset.seq);else p.set('step',cur.dataset.step);}
  var q=document.getElementById('q');if(q&&q.value)p.set('q',q.value);else p.delete('q');
  var kinds=[].slice.call(document.querySelectorAll('.kind:not(:checked)'))
    .map(function(c){return c.value;});
  if(kinds.length)p.set('hide',kinds.join(','));else p.delete('hide');
  var s=p.toString();var path=table.getAttribute('data-path');
  if(location.pathname===path)history.replaceState(null,'',path+(s?'?'+s:''));
  var link=document.getElementById('viewlink');if(link)link.href=location.href;
}
function select(tr){
  if(!tr||!detail)return;
  [].forEach.call(table.querySelectorAll('tr[aria-selected]'),function(r){r.removeAttribute('aria-selected');});
  tr.setAttribute('aria-selected','true');
  var qs=tr.dataset.seq?'action='+tr.dataset.seq:'step='+tr.dataset.step;
  detail.setAttribute('aria-busy','true');
  var old=detail.innerHTML;detail.innerHTML='<p class=mute>loading\u2026</p>';
  fetch('/run/'+encodeURIComponent(runId)+'/detail?'+qs+'&fragment=1',{headers:{'Accept':'text/html'}})
    .then(function(r){if(!r.ok)throw new Error('HTTP '+r.status);return r.text();})
    .then(function(t){detail.innerHTML=t;})
    .catch(function(e){detail.innerHTML='<p class=bad>could not load this action: '
      +String(e).replace(/[<>&]/g,'')+'</p>'+old;})
    .then(function(){detail.removeAttribute('aria-busy');setUrl();});
}
if(table){
  table.addEventListener('click',function(ev){
    var tr=ev.target.closest('tr.row');if(!tr)return;
    if(ev.target.closest('a')&&!ev.target.closest('a.pick'))return;
    ev.preventDefault();select(tr);
  });
  table.addEventListener('keydown',function(ev){
    var tr=ev.target.closest('tr.row');if(!tr)return;
    if(ev.key==='Enter'||ev.key===' '){ev.preventDefault();select(tr);}
    var rows=[].filter.call(table.querySelectorAll('tr.row'),
      function(r){return !r.classList.contains('hidden');});
    var i=rows.indexOf(tr);
    if(ev.key==='ArrowDown'&&rows[i+1]){ev.preventDefault();rows[i+1].focus();}
    if(ev.key==='ArrowUp'&&rows[i-1]){ev.preventDefault();rows[i-1].focus();}
  });
  function filter(){
    var q=(document.getElementById('q').value||'').toLowerCase();
    var hide={};[].forEach.call(document.querySelectorAll('.kind:not(:checked)'),
      function(c){hide[c.value]=1;});
    var shown=0;
    [].forEach.call(table.querySelectorAll('tr.row'),function(tr){
      var ok=!(hide[tr.dataset.kind])&&(!q||tr.dataset.text.indexOf(q)>=0);
      tr.classList.toggle('hidden',!ok);if(ok)shown++;
    });
    [].forEach.call(table.querySelectorAll('tr.step'),function(tr){
      if(tr.classList.contains('row'))return;
      var any=false,kids=0,n=tr.nextElementSibling;
      while(n&&!n.classList.contains('step')){kids++;if(!n.classList.contains('hidden'))any=true;
        n=n.nextElementSibling;}
      if(kids===0)tr.classList.toggle('hidden',!!q&&(tr.dataset.text||'').indexOf(q)<0);
      else tr.classList.toggle('hidden',!any);
    });
    var c=document.getElementById('shown');if(c)c.textContent=shown+' shown';
    setUrl();
  }
  var q=document.getElementById('q');if(q){q.addEventListener('input',filter);}
  [].forEach.call(document.querySelectorAll('.kind'),function(c){c.addEventListener('change',filter);});
  var f=document.getElementById('filters');
  if(f)f.addEventListener('submit',function(ev){ev.preventDefault();filter();});
  var ff=document.getElementById('filter-go');if(ff)ff.classList.add('hid');
  filter();
}
var dlg=document.getElementById('apply-dialog');
var open=document.getElementById('apply-open');
if(dlg&&open&&dlg.showModal){
  open.addEventListener('click',function(ev){ev.preventDefault();dlg.showModal();});
  var cancel=dlg.querySelector('.cancel');
  if(cancel)cancel.addEventListener('click',function(){dlg.close();});
}
})();
"""

THEME_BOOT = (
    "<script>try{var t=localStorage.getItem('saferun-theme');"
    "if(t)document.documentElement.setAttribute('data-theme',t);}catch(e){}</script>"
)


def esc(value: object) -> str:
    return html.escape(str(value), quote=True)


def fmt_s(seconds: float | None) -> str:
    if seconds is None:
        return "running"
    if seconds < 1:
        return f"{seconds * 1000:.0f} ms"
    return f"{seconds:.2f} s"


def _undo_label(e: Entry) -> tuple[str, str]:
    """(css class, text) for the undo column of one action."""
    if e.undone_at:
        return "undone", f"undone {e.undone_at[11:19]}"
    if e.reversible:
        return "ok", "can be undone"
    return "warn", f"cannot be undone: {e.reason}"


def _refusal(step: StepRecord) -> tuple[str, str]:
    """A refused step's summary is `<what> -- <reason>`."""
    what, _, reason = step.summary.partition(" -- ")
    return what, reason or "refused by the policy"


def _text_lines(data: bytes | None) -> list[str] | None:
    if data is None:
        return []
    try:
        return data.decode("utf-8").splitlines(keepends=True)
    except UnicodeDecodeError:
        return None


def _diff_html(path: str, before: bytes | None, after: bytes | None) -> str:
    b_lines, a_lines = _text_lines(before), _text_lines(after)
    if b_lines is None or a_lines is None:
        return f"<pre>binary: {len(before or b'')} &rarr; {len(after or b'')} bytes</pre>"
    out = []
    for line in difflib.unified_diff(
        b_lines, a_lines, fromfile=f"before/{path}", tofile=f"after/{path}", n=3
    ):
        cls = (
            "a" if line.startswith("+") and not line.startswith("+++") else
            "d" if line.startswith("-") and not line.startswith("---") else
            "h" if line.startswith(("@@", "+++", "---")) else ""
        )  # fmt: skip
        out.append(f"<span class='{cls}'>{esc(line.rstrip(chr(10)))}</span>")
    if not out:
        return "<pre class=mute>no difference in content</pre>"
    return "<pre class='diff'>" + "\n".join(out) + "</pre>"


def _content_html(data: bytes | None, label: str) -> str:
    if data is None:
        return f"<pre class=mute>({label}: file does not exist)</pre>"
    shown = data[:MAX_SHOWN_BYTES]
    try:
        text = shown.decode("utf-8")
    except UnicodeDecodeError:
        return f"<pre class=mute>binary, {len(data)} bytes</pre>"
    tail = (
        f"\n\u2026 {len(data) - len(shown)} more bytes not shown" if len(data) > len(shown) else ""
    )
    return f"<pre>{esc(text)}{esc(tail)}</pre>"


class ReviewApp:
    def __init__(self, home: Path) -> None:
        self.home = Path(home)

    def journal(self) -> Journal:
        return Journal(self.home)

    # ----- frame --------------------------------------------------------
    def page(self, title: str, body: str, journal: Journal | None = None, current: str = "") -> str:
        journal = journal or self.journal()
        runs = list(reversed(journal.list_runs()))
        options = "".join(
            f"<option value='{esc(r.id)}'{' selected' if r.id == current else ''}>"
            f"{esc(r.id)} &middot; {esc(r.status)} &middot; {esc(r.task[:40] or '(no task)')}"
            "</option>"
            for r in runs
        )
        selector = (
            "<form action='/go' method='get'><label for='runsel'>run</label>"
            f"<select id='runsel' name='run'>{options}</select>"
            "<button id='runsel-go'>open</button></form>"
            if runs
            else ""
        )
        return (
            "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
            "<meta name='viewport' content='width=device-width,initial-scale=1'>"
            f"<title>{esc(title)} &middot; saferun review</title>{THEME_BOOT}"
            f"<style>{STYLE}</style></head><body>"
            f"<header><a class='brand' href='/'>saferun review</a>{selector}"
            "<a href='/runs'>all runs</a>"
            "<button id='theme' type='button' aria-label='switch light and dark'>light/dark"
            f"</button><span class='home' title='{esc(self.home)}'>{esc(self.home)}</span>"
            f"</header><main>{body}</main><script>{SCRIPT}</script></body></html>"
        )

    def error_page(self, status: int, message: str) -> str:
        title = {404: "not found", 400: "bad request", 405: "method not allowed"}.get(
            status, "error"
        )
        return self.page(title, f"<h1>{esc(title)}</h1><p class='bad'>{esc(message)}</p>")

    # ----- pages --------------------------------------------------------
    def latest(self) -> str:
        journal = self.journal()
        runs = journal.list_runs()
        if not runs:
            return self.page(
                "no runs",
                "<h1>No runs yet</h1><p class='empty'>This journal is empty. Start a run with "
                "<code>saferun run TASK --workdir DIR</code> or try <code>saferun demo</code>, "
                "then reload.</p>",
                journal,
            )
        kept = [r for r in runs if r.status != "discarded"] or runs
        return self.screen(kept[-1].id)

    def runs(self) -> str:
        journal = self.journal()
        rows = []
        for rec in reversed(journal.list_runs()):
            entries = journal.entries(rec.id)
            steps = journal.step_records(rec.id)
            irreversible = sum(1 for e in entries if not e.reversible)
            refused = sum(1 for s in steps if s.refused)
            undone = sum(1 for e in entries if e.undone_at)
            flags = self._flags(rec)
            rows.append(
                f"<tr><td><a href='/run/{esc(rec.id)}'>{esc(rec.id)}</a></td>"
                f"<td>{esc(rec.created_at[:19].replace('T', ' '))}</td>"
                f"<td>{esc(rec.backend)}</td><td>{esc(rec.status)}</td>"
                f"<td class='num'>{len(steps)}</td><td class='num'>{len(entries)}</td>"
                f"<td class='num {'warn' if irreversible else ''}'>{irreversible}</td>"
                f"<td class='num {'bad' if refused else ''}'>{refused}</td>"
                f"<td class='num'>{undone}</td><td>{flags}</td><td>{esc(rec.task[:80])}</td></tr>"
            )
        body = "<h1>Runs</h1>" + (
            "<table><thead><tr><th>run</th><th>started</th><th>backend</th><th>status</th>"
            "<th class='num'>steps</th><th class='num'>actions</th>"
            "<th class='num'>cannot undo</th><th class='num'>refused</th>"
            "<th class='num'>undone</th><th></th><th>task</th></tr></thead>"
            f"<tbody>{''.join(rows)}</tbody></table>"
            if rows
            else "<p class='empty'>no runs yet</p>"
        )
        return self.page("runs", body, journal)

    def _flags(self, rec: RunRecord) -> str:
        out = []
        if rec.staged:
            out.append("<span class='badge'>staged</span>")
        if rec.meta.get("applied"):
            out.append("<span class='badge ok'>applied</span>")
        if rec.meta.get("race_winner") is True:
            out.append("<span class='badge kept'>kept</span>")
        if rec.status == "discarded":
            out.append("<span class='badge'>discarded</span>")
        if rec.parent_run:
            out.append(
                f"<span class='badge'>fork of <a href='/run/{esc(rec.parent_run)}'>"
                f"{esc(rec.parent_run)}</a></span>"
            )
        return " ".join(out)

    def screen(
        self,
        run_id: str,
        selected_action: int | None = None,
        selected_step: int | None = None,
        q: str = "",
        hide: set[str] | None = None,
        notice: str = "",
    ) -> str:
        journal = self.journal()
        rec = journal.get_run(run_id)
        entries = journal.entries(run_id)
        steps = journal.step_records(run_id)
        hide = hide or set()
        by_step: dict[int, list[Entry]] = {}
        for e in entries:
            by_step.setdefault(e.step, []).append(e)
        if selected_action is None and selected_step is None:
            if entries:
                selected_action = entries[0].seq
            elif steps:
                selected_step = steps[0].step

        # --- summary strip -------------------------------------------------
        irreversible = [e for e in entries if not e.reversible]
        refused = [s for s in steps if s.refused]
        undone = [e for e in entries if e.undone_at]
        total_s = sum(s.duration_s or 0.0 for s in steps)
        status_cls = {"succeeded": "ok", "failed": "warn", "error": "bad", "running": ""}.get(
            rec.status, ""
        )
        badges = (
            f"<span class='badge'>{esc(rec.backend)}</span>"
            f"<span class='badge {status_cls}'>{esc(rec.status)}</span>" + self._flags(rec)
        )
        counts = (
            f"<span class='counts'><span><b>{len(steps)}</b> steps</span>"
            f"<span><b>{len(entries)}</b> actions</span>"
            f"<span class='{'warn' if irreversible else ''}'><b>{len(irreversible)}</b> cannot be"
            " undone</span>"
            f"<span class='{'bad' if refused else ''}'><b>{len(refused)}</b> refused</span>"
            f"<span><b>{len(undone)}</b> undone</span>"
            f"<span><b>{fmt_s(total_s)}</b> in steps</span>"
            + (
                f"<span><b>{fmt_s(rec.meta['snapshot_s'])}</b> snapshot at close</span>"
                if isinstance(rec.meta.get("snapshot_s"), (int, float))
                else ""
            )
            + f"<span>started <b>{esc(rec.created_at[:19].replace('T', ' '))}</b> UTC</span></span>"
        )
        base = f"/run/{quote(run_id, safe='')}"
        buttons = (
            f"<form method='post' action='{base}/undo'>"
            "<button title='Reverse every action of this run on the source directory and "
            "database, as `saferun undo` does'>Undo run</button></form>"
        )
        can_apply = rec.staged and not rec.meta.get("applied") and rec.status != "discarded"
        if can_apply:
            buttons += (
                f"<a class='btn primary' id='apply-open' href='{base}/apply'>Apply&hellip;</a>"
            )
        where = (
            f"<dl><dt>source</dt><dd>{esc(rec.source_dir or '(none)')}</dd>"
            f"<dt>database</dt><dd>{esc(rec.meta.get('db_path') or '(none)')}</dd>"
            + (
                f"<dt>summary</dt><dd>{esc(rec.meta['summary'])}</dd>"
                if rec.meta.get("summary")
                else ""
            )
            + "</dl>"
        )
        summary = (
            f"<div class='summary'><h1>{esc(rec.id)}</h1>{badges}"
            f"<span class='task'>{esc(rec.task or '(no task)')}</span>"
            f"<span class='actions'>{buttons}</span></div>{counts}{where}"
        )
        notice_html = (
            f"<div class='notice' role='status' aria-live='polite'>{esc(notice)}</div>"
            if notice
            else ""
        )

        # --- steps table -----------------------------------------------------
        rows = []
        qlow = q.lower()

        def visible(kind: str, text: str) -> bool:
            return kind not in hide and (not qlow or qlow in text.lower())

        for s in steps:
            acts = by_step.get(s.step, [])
            time_cell = esc(s.started_at[11:23])
            if s.refused:
                what, reason = _refusal(s)
                text = f"refused {s.tool[7:]} {what} {reason}"
                is_sel = selected_step == s.step and selected_action is None
                hidden = "" if visible("refused", text) else " hidden"
                rows.append(
                    f"<tr class='step row{hidden}' tabindex='0' data-step='{s.step}'"
                    f" data-kind='refused' data-text='{esc(text.lower())}'"
                    f"{' aria-selected=true' if is_sel else ''}>"
                    f"<td class='num'>{s.step}</td><td class='num'>{time_cell}</td>"
                    f"<td class='num'>{esc(fmt_s(s.duration_s))}</td>"
                    f"<td><span class='k' title='refused'>R</span>{esc(s.tool[7:])}</td>"
                    f"<td><a class='pick' href='{base}?step={s.step}'>{esc(what)}</a></td>"
                    f"<td class='bad'>refused: {esc(reason)}</td></tr>"
                )
                continue
            step_text = f"{s.tool} {s.summary}".lower()
            step_hidden = " hidden" if not acts and qlow and qlow not in step_text else ""
            rows.append(
                f"<tr class='step{step_hidden}' data-step='{s.step}'"
                f" data-text='{esc(step_text)}'><td class='num'>{s.step}</td>"
                f"<td class='num'>{time_cell}</td><td class='num'>{esc(fmt_s(s.duration_s))}</td>"
                f"<td>{esc(s.tool)}</td><td colspan='2'>{esc(s.summary)}"
                + ("" if acts else " <span class='mute'>(no recorded change)</span>")
                + "</td></tr>"
            )
            for e in acts:
                cls, label = _undo_label(e)
                kind = e.action.kind
                text = f"{kind} {e.action.summary()} {label}"
                is_sel = selected_action == e.seq
                hidden = "" if visible(kind, text) else " hidden"
                letter = {"file": "F", "db": "D", "network": "N"}[kind]
                rows.append(
                    f"<tr class='row{hidden}' tabindex='0' data-seq='{e.seq}'"
                    f" data-step='{e.step}' data-kind='{kind}' data-text='{esc(text.lower())}'"
                    f"{' aria-selected=true' if is_sel else ''}>"
                    f"<td></td><td class='num mute'>{esc(e.ts[11:23])}</td><td></td>"
                    f"<td><span class='k' title='{kind}'>{letter}</span>{kind}</td>"
                    f"<td><a class='pick' href='{base}?action={e.seq}'>"
                    f"{esc(e.action.summary())}</a></td>"
                    f"<td class='{cls}'>{esc(label)}</td></tr>"
                )
        kinds = [
            ("file", "files"),
            ("db", "database"),
            ("network", "network"),
            ("refused", "refused"),
        ]
        checks = "".join(
            f"<label><input class='kind' type='checkbox' name='show' value='{k}'"
            f"{'' if k in hide else ' checked'}>{t}</label>"
            for k, t in kinds
        )
        toolbar = (
            f"<form id='filters' class='toolbar' method='get' action='{base}'>"
            f"<label for='q'>filter</label><input id='q' name='q' type='search' value='{esc(q)}'"
            f" placeholder='path, table, host, reason'>{checks}"
            f"<button id='filter-go'>apply filter</button>"
            f"<span id='shown' class='mute'></span>"
            f"<a id='viewlink' href='{base}' title='link to this view'>link</a></form>"
        )
        steps_html = (
            f"<section class='panel'><h2>Steps</h2>{toolbar}"
            f"<table id='steps' data-run='{esc(run_id)}' data-path='{base}'><thead><tr>"
            "<th class='num'>#</th>"
            "<th class='num'>at (UTC)</th><th class='num'>took</th><th>tool / kind</th>"
            "<th>action</th><th>undo</th></tr></thead>"
            f"<tbody>{''.join(rows)}</tbody></table>"
            + ("" if rows else "<p class='empty'>no steps recorded for this run</p>")
            + "</section>"
        )

        # --- detail + forks + preview --------------------------------------
        detail = self.detail_fragment(journal, rec, entries, steps, selected_action, selected_step)
        detail_html = (
            "<aside class='panel' id='detail' aria-live='polite'>"
            f"<h2>Selected action</h2>{detail}</aside>"
        )
        forks_html = f"<aside class='panel forks'><h2>Forks</h2>{self.forks(journal, rec)}</aside>"
        preview = esc(format_diff(journal, run_id))
        preview_html = (
            "<details class='panel'><summary>Preview of every change"
            + (" (what apply would write)" if can_apply else "")
            + f"</summary><pre>{preview}</pre></details>"
        )
        dialog = self.apply_dialog(journal, rec) if can_apply else ""
        body = (
            f"{summary}{notice_html}<div class='grid'>{steps_html}"
            f"<div>{detail_html}{forks_html}</div></div>{preview_html}{dialog}"
        )
        return self.page(run_id, body, journal, current=run_id)

    # ----- selected action -----------------------------------------------
    def detail_fragment(
        self,
        journal: Journal,
        rec: RunRecord,
        entries: list[Entry],
        steps: list[StepRecord],
        action_seq: int | None,
        step_no: int | None,
    ) -> str:
        if action_seq is not None:
            entry = next((e for e in entries if e.seq == action_seq), None)
            if entry is None:
                return f"<p class='bad'>no action {action_seq} in this run</p>"
            return self._action_detail(journal, rec, entry)
        if step_no is not None:
            step = next((s for s in steps if s.step == step_no), None)
            if step is None:
                return f"<p class='bad'>no step {step_no} in this run</p>"
            if step.refused:
                what, reason = _refusal(step)
                return (
                    f"<dl><dt>step</dt><dd>{step.step}</dd><dt>tool</dt><dd>{esc(step.tool[7:])}"
                    f"</dd><dt>tried</dt><dd><code>{esc(what)}</code></dd>"
                    f"<dt>refused because</dt><dd class='bad'>{esc(reason)}</dd>"
                    f"<dt>effect</dt><dd>nothing ran; the agent received "
                    f"<code>denied: {esc(reason)}</code> and went on</dd></dl>"
                )
            return (
                f"<dl><dt>step</dt><dd>{step.step}</dd><dt>tool</dt><dd>{esc(step.tool)}</dd>"
                f"<dt>summary</dt><dd>{esc(step.summary)}</dd><dt>took</dt>"
                f"<dd>{esc(fmt_s(step.duration_s))}</dd></dl>"
                "<p class='mute'>this step recorded no change</p>"
            )
        return "<p class='empty'>select a step or an action to see its before and after</p>"

    def _action_detail(self, journal: Journal, rec: RunRecord, e: Entry) -> str:
        cls, label = _undo_label(e)
        a = e.action
        head = (
            f"<dl><dt>step</dt><dd>{e.step} &middot; action {e.seq} &middot; {esc(e.ts[11:23])}"
            f" UTC</dd><dt>kind</dt><dd>{esc(a.kind)}</dd>"
            f"<dt>undo</dt><dd class='{cls}'>{esc(label)}</dd>"
        )
        base = f"/run/{quote(rec.id, safe='')}"
        if isinstance(a, FileAction):
            before = journal.store.get(a.before_hash) if a.before_hash else None
            after = journal.store.get(a.after_hash) if a.after_hash else None
            head += f"<dt>path</dt><dd><code>{esc(a.path)}</code> {esc(a.op)}</dd></dl>"
            if a.op in ("mkdir", "rmdir"):
                return head + f"<p>directory {'created' if a.op == 'mkdir' else 'removed'}</p>"
            size = (
                f"{len(before) if before is not None else 0} &rarr; "
                f"{len(after) if after is not None else 0} bytes"
            )
            return (
                head + f"<p class='mute'>{size} &middot; "
                f"<a href='{base}/file?path={quote(a.path)}&step={e.step}'>open the file as it "
                "was after this step</a></p>"
                + _diff_html(a.path, before, after)
                + "<details><summary>before and after, side by side</summary>"
                f"<div class='twocol'><div><h3>before</h3>{_content_html(before, 'before')}</div>"
                f"<div><h3>after</h3>{_content_html(after, 'after')}</div></div></details>"
            )
        if isinstance(a, DbAction):
            comp = "".join(
                f"<li><code>{esc(c.get('sql', ''))}</code>"
                + (f" <span class='mute'>{esc(c.get('params'))}</span>" if c.get("params") else "")
                + "</li>"
                for c in a.compensation
            )
            head += (
                f"<dt>database</dt><dd>{esc(a.database)}</dd><dt>table</dt>"
                f"<dd>{esc(a.table or '(none)')}</dd><dt>rows affected</dt>"
                f"<dd>{a.rows_affected}</dd></dl>"
            )
            return (
                head + "<div class='twocol'><div><h3>after: the statement as run</h3>"
                f"<pre>{esc(a.statement)}"
                + (f"\nparams: {esc(a.params)}" if a.params else "")
                + "</pre></div><div><h3>before: restored by</h3>"
                + (
                    f"<ol>{comp}</ol>"
                    if comp
                    else f"<p class='{cls}'>{esc(label)}</p>"
                    if not e.reversible
                    else "<p class='mute'>no compensation needed</p>"
                )
                + "</div></div>"
            )
        if isinstance(a, NetworkAction):
            sent = "recorded while staged, not sent" if a.status is None else f"status {a.status}"
            head += (
                f"<dt>request</dt><dd><code>{esc(a.method)} {esc(a.host)}{esc(a.path)}</code></dd>"
                f"<dt>service</dt><dd>{esc(a.service or '(direct)')}</dd>"
                f"<dt>response</dt><dd>{esc(sent)}</dd>"
                f"<dt>request hash</dt><dd><code>{esc(a.request_hash[:16])}&hellip;</code>"
                "</dd></dl>"
            )
            if e.reversible:
                return head + "<p>a read; nothing to restore</p>"
            return (
                head + "<p class='warn'>a remote side effect: the state before it is not held "
                "anywhere this runtime controls. The undo report names it; a policy with "
                '<code>irreversible = "block"</code> refuses it before it is sent.</p>'
            )
        return head + "</dl>"

    # ----- forks -------------------------------------------------------------
    def forks(self, journal: Journal, rec: RunRecord) -> str:
        runs = journal.list_runs()
        children = [r for r in runs if r.parent_run == rec.id]
        if children:
            group, title = children, f"forks of {esc(rec.id)}"
        elif rec.parent_run:
            group = [r for r in runs if r.parent_run == rec.parent_run]
            title = (
                f"forked from <a href='/run/{esc(rec.parent_run)}'>{esc(rec.parent_run)}</a>, "
                "with its siblings"
            )
        else:
            return (
                "<p class='empty'>no forks of this run. <code>saferun fork RUN --task ...</code>"
                " starts one from its snapshot; <code>saferun race</code> starts several and "
                "keeps the best.</p>"
            )
        cols = []
        for r in group:
            entries = journal.entries(r.id)
            steps = journal.step_records(r.id)
            files = {p for p, d in final_file_state(journal, r.id).items() if d != "dir"}
            kept = r.meta.get("race_winner") is True
            if kept:
                result = "<span class='kept'>kept</span>"
            elif r.status == "discarded":
                result = "discarded"
            elif r.meta.get("applied"):
                result = "applied"
            else:
                result = "staged" if r.staged else "live"
            check = r.meta.get("race_check")
            cols.append(
                {
                    "cur": r.id == rec.id,
                    "head": f"<a href='/run/{esc(r.id)}'>{esc(r.id)}</a>"
                    + (" <span class='mute'>(this run)</span>" if r.id == rec.id else ""),
                    "candidate": esc(r.meta.get("candidate") or r.task[:30] or ""),
                    "result": result,
                    "status": esc(r.status),
                    "check": "passed"
                    if check is True
                    else "failed"
                    if check is False
                    else "<span class='mute'>none</span>",
                    "steps": str(len(steps)),
                    "actions": str(len(entries)),
                    "cannot undo": str(sum(1 for e in entries if not e.reversible)),
                    "refused": str(sum(1 for s in steps if s.refused)),
                    "undone": str(sum(1 for e in entries if e.undone_at)),
                    "files changed": str(len(files)),
                    "wall time": esc(
                        fmt_s(r.meta["race_duration_s"])
                        if isinstance(r.meta.get("race_duration_s"), (int, float))
                        else fmt_s(sum(s.duration_s or 0.0 for s in steps))
                    ),
                    "summary": esc((r.meta.get("summary") or "")[:60]),
                }
            )
        heads = "".join(f"<th class='{'cur' if c['cur'] else ''}'>{c['head']}</th>" for c in cols)
        body = ""
        for key in (
            "candidate", "result", "status", "check", "steps", "actions", "cannot undo",
            "refused", "undone", "files changed", "wall time", "summary",
        ):  # fmt: skip
            body += (
                f"<tr><th>{key}</th>"
                + "".join(f"<td class='{'cur' if c['cur'] else ''}'>{c[key]}</td>" for c in cols)
                + "</tr>"
            )
        return (
            f"<p class='mute'>{title}</p><div style='overflow:auto'><table>"
            f"<thead><tr><th></th>{heads}</tr></thead><tbody>{body}</tbody></table></div>"
        )

    # ----- apply -------------------------------------------------------------
    def _apply_summary(self, journal: Journal, rec: RunRecord) -> tuple[str, int, int]:
        state = final_file_state(journal, rec.id)
        files = [(p, d) for p, d in sorted(state.items()) if d != "dir"]
        statements = [
            e
            for e in journal.entries(rec.id)
            if isinstance(e.action, DbAction) and e.action.op not in ("read", "transaction")
        ]
        irreversible = [e for e in journal.entries(rec.id) if not e.reversible]
        items = "".join(
            f"<li><code>{esc(p)}</code> {'deleted' if d is None else 'written'}</li>"
            for p, d in files
        )
        text = (
            f"<p>This writes <b>{len(files)}</b> file change(s) into "
            f"<code>{esc(rec.source_dir)}</code> and replays <b>{len(statements)}</b> database "
            f"statement(s) on <code>{esc(rec.meta.get('db_path') or '(no database)')}</code>, "
            "exactly what <code>saferun apply</code> does. Network requests are not replayed.</p>"
            + (f"<ul>{items}</ul>" if items else "<p class='mute'>no file changes</p>")
            + (
                f"<p class='warn'>{len(irreversible)} recorded action(s) cannot be undone "
                "afterwards; they are listed in the steps table.</p>"
                if irreversible
                else ""
            )
        )
        return text, len(files), len(statements)

    def apply_dialog(self, journal: Journal, rec: RunRecord) -> str:
        text, files, statements = self._apply_summary(journal, rec)
        base = f"/run/{quote(rec.id, safe='')}"
        return (
            f"<dialog id='apply-dialog' aria-labelledby='apply-title'><h2 id='apply-title'>"
            f"Apply {esc(rec.id)}?</h2>{text}<form method='post' action='{base}/apply'>"
            "<input type='hidden' name='confirm' value='1'><div class='buttons'>"
            "<button type='button' class='cancel'>Cancel</button>"
            f"<button class='primary'>Apply {files} file(s) and {statements} statement(s)</button>"
            "</div></form></dialog>"
        )

    def apply_confirm_page(self, run_id: str) -> str:
        journal = self.journal()
        rec = journal.get_run(run_id)
        text, files, statements = self._apply_summary(journal, rec)
        base = f"/run/{quote(rec.id, safe='')}"
        body = (
            f"<h1>Apply {esc(rec.id)}?</h1>{text}<form method='post' action='{base}/apply'>"
            "<input type='hidden' name='confirm' value='1'>"
            f"<a class='btn' href='{base}'>Cancel</a> "
            f"<button class='primary'>Apply {files} file(s) and {statements} statement(s)</button>"
            "</form>"
        )
        return self.page("apply", body, journal, current=run_id)

    def do_apply(self, run_id: str) -> str:
        journal = self.journal()
        rec = journal.get_run(run_id)
        files, statements = apply_run(journal, rec.id)
        notice = f"applied {files} file change(s) to {rec.source_dir}"
        if rec.meta.get("db_path"):
            notice += f"\nreplayed {statements} database statement(s) on {rec.meta['db_path']}"
        return self.screen(run_id, notice=notice)

    def do_undo(self, run_id: str, step: int | None) -> str:
        report = undo_run(self.journal(), run_id, step)
        return self.screen(run_id, notice=report.text())

    # ----- one file ----------------------------------------------------------
    def file(self, run_id: str, path: str, step: int) -> str:
        journal = self.journal()
        last: Entry | None = None
        for e in journal.entries(run_id):
            if e.step > step:
                break
            if isinstance(e.action, FileAction) and e.action.path == path:
                last = e
        base = f"/run/{quote(run_id, safe='')}"
        nav = f"<p><a href='{base}'>&larr; back to the run</a></p>"
        if last is None:
            content = f"<p class='mute'>this file was not changed by step {step} or before</p>"
        else:
            a = last.action
            assert isinstance(a, FileAction)
            data = journal.store.get(a.after_hash) if a.after_hash else None
            content = _content_html(data, "after")
        return self.page(path, f"<h1>{esc(path)} after step {step}</h1>{nav}{content}", journal)

    # ----- routing -----------------------------------------------------------
    def handle(
        self, method: str, raw_path: str, body: bytes = b""
    ) -> tuple[int, str, dict[str, str]]:
        url = urlsplit(raw_path)
        parts = [p for p in url.path.split("/") if p]
        query = parse_qs(url.query)
        form = parse_qs(body.decode("utf-8", "replace")) if body else {}

        def intq(name: str) -> int | None:
            return int(query[name][0]) if query.get(name) else None

        try:
            if not parts:
                return 200, self.latest(), {}
            if parts[0] == "runs":
                return 200, self.runs(), {}
            if parts[0] == "go":
                target = query.get("run", [""])[0]
                return 303, "", {"Location": f"/run/{quote(target, safe='')}"}
            if parts[0] != "run" or len(parts) < 2:
                return 404, self.error_page(404, raw_path), {}
            run_id = parts[1]
            sub = parts[2] if len(parts) > 2 else ""
            if method == "POST" and sub == "undo":
                return 200, self.do_undo(run_id, intq("step")), {}
            if method == "POST" and sub == "apply":
                if form.get("confirm", [""])[0] != "1":
                    return 400, self.error_page(400, "apply needs confirmation"), {}
                return 200, self.do_apply(run_id), {}
            if method != "GET":
                return 405, self.error_page(405, method), {}
            if sub == "":
                hide = set(query["hide"][0].split(",")) - {""} if query.get("hide") else set()
                return (
                    200,
                    self.screen(
                        run_id, intq("action"), intq("step"), query.get("q", [""])[0], hide
                    ),
                    {},
                )
            if sub == "detail":
                journal = self.journal()
                rec = journal.get_run(run_id)
                fragment = self.detail_fragment(
                    journal,
                    rec,
                    journal.entries(run_id),
                    journal.step_records(run_id),
                    intq("action"),
                    intq("step"),
                )
                if query.get("fragment"):
                    return 200, fragment, {}
                return 200, self.page(run_id, fragment, journal, current=run_id), {}
            if sub == "file":
                return 200, self.file(run_id, query.get("path", [""])[0], intq("step") or 1), {}
            if sub == "apply":
                return 200, self.apply_confirm_page(run_id), {}
            return 404, self.error_page(404, raw_path), {}
        except KeyError as exc:
            return 404, self.error_page(404, str(exc)), {}
        except ValueError as exc:
            return 400, self.error_page(400, str(exc)), {}


class ReviewServer:
    def __init__(self, home: Path, host: str = "127.0.0.1", port: int = 8765) -> None:
        self.app = ReviewApp(home)
        app = self.app

        class Handler(BaseHTTPRequestHandler):
            def _serve(self, method: str, body: bytes = b"") -> None:
                status, text, headers = app.handle(method, self.path, body)
                data = text.encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                for key, value in headers.items():
                    self.send_header(key, value)
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self) -> None:  # noqa: N802
                self._serve("GET")

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length") or 0)
                self._serve("POST", self.rfile.read(length) if length else b"")

            def log_message(self, *args: object) -> None:
                pass

        self.server = ThreadingHTTPServer((host, port), Handler)
        self._thread: threading.Thread | None = None

    @property
    def url(self) -> str:
        host, port = self.server.server_address[:2]
        return f"http://{host}:{port}"

    def start(self) -> ReviewServer:
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def serve_forever(self) -> None:
        self.server.serve_forever()

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()
