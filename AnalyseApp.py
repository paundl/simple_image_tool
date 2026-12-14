"""Simple Image Analysis: a separate tool next to Simple Image Tool (ImageApp.py).

It never moves or changes files in the folders it looks at. Two jobs:
  * compare a folder with the image library (library report)
  * find the copies of a subfolder's photos inside a big folder (subfolder trace), and optionally
    copy everything that belongs together into one new folder
"""
import os
import queue
import threading
import time
import tkinter as tk
import webbrowser
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

import focus
import focus_html
import library
import report_html


class AnalysisApp:
    def __init__(self, root: tk.Tk):
        self.root = root
        root.title("Simple Image Analysis")
        root.geometry("900x560")
        self.settings = library.Settings(os.path.join(library.config_dir(), "settings.json"))
        self.library = library.LibraryIndex(os.path.join(library.config_dir(), "library_index.db"))
        self.busy = False
        self.cancel_flag = False

        bar = ttk.Frame(root, padding=8)
        bar.pack(fill=tk.X)
        for text, cmd in (("Library folder…", self.set_library_folder), ("Rescan library", self.rescan_library),
                          ("Compare folder with library…", self.compare_folder_with_library),
                          ("Find copies of a subfolder…", self.trace_subfolder)):
            ttk.Button(bar, text=text, command=cmd).pack(side=tk.LEFT, padx=(0, 6))
        self.cancel_btn = ttk.Button(bar, text="Cancel job", command=self._cancel, state=tk.DISABLED)
        self.cancel_btn.pack(side=tk.RIGHT)
        self.status = tk.StringVar()
        ttk.Label(root, textvariable=self.status, padding=(8, 0)).pack(fill=tk.X)
        self.progress = ttk.Progressbar(root, mode="determinate")
        self.progress.pack(fill=tk.X, padx=8, pady=6)
        self.console = tk.Text(root, state=tk.DISABLED, wrap=tk.WORD, font=("TkFixedFont", 10))
        self.console.pack(fill=tk.BOTH, expand=True, padx=8, pady=(0, 8))
        self.console.tag_config("warning", foreground="#b36b00")
        self.console.tag_config("error", foreground="#c0392b")
        self.console.tag_config("time", foreground="#888888")
        self._update_status()
        self.log("Read-only tool: nothing in the analysed folders is moved or changed.")

    # ---------- helpers ----------

    def log(self, message: str, level: str = "info"):
        self.console.config(state=tk.NORMAL)
        self.console.insert(tk.END, time.strftime("%H:%M:%S "), "time")
        self.console.insert(tk.END, message.rstrip() + "\n", level)
        self.console.config(state=tk.DISABLED)
        self.console.see(tk.END)

    def _update_status(self):
        path = self.settings.library_path
        info = self.library.info() if path else {"files": 0}
        self.status.set(f"Library: {path} ({info['files']} indexed files)" if path
                        else "Library: not set (only needed for the library comparison)")

    def _cancel(self):
        self.cancel_flag = True
        self.log("Cancelling…", "warning")

    def _run_background(self, title: str, work, on_done):
        """Run work(progress, cancel) in a thread; the log and on_done stay on the Tk thread."""
        if self.busy:
            self.log(f"{title}: another job is still running, please wait.", "warning")
            return
        self.busy, self.cancel_flag = True, False
        self.cancel_btn.config(state=tk.NORMAL)
        messages: "queue.Queue" = queue.Queue()

        def runner():
            try:
                messages.put(("done", work(lambda d, t: messages.put(("progress", d, t)), lambda: self.cancel_flag)))
            except library.Cancelled:
                messages.put(("cancelled",))
            except Exception as e:  # shown in the console, never crashes the tool
                messages.put(("error", e))

        threading.Thread(target=runner, daemon=True).start()
        state = {"last": 0.0}

        def finish():
            self.busy = False
            self.cancel_btn.config(state=tk.DISABLED)
            self.progress["value"] = 0
            self._update_status()

        def poll():
            finished = False
            while True:
                try:
                    msg = messages.get_nowait()
                except queue.Empty:
                    break
                if msg[0] == "progress":
                    if msg[2]:
                        self.progress["maximum"], self.progress["value"] = msg[2], msg[1]
                        if time.time() - state["last"] > 2:
                            state["last"] = time.time()
                            self.log(f"{title}: {msg[1]} / {msg[2]} files…")
                elif msg[0] == "error":
                    finished = True
                    finish()
                    self.log(f"{title} failed: {msg[1]}", "error")
                elif msg[0] == "cancelled":
                    finished = True
                    finish()
                    self.log(f"{title} cancelled.", "warning")
                else:
                    finished = True
                    finish()
                    on_done(msg[1])
            if not finished:
                self.root.after(150, poll)

        self.root.after(150, poll)

    def _open_report(self, html_text: str, prefix: str):
        try:
            out_dir = os.path.join(library.config_dir(), "reports")
            os.makedirs(out_dir, exist_ok=True)
            out = os.path.join(out_dir, time.strftime(f"{prefix}_%Y%m%d_%H%M%S.html"))
            with open(out, "w", encoding="utf-8") as f:
                f.write(html_text)
        except OSError as e:
            self.log(f"Could not write the report: {e}", "error")
            return
        self.log(f"Report saved to {out}")
        try:
            webbrowser.open(Path(out).as_uri())
        except Exception as e:
            self.log(f"Could not open the browser: {e}", "warning")

    # ---------- library report ----------

    def set_library_folder(self):
        folder = filedialog.askdirectory(title="Select the image library (source of truth)",
                                         initialdir=self.settings.library_path or None)
        if not folder:
            return
        folder = os.path.normpath(folder)
        if self.settings.library_path and self.settings.library_path != folder:
            if not messagebox.askyesno("Change library folder",
                                       "The old index is forgotten and the new folder is scanned from "
                                       "scratch. This reads every file once.\n\nContinue?"):
                return
        self.settings.library_path = folder
        try:
            self.settings.save()
        except OSError as e:
            self.log(f"Could not save the settings: {e}", "error")
        self.rescan_library()

    def rescan_library(self):
        path = self.settings.library_path
        if not path:
            self.log("Set the library folder first.", "warning")
            return
        if not os.path.isdir(path):
            self.log(f"Library folder not reachable: {path}", "warning")
            return
        self.log(f"Library: scanning {path} (only new or changed files are read)…")

        def done(r):
            self.log(f"Library: {r.total} files, {r.added} added, {r.updated} changed, {r.removed} removed"
                     + (f", {len(r.unreadable)} unreadable" if r.unreadable else "") + ".",
                     "warning" if r.unreadable else "info")

        self._run_background("Library scan", lambda progress, cancel: self.library.scan(path, progress, cancel), done)

    def compare_folder_with_library(self):
        path = self.settings.library_path
        if not path:
            self.log("Set the library folder first.", "warning")
            return
        info = self.library.info()
        if not info["files"]:
            self.log("The library index is empty, run Rescan library first.", "warning")
            return
        folder = filedialog.askdirectory(title="Folder to compare with the library")
        if not folder:
            return
        self.log(f"Comparing {folder} with the library ({info['files']} indexed files)…")
        snapshot = self.library.snapshot()

        def done(r):
            self.log(f"{r.verdict}. {r.new} new, {r.in_library} in library, {r.copies} extra copies.")
            self._open_report(report_html.render(r), "library_report")

        self._run_background("Report", lambda progress, cancel: library.analyze_folder(
            folder, snapshot, path, progress, cancel), done)

    # ---------- subfolder trace ----------

    def trace_subfolder(self):
        big = filedialog.askdirectory(title="Big folder to search in")
        if not big:
            return
        sub = filedialog.askdirectory(title="Subfolder whose photos you look for (inside the big folder)",
                                      initialdir=big)
        if not sub:
            return
        big, sub = os.path.normpath(big), os.path.normpath(sub)
        if sub == big or not sub.startswith(big + os.sep):
            self.log("The subfolder must be inside the big folder.", "warning")
            return
        self.log(f"Searching {big} for copies of the photos in {os.path.relpath(sub, big)}…")

        def done(r):
            self.log(r.verdict + ".")
            self._open_report(focus_html.render(r), "subfolder_trace")
            if r.with_copies:
                self._offer_collect(r)

        self._run_background("Subfolder trace", lambda progress, cancel: focus.trace_subfolder(
            big, sub, progress, cancel), done)

    def _offer_collect(self, r: "focus.FocusReport"):
        n_src = len(focus.collect_sources(r))
        if not messagebox.askyesno(
                "Collect into one folder?",
                f"{len(r.with_copies)} photos of '{r.focus}' exist elsewhere.\n\nCopy the photos of the "
                f"subfolder and of the {len(r.folders)} folder(s) that hold copies into ONE new folder, "
                f"without duplicates? ({n_src} files are looked at.)\n\nThe originals and the library are "
                "not touched; files are only copied."):
            return
        target = filedialog.askdirectory(title="Choose an EMPTY target folder outside the big folder")
        if not target:
            return

        def done(c):
            self.log(f"Collected {len(c.copied)} files into {c.target} ({c.skipped_duplicates} duplicates left out"
                     + (f", {len(c.errors)} errors" if c.errors else "") + ").",
                     "warning" if c.errors else "info")
            for name, msg in c.errors[:10]:
                self.log(f"  {name}: {msg}", "warning")

        self._run_background("Collect", lambda progress, cancel: focus.collect_unique(
            r, target, True, progress, cancel), done)


def main():
    root = tk.Tk()
    AnalysisApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
