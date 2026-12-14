"""HTML report for a subfolder trace (see focus.py). Self-contained and read-only."""
import os
import time

from focus import ECHO, ONLY_HERE, OTHER, SHARED, FocusReport
from report_html import CSS, _e, human_size, treemap_section

MAX_LISTED = 200
FOCUS_CFG = {
    "col": {ONLY_HERE: "#2e9e5b", SHARED: "#8a5cc7", ECHO: "#e9a23b", OTHER: "#b9bfd0"},
    "lab": {ONLY_HERE: "only here", SHARED: "also exists elsewhere", ECHO: "copy of a photo of the subfolder",
            OTHER: "other file"},
    "modes": [(ONLY_HERE, "Only here"), (SHARED, "Subfolder photos with copies"), (ECHO, "Copies elsewhere")],
}


def render(r: FocusReport) -> str:
    n = len(r.focus_files)
    cards = [
        ("Only here", str(r.only_here), [f"<b>{r.only_here}</b> of {n} photos occur nowhere else"],
         "unique in the big folder"),
        ("Also elsewhere", str(len(r.with_copies)),
         [f"<b>{r.copy_files}</b> copies outside the subfolder", f"in <b>{len(r.folders)}</b> folder(s)"],
         "photos with copies"),
        ("Inside the subfolder", str(r.internal_duplicates),
         ["photos that exist twice inside the subfolder"], "internal duplicates"),
    ]
    card_html = "".join(
        f'<div class="card"><h2>{t}</h2><div class="big">{big}</div><div class="sub">{unit}</div>'
        f'<ul>{"".join(f"<li>{x}</li>" for x in lines)}</ul></div>' for t, big, lines, unit in cards)
    rows = "".join(f"<tr><td>{_e(d)}</td><td class='n'>{c}</td></tr>" for d, c in r.folders)
    table = (f"<h3>Folders that hold copies</h3><table><tr><th>Folder</th><th class='n'>Photos of the subfolder found here</th></tr>"
             f"{rows}</table>") if rows else ""
    listed = []
    for f in r.with_copies[:MAX_LISTED]:
        items = "".join(f"<li>{_e(c)}</li>" for c in f.copies)
        listed.append(f"<details><summary>{_e(os.path.basename(f.path))} · {human_size(f.size)} · "
                      f"{len(f.copies)} copy/copies</summary><ul>{items}</ul></details>")
    more = (f"<p class='sub'>… and {len(r.with_copies) - MAX_LISTED} more photos.</p>"
            if len(r.with_copies) > MAX_LISTED else "")
    listing = f"<h3>Photos with copies</h3>{''.join(listed)}{more}" if listed else ""
    foot = (f"Local comparison inside <b>{_e(r.folder)}</b> ({r.total} files), independent of the library. "
            f"Read-only report: no file was moved or changed. Created {time.strftime('%Y-%m-%d %H:%M')}.")
    return (f"<!doctype html><html lang='en'><head><meta charset='utf-8'><title>Subfolder trace</title>"
            f"<style>{CSS}</style></head><body><main><h1>Subfolder trace: {_e(r.focus)}</h1>"
            f"<div class='sub'>{_e(r.folder)}</div><div class='verdict'>{_e(r.verdict)}</div>"
            f"<div class='cards'>{card_html}</div>{treemap_section(r, FOCUS_CFG)}{table}{listing}"
            f"<p class='foot'>{foot}</p></main></body></html>")
