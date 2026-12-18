"""The GUI's global frame: a vertical ribbon on the left edge of every page (served by blade/gui.py, which injects it into each page).

Top to bottom it holds the TWO GLOBAL SELECTIONS that apply to the whole BLADE workflow, then the pages:
  1. BLADE (title)
  2. MODE        SIMULATION / REAL BEAMLINE   - one switch for everything (blade/mode.py): GUI pages, MCP tools in this process, procedures, Sync & Loop, real motors
  3. BEAMLINE    profile dropdown             - one selection for everything (blade/beamline.py): profile, twin, PV maps, simulator, per-beamline folders, real motors
  4. the pages, each with a one-line STATUS INHERITED from the mode (e.g. Devices: "sync reads the devices" in REAL, "cached sync" in SIMULATION)
Pages mark their own status pills with `data-section-status="<section>"`; this script fills them from the same table, so a page can never disagree with the global mode.
A red bar across the top shows while REAL. The server renders the first paint from the live state (no flash of the wrong mode); the script keeps it current (poll + events).
Adding a page = one entry in TABS (and a route in gui.py). The ribbon uses the theme variables every page defines. Nothing here talks to hardware: the buttons call /api/mode*
and /api/beamline*, and the server decides (confirmation text, pre-flight, local-only header, "not while REAL", "not while a job runs")."""
import html
import json

# (id, path, label, icon paths, {mode: status shown under the label and in the page's own status pill})
TABS = [
    ("vbl", "/vbl", "Virtual Beamline", '<path d="M2 12h6M8 6v12M12 6v4M12 14v4M12 12h5"/><rect x="17" y="8" width="5" height="8" rx="1"/>',
     {"sim": "simulator", "real": "camera = simulator; controls move real devices"}),
    ("loop", "/devices", "Devices", '<path d="M4 12a8 8 0 0114-5.3M20 12a8 8 0 01-14 5.3"/><path d="M18 3v4h-4M6 21v-4h4"/>',
     {"sim": "cached device sync", "real": "LIVE: sync reads the devices"}),
    ("physics", "/physics", "Physics", '<path d="M2 12c3-8 5-8 8 0s5 8 8 0c1-2 2-3 4-3"/><path d="M2 20h20" opacity=".5"/>',
     {"sim": "simulator models", "real": "model reference (offline)"}),
    ("kb", "/kb", "Knowledge Base", '<path d="M5 4h11a3 3 0 013 3v13H8a3 3 0 01-3-3z"/><path d="M5 17a3 3 0 013-3h11"/>',
     {"sim": "offline reference", "real": "offline reference"}),
    ("twin", "/twin", "Beamline Twin", '<rect x="3" y="4" width="7" height="5" rx="1"/><rect x="14" y="15" width="7" height="5" rx="1"/><path d="M6.5 9v3h11v3"/>',
     {"sim": "offline reference", "real": "offline reference"}),
    ("pending", "/pending", "Pending (temp)", '<path d="M12 3a9 9 0 100 18 9 9 0 000-18z"/><path d="M12 7v5l3 2"/>',
     {"sim": "checks to make at the beamline", "real": "checks to make at the beamline"}),
]
WIDTH = 196

CSS = f"""<style id="blade-nav-css">
body{{padding-left:{WIDTH}px!important}}
#bnav{{position:fixed;left:0;top:0;bottom:0;width:{WIDTH}px;z-index:40;background:var(--panel,#fff);border-right:1px solid var(--line,#dde2ea);display:flex;flex-direction:column;align-items:stretch;padding:10px 8px;gap:4px;overflow-y:auto;font:12px/1.2 system-ui,sans-serif;box-sizing:border-box}}
#bnav .mark{{font:800 17px/1 ui-monospace,Menlo,Consolas,monospace;letter-spacing:.2em;color:var(--ink,#1b2330);padding:2px 2px 8px}}
#bnav .blk{{border:1px solid var(--line,#dde2ea);border-radius:8px;padding:6px 7px 7px;background:var(--bg,#f4f5f8)}}
#bnav .blk>label,#bnav .blk>.lab{{display:block;font:700 9.5px/1 system-ui,sans-serif;letter-spacing:.1em;text-transform:uppercase;color:var(--mute,#677386);margin-bottom:5px}}
#bmode button{{display:block;width:100%;font:800 13px/1.15 ui-monospace,Menlo,Consolas,monospace;letter-spacing:.04em;padding:9px 4px;border-radius:7px;cursor:pointer;border:2px solid var(--warn,#a96a08);background:var(--warnbg,#fdf1dc);color:var(--warn,#a96a08)}}
#bmode.real button{{background:var(--bad,#c0352b);color:#fff;border-color:var(--bad,#c0352b)}}
#bmode #bstop{{margin-top:6px;background:#7a0f08;color:#fff;border:2px solid #fff;font-size:14px;padding:11px 4px;box-shadow:0 0 0 2px var(--bad,#c0352b)}}#bmode:not(.real) #bstop{{display:none}}#bmode.off button:first-child{{background:#444;border-color:#444}}
#bmode small,#bbl small{{display:block;margin-top:4px;font-size:10px;color:var(--mute,#677386)}}
#bbl select{{width:100%;font:600 12.5px system-ui,sans-serif;padding:6px 4px;border:1px solid var(--line,#dde2ea);border-radius:6px;background:var(--panel,#fff);color:var(--ink,#1b2330);cursor:pointer}}
#bbl select:disabled{{opacity:.6;cursor:not-allowed}}#bbl .err{{color:var(--bad,#c0352b);font-weight:600}}
#bnav .pages{{margin-top:6px;display:flex;flex-direction:column;gap:1px}}
#bnav a{{display:grid;grid-template-columns:24px 1fr;column-gap:8px;align-items:center;padding:7px 6px 6px;text-decoration:none;color:var(--mute,#677386);border-left:3px solid transparent;border-radius:0 6px 6px 0}}
#bnav a svg{{grid-row:1/3;width:22px;height:22px;fill:none;stroke:currentColor;stroke-width:1.7;stroke-linecap:round;stroke-linejoin:round}}
#bnav a span{{font-size:12px;font-weight:700}}#bnav a small{{font-size:10px;font-weight:500;color:var(--mute,#677386)}}
#bnav a small.live{{color:var(--bad,#c0352b);font-weight:700}}
#bnav a:hover{{background:var(--accbg,#e6eefb);color:var(--ink,#1b2330)}}
#bnav a[aria-current=page]{{background:var(--accbg,#e6eefb);color:var(--acc,#2160c4);border-left-color:var(--acc,#2160c4)}}
#bnav a:focus-visible{{outline:2px solid var(--acc,#2160c4);outline-offset:-2px}}
[data-section-status]{{white-space:nowrap}}.real-only{{display:none}}html[data-real] .real-only{{display:block}}html[data-real] .sim-only{{display:none}}html[data-real] [data-section-status].pill{{background:var(--bad,#c0352b)!important;color:#fff!important;border-color:transparent!important}}
html[data-real] body{{padding-top:20px!important}}
html[data-real] body::before{{content:"REAL BEAMLINE - actions command the real motors";position:fixed;top:0;left:0;right:0;height:20px;background:#c0352b;color:#fff;text-align:center;font:700 11px/20px system-ui,sans-serif;letter-spacing:.05em;z-index:60}}
html[data-real] #bnav{{top:20px}}
#bmdlg{{position:fixed;inset:0;z-index:70;background:rgba(0,0,0,.45);display:flex;align-items:center;justify-content:center;font:13px/1.4 system-ui,sans-serif}}
#bmdlg .p{{background:var(--panel,#fff);color:var(--ink,#1b2330);border:1px solid var(--line,#dde2ea);border-radius:10px;max-width:560px;width:92%;padding:14px 16px;max-height:86vh;overflow:auto}}
#bmdlg h3{{margin:0 0 6px;font-size:15px}}#bmdlg .bad{{color:var(--bad,#c0352b)}}#bmdlg .good{{color:var(--ok,#168a4a)}}#bmdlg code{{font:12px ui-monospace,Menlo,monospace}}
#bmdlg input{{font:13px ui-monospace,Menlo,monospace;padding:4px 8px;width:100%;box-sizing:border-box;margin:6px 0}}#bmdlg .r{{display:flex;gap:8px;justify-content:flex-end;margin-top:8px}}
#bmdlg button{{font:12px system-ui;padding:5px 12px;border-radius:6px;border:1px solid var(--line,#dde2ea);background:var(--panel,#fff);color:var(--ink,#1b2330);cursor:pointer}}#bmdlg button.go{{background:var(--bad,#c0352b);color:#fff;border-color:var(--bad,#c0352b)}}#bmdlg button:disabled{{opacity:.45;cursor:not-allowed}}
@media(max-width:640px){{body{{padding-left:52px!important}}#bnav{{width:52px;padding:6px 3px}}#bnav .mark{{font-size:9px;letter-spacing:.05em}}#bnav a span,#bnav a small,#bnav .blk>label,#bnav .blk>.lab,#bmode small,#bbl small{{display:none}}#bnav a{{grid-template-columns:1fr;justify-items:center}}#bnav a svg{{grid-row:auto}}#bmode button{{font-size:10px;padding:6px 1px}}#bbl select{{font-size:10px;padding:3px 0}}}}
</style>"""


def _state(state):
    """Normalise the optional server-side state {"mode": str, "beamline": {"current": {...}, "available": [...]}} (defaults: SIMULATION, no beamline list)."""
    st = state or {}
    bl = st.get("beamline") or {}
    return st.get("mode") or "SIMULATION", bl.get("current") or {}, bl.get("available") or []


def ribbon(active, state=None):
    """The ribbon HTML with `active` (a TABS id) marked as the current page; `state` (optional) renders the first paint of mode + beamline."""
    mode, cur, avail = _state(state)
    real = mode == "REAL BEAMLINE"
    key = "real" if real else "sim"
    items = []
    for tid, path, label, icon, status in TABS:
        c = ' aria-current="page"' if tid == active else ""
        live = ' class="live"' if real and tid == "loop" else ""
        items.append(f'<a href="{path}" title="{html.escape(label)}"{c}><svg viewBox="0 0 24 24" aria-hidden="true">{icon}</svg><span>{html.escape(label)}</span>'
                     f'<small data-tab-status="{tid}"{live}>{html.escape(status[key])}</small></a>')
    opts = "".join(f'<option value="{html.escape(b["id"])}"{" selected" if b["id"] == cur.get("id") else ""}>{html.escape(b["label"])}</option>' for b in avail) \
        or f'<option>{html.escape(cur.get("label") or "-")}</option>'
    dis = " disabled" if real else ""
    tw = f'profile {html.escape(cur.get("id", ""))} · twin {html.escape(cur.get("twin", ""))}' if cur else ""
    return (f'<nav id="bnav" aria-label="BLADE pages"><div class="mark">BLADE</div>'
            f'<div class="blk{" real" if real else ""}" id="bmode"><span class="lab">Mode</span><button type="button" title="Global mode for ALL of BLADE: click to switch">'
            f'<span class="m">{"REAL BEAMLINE" if real else "SIMULATION"}</span></button><button type="button" id="bstop" title="EMERGENCY STOP: disarm BLADE and stop every motor it moved">&#9632; STOP</button><small>{"commands the real motors" if real else "nothing touches hardware"}</small></div>'
            f'<div class="blk" id="bbl"><label for="bblsel">Beamline</label><select id="bblsel" title="Global beamline profile for ALL of BLADE"{dis}>{opts}</select>'
            f'<small>{tw}</small></div>'
            f'<div class="pages">{"".join(items)}</div></nav>')


MODE_JS = r"""<script id="blade-mode-js">(function(){
var box=document.getElementById('bmode');if(!box)return;var btn=box.querySelector('button'),sel=document.getElementById('bblsel'),info=document.querySelector('#bbl small'),
 H={'Content-Type':'application/json','X-Blade-Edit':'1'},cur={mode:'SIMULATION'},TABS=__TABS__,SECT=__SECT__;
function el(t,c,x){var e=document.createElement(t);if(c)e.className=c;if(x!=null)e.textContent=x;return e}
function paint(s){cur=s;var real=s.mode==='REAL BEAMLINE',k=real?'real':'sim';var off=real&&s.armed===false;box.className='blk'+(real?' real':'')+(off?' off':'');btn.firstChild.textContent=off?'REAL - DISARMED':s.mode;box.querySelector('small').textContent=off?'STOPPED: click to re-arm':real?'commands the real motors':'nothing touches hardware';
 btn.title=real?'REAL BEAMLINE - click to return to SIMULATION':'SIMULATION - click to switch to REAL BEAMLINE';
 if(real)document.documentElement.setAttribute('data-real','1');else document.documentElement.removeAttribute('data-real');document.documentElement.setAttribute('data-mode',k);
 Object.keys(TABS).forEach(function(t){var n=document.querySelector('[data-tab-status="'+t+'"]');if(n){n.textContent=TABS[t][k];n.className=(real&&t==='loop')?'live':''}});
 document.querySelectorAll('[data-section-status]').forEach(function(n){var d=SECT[n.getAttribute('data-section-status')];if(d)n.textContent=d[k]});
 if(sel)sel.disabled=real;if(sel)sel.title=real?'Switch to SIMULATION before changing the beamline':'Global beamline profile for ALL of BLADE';
 if(s.beamline&&sel){if(sel.value!==s.beamline.id&&Array.prototype.some.call(sel.options,function(o){return o.value===s.beamline.id}))sel.value=s.beamline.id;if(info)info.textContent='profile '+s.beamline.id+' \u00b7 twin '+s.beamline.twin}
 try{window.dispatchEvent(new CustomEvent('blade-mode',{detail:s}))}catch(e){}}
function poll(){fetch('/api/mode',{cache:'no-store'}).then(function(r){return r.json()}).then(function(s){if(s.beamline&&cur.beamline&&s.beamline.id!==cur.beamline.id){location.reload();return}paint(s)}).catch(function(){})}
async function post(u,b){var r=await fetch(u,{method:'POST',headers:H,body:JSON.stringify(b||{})});var j=await r.json();if(j.error)throw new Error(j.error);return j}
if(sel){var last=sel.value;sel.onchange=async function(){var want=sel.value;try{await post('/api/beamline/set',{id:want});location.reload()}catch(e){sel.value=last;if(info){info.textContent=e.message;info.className='err'}}}}
function dialog(){var ov=el('div');ov.id='bmdlg';var p=el('div','p');ov.appendChild(p);document.body.appendChild(ov);var close=function(){ov.remove()};ov.onclick=function(e){if(e.target===ov)close()};
 var bl=(cur.beamline&&cur.beamline.label)||'';
 if(cur.mode==='REAL BEAMLINE'&&cur.armed===false){p.appendChild(el('h3',null,'BLADE is DISARMED (stopped)'));p.appendChild(el('div',null,'No move can start. Re-arm only when the stage is safe: this repeats the pre-flight and needs the typed confirmation. Switching to SIMULATION keeps it disarmed.'));
  var ri=el('input');ri.placeholder='type REAL BEAMLINE to re-arm';p.appendChild(ri);var rm=el('div','bad');p.appendChild(rm);var rr=el('div','r'),rc=el('button',null,'Cancel'),rg=el('button','go','Re-arm'),rs=el('button',null,'Switch to SIMULATION');rc.onclick=close;rg.disabled=true;ri.oninput=function(){rg.disabled=ri.value!=='REAL BEAMLINE'};
  rg.onclick=async function(){rg.disabled=true;try{paint(await post('/api/mode/set',{mode:'real',confirm:ri.value}));close()}catch(e){rm.textContent=e.message;rg.disabled=false}};rs.onclick=async function(){try{paint(await post('/api/mode/set',{mode:'simulation'}));close()}catch(e){rm.textContent=e.message}};rr.append(rc,rs,rg);p.appendChild(rr);return}
 if(cur.mode==='REAL BEAMLINE'){p.appendChild(el('h3',null,'Switch back to SIMULATION?'));p.appendChild(el('div',null,'The real instrument is disarmed and disconnected for the whole of BLADE. Nothing moves.'));
  var r=el('div','r'),c=el('button',null,'Cancel'),g=el('button',null,'Switch to SIMULATION');c.onclick=close;g.onclick=async function(){try{paint(await post('/api/mode/set',{mode:'simulation'}));close()}catch(e){p.appendChild(el('div','bad',e.message))}};r.append(c,g);p.appendChild(r);return}
 p.appendChild(el('h3',null,'Switch BLADE to REAL BEAMLINE'+(bl?' - '+bl:'')));
 p.appendChild(el('div',null,'This one switch changes the whole workflow: every move BLADE then makes (MCP tools, procedures) commands the real motors of the selected beamline - omega, x, y, z and the aero-X base of the active station only, in small checked steps - and Sync & Loop reads the live devices. Use only at the beamline, with the staff\'s agreement.'));
 var out=el('div');out.style.margin='8px 0';out.textContent='Checking readiness (read-only)...';p.appendChild(out);
 var inp=el('input');inp.placeholder='type REAL BEAMLINE to confirm';inp.disabled=true;p.appendChild(inp);var msg=el('div','bad');p.appendChild(msg);
 var r2=el('div','r'),c2=el('button',null,'Cancel'),g2=el('button','go','Switch to REAL BEAMLINE');g2.disabled=true;c2.onclick=close;r2.append(c2,g2);p.appendChild(r2);
 var ready=false;function upd(){g2.disabled=!(ready&&inp.value==='REAL BEAMLINE')}inp.oninput=upd;
 g2.onclick=async function(){g2.disabled=true;msg.textContent='';try{paint(await post('/api/mode/set',{mode:'real',confirm:inp.value}));close()}catch(e){msg.textContent=e.message;upd()}};
 post('/api/mode/preflight').then(function(pf){out.textContent='';ready=!!pf.ready;
  out.appendChild(el('div',pf.ready?'good':'bad',pf.ready?'Pre-flight passed: all motors reachable, units right, mappings verified.':'Not ready - the switch stays disabled:'));
  (pf.blockers||[]).forEach(function(b){out.appendChild(el('div','bad','- '+b))});Object.keys(pf.controls||{}).forEach(function(k){var c=pf.controls[k];out.appendChild(el('div',null,k+'  '+(c.record||'')+'  '+(c.units||'?')+'  limits '+JSON.stringify(c.limits||[])+'  map: '+(c.mapping||'none')))});
  inp.disabled=!ready;upd();if(ready)inp.focus()}).catch(function(e){out.textContent='';out.appendChild(el('div','bad','Pre-flight failed: '+e.message))})}
btn.onclick=dialog;var stp=document.getElementById('bstop');if(stp)stp.onclick=async function(){stp.disabled=true;try{paint(await post('/api/mode/stop',{}))}catch(e){alert('STOP request failed: '+e.message+'  -> switch the mode to SIMULATION or stop the motors by hand')}stp.disabled=false};poll();setInterval(poll,8000);})();</script>"""


def _js():
    tabs = {t[0]: t[4] for t in TABS}
    return MODE_JS.replace("__TABS__", json.dumps(tabs)).replace("__SECT__", json.dumps(SECTIONS))


# status text for a page's own pill (`data-section-status="<id>"`): same words as the ribbon unless the page needs its own
SECTIONS = {**{t[0]: t[4] for t in TABS}, "vbl-pill": {"sim": "SIMULATION", "real": "SIMULATOR VIEW - real mode on"}, "model-pill": {"sim": "SIMULATION", "real": "MODEL REFERENCE"},
            "loop-pill": {"sim": "SIMULATION", "real": "REAL BEAMLINE - live"}}


def inject(page, active, state=None):
    """Put the ribbon (and its CSS + script) into a page's HTML: CSS before </head>, the nav right after <body>, the script before </body>. `state` (optional): server-side mode/beamline."""
    if 'id="bnav"' in page:
        return page
    assert "</head>" in page and "<body>" in page, "page has no <head>/<body> to inject the navigation into"
    return page.replace("</head>", CSS + "</head>", 1).replace("<body>", "<body>" + ribbon(active, state), 1).replace("</body>", _js() + "</body>", 1)
