"""Visual HTML report of a library comparison. One self-contained file: opens in any browser
and can be kept or shared; no external resources (a small inline script draws the treemap)."""
import html
import json
import os
import time
from typing import Dict, List

from library import FolderReport, ROOT_LABEL

MAX_GROUPS = 50
MAX_TILES = 4000   # above this many files the treemap groups files per folder and status

CSS = """
:root{--bg:#f6f7fb;--card:#fff;--tx:#1d2233;--mt:#6a7088;--bd:#e3e6f0;--new:#2e9e5b;--copy:#e9a23b;--lib:#3b82d6;--bad:#d64545}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--tx);font:15px/1.5 system-ui,-apple-system,Segoe UI,Roboto,sans-serif}
main{max-width:980px;margin:0 auto;padding:28px 20px 60px}
h1{font-size:22px;margin:0 0 4px}
.sub{color:var(--mt);font-size:13px;word-break:break-all}
.verdict{margin:22px 0 14px;padding:16px 20px;border-radius:12px;background:var(--card);border:1px solid var(--bd);font-size:19px;font-weight:600}
.bar{display:flex;height:34px;border-radius:10px;overflow:hidden;background:var(--bd)}
.bar div{min-width:0}
.legend{display:flex;gap:22px;flex-wrap:wrap;margin:10px 2px 22px;font-size:14px}
.dot{display:inline-block;width:11px;height:11px;border-radius:3px;margin-right:6px;vertical-align:-1px}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(260px,1fr));gap:14px;margin-bottom:26px}
.card{background:var(--card);border:1px solid var(--bd);border-radius:12px;padding:16px 18px}
.card h2{font-size:13px;text-transform:uppercase;letter-spacing:.06em;color:var(--mt);margin:0 0 8px}
.card .big{font-size:30px;font-weight:700;line-height:1.1}
.card ul{margin:10px 0 0;padding:0;list-style:none;font-size:14px}
.card li{padding:3px 0;color:var(--mt)}
.card li b{color:var(--tx);font-weight:600}
.warn{color:var(--bad)!important}
h3{font-size:16px;margin:26px 0 8px}
table{width:100%;border-collapse:collapse;background:var(--card);border:1px solid var(--bd);border-radius:12px;overflow:hidden;font-size:14px}
th,td{text-align:left;padding:8px 12px;border-bottom:1px solid var(--bd)}
th{font-size:12px;text-transform:uppercase;letter-spacing:.05em;color:var(--mt);background:#fafbfe}
td.n,th.n{text-align:right;font-variant-numeric:tabular-nums}
tr:last-child td{border-bottom:0}
.mini{display:flex;height:10px;width:140px;border-radius:5px;overflow:hidden;background:var(--bd)}
details{background:var(--card);border:1px solid var(--bd);border-radius:10px;margin:8px 0;padding:8px 14px;font-size:13px}
summary{cursor:pointer;font-weight:600}
details ul{margin:8px 0 2px;padding-left:18px;color:var(--mt);word-break:break-all}
.modes{display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin:0 0 10px}
.modes button{font:inherit;font-size:13px;padding:4px 10px;border:1px solid var(--bd);border-radius:8px;background:var(--card);color:var(--tx);cursor:pointer}
.modes button.on{border:2px solid var(--lib);padding:3px 9px}
#tm{display:block;background:var(--card);border:1px solid var(--bd);border-radius:12px}
.info{min-height:44px;margin:10px 2px 0;font-size:14px}
.foot{margin-top:30px;color:var(--mt);font-size:12px}
"""


def human_size(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def _date(ts: float) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(ts)) if ts else "?"


def _seg(count: int, total: int, color: str) -> str:
    if not total or not count:
        return ""
    return f'<div style="width:{100.0 * count / total:.3f}%;background:var({color})"></div>'


def _e(s) -> str:
    return html.escape(str(s))


def build_tree(report: FolderReport) -> Dict:
    """Nested folders for the treemap. Leaves are files [size, status] or, for big folders,
    groups of files per folder and status."""
    mixed = {m for m in report.mixed_folders}
    grouped = len(report.files) > MAX_TILES
    root: Dict = {"n": "", "c": []}
    nodes = {"": root}

    def folder(parts: List[str]) -> Dict:
        key = os.sep.join(parts)
        if key not in nodes:
            parent = folder(parts[:-1])
            node = {"n": parts[-1], "c": []}
            if key in mixed:
                node["m"] = 1
            parent["c"].append(node)
            nodes[key] = node
        return nodes[key]

    if "." in mixed:
        root["m"] = 1
    for f in report.files:
        parts = f.path.split(os.sep)
        parent = folder(parts[:-1]) if len(parts) > 1 else folder([ROOT_LABEL])
        if grouped:
            hit = next((c for c in parent["c"] if c.get("t") == f.status and "k" in c), None)
            if hit is None:
                hit = {"n": "", "s": 0, "t": f.status, "k": 0}
                parent["c"].append(hit)
            hit["s"] += max(f.size, 1)
            hit["k"] += 1
            hit["n"] = f"{hit['k']} files"
        else:
            parent["c"].append({"n": parts[-1], "s": max(f.size, 1), "t": f.status})
    return root


def _json(data) -> str:
    """JSON that is safe inside a <script> element."""
    return (json.dumps(data, separators=(",", ":")).replace("<", "\\u003c")
            .replace(">", "\\u003e").replace("&", "\\u0026"))


TREEMAP_JS = r"""
var COL=CFG.col,LAB=CFG.lab,KEYS=Object.keys(CFG.col);
var NS='http://www.w3.org/2000/svg',svg=document.getElementById('tm'),info=document.getElementById('info'),mode='all',W=960,H=520;
function sum(n){if(n.c){if(n.tot===undefined){n.tot=n.c.reduce(function(s,c){return s+sum(c)},0)}return n.tot}return n.s}
function cnt(n,o){if(!o){o={files:0,b:0};KEYS.forEach(function(k){o[k]=0})}if(n.c){n.c.forEach(function(c){cnt(c,o)})}else{var k=n.k||1;o[n.t]+=k;o.files+=k;o.b+=n.s}return o}
function mb(b){return b>=1073741824?(b/1073741824).toFixed(1)+' GB':b>=1048576?(b/1048576).toFixed(1)+' MB':(b/1024).toFixed(0)+' KB'}
function el(t,a){var e=document.createElementNS(NS,t);for(var k in a)e.setAttribute(k,a[k]);svg.appendChild(e);return e}
function squarify(items,x,y,w,h){var out=[],rest=items.slice().sort(function(a,b){return b.v-a.v}),tot=rest.reduce(function(s,i){return s+i.v},0);if(tot<=0)return out;var k=w*h/tot;rest.forEach(function(i){i.a=i.v*k});
 function worst(r,s,side){var mx=Math.max.apply(null,r.map(function(i){return i.a})),mn=Math.min.apply(null,r.map(function(i){return i.a}));return Math.max(side*side*mx/(s*s),s*s/(side*side*mn))}
 while(rest.length){var side=Math.min(w,h),row=[rest[0]],s=rest[0].a,i=1;
  while(i<rest.length){var nr=row.concat(rest[i]),ns=s+rest[i].a;if(worst(nr,ns,side)<=worst(row,s,side)){row=nr;s=ns;i++}else break}
  var t=s/side;
  if(w>=h){var yy=y;row.forEach(function(it){var hh=it.a/t;out.push({n:it.n,x:x,y:yy,w:t,h:hh});yy+=hh});x+=t;w-=t}
  else{var xx=x;row.forEach(function(it){var ww=it.a/t;out.push({n:it.n,x:xx,y:y,w:ww,h:t});xx+=ww});y+=t;h-=t}
  rest=rest.slice(row.length)}
 return out}
function draw(n,x,y,w,h,path){
 squarify(n.c.map(function(c){return{n:c,v:sum(c)}}),x,y,w,h).forEach(function(r){var c=r.n;
  if(c.c){var hd=r.w>70&&r.h>40?18:0,pp=path+c.n+'/',o=cnt(c);
   var f=el('rect',{x:r.x+.5,y:r.y+.5,width:Math.max(0,r.w-1),height:Math.max(0,r.h-1),rx:4,fill:'#eef0f7',stroke:c.m?'#d64545':'#c9cde0','stroke-width':c.m?2:1});
   var msg=pp+'  -  '+o.files+' files, '+mb(o.b)+': '+KEYS.map(function(k){return o[k]+' '+LAB[k]}).join(', ')+(c.m?'.  Mixed folder: clean it up before sorting.':'');
   f.addEventListener('mouseenter',function(){info.textContent=msg});
   if(hd){var t=el('text',{x:r.x+6,y:r.y+14,'font-size':12,'font-weight':600,fill:'#1d2233','pointer-events':'none'});t.textContent=c.n;
    if(c.m){el('circle',{cx:r.x+r.w-12,cy:r.y+10,r:7,fill:'#d64545'});var b=el('text',{x:r.x+r.w-12,y:r.y+14,'font-size':11,'font-weight':700,'text-anchor':'middle',fill:'#fff','pointer-events':'none'});b.textContent='!'}}
   draw(c,r.x+3,r.y+hd+3,r.w-6,r.h-hd-6,pp)
  }else{var on=mode==='all'||mode===c.t,j=0.75+((c.s*7919)%100)/400;
   var tile=el('rect',{x:r.x+.5,y:r.y+.5,width:Math.max(0,r.w-1),height:Math.max(0,r.h-1),fill:COL[c.t],'fill-opacity':on?j:0.12,stroke:'#fff','stroke-width':.8});
   tile.addEventListener('mouseenter',function(){info.textContent=path+c.n+'  -  '+(c.k?c.k+' files, ':'')+mb(c.s)+', '+LAB[c.t]})}})}
function render(){while(svg.firstChild)svg.removeChild(svg.firstChild);draw(DATA,0,0,W,H,'')}
document.getElementById('modes').addEventListener('click',function(e){var m=e.target.getAttribute('data-m');if(!m)return;mode=m;
 this.querySelectorAll('button').forEach(function(b){b.className=b.getAttribute('data-m')===m?'on':''});render()});
render();
"""


LIBRARY_CFG = {
    "col": {"new": "#2e9e5b", "copy": "#e9a23b", "lib": "#3b82d6"},
    "lab": {"new": "new", "copy": "extra copy inside the folder", "lib": "already in the library"},
    "modes": [("new", "New only"), ("copy", "Extra copies only"), ("lib", "Already in library only")],
}


def treemap_section(report, cfg=LIBRARY_CFG) -> str:
    if not report.files:
        return ""
    grouped = len(report.files) > MAX_TILES
    note = (f"<p class='sub'>Large folder: files are grouped per folder and status "
            f"({len(report.files)} files).</p>" if grouped else "")
    return ("<h3>Treemap</h3>"
            "<div id='modes' class='modes'><span class='sub'>Highlight</span>"
            "<button data-m='all' class='on'>Everything</button>"
            + "".join(f"<button data-m='{k}'>{_e(t)}</button>" for k, t in cfg["modes"]) + "</div>"
            "<svg id='tm' viewBox='0 0 960 520' width='100%' role='img' "
            "aria-label='Treemap: every folder is a tile, every file a sub-tile coloured by status'></svg>"
            f"<div id='info' class='info'>Hover a tile or a folder title. The area of a tile is the file size.</div>{note}"
            f"<script>var CFG={_json(cfg)};var DATA={_json(build_tree(report))};{TREEMAP_JS}</script>")


def render(report: FolderReport) -> str:
    r = report
    total = r.total
    bar = _seg(r.new, total, "--new") + _seg(r.copies, total, "--copy") + _seg(r.in_library, total, "--lib")
    legend = (
        f'<span><i class="dot" style="background:var(--new)"></i><b>New</b> {r.new} '
        f'({r.percent(r.new):.0f} %) · {human_size(r.new_bytes)}</span>'
        f'<span><i class="dot" style="background:var(--copy)"></i><b>Extra copies in this folder</b> {r.copies} '
        f'({r.percent(r.copies):.0f} %) · {human_size(r.copies_bytes)}</span>'
        f'<span><i class="dot" style="background:var(--lib)"></i><b>Already in library</b> {r.in_library} '
        f'({r.percent(r.in_library):.0f} %) · {human_size(r.in_library_bytes)}</span>')

    mixed = len(r.mixed_folders)
    cards = [
        ("How new?", f"{r.new + r.copies}", [
            f"<b>{r.new}</b> new files ({human_size(r.new_bytes)})",
            f"<b>{r.in_library}</b> already in the library ({human_size(r.in_library_bytes)})",
            f"<b>{r.total}</b> files in total ({human_size(r.total_bytes)})"],
         "not in the library"),
        ("How clean?", f"{len(r.groups)}", [
            f"<b>{r.extra_copies}</b> redundant copies inside the folder",
            f"<b>{human_size(r.wasted_bytes)}</b> wasted by them",
            "e.g. a backup copy in a subfolder" if r.groups else "no identical files inside the folder"],
         "groups of identical files"),
        ("How consistent?", f"{mixed}", [
            ("<b class='warn'>mixed folders (images and subfolders), clean up first</b>" if mixed
             else "<b>no</b> mixed folders"),
            (f"<b class='warn'>{len(r.unreadable)}</b> unreadable files" if r.unreadable
             else "<b>0</b> unreadable files"),
            f"<b>{max(0, len(r.subfolders) - (1 if any(s.name == ROOT_LABEL for s in r.subfolders) else 0))}</b>"
            f" subfolders, files from {_date(r.first_time)} to {_date(r.last_time)}"],
         "mixed folders"),
    ]
    card_html = "".join(
        f'<div class="card"><h2>{t}</h2><div class="big{" warn" if t == "How consistent?" and (mixed or r.unreadable) else ""}">'
        f'{big}</div><div class="sub">{unit}</div><ul>{"".join(f"<li>{x}</li>" for x in lines)}</ul></div>'
        for t, big, lines, unit in cards)

    rows = []
    for s in r.subfolders:
        if s.in_library == s.files and s.files:
            status = "already in library"
        elif s.in_library == 0:
            status = "all new"
        else:
            status = "partly in library"
        mini = _seg(s.new, s.files, "--new") + _seg(s.copies, s.files, "--copy") + _seg(s.in_library, s.files, "--lib")
        rows.append(f"<tr><td>{_e(s.name)}</td><td class='n'>{s.files}</td><td class='n'>{s.new}</td>"
                    f"<td class='n'>{s.copies}</td><td class='n'>{s.in_library}</td>"
                    f"<td class='n'>{human_size(s.size)}</td><td><div class='mini'>{mini}</div></td>"
                    f"<td>{status}</td></tr>")
    table = ("<table><tr><th>Subfolder</th><th class='n'>Files</th><th class='n'>New</th>"
             "<th class='n'>Copies</th><th class='n'>In library</th><th class='n'>Size</th><th></th>"
             f"<th>Status</th></tr>{''.join(rows)}</table>") if rows else ""

    groups = []
    for g in r.groups[:MAX_GROUPS]:
        items = "".join(f"<li>{_e(p)}</li>" for p in g.paths)
        groups.append(f"<details><summary>{_e(g.paths[0])} + {g.extra_copies} identical "
                      f"{'copy' if g.extra_copies == 1 else 'copies'}, {human_size(g.size)} each</summary>"
                      f"<ul>{items}</ul></details>")
    more = (f"<p class='sub'>… and {len(r.groups) - MAX_GROUPS} more groups.</p>"
            if len(r.groups) > MAX_GROUPS else "")
    dup_html = (f"<h3>Identical files inside the folder</h3>{''.join(groups)}{more}" if r.groups else "")

    mixed_html = ""
    if r.mixed_folders:
        items = "".join(f"<li>{_e(m)}</li>" for m in r.mixed_folders[:50])
        mixed_html = (f"<h3>Mixed folders (images and subfolders)</h3><details open><summary>{mixed} "
                      f"folder(s) should be cleaned up before sorting</summary><ul>{items}</ul></details>")

    foot = (f"Compared with the library <b>{_e(r.library_path or '?')}</b> ({r.library_files} indexed files). "
            f"Dates are file modification times. Read-only report: no file was moved or changed. "
            f"Created {time.strftime('%Y-%m-%d %H:%M')}.")
    return (f"<!doctype html><html lang='en'><head><meta charset='utf-8'><title>Library report</title>"
            f"<style>{CSS}</style></head><body><main>"
            f"<h1>Library report</h1><div class='sub'>{_e(r.folder)}</div>"
            f"<div class='verdict'>{_e(r.verdict)}</div>"
            f"<div class='bar'>{bar}</div><div class='legend'>{legend}</div>"
            f"<div class='cards'>{card_html}</div>"
            f"{treemap_section(r)}<h3>Per subfolder</h3>{table}{mixed_html}{dup_html}"
            f"<p class='foot'>{foot}</p></main></body></html>")
