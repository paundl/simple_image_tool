import ctypes.util
import dataclasses
import glob
import os
import queue
import sys
import threading
import tkinter as tk
from collections import OrderedDict
from tkinter import filedialog, messagebox, ttk
import tkinter.font as tkfont
from PIL import Image, ImageTk, ImageOps
import json
from typing import Callable, List, Dict, Optional
import time

import fileops
import library

# In the Linux executable, make python-mpv load the libmpv bundled with it. Otherwise
# find_library picks the system libmpv, whose dependencies clash with the bundled libs.
if getattr(sys, 'frozen', False) and sys.platform.startswith('linux'):
    _bundled_mpv = sorted(glob.glob(os.path.join(sys._MEIPASS, 'libmpv.so*')))
    if _bundled_mpv:
        _find_library = ctypes.util.find_library
        ctypes.util.find_library = (
            lambda name: _bundled_mpv[0] if name == 'mpv' else _find_library(name))

try:
    import mpv  # python-mpv, needs libmpv installed on the system
    MPV_IMPORT_ERROR = None
except (ImportError, OSError) as e:  # OSError if libmpv itself is missing
    mpv = None
    MPV_IMPORT_ERROR = e


def format_time(seconds) -> str:
    if seconds is None:
        return "--:--"
    seconds = int(seconds)
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def format_size(size: Optional[int]) -> str:
    if size is None:
        return ""
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024


class Background:
    """Runs slow work (network share, database, hashing) in daemon threads and hands the
    results back to the Tk thread, which is the only one allowed to touch widgets."""

    def __init__(self, root: tk.Tk):
        self.root = root
        self.queue: "queue.Queue" = queue.Queue()
        self._poll()

    def run(self, work: Callable, done: Callable, error: Optional[Callable] = None):
        """work() runs in a thread; then done(result) or error(exception) on the Tk thread."""
        def target():
            try:
                self.queue.put((done, work()))
            except Exception as e:
                self.queue.put((error or self._unhandled, e))
        threading.Thread(target=target, daemon=True).start()

    def post(self, fn: Callable, *args):
        """Call fn(*args) on the Tk thread (safe to use from any thread)."""
        self.queue.put((lambda a: fn(*a), args))

    @staticmethod
    def _unhandled(error: Exception):
        print(f"Background task failed: {error!r}", file=sys.stderr)

    def pump(self):
        while True:
            try:
                callback, value = self.queue.get_nowait()
            except queue.Empty:
                return
            try:
                callback(value)
            except Exception as e:  # keep polling: one failing callback must not stop the others
                self._unhandled(e)

    def _poll(self):
        self.pump()
        self.root.after(50, self._poll)


def config_dir() -> str:
    base = os.environ.get("APPDATA") if os.name == "nt" else None
    base = base or os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
    return os.path.join(base, "simple_image_tool")


class WorkspaceStore:
    """Remembered workspace folders, most recently opened first."""

    def __init__(self, path: str = ""):
        self.path = path or os.path.join(config_dir(), "workspaces.json")
        self.folders: List[str] = []
        self.load()

    def load(self):
        try:
            with open(self.path, 'r') as f:
                data = json.load(f)
            self.folders = [p for p in data.get("workspaces", []) if isinstance(p, str)]
        except FileNotFoundError:
            self.folders = []
        except (OSError, ValueError) as e:
            print(f"Error loading workspaces: {e}")
            self.folders = []

    def save(self):
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            with open(self.path, 'w') as f:
                json.dump({"workspaces": self.folders}, f, indent=2)
        except OSError as e:
            messagebox.showerror("Error", f"Could not save workspace list: {e}")

    def touch(self, folder: str):
        """Add a folder (or move it) to the top of the list."""
        folder = os.path.normpath(folder)
        if folder in self.folders:
            self.folders.remove(folder)
        self.folders.insert(0, folder)
        self.save()

    def remove(self, folder: str):
        if folder in self.folders:
            self.folders.remove(folder)
            self.save()


class FileList(ttk.Treeview):
    """Single-column list of file names. Unlike tk.Listbox it can give single
    rows their own font, which is how tagged files are shown in bold."""

    def __init__(self, master, width_chars: int = 30, **kw):
        super().__init__(master, show="tree", selectmode="browse", style="FileList.Treeview", **kw)
        self.font = tkfont.nametofont("TkDefaultFont")
        # copy the configured options: Font.copy() takes the already scaled size,
        # which Tk then scales again on HiDPI screens (double-size text)
        self.bold_font = tkfont.Font(**{**self.font.configure(), "weight": "bold"})
        row_height = max(self.font.metrics("linespace"), self.bold_font.metrics("linespace")) + 4
        ttk.Style(master).configure("FileList.Treeview", rowheight=row_height)
        self.column("#0", width=self.font.measure("0") * width_chars, stretch=True)

    def set_rows(self, rows: List[str]):
        self.delete(*self.get_children())
        for i, text in enumerate(rows):
            self.insert("", tk.END, iid=str(i), text=text)

    def set_row(self, index: int, text: str, tags=()):
        self.item(str(index), text=text, tags=tags)

    def row_text(self, index: int) -> str:
        return self.item(str(index), "text")

    def row_tags(self, index: int) -> tuple:
        return tuple(self.item(str(index), "tags"))

    def size(self) -> int:
        return len(self.get_children())

    def selected_index(self) -> int:
        """Index of the selected row, -1 if none."""
        sel = self.selection()
        return int(sel[0]) if sel else -1

    def select(self, index: int):
        """Select a row, make it the keyboard cursor and scroll it into view."""
        iid = str(index)
        self.selection_set(iid)
        self.focus(iid)
        self.see(iid)

    def clear_selection(self):
        self.selection_remove(*self.selection())


class LibraryDialog(tk.Toplevel):
    """Settings -> Library…: the library folder, the index database and scanning.
    Not modal: culling goes on while a scan runs. Always opens, whatever is reachable."""

    def __init__(self, app: "ImageBrowserApp"):
        super().__init__(app.root)
        self.app = app
        self.title("Library settings")
        self.transient(app.root)
        self.protocol("WM_DELETE_WINDOW", self.close)
        s = app.lib_settings
        pad = {"padx": 6, "pady": 3}

        body = tk.Frame(self, padx=12, pady=10)
        body.pack(fill=tk.BOTH, expand=True)
        body.columnconfigure(1, weight=1)
        tk.Label(body, text="Library path:").grid(row=0, column=0, sticky="w", **pad)
        self.path_var = tk.StringVar(value=s.path)
        self.path_entry = tk.Entry(body, textvariable=self.path_var, width=50)
        self.path_entry.grid(row=0, column=1, sticky="ew", **pad)
        tk.Button(body, text="Browse…", command=self.browse).grid(row=0, column=2, sticky="ew", **pad)
        tk.Label(body, text="Status:").grid(row=1, column=0, sticky="w", **pad)
        self.status_label = tk.Label(body, anchor="w")
        self.status_label.grid(row=1, column=1, sticky="ew", **pad)
        tk.Button(body, text="Check again", command=self.check_again).grid(row=1, column=2, sticky="ew", **pad)

        db = tk.LabelFrame(body, text="Hash database (never stored on the library)", padx=8, pady=6)
        db.grid(row=2, column=0, columnspan=3, sticky="ew", pady=(10, 4))
        db.columnconfigure(2, weight=1)
        self.backend_var = tk.StringVar(value=s.backend)
        tk.Radiobutton(db, text="Local file", value=library.BACKEND_SQLITE, variable=self.backend_var,
                       command=self.refresh).grid(row=0, column=0, sticky="w")
        self.sqlite_var = tk.StringVar(value=s.index_file)
        self.sqlite_entry = tk.Entry(db, textvariable=self.sqlite_var)
        self.sqlite_entry.grid(row=0, column=1, columnspan=4, sticky="ew", **pad)
        tk.Label(db, text="on this computer's disk – not on a network share", fg="gray40",
                 font=("TkDefaultFont", 8)).grid(row=1, column=1, columnspan=4, sticky="w", padx=6)
        tk.Radiobutton(db, text="Server (PostgreSQL)", value=library.BACKEND_POSTGRES,
                       variable=self.backend_var, command=self.refresh).grid(row=2, column=0, sticky="w")
        self.server_vars = {"pg_host": tk.StringVar(value=s.pg_host),
                            "pg_port": tk.StringVar(value=str(s.pg_port)),
                            "pg_db": tk.StringVar(value=s.pg_db),
                            "pg_user": tk.StringVar(value=s.pg_user)}
        self.password_var = tk.StringVar()
        self.server_entries = []
        fields = (("host", "pg_host", 2, 1), ("port", "pg_port", 2, 3),
                  ("database", "pg_db", 3, 1), ("user", "pg_user", 3, 3))
        for label, key, row, column in fields:
            tk.Label(db, text=label).grid(row=row, column=column, sticky="e", padx=(6, 2))
            entry = tk.Entry(db, textvariable=self.server_vars[key], width=16 if key != "pg_port" else 7)
            entry.grid(row=row, column=column + 1, sticky="ew", pady=2)
            self.server_entries.append(entry)
        tk.Label(db, text="password").grid(row=4, column=1, sticky="e", padx=(6, 2))
        self.password_entry = tk.Entry(db, textvariable=self.password_var, show="*", width=16)
        self.password_entry.grid(row=4, column=2, sticky="ew", pady=2)
        self.server_entries.append(self.password_entry)
        self.password_hint = tk.Label(db, fg="gray40", font=("TkDefaultFont", 8), anchor="w")
        self.password_hint.grid(row=4, column=3, columnspan=2, sticky="w", padx=6)
        tk.Button(db, text="Test connection", command=self.test_connection).grid(
            row=5, column=0, sticky="w", pady=(6, 0))
        self.db_label = tk.Label(db, anchor="w", justify=tk.LEFT,
                                 wraplength=tkfont.nametofont("TkDefaultFont").measure("0") * 45)
        self.db_label.grid(row=5, column=1, columnspan=4, sticky="ew", padx=6, pady=(6, 0))

        index = tk.Frame(body)
        index.grid(row=3, column=0, columnspan=3, sticky="ew", pady=(8, 0))
        index.columnconfigure(0, weight=1)
        self.count_label = tk.Label(index, anchor="w")
        self.count_label.grid(row=0, column=0, columnspan=2, sticky="ew")
        self.progress = ttk.Progressbar(index, maximum=100)
        self.progress.grid(row=1, column=0, sticky="ew", pady=4)
        self.cancel_button = tk.Button(index, text="Cancel scan", command=app.cancel_scan)
        self.cancel_button.grid(row=1, column=1, padx=(6, 0))
        self.scan_label = tk.Label(index, anchor="w", fg="gray30")
        self.scan_label.grid(row=2, column=0, columnspan=2, sticky="ew")

        buttons = tk.Frame(body)
        buttons.grid(row=4, column=0, columnspan=3, sticky="ew", pady=(10, 0))
        self.rescan_button = tk.Button(buttons, text="Rescan (new/changed files)", command=self.rescan)
        self.rescan_button.pack(side=tk.TOP, anchor="w", pady=2)
        self.change_button = tk.Button(buttons, text="Change path: forget index and rescan…",
                                       command=self.change_path)
        self.change_button.pack(side=tk.TOP, anchor="w", pady=2)
        self.hint_label = tk.Label(buttons, fg="gray30", anchor="w", justify=tk.LEFT)
        self.hint_label.pack(side=tk.LEFT)
        tk.Button(buttons, text="Close", width=10, command=self.close).pack(side=tk.RIGHT)

        self.path_var.trace_add("write", lambda *a: self.refresh())
        self.refresh()
        app.check_library(force_db=True)  # fresh status; also probes the database on first setup

    # -- reading the form --

    def _form_settings(self) -> Optional[library.LibrarySettings]:
        """The settings as entered (path excluded: it changes only via Change path)."""
        new = dataclasses.replace(self.app.lib_settings)
        new.backend = self.backend_var.get()
        sqlite_path = self.sqlite_var.get().strip()
        # the default location stays "" so it follows the config folder
        new.sqlite_path = "" if not sqlite_path or sqlite_path == os.path.join(new.config_dir, "index.db") \
            else sqlite_path
        try:
            new.pg_port = int(self.server_vars["pg_port"].get().strip() or 5432)
        except ValueError:
            messagebox.showerror("Library settings", "The port must be a number.", parent=self)
            return None
        for key in ("pg_host", "pg_db", "pg_user"):
            setattr(new, key, self.server_vars[key].get().strip())
        return new

    def apply(self) -> bool:
        """Save the database settings (and a newly entered password). False on bad input."""
        new = self._form_settings()
        if new is None:
            return False
        old = self.app.lib_settings
        password = self.password_var.get()
        db_keys = ("backend", "sqlite_path", "pg_host", "pg_port", "pg_db", "pg_user")
        changed = any(getattr(new, k) != getattr(old, k) for k in db_keys) or bool(password)
        if password:
            try:
                self.app.passwords.set(new.pg_user, new.pg_host, password)
            except OSError as e:
                messagebox.showerror("Library settings", f"Could not store the password: {e}", parent=self)
                return False
            self.password_var.set("")
        if changed:
            self.app.lib_settings = new
            self._save()
            self.app._duplicate_check_off()
            self.app.lib_state = library.ConnectionState(library=self.app.lib_state.library)
            self.app.check_library(force_db=True)
        return True

    def _save(self):
        try:
            self.app.lib_settings.save()
        except OSError as e:
            self.app.log(f"Could not save the library settings: {e}", "error")

    # -- buttons --

    def browse(self):
        start = self.path_var.get() if os.path.isdir(self.path_var.get() or "") else os.path.expanduser("~")
        folder = filedialog.askdirectory(parent=self, initialdir=start, title="Choose the library folder")
        if folder:
            self.path_var.set(os.path.normpath(folder))

    def check_again(self):
        if self.apply():
            self.app.check_library(force_db=True)

    def test_connection(self):
        self.check_again()

    def rescan(self):
        if self.apply():
            self.app.start_scan(full=False)

    def change_path(self):
        if not self.apply():
            return
        new_path = os.path.normpath(self.path_var.get().strip())
        count = self.app.lib_state.count
        if not messagebox.askyesno(
                "Change library path",
                f"Use this folder as the library?\n\n{new_path}\n\n"
                f"The current index ({count} files) is forgotten, and every file in the library is "
                "read once to build the new one. On a network share this can take a long time.\n\n"
                "Do you want to continue?", parent=self):
            return
        self.app.lib_settings.path = new_path
        self._save()
        self.app.lib_state.library = None
        self.app.start_scan(full=True)
        self.app.check_library(force_db=True)

    def close(self):
        if self.apply():
            self.app.library_dialog = None
            self.destroy()

    # -- state --

    def _path_changed(self) -> bool:
        entered = self.path_var.get().strip()
        saved = self.app.lib_settings.path
        return bool(entered) and (not saved or os.path.normpath(entered) != os.path.normpath(saved))

    def refresh(self):
        app, s, st = self.app, self.app.lib_settings, self.app.lib_state
        if not s.configured:
            status, color = "no library set", "gray30"
        elif app.lib_checking and st.library is None:
            status, color = "checking…", "gray30"
        elif st.library:
            status, color = "reachable", "dark green"
        else:
            status, color = "not reachable", "firebrick"
        self.status_label.config(text=status, fg=color)

        server = self.backend_var.get() == library.BACKEND_POSTGRES
        self.sqlite_entry.config(state=tk.DISABLED if server else tk.NORMAL)
        for entry in self.server_entries:
            entry.config(state=tk.NORMAL if server else tk.DISABLED)
        has_pw = bool(app.passwords.get(s.pg_user, s.pg_host)) if server and s.pg_host else False
        self.password_hint.config(text=f"stored in {app.passwords.location}" if has_pw else "")
        if app.lib_checking:
            self.db_label.config(text="checking…", fg="gray30")
        elif st.database:
            where = "" if s.backend == library.BACKEND_SQLITE else f" to {s.database_label()}"
            self.db_label.config(text=f"connected{where}", fg="dark green")
        elif st.db_message:
            self.db_label.config(text=f"not reachable: {st.db_message}", fg="firebrick")
        else:
            self.db_label.config(text="", fg="gray30")

        count = f"{st.count:,}".replace(",", " ")
        self.count_label.config(text=f"{count} files indexed        Last scan: {st.last_scan or 'never'}"
                                if st.database else "Index: database not connected")
        scanning = app.scan_cancel is not None
        self.progress.config(value=app.scan_fraction * 100 if scanning else 0)
        self.scan_label.config(text=app.scan_text)
        self.cancel_button.config(state=tk.NORMAL if scanning else tk.DISABLED)

        path_changed = self._path_changed()
        idle = not scanning and not app.lib_checking
        can_rescan = s.configured and not path_changed and bool(st.library) and st.database and idle
        self.rescan_button.config(state=tk.NORMAL if can_rescan else tk.DISABLED)
        can_change = bool(self.path_var.get().strip()) and st.database and idle
        self.change_button.config(state=tk.NORMAL if can_change else tk.DISABLED)
        if scanning:
            hint = "A scan is running."
        elif path_changed:
            hint = "The path changed: use “Change path…” to index the new library."
        elif not st.database and not app.lib_checking:
            hint = "Rescan needs a connected database."
        elif s.configured and not st.library and not app.lib_checking:
            hint = "Rescan needs a reachable library."
        else:
            hint = ""
        self.hint_label.config(text=hint)


class ImageBrowserApp:
    IMAGE_EXTENSIONS = fileops.IMAGE_EXTENSIONS
    VIDEO_EXTENSIONS = fileops.VIDEO_EXTENSIONS
    MEDIA_EXTENSIONS = fileops.MEDIA_EXTENSIONS
    SEEK_STEP_SECONDS = 5
    CHECK_TIMEOUT = library.CONNECT_TIMEOUT   # seconds for library/database reachability checks
    WATCH_INTERVAL_MS = 30000                  # re-check the library while compare mode is on
    LIBRARY_CACHE_SIZE = 8                     # library images kept in memory (compare mode)
    DUP_MARKERS = {fileops.DUP: "=", fileops.PARTIAL: "≈"}
    DUP_COLORS = {fileops.DUP: "#ffd9a8", fileops.PARTIAL: "#fff0dc"}  # light orange, paler: partly
    FILTERS = (("all", "All"), ("new", "New"), ("dup", "Duplicates"))
    # degrees clockwise -> PIL transpose (PIL's ROTATE_* turn counter-clockwise)
    TURNS = {90: Image.Transpose.ROTATE_270, 180: Image.Transpose.ROTATE_180, 270: Image.Transpose.ROTATE_90}
    TAG_OUTTAKE = fileops.TAG_OUTTAKE
    TAG_DELETE = fileops.TAG_DELETE
    TAG_COLORS = {fileops.TAG_OUTTAKE: "blue", fileops.TAG_DELETE: "red3"}
    TAG_ICONS = {fileops.TAG_OUTTAKE: "😞", fileops.TAG_DELETE: "🗑"}
    TAGS_FILENAME = ".image_tags.json"

    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title("Image Browser")
        screen_w = self.root.winfo_screenwidth()
        screen_h = self.root.winfo_screenheight()
        win_w, win_h = int(screen_w * 0.75), int(screen_h * 0.75)
        pos_x, pos_y = (screen_w - win_w) // 2, (screen_h - win_h) // 2
        self.root.geometry(f"{win_w}x{win_h}+{pos_x}+{pos_y}")

        self.current_folder = ""
        self.tags: Dict[str, List[str]] = {}
        self.all_files: List[str] = []  # every media file of the folder
        self.filenames: List[str] = []  # the files shown (filter applied), same order as the list
        self.tags_file = ""
        self.rotations: Dict[str, int] = {}  # file name -> degrees clockwise (view only)
        self.rotation_file = ""
        self.last_idx = -1
        self.player = None          # created lazily on the first video
        self.compare_players = {}   # "workspace"/"library" -> player in the compare panes
        self.active_players = []    # the players the controls drive (first one leads)
        self.video_active = False   # True while the video panel is shown
        self.seek_dragging = False
        self.workspaces = WorkspaceStore()

        # library / duplicate check: optional, every original feature works without it
        self.background = Background(root)
        self.lib_settings = library.LibrarySettings.load(config_dir())
        self.passwords = library.PasswordStore(config_dir())
        self.lib_state = library.ConnectionState()
        self.lib_checking = False
        self._recheck = False                 # settings changed while a check was running
        self.matches: Dict[str, Optional[library.LibraryFile]] = {}  # last duplicate check
        self.statuses: Dict[str, str] = {}    # DUP/PARTIAL/NEW per file; empty = check off
        self.dup_checking = False
        self._check_gen = 0                   # drops results of an outdated duplicate check
        self.compare_on = False               # never persisted: OFF at every start
        self.lib_cache: "OrderedDict[str, object]" = OrderedDict()
        self.lib_loading = set()
        self._compare_entry: Optional[library.LibraryFile] = None
        self.scan_cancel: Optional[threading.Event] = None
        self.scan_text = ""
        self.scan_fraction = 0.0
        self.library_dialog: Optional["LibraryDialog"] = None

        self._setup_ui()
        self._setup_workspace_screen()
        # Bind specifically to the listbox so it catches the event first
        self.file_list.bind('1', lambda e: self.toggle_tag(self.TAG_OUTTAKE))
        self.file_list.bind('2', lambda e: self.toggle_tag(self.TAG_DELETE))
        self.file_list.bind('r', lambda e: self.rotate_image(90))
        self.file_list.bind('R', lambda e: self.rotate_image(-90))
        self.file_list.bind('<space>', self.toggle_pause)
        self.file_list.bind('<Left>', lambda e: self.seek_relative(-self.SEEK_STEP_SECONDS))
        self.file_list.bind('<Right>', lambda e: self.seek_relative(self.SEEK_STEP_SECONDS))
        for key in ('c', 'C'):
            self.file_list.bind(key, self.toggle_compare)
        for key in ('d', 'D'):
            self.file_list.bind(key, self.next_duplicate)
        self.root.protocol("WM_DELETE_WINDOW", self.quit)
        self._poll_video()
        self.show_workspace_screen()
        self._update_library_ui()
        self.check_library()  # in the background: never delays the start
        self.root.after(self.WATCH_INTERVAL_MS, self._watch_library)

    def _setup_ui(self):
        self._create_menu()

        # Not packed yet: the workspace screen is shown first
        self.browser_frame = tk.Frame(self.root)
        self.paned_window = tk.PanedWindow(self.browser_frame, orient=tk.HORIZONTAL, sashrelief=tk.RAISED)

        # Left Column - Listbox
        self.left_frame = tk.Frame(self.paned_window)
        # width in characters (Tk default 20); the pane starts at this size
        self.file_list = FileList(self.left_frame, width_chars=30)
        # tagged files: bold, in the colour of their tag
        self.file_list.tag_configure("tagged", font=self.file_list.bold_font)
        for tag, color in self.TAG_COLORS.items():
            self.file_list.tag_configure(tag, foreground=color)
        for status, color in self.DUP_COLORS.items():
            self.file_list.tag_configure(status, background=color)
        # filter by duplicate status, below the list (only usable while the check is on)
        # above the list (so only while a workspace is open): the folder in the file browser
        self.open_folder_button = tk.Button(self.left_frame, text="📂 Open folder", takefocus=0,
                                            command=self.show_in_file_browser)
        self.open_folder_button.pack(side=tk.TOP, fill=tk.X)
        filter_bar = tk.Frame(self.left_frame)
        filter_bar.pack(side=tk.BOTTOM, fill=tk.X)
        tk.Label(filter_bar, text="Show:").pack(side=tk.LEFT, padx=(2, 4))
        self.filter_var = tk.StringVar(value="all")
        self.filter_buttons = []
        for value, label in self.FILTERS:
            button = tk.Radiobutton(filter_bar, text=label, value=value, variable=self.filter_var,
                                    indicatoron=0, padx=6, takefocus=0, command=self.apply_filter)
            button.pack(side=tk.LEFT)
            self.filter_buttons.append(button)
        # the scrollbar sits next to the list; packed inside it, it shrank the list to its own size
        scrollbar = tk.Scrollbar(self.left_frame, command=self.file_list.yview)
        scrollbar.pack(side=tk.RIGHT, fill=tk.Y)
        self.file_list.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        self.file_list.config(yscrollcommand=scrollbar.set)
        self.file_list.bind('<<TreeviewSelect>>', self.on_image_select)

        # Legend
        legend_text = ("how to use\n * select folder with images/videos\n * navigate with arrow keys\n"
                       " * tag with [1] 😞 outtake, [2] 🗑 delete\n * Actions -> Move files moves them\n   to OUTTAKES / DELETE\n"
                       " * [r] / [R] rotate right / left\n"
                       "videos\n * [space] play / pause\n * [←] / [→] seek 5 s\n"
                       "library\n * = already in library, ≈ partly\n * [d] next duplicate, [c] compare")
        bottom_bar = tk.Frame(self.browser_frame, bd=1, relief=tk.SUNKEN)
        bottom_bar.pack(side=tk.BOTTOM, fill=tk.X)

        # Status of the library / database / duplicate check, above the console
        status_bar = tk.Frame(self.browser_frame, bd=1, relief=tk.SUNKEN)
        status_bar.pack(side=tk.BOTTOM, fill=tk.X)
        tk.Button(status_bar, text="Library…", takefocus=0, pady=0,
                  command=self.open_library_settings).pack(side=tk.RIGHT, padx=2)
        self.retry_button = tk.Button(status_bar, text="Check again", takefocus=0, pady=0,
                                      command=self.check_library)
        self.retry_button.pack(side=tk.RIGHT, padx=2)
        self.status_label = tk.Label(status_bar, anchor="w", padx=5)
        self.status_label.pack(side=tk.LEFT, fill=tk.X, expand=True)
        self.legend_label = tk.Label(bottom_bar, text=legend_text, justify=tk.LEFT,
                                     anchor="nw", font=("TkDefaultFont", 8, "italic"),
                                     padx=5, pady=5)
        self.legend_label.pack(side=tk.LEFT, fill=tk.Y)

        # Console - output of actions
        console_frame = tk.Frame(bottom_bar)
        console_frame.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        console_scroll = tk.Scrollbar(console_frame)
        console_scroll.pack(side=tk.RIGHT, fill=tk.Y)
        self.console = tk.Text(console_frame, height=8, wrap=tk.WORD, state=tk.DISABLED,
                               takefocus=0, bg="black", fg="gray85",
                               font=("TkFixedFont", 9), yscrollcommand=console_scroll.set)
        self.console.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        console_scroll.config(command=self.console.yview)
        self.console.tag_configure("warning", foreground="orange")
        self.console.tag_configure("error", foreground="tomato")
        self.console.tag_configure("time", foreground="gray50")

        self.paned_window.pack(side=tk.TOP, fill=tk.BOTH, expand=True)

        # Right Column - Preview
        self.right_frame = tk.Frame(self.paned_window, bg="gray")
        header = tk.Frame(self.right_frame, bg="gray")
        header.pack(side=tk.TOP, fill=tk.X)
        self.compare_button = tk.Button(header, text="Compare: OFF (C)", takefocus=0,
                                        command=self.toggle_compare)
        self.compare_button.pack(side=tk.RIGHT, padx=4, pady=2)
        self.compare_reason = tk.Label(header, bg="gray", fg="gray90", anchor="e")
        self.compare_reason.pack(side=tk.RIGHT)
        # file details and duplicate information of the selected file
        self.info_label = tk.Label(self.right_frame, bg="gray", fg="white", justify=tk.LEFT,
                                   anchor="w", padx=6)
        self.info_label.pack(side=tk.BOTTOM, fill=tk.X)
        self.content_frame = tk.Frame(self.right_frame, bg="gray")
        self.content_frame.pack(fill=tk.BOTH, expand=True)
        self.preview_label = tk.Label(self.content_frame, text="Select an image or video to preview", bg="gray", fg="white")
        self.preview_label.pack(fill=tk.BOTH, expand=True)

        # Compare mode: workspace and library image side by side (instead of preview_label)
        self.compare_frame = tk.Frame(self.content_frame, bg="gray")
        self.compare_frame.rowconfigure(0, weight=1)
        self.compare_panes = {}
        self.compare_videos = {}
        for column, (side, title) in enumerate((("workspace", "This workspace"), ("library", "Library"))):
            self.compare_frame.columnconfigure(column, weight=1, uniform="compare")
            pane = tk.Frame(self.compare_frame, bg="gray25")
            pane.grid(row=0, column=column, sticky="nsew", padx=2, pady=2)
            pane.pack_propagate(False)  # the image never resizes the pane
            tk.Label(pane, text=title, bg="gray25", fg="white",
                     font=("TkDefaultFont", 10, "bold")).pack(side=tk.TOP, fill=tk.X)
            caption = tk.Label(pane, bg="gray25", fg="white", justify=tk.LEFT, anchor="w", padx=4)
            caption.pack(side=tk.BOTTOM, fill=tk.X)
            image = tk.Label(pane, bg="gray25", fg="white", wraplength=300)
            image.pack(fill=tk.BOTH, expand=True)
            self.compare_panes[side] = (image, caption)
            # shown instead of the image label when a video pair is compared
            self.compare_videos[side] = tk.Frame(pane, bg="black")

        # Video panel (shown instead of preview_label while a video is selected)
        self.video_panel = tk.Frame(self.content_frame, bg="black")
        self.video_frame = tk.Frame(self.video_panel, bg="black")
        self.video_frame.pack(side=tk.TOP, fill=tk.BOTH, expand=True)

        # playback controls: shared by the single video and a compared video pair
        controls = self.video_controls = tk.Frame(self.right_frame)
        self.play_button = tk.Button(controls, text="Pause", width=6, takefocus=0,
                                     command=self._on_play_button)
        self.play_button.pack(side=tk.LEFT, padx=4, pady=2)
        self.time_label = tk.Label(controls, text="--:-- / --:--", width=16)
        self.time_label.pack(side=tk.RIGHT, padx=4)
        self.seek_scale = tk.Scale(controls, orient=tk.HORIZONTAL, showvalue=0,
                                   from_=0, to=1, resolution=0.1, takefocus=0)
        self.seek_scale.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=4)
        self.seek_scale.bind('<ButtonPress-1>', self._on_seek_press)
        self.seek_scale.bind('<ButtonRelease-1>', self._on_seek_release)

        self.paned_window.add(self.left_frame, stretch="never")
        self.paned_window.add(self.right_frame, stretch="always")

    def _create_menu(self):
        """Menu bar built from menu buttons: unlike Tk's native menu bar it can put
        Settings at the right end of the window."""
        bar = self.menu_bar = tk.Frame(self.root, bd=1, relief=tk.RAISED)
        bar.pack(side=tk.TOP, fill=tk.X)
        self.menus: Dict[str, tk.Menu] = {}

        def cascade(label: str, side=tk.LEFT) -> tk.Menu:
            button = tk.Menubutton(bar, text=label, relief=tk.FLAT, padx=8, pady=2)
            menu = tk.Menu(button, tearoff=0)
            button.config(menu=menu)
            button.pack(side=side)
            self.menus[label] = menu
            return menu

        file_menu = cascade("File")
        file_menu.add_command(label="Workspaces…", command=self.show_workspace_screen)
        file_menu.add_command(label="Open Folder…", command=self.open_folder)
        file_menu.add_separator()
        file_menu.add_command(label="Exit", command=self.quit)

        action_menu = cascade("Actions")
        action_menu.add_command(label="Move files (outtakes and delete)", command=self.move_files)
        action_menu.add_command(label="Move to OUTTAKES", command=self.move_outtakes)
        action_menu.add_command(label="Move all raw images to dir RAW", command=self.move_all_nef_to_raw_dir)
        action_menu.add_separator()
        action_menu.add_command(label="Tag duplicates (already in library) as delete",
                                command=self.tag_duplicates_for_delete)
        action_menu.add_separator()
        action_menu.add_command(label="Remove all tags", command=self.remove_all_tags)

        settings_menu = cascade("Settings", side=tk.RIGHT)
        settings_menu.add_command(label="Library…", command=self.open_library_settings)

    # ---------- workspace screen ----------

    def _setup_workspace_screen(self):
        self.workspace_screen = tk.Frame(self.root, padx=30, pady=20)
        tk.Label(self.workspace_screen, text="Choose a workspace",
                 font=("TkDefaultFont", 14, "bold"), anchor="w").pack(fill=tk.X)
        tk.Label(self.workspace_screen, anchor="w", fg="gray30",
                 text="Double-click or press Enter to open.   ✔ folder exists   ✘ folder not found"
                 ).pack(fill=tk.X, pady=(0, 8))

        buttons = tk.Frame(self.workspace_screen)
        buttons.pack(side=tk.BOTTOM, fill=tk.X, pady=(8, 0))
        self.ws_open_button = tk.Button(buttons, text="Open", width=10, command=self.open_selected_workspace)
        self.ws_open_button.pack(side=tk.RIGHT)
        tk.Button(buttons, text="Add folder…", command=self.open_folder).pack(side=tk.LEFT)
        self.ws_remove_button = tk.Button(buttons, text="Remove from list", command=self.remove_selected_workspace)
        self.ws_remove_button.pack(side=tk.LEFT, padx=8)

        list_frame = tk.Frame(self.workspace_screen)
        list_frame.pack(fill=tk.BOTH, expand=True)
        self.ws_listbox = tk.Listbox(list_frame, font=("TkDefaultFont", 11), activestyle="none",
                                     exportselection=False)
        ws_scroll = tk.Scrollbar(list_frame, command=self.ws_listbox.yview)
        ws_scroll.pack(side=tk.RIGHT, fill=tk.Y)
        self.ws_listbox.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        self.ws_listbox.config(yscrollcommand=ws_scroll.set)
        self.ws_listbox.bind('<Double-Button-1>', lambda e: self.open_selected_workspace())
        self.ws_listbox.bind('<Return>', lambda e: self.open_selected_workspace())
        self.ws_listbox.bind('<Delete>', lambda e: self.remove_selected_workspace())
        self.ws_listbox.bind('<<ListboxSelect>>', lambda e: self._update_workspace_buttons())

    def show_workspace_screen(self):
        self.show_placeholder()  # stops a playing video
        self.browser_frame.pack_forget()
        self.root.title("Image Browser - Workspaces")
        self._refresh_workspace_list()
        self.workspace_screen.pack(fill=tk.BOTH, expand=True)
        self.ws_listbox.focus_set()

    def _refresh_workspace_list(self, select: int = 0):
        self.ws_listbox.delete(0, tk.END)
        if not self.workspaces.folders:
            self.ws_listbox.insert(tk.END, "  No workspaces yet – click “Add folder…” to choose one.")
            self.ws_listbox.itemconfig(0, fg="gray50", selectbackground="white", selectforeground="gray50")
        for i, folder in enumerate(self.workspaces.folders):
            exists = os.path.isdir(folder)
            self.ws_listbox.insert(tk.END, f"  {'✔' if exists else '✘'}  {folder}")
            self.ws_listbox.itemconfig(i, fg="dark green" if exists else "firebrick")
        if self.workspaces.folders:
            select = min(select, len(self.workspaces.folders) - 1)
            self.ws_listbox.selection_set(select)
            self.ws_listbox.activate(select)
            self.ws_listbox.see(select)
        self._update_workspace_buttons()

    def _selected_workspace(self) -> str:
        sel = self.ws_listbox.curselection()
        if not sel or sel[0] >= len(self.workspaces.folders):
            return ""
        return self.workspaces.folders[sel[0]]

    def _update_workspace_buttons(self):
        folder = self._selected_workspace()
        self.ws_remove_button.config(state=tk.NORMAL if folder else tk.DISABLED)
        self.ws_open_button.config(state=tk.NORMAL if folder and os.path.isdir(folder) else tk.DISABLED)

    def open_selected_workspace(self):
        folder = self._selected_workspace()
        if not folder:
            return
        if not os.path.isdir(folder):
            messagebox.showwarning("Folder not found",
                                   f"The folder no longer exists:\n{folder}\n\n"
                                   "Remove it from the list or reconnect the drive.")
            return
        self.open_workspace(folder)

    def remove_selected_workspace(self):
        sel = self.ws_listbox.curselection()
        folder = self._selected_workspace()
        if folder:
            self.workspaces.remove(folder)  # only forgets it, the folder itself is untouched
            self._refresh_workspace_list(select=sel[0])

    def open_folder(self):
        folder_path = filedialog.askdirectory()
        if folder_path:
            self.open_workspace(folder_path)

    def open_workspace(self, folder_path: str):
        folder_path = os.path.normpath(folder_path)
        self.workspaces.touch(folder_path)
        self.workspace_screen.pack_forget()
        self.browser_frame.pack(fill=tk.BOTH, expand=True)
        self.show_placeholder()
        self.last_idx = -1
        self.current_folder = folder_path
        self.root.title(f"Image Browser - {self.current_folder}")
        self.tags_file = os.path.join(folder_path, self.TAGS_FILENAME)
        self.rotation_file = os.path.join(folder_path, fileops.ROTATION_FILENAME)
        self.rotations, error = fileops.load_rotations(self.rotation_file)
        if error:
            self.log(error, "error")
        # duplicate results belong to the previous folder
        self._check_gen += 1
        self.matches, self.statuses, self.dup_checking = {}, {}, False
        self.filter_var.set("all")
        self.load_tags()
        self.load_images()
        if self.file_list.size():
            # select the first item (skips RAW files like arrow navigation does)
            self.file_list.select(0)
            self.on_image_select(None)
        self.file_list.focus_set()
        self.run_duplicate_check()  # in the background; flags appear when it is done

    def load_tags(self):
        self.tags, error = fileops.load_tags(self.tags_file)
        if error:
            self.log(error, "error")

    def save_tags(self):
        try:
            fileops.save_tags(self.tags_file, self.tags)
        except OSError as e:
            self.log(f"Could not save tags: {e}", "error")

    def load_images(self):
        self.file_list.set_rows([])
        self.filenames = []
        self.all_files = []
        try:
            files = [f for f in os.listdir(self.current_folder)
                     if f.lower().endswith(self.MEDIA_EXTENSIONS)
                     and os.path.isfile(os.path.join(self.current_folder, f))]
        except OSError as e:
            self.log(f"Could not load images: {e}", "error")
            return
        files.sort(key=str.casefold)
        if not files:
            self.log("No supported image or video files found.", "warning")
            return
        self.all_files = files
        if self.matches:  # e.g. after moving files: the others keep their result
            self.statuses = fileops.unit_statuses(files, self.matches)
        self._show_rows()

    def _visible_files(self) -> List[str]:
        mode = self.filter_var.get() if self.statuses else "all"
        if mode == "dup":
            return [f for f in self.all_files if self.statuses.get(f) == fileops.DUP]
        if mode == "new":  # a partly known unit still holds something new
            return [f for f in self.all_files if self.statuses.get(f) != fileops.DUP]
        return list(self.all_files)

    def _show_rows(self):
        self.filenames = self._visible_files()
        self.file_list.set_rows(self.filenames)
        for i, file in enumerate(self.filenames):
            self._render_row(i, file)
        self._update_filter_buttons()

    def _update_filter_buttons(self):
        state = tk.NORMAL if self.statuses else tk.DISABLED
        for button in self.filter_buttons:
            button.config(state=state)

    def apply_filter(self):
        """Show All / New / Duplicates; the selected file stays selected if it is still shown."""
        idx = self.file_list.selected_index()
        keep = self.filenames[idx] if 0 <= idx < len(self.filenames) else None
        self._show_rows()
        if keep in self.filenames:
            new_idx = self.filenames.index(keep)
            self.last_idx = new_idx       # same file: no need to load it again
            self.file_list.select(new_idx)
        elif self.filenames:
            self.last_idx = -1
            self.file_list.select(0)
            self.on_image_select(None)
        else:
            self.last_idx = -1
            self.show_placeholder("No files match this filter.")
        self.file_list.focus_set()

    def _icon_prefixes(self) -> Dict[str, str]:
        """Icon + padding per tag ("" key = no tag), all the same pixel width,
        so the file names line up. Tagged rows are bold, so their padding is
        measured in the bold font."""
        if not hasattr(self, "_prefixes"):
            normal, bold = self.file_list.font, self.file_list.bold_font
            column = max(f.measure(icon) for icon in self.TAG_ICONS.values() for f in (normal, bold))
            column += normal.measure(" ")
            self._prefixes = {tag: icon + self._padding(bold, column - bold.measure(icon))
                              for tag, icon in self.TAG_ICONS.items()}
            self._prefixes[""] = self._padding(normal, column)
        return self._prefixes

    @staticmethod
    def _padding(font: tkfont.Font, pixels: int) -> str:
        """Spaces filling `pixels`: normal, thin and hair spaces, widest first."""
        pad = ""
        for space in (" ", "\u2009", "\u200a"):
            width = font.measure(space)
            if width > 0:
                count = max(pixels - font.measure(pad), 0) // width
                pad += space * count
        return pad

    def get_display_name(self, filename: str) -> str:
        file_tags = self.tags.get(filename, [])
        prefixes = self._icon_prefixes()
        icon_tag = next((t for t in file_tags if t in prefixes), "")
        other = [t for t in file_tags if t not in self.TAG_ICONS]  # tags without an icon
        suffix = f" [{', '.join(other)}]" if other else ""
        return prefixes[icon_tag] + self._dup_prefix(filename, bool(file_tags)) + filename + suffix

    def _dup_prefix(self, filename: str, bold: bool) -> str:
        """Library marker column ("=" in library, "≈" partly), only while the check is on."""
        if not self.statuses:
            return ""
        normal, bold_font = self.file_list.font, self.file_list.bold_font
        if not hasattr(self, "_dup_column"):
            self._dup_column = max(f.measure(m) for m in self.DUP_MARKERS.values()
                                   for f in (normal, bold_font)) + normal.measure(" ")
        font = bold_font if bold else normal
        marker = self.DUP_MARKERS.get(self.statuses.get(filename, ""), "")
        return marker + self._padding(font, self._dup_column - font.measure(marker))

    def _render_row(self, index: int, filename: str):
        """Show a file's icon, name and style (bold + colour when tagged, tinted when in library)."""
        file_tags = self.tags.get(filename, [])
        row_tags = (["tagged"] if file_tags else []) + [t for t in file_tags if t in self.TAG_COLORS]
        status = self.statuses.get(filename)
        if status in self.DUP_COLORS:
            row_tags.append(status)
        self.file_list.set_row(index, self.get_display_name(filename), row_tags)

    def toggle_tag(self, tag: str):
        original_idx = self.file_list.selected_index()
        if original_idx < 0:
            return "break"
        filename = self.filenames[original_idx]

        # Tag/untag the whole group sharing the base name (e.g. JPG + NEF)
        # A file can only go to one folder, so a move tag replaces the others
        others = [t for t in fileops.TAG_FOLDERS if t != tag]
        group = fileops.toggle_tag(self.tags, self.filenames, filename, tag, replaces=others)
        self.save_tags()

        # Update the rows of all affected sister files (the selection stays put)
        for i, fname in enumerate(self.filenames):
            if fname in group:
                self._render_row(i, fname)
        return "break"

    def on_image_select(self, event):
        # Note: the Treeview also reports selections made by the code itself
        # (later, as an event); they end at the idx == last_idx check.
        idx = self.file_list.selected_index()
        if idx < 0:
            return

        # If we didn't actually move, do nothing
        if idx == self.last_idx:
            return

        # RAW files have no preview: skip them in the direction we were moving
        target = fileops.viewable_index(self.filenames, idx, self.last_idx)
        if target != idx:
            if target >= 0:
                self.file_list.select(target)
            else:
                self.file_list.clear_selection()
                self.show_placeholder("Only RAW files here – no preview.")
            if target == self.last_idx:
                return  # nothing viewable that way, stay where we were
            idx = target

        self.last_idx = idx
        self._show_file(self.filenames[idx])

    def _selected_file(self) -> Optional[str]:
        idx = self.last_idx
        return self.filenames[idx] if 0 <= idx < len(self.filenames) else None

    def _show_file(self, filename: str):
        filepath = os.path.join(self.current_folder, filename)
        entry = self.matches.get(filename)
        if filename.lower().endswith(self.VIDEO_EXTENSIONS):
            if self.compare_on and entry is not None:
                self.show_compare_video(filename, entry)
            else:
                self.show_video(filepath)
                self._update_info(filename)
        elif self.compare_on and entry is not None:
            self.show_compare(filename, entry)
        else:
            self.show_preview(filepath)
            self._update_info(filename)

    # ---------- preview area ----------

    def show_placeholder(self, text: str = "Select an image or video to preview"):
        self._hide_video()
        self._hide_compare()
        self.preview_label.config(image='', text=text)
        self.info_label.config(text="")

    def _load_scaled(self, filepath: str, width: int, height: int):
        """(scaled image, original size) of a workspace image."""
        img = Image.open(filepath)
        img = ImageOps.exif_transpose(img)  # Auto-rotate based on EXIF data
        img = self._turn(img, self.rotations.get(os.path.basename(filepath), 0))  # turned by the user
        size = img.size
        img.thumbnail((width, height))
        return img, size

    @classmethod
    def _turn(cls, img: Image.Image, degrees: int) -> Image.Image:
        return img.transpose(cls.TURNS[degrees]) if degrees in cls.TURNS else img

    def rotate_image(self, degrees: int):
        """Turn the selected image by 90 degrees ([r] right, [R] left). View only: the
        rotation is remembered next to the photos, the file itself is not changed."""
        idx = self.file_list.selected_index()
        if idx < 0:
            return "break"
        filename = self.filenames[idx]
        if fileops.is_raw(filename) or filename.lower().endswith(self.VIDEO_EXTENSIONS):
            self.log("Rotating works for images only.", "warning")
            return "break"
        fileops.rotate(self.rotations, filename, degrees)
        try:
            fileops.save_rotations(self.rotation_file, self.rotations)
        except OSError as e:
            self.log(f"Could not save the rotation: {e}", "error")
        self._show_file(filename)
        return "break"

    def show_preview(self, filepath: str):
        self._hide_video()
        self._hide_compare()
        self.shown_resolution = ""
        try:
            self.root.update_idletasks()  # Ensure dimensions are updated
            width = max(self.content_frame.winfo_width() - 20, 100)
            height = max(self.content_frame.winfo_height() - 20, 100)
            img, size = self._load_scaled(filepath, width, height)
            self.shown_resolution = f"{size[0]}x{size[1]}"
            self.tk_img = ImageTk.PhotoImage(img)
            self.preview_label.config(image=self.tk_img, text="")
        except Exception as e:
            self.preview_label.config(image='', text=f"Error: {e}")

    def _file_line(self, filename: str, resolution: str = "") -> str:
        try:
            size = format_size(os.path.getsize(os.path.join(self.current_folder, filename)))
        except OSError:
            size = ""
        return "   ".join(p for p in (filename, size, resolution) if p)

    def _duplicate_text(self, filename: str) -> str:
        """What the index says about the file (no library file is opened for this)."""
        if not self.statuses:
            return "Duplicate check running…" if self.dup_checking else ""
        entry = self.matches.get(filename)
        status = self.statuses.get(filename)
        unit = fileops.file_units(self.all_files).get(os.path.splitext(filename)[0], [filename])
        if entry is not None:
            text = f"Already in library: identical (hash)\n{entry.path}"
            missing = [m for m in unit if self.matches.get(m) is None]
            if missing:
                text += f"\nNot in library: {', '.join(missing)}"
            return text
        if status == fileops.PARTIAL:
            found = [m for m in unit if self.matches.get(m) is not None]
            return f"Not in library (but {', '.join(found)} of this pair is)"
        return "New: not in library"

    def _update_info(self, filename: str):
        if filename.lower().endswith(self.VIDEO_EXTENSIONS):
            resolution = ""
        else:
            resolution = getattr(self, "shown_resolution", "")
        angle = self.rotations.get(filename, 0)
        turned = f"rotated {angle}° (view only, [r] / [R])" if angle else ""
        lines = [self._file_line(filename, resolution), turned, self._duplicate_text(filename)]
        self.info_label.config(text="\n".join(l for l in lines if l))

    # ---------- compare mode ----------

    def _hide_compare(self):
        if self.compare_frame.winfo_manager():
            self.compare_frame.pack_forget()
            self.preview_label.pack(fill=tk.BOTH, expand=True)
        for side, frame in self.compare_videos.items():
            if frame.winfo_manager():
                player = self.compare_players.get(side)
                if player is not None:
                    player.command('stop')
                frame.pack_forget()
                self.compare_panes[side][0].pack(fill=tk.BOTH, expand=True)
        if any(p in self.compare_players.values() for p in self.active_players):
            self.active_players = []
        self._end_playback()
        self._compare_entry = None

    def _pane_size(self):
        self.root.update_idletasks()
        width = max(self.content_frame.winfo_width() // 2 - 20, 100)
        height = max(self.content_frame.winfo_height() - 80, 100)
        return width, height

    def show_compare(self, filename: str, entry: library.LibraryFile):
        """Workspace file and its library copy side by side; the library image loads lazily."""
        self._hide_video()
        self._hide_compare()  # stops a compared video pair
        self.preview_label.pack_forget()
        self.compare_frame.pack(fill=tk.BOTH, expand=True)
        self._compare_entry = entry
        width, height = self._pane_size()
        image_label, caption = self.compare_panes["workspace"]
        path = os.path.join(self.current_folder, filename)
        try:
            img, size = self._load_scaled(path, width, height)
            self.tk_img = ImageTk.PhotoImage(img)
            image_label.config(image=self.tk_img, text="")
            resolution = f"{size[0]}x{size[1]}"
        except Exception as e:
            image_label.config(image="", text=f"Error: {e}")
            resolution = ""
        taken = library.media_info(path)[2]
        caption.config(text=self._file_line(filename, resolution) + (f"\n{taken}" if taken else ""))

        lib_image, lib_caption = self.compare_panes["library"]
        details = "   ".join(p for p in (format_size(entry.size), entry.resolution, entry.taken) if p)
        lib_caption.config(text=f"{entry.path}\n{details}")
        cached = self.lib_cache.get(entry.path)
        if cached is None:
            lib_image.config(image="", text="loading…")
            self.info_label.config(text="Identical (hash, from the index) – loading the library file…")
            self._request_library_image(entry)
        else:
            self.lib_cache.move_to_end(entry.path)
            self._show_library_result(entry, cached)
            self._preload_next(filename)

    def _show_library_result(self, entry: library.LibraryFile, result):
        lib_image, _ = self.compare_panes["library"]
        if isinstance(result, Exception):
            self.tk_lib_img = None
            lib_image.config(image="", text=f"{result}\n\nRun Settings → Library… → Rescan.")
            self.info_label.config(text="The library file could not be shown.")
            return
        img, unchanged = result
        width, height = self._pane_size()
        # identical content: the library copy needs the same turn as the workspace file
        shown = self._turn(img, self.rotations.get(self._selected_file() or "", 0)).copy()
        shown.thumbnail((width, height))
        self.tk_lib_img = ImageTk.PhotoImage(shown)
        lib_image.config(image=self.tk_lib_img, text="")
        if unchanged:
            self.info_label.config(text="Identical (hash)")
        else:
            self.info_label.config(text="The library file changed since the last scan (hash differs) – "
                                        "run Settings → Library… → Rescan.")

    def _request_library_image(self, entry: library.LibraryFile):
        """Load one library image in the background (it may come over a slow network)."""
        key = entry.path
        if key in self.lib_cache or key in self.lib_loading:
            return
        self.lib_loading.add(key)
        root = self.lib_settings.path
        self.background.run(lambda: library.load_library_image(root, entry),
                            lambda result: self._library_image_done(entry, result),
                            lambda error: self._library_image_done(entry, error))

    def _library_image_done(self, entry: library.LibraryFile, result):
        self.lib_loading.discard(entry.path)
        if isinstance(result, library.LibraryUnreachable):
            self._library_lost()
            return
        self.lib_cache[entry.path] = result
        while len(self.lib_cache) > self.LIBRARY_CACHE_SIZE:
            self.lib_cache.popitem(last=False)
        current = self._compare_entry
        if self.compare_on and current is not None and current.path == entry.path:
            self._show_library_result(entry, result)
            filename = self._selected_file()
            if filename:
                self._preload_next(filename)

    def _preload_next(self, filename: str):
        """Load the next duplicate's library image ahead of time (only that one)."""
        if filename not in self.filenames:
            return
        start = self.filenames.index(filename)
        for name in self.filenames[start + 1:]:
            entry = self.matches.get(name)
            if entry is not None and not fileops.is_raw(name) \
                    and not name.lower().endswith(self.VIDEO_EXTENSIONS):
                self._request_library_image(entry)
                return

    def compare_unavailable_reason(self) -> str:
        """Why compare mode cannot be switched on ("" = it can)."""
        if not self.lib_settings.configured:
            return "no library set (Settings → Library…)"
        if self.lib_checking and self.lib_state.library is None:
            return "checking the library…"
        if not self.lib_state.library:
            return "library not reachable"
        if not self.lib_state.database:
            return "duplicate check off (database not reachable)"
        return ""

    def toggle_compare(self, event=None):
        reason = self.compare_unavailable_reason()
        if not self.compare_on and reason:
            self.log(f"Compare mode is not available: {reason}.", "warning")
            return "break"
        self.compare_on = not self.compare_on
        self._update_library_ui()
        filename = self._selected_file()
        if filename:
            self._show_file(filename)
        self.file_list.focus_set()
        return "break"

    def _library_lost(self):
        """The library cannot be reached (any more): compare mode switches off."""
        self.lib_state.library = False
        if self.compare_on:
            self.compare_on = False
            self.log("Library not reachable any more – compare mode switched off.", "warning")
            filename = self._selected_file()
            if filename:
                self._show_file(filename)
        self._update_library_ui()

    def _watch_library(self):
        """While compare mode is on, notice when the library share goes away."""
        if self.compare_on and not self.lib_checking:
            path, timeout = self.lib_settings.path, self.CHECK_TIMEOUT
            self.background.run(lambda: library.path_reachable(path, timeout),
                                lambda ok: None if ok else self._library_lost())
        self.root.after(self.WATCH_INTERVAL_MS, self._watch_library)

    # ---------- library: connection check, duplicate check, scan ----------

    def _password(self, settings: library.LibrarySettings) -> str:
        if settings.backend != library.BACKEND_POSTGRES:
            return ""
        return self.passwords.get(settings.pg_user, settings.pg_host)

    def check_library(self, force_db: bool = False):
        """Test library folder and database in the background ("Check again")."""
        if self.lib_checking:
            self._recheck = True
            return
        self.lib_checking = True
        settings = dataclasses.replace(self.lib_settings)
        probe_db = settings.configured or force_db
        timeout = self.CHECK_TIMEOUT

        def work():
            return library.check_connections(settings, self._password(settings), timeout, probe_db)
        self.background.run(work, self._library_checked,
                            lambda e: self._library_checked(library.ConnectionState(db_message=str(e))))
        self._update_library_ui()

    def _library_checked(self, state: library.ConnectionState):
        self.lib_checking = False
        if self._recheck:  # the settings changed meanwhile: this result is outdated
            self._recheck = False
            self.check_library(force_db=True)
            return
        self.lib_state = state
        if self.lib_settings.configured:
            if state.library is False:
                self.log(f"Library not reachable: {self.lib_settings.path} – compare mode is unavailable.",
                         "warning")
            if not state.database:
                self.log(f"Database not reachable: {state.db_message} – duplicate check is off.", "warning")
        if self.compare_on and not state.library:
            self._library_lost()
        if self.lib_settings.configured and state.database:
            if self.current_folder and not self.dup_checking:
                self.run_duplicate_check()
        else:
            self._duplicate_check_off()
        self._update_library_ui()

    def _duplicate_check_off(self):
        """Forget duplicate results: the list looks exactly like without a library."""
        self._check_gen += 1
        self.dup_checking = False
        if self.compare_on:
            self.compare_on = False
        if self.statuses or self.matches:
            self.matches, self.statuses = {}, {}
            self.filter_var.set("all")
            if self.current_folder:
                self.apply_filter()
        filename = self._selected_file()
        if filename:
            self._update_info(filename)

    def run_duplicate_check(self):
        """Classify the open workspace NEW / DUPLICATE from the index (background)."""
        if not (self.lib_settings.configured and self.lib_state.database
                and self.current_folder and self.all_files):
            return
        self._check_gen += 1
        gen, folder, names = self._check_gen, self.current_folder, list(self.all_files)
        settings = dataclasses.replace(self.lib_settings)
        self.dup_checking = True

        def work():
            with settings.open_store(self._password(settings)) as store:
                return library.classify_workspace(folder, names, store)
        self.background.run(work, lambda matches: self._duplicate_check_done(gen, matches),
                            lambda error: self._duplicate_check_failed(gen, error))
        self._update_library_ui()

    def _duplicate_check_done(self, gen: int, matches):
        if gen != self._check_gen:
            return  # another folder was opened meanwhile
        self.dup_checking = False
        self.matches = matches
        self.statuses = fileops.unit_statuses(self.all_files, matches)
        found = sum(1 for m in matches.values() if m is not None)
        self.log(f"Duplicate check: {found} of {len(matches)} files already in library.")
        self.apply_filter()
        filename = self._selected_file()
        if filename and not self.compare_on:
            self._update_info(filename)
        elif filename:
            self._show_file(filename)
        self._update_library_ui()

    def _duplicate_check_failed(self, gen: int, error: Exception):
        if gen != self._check_gen:
            return
        self.dup_checking = False
        self.lib_state.database = False
        self.lib_state.db_message = str(error)
        self.log(f"Duplicate check off: {error}", "warning")
        self._duplicate_check_off()
        self._update_library_ui()

    def start_scan(self, full: bool = False):
        """Index the library in the background: incremental, or (full) forgetting the old index."""
        if self.scan_cancel is not None:
            return
        cancel = threading.Event()
        self.scan_cancel = cancel
        settings = dataclasses.replace(self.lib_settings)
        last_post = [0.0]

        def progress(done, total, message):
            now = time.monotonic()
            if now - last_post[0] > 0.1 or (total and done == total):
                last_post[0] = now
                self.background.post(self._scan_progress, done, total, message)

        def work():
            with settings.open_store(self._password(settings)) as store:
                return library.scan_library(settings.path, store, cancel, progress, full=full)
        self.scan_text = "Scanning library…"
        self.scan_fraction = 0.0
        self.log(f"Library scan started ({'full' if full else 'new and changed files'}): {settings.path}")
        self.background.run(work, self._scan_done, self._scan_failed)
        self._update_library_ui()

    def cancel_scan(self):
        if self.scan_cancel is not None:
            self.scan_cancel.set()
            self.scan_text = "Cancelling scan…"
            self._update_library_ui()

    def _scan_progress(self, done: int, total: int, message: str):
        if self.scan_cancel is None:
            return
        if total:
            self.scan_text = f"Scanning library: {done} / {total}"
            self.scan_fraction = done / total
        else:
            self.scan_text = message
        self._update_library_ui()

    def _scan_finished(self):
        self.scan_cancel = None
        self.scan_text = ""
        self.lib_cache.clear()  # the index changed: re-read library files when needed
        self.check_library()    # new file count; then the duplicate check runs again

    def _scan_done(self, result: library.ScanResult):
        state = "cancelled (it continues from here next time)" if result.cancelled else "finished"
        self.log(f"Library scan {state}: {result.hashed} new/changed file(s) indexed, "
                 f"{result.removed} removed, {result.unchanged} unchanged.")
        if result.errors:
            self.log(f"Library scan: {len(result.errors)} file(s) could not be read: "
                     f"{', '.join(result.errors[:10])}{' …' if len(result.errors) > 10 else ''}", "warning")
        self._scan_finished()

    def _scan_failed(self, error: Exception):
        self.log(f"Library scan failed: {error}", "error")
        self._scan_finished()

    def _update_library_ui(self):
        """Status bar, compare toggle, filter buttons and the settings dialog."""
        s, st = self.lib_settings, self.lib_state
        if not s.configured:
            parts = ["Library: not set (Settings → Library…)", "Duplicate check: off"]
        else:
            if self.lib_checking and st.library is None:
                lib = "checking…"
            else:
                lib = "reachable" if st.library else "not reachable"
            if self.lib_checking and not st.database:
                db = "checking…"
            elif st.database:
                db = f"connected ({st.count} files indexed)"
            else:
                db = "not reachable"
            dup = "running…" if self.dup_checking else "on" if st.database else "off"
            parts = [f"Library: {lib}", f"Database: {db}", f"Duplicate check: {dup}"]
        if self.scan_text:
            parts.append(self.scan_text)
        problem = s.configured and not self.lib_checking and not (st.library and st.database)
        self.status_label.config(text="   |   ".join(parts), fg="firebrick" if problem else "black")

        reason = self.compare_unavailable_reason()
        self.compare_button.config(text=f"Compare: {'ON' if self.compare_on else 'OFF'} (C)",
                                   state=tk.DISABLED if reason and not self.compare_on else tk.NORMAL,
                                   relief=tk.SUNKEN if self.compare_on else tk.RAISED)
        self.compare_reason.config(text=reason if not self.compare_on else "")
        self._update_filter_buttons()
        if self.library_dialog is not None:
            self.library_dialog.refresh()

    def open_library_settings(self):
        if self.library_dialog is not None and self.library_dialog.winfo_exists():
            self.library_dialog.lift()
            return
        self.library_dialog = LibraryDialog(self)

    def next_duplicate(self, event=None):
        """Jump to the next file that is (partly) in the library, wrapping around."""
        if not self.statuses:
            self.log("Duplicate check is off: no library flags to jump to.", "warning")
            return "break"
        count = len(self.filenames)
        start = self.file_list.selected_index()
        order = [(start + step) % count for step in range(1, count + 1)]
        known = [i for i in order if self.statuses.get(self.filenames[i]) in self.DUP_MARKERS]
        viewable = [i for i in known if not fileops.is_raw(self.filenames[i])]
        target = (viewable or known or [None])[0]
        if target is None:
            self.log("No files of this list are in the library.")
            return "break"
        self.file_list.select(target)
        self.on_image_select(None)
        return "break"

    def tag_duplicates_for_delete(self):
        """Tag every file already in the library as delete; Move files then moves them
        (hash-verified, never overwriting). Nothing is deleted here."""
        if not self.current_folder:
            self.log("Please open a folder first.", "warning")
            return
        if not self.statuses:
            self.log("Duplicate check is off: nothing to tag.", "warning")
            return
        dups = [f for f in self.all_files if self.statuses.get(f) == fileops.DUP]
        partial = [f for f in self.all_files if self.statuses.get(f) == fileops.PARTIAL]
        added = fileops.set_tag(self.tags, dups, self.TAG_DELETE, replaces=[self.TAG_OUTTAKE])
        self.save_tags()
        for i, name in enumerate(self.filenames):
            self._render_row(i, name)
        self.log(f"Tagged {len(added)} file(s) already in the library as delete "
                 f"({len(dups)} in total). Actions → Move files moves them to DELETE.")
        if partial:
            self.log(f"{len(partial)} file(s) are only partly in the library and were not tagged: "
                     f"{', '.join(partial)}", "warning")

    # ---------- video playback ----------

    def _make_player(self, frame: tk.Frame):
        """An mpv player drawing into `frame`, or None if libmpv is missing."""
        if mpv is None:
            return None
        self.root.update_idletasks()  # the frame needs a real X window id first
        return mpv.MPV(
            wid=str(frame.winfo_id()),
            keep_open='yes',              # stay on the last frame instead of going black
            input_default_bindings=False,  # keyboard stays with the Tk app
            input_vo_keyboard=False,
            osc=False,
            hwdec='auto-safe',
        )

    def _ensure_player(self) -> bool:
        if self.player is None:
            self.player = self._make_player(self.video_frame)
        return self.player is not None

    def _compare_player(self, side: str):
        if side not in self.compare_players:
            player = self._make_player(self.compare_videos[side])
            if player is None:
                return None
            self.compare_players[side] = player
        return self.compare_players[side]

    def _show_controls(self):
        if not self.video_controls.winfo_manager():
            # packed before the content so the expanding preview cannot squeeze it out
            self.video_controls.pack(side=tk.BOTTOM, fill=tk.X, before=self.content_frame)
        self.seek_scale.set(0)
        self.time_label.config(text="--:-- / --:--")

    def _no_mpv_message(self) -> str:
        return (f"Cannot play videos: {MPV_IMPORT_ERROR}\n\n"
                "Install libmpv (e.g. 'sudo apt install libmpv2') and 'pip install mpv'.")

    def show_video(self, filepath: str):
        self._hide_compare()  # an open split view would stay next to the video otherwise
        if not self._ensure_player():
            self.show_placeholder(self._no_mpv_message())
            return
        self.preview_label.pack_forget()
        self.video_panel.pack(fill=tk.BOTH, expand=True)
        self.video_active = True
        self.active_players = [self.player]
        self._show_controls()
        self.player.play(filepath)
        self.player.pause = False
        self.file_list.focus_set()

    def show_compare_video(self, filename: str, entry: library.LibraryFile):
        """A video and its library copy side by side, both playing; the controls drive both.
        The library copy is muted and streamed from the share, never read whole."""
        self._hide_video()
        self._hide_compare()
        self.preview_label.pack_forget()
        self.compare_frame.pack(fill=tk.BOTH, expand=True)
        self._compare_entry = entry
        for side in ("workspace", "library"):
            image_label, _ = self.compare_panes[side]
            image_label.pack_forget()
            self.compare_videos[side].pack(fill=tk.BOTH, expand=True)
        workspace = self._compare_player("workspace")
        if workspace is None:
            self._compare_video_message("workspace", self._no_mpv_message())
            self._compare_video_message("library", "")
            return
        _, caption = self.compare_panes["workspace"]
        caption.config(text=self._file_line(filename))
        _, lib_caption = self.compare_panes["library"]
        lib_caption.config(text=f"{entry.path}\n{format_size(entry.size)}")
        self.video_active = True
        self.active_players = [workspace]
        self._show_controls()
        workspace.play(os.path.join(self.current_folder, filename))
        workspace.pause = False
        self.info_label.config(text="Identical (hash, from the index) – opening the library file…")

        root = self.lib_settings.path
        self.background.run(lambda: library.library_file_path(root, entry),
                            lambda result: self._library_video_ready(entry, result),
                            lambda error: self._library_video_ready(entry, error))
        self.file_list.focus_set()

    def _compare_video_message(self, side: str, text: str):
        """Show a text in a compare pane instead of its video."""
        image_label, _ = self.compare_panes[side]
        self.compare_videos[side].pack_forget()
        image_label.config(image="", text=text)
        image_label.pack(fill=tk.BOTH, expand=True)

    def _library_video_ready(self, entry: library.LibraryFile, result):
        current = self._compare_entry
        if not (self.compare_on and current is not None and current.path == entry.path
                and self.active_players):
            return  # the selection moved on meanwhile
        if isinstance(result, library.LibraryUnreachable):
            self._library_lost()
            return
        if isinstance(result, Exception):
            self._compare_video_message("library", f"{result}\n\nRun Settings → Library… → Rescan.")
            self.info_label.config(text="The library file could not be shown.")
            return
        path, same_size = result
        player = self._compare_player("library")
        lead = self.active_players[0]
        position = lead.time_pos or 0
        # start where the workspace video is now, muted: both run in step
        player.loadfile(path, start=f"{position:.2f}", mute="yes", pause="yes" if lead.pause else "no")
        self.active_players = [lead, player]
        if same_size:
            self.info_label.config(text="Identical (hash, from the index) – library copy muted")
        else:
            self.info_label.config(text="The library file changed since the last scan (size differs) – "
                                        "run Settings → Library… → Rescan.")

    def stop_video(self):
        """Stop playback and release the files (needed before moving them)."""
        for player in [self.player, *self.compare_players.values()]:
            if player is not None:
                player.command('stop')
        self.active_players = []

    def _hide_video(self):
        if self.video_panel.winfo_manager():
            if self.player is not None:
                self.player.command('stop')
            self.video_panel.pack_forget()
            self.preview_label.pack(fill=tk.BOTH, expand=True)
        if self.active_players and self.active_players[0] is self.player:
            self.active_players = []
        self._end_playback()

    def _end_playback(self):
        if not self.active_players:
            self.video_active = False
            self.video_controls.pack_forget()

    def toggle_pause(self, event=None):
        if self.video_active and self.active_players:
            paused = not self.active_players[0].pause
            for player in self.active_players:
                player.pause = paused
        return "break"

    def _on_play_button(self):
        self.toggle_pause()
        self.file_list.focus_set()

    def seek_relative(self, seconds: float):
        if not (self.video_active and self.active_players):
            return None  # keep the listbox's default behaviour for images
        for player in self.active_players:
            try:
                player.seek(seconds, reference='relative')
            except Exception:
                pass  # e.g. nothing loaded yet
        return "break"

    def _on_seek_press(self, event):
        self.seek_dragging = True

    def _on_seek_release(self, event):
        self.seek_dragging = False
        if self.video_active:
            for player in self.active_players:
                try:
                    player.seek(self.seek_scale.get(), reference='absolute')
                except Exception:
                    pass
        self.file_list.focus_set()

    def _poll_video(self):
        """Refresh the seek bar and time label from the Tk thread (mpv callbacks run on another thread)."""
        if self.video_active and self.active_players:
            lead = self.active_players[0]
            pos = lead.time_pos
            dur = lead.duration
            if dur:
                self.seek_scale.config(to=dur)
            if pos is not None and not self.seek_dragging:
                self.seek_scale.set(pos)
            self.time_label.config(text=f"{format_time(pos)} / {format_time(dur)}")
            self.play_button.config(text="Play" if lead.pause else "Pause")
        self.root.after(200, self._poll_video)

    def log(self, message: str, level: str = "info"):
        """Append a line to the console panel (level: info, warning, error)."""
        self.console.config(state=tk.NORMAL)
        self.console.insert(tk.END, time.strftime("%H:%M:%S "), "time")
        self.console.insert(tk.END, message.rstrip() + "\n", level)
        self.console.config(state=tk.DISABLED)
        self.console.see(tk.END)

    def quit(self):
        if self.scan_cancel is not None:
            self.scan_cancel.set()  # progress up to the last batch is already saved
        for player in [self.player, *self.compare_players.values()]:
            if player is not None:
                player.terminate()
        self.player = None
        self.compare_players = {}
        self.active_players = []
        self.root.quit()

    def show_in_file_browser(self):
        if not self.current_folder:
            self.log("Please open a folder first.", "warning")
            return
        try:
            fileops.open_in_file_browser(self.current_folder)
        except OSError as e:
            self.log(f"Could not open the file browser: {e}", "error")

    def _refresh_after_move(self):
        self.load_images()
        self.last_idx = -1
        self.show_placeholder()

    def _log_move_problems(self, action: str, report: fileops.MoveReport, target_dir: str):
        if report.existing:
            self.log(f"{action}: {len(report.existing)} file(s) skipped, a file with the same name is "
                     f"already in {target_dir}: {', '.join(report.existing)}", "warning")
        if report.mismatch:
            self.log(f"{action}: {len(report.mismatch)} file(s) failed the SHA-1 check, the originals "
                     f"were NOT deleted: {', '.join(report.mismatch)}", "warning")
        if report.missing:
            self.log(f"{action}: {len(report.missing)} file(s) no longer exist: "
                     f"{', '.join(report.missing)}", "warning")
        for name, error in report.errors:
            self.log(f"{action}: {name}: {error}", "error")

    def move_outtakes(self):
        self._move_tagged_files("Move to OUTTAKES", [self.TAG_OUTTAKE])

    def move_files(self):
        """Move every tagged file into the folder of its tag (OUTTAKES, DELETE)."""
        self._move_tagged_files("Move files", list(fileops.TAG_FOLDERS))

    def _move_tagged_files(self, action: str, tag_list: List[str]):
        if not self.current_folder:
            self.log("Please open a folder first.", "warning")
            return

        pending = [t for t in tag_list if fileops.tagged_files(self.tags, t)]
        if not pending:
            self.log(f"{action}: no files are currently tagged as {' or '.join(tag_list)}.")
            return

        self.show_placeholder()  # releases a video that may be playing
        try:
            for tag in pending:
                target_dir = fileops.TAG_FOLDERS[tag]
                step = f"Move to {target_dir}"
                try:
                    report = fileops.move_tagged(self.current_folder, self.tags, tag)
                except OSError as e:
                    self.log(f"{step} failed: {e}", "error")
                    continue
                self.log(f"{step}: {len(report.moved)} file(s) moved and verified (SHA-1).")
                self._log_move_problems(step, report, target_dir)
                error = fileops.carry_rotations(self.rotations, report.moved,
                                                os.path.join(self.current_folder, target_dir))
                if error:
                    self.log(f"{step}: rotations not carried over: {error}", "warning")
                if report.failed:
                    self.log(f"{len(report.failed)} file(s) stay tagged as {tag}, "
                             f"fix the problem and run again.", "warning")
        finally:
            self.save_tags()  # tags of moved files are gone, failed ones keep theirs
            try:
                fileops.save_rotations(self.rotation_file, self.rotations)
            except OSError as e:
                self.log(f"Could not save the rotations: {e}", "error")
            self._refresh_after_move()

    def move_all_nef_to_raw_dir(self):
        if not self.current_folder:
            self.log("Please open a folder first.", "warning")
            return

        try:
            nef_files = fileops.raw_files(self.current_folder)
        except OSError as e:
            self.log(f"Could not scan folder: {e}", "error")
            return

        if not nef_files:
            self.log("Move RAW: no NEF files found in this folder.")
            return

        raw_dir = os.path.join(self.current_folder, fileops.RAW_DIRNAME)
        confirm = messagebox.askyesno(
            "Confirm move",
            f"This will move {len(nef_files)} NEF file(s) into:\n{raw_dir}\n\n"
            f"Do you want to continue?"
        )
        if not confirm:
            return

        self.show_placeholder()
        try:
            report = fileops.move_raw_files(self.current_folder, nef_files)
        except OSError as e:
            self.log(f"Move RAW failed: {e}", "error")
            return
        finally:
            self._refresh_after_move()

        self.log(f"Move RAW: moved {len(report.moved)} NEF file(s) to {raw_dir}.")
        self._log_move_problems("Move RAW", report, fileops.RAW_DIRNAME)

    def remove_all_tags(self):
        if not self.current_folder:
            self.log("Please open a folder first.", "warning")
            return

        if not self.tags:
            self.log("Remove all tags: there are no tags to remove.")
            return

        confirm = messagebox.askyesno(
            "Remove all tags",
            f"This will remove all tags for {len(self.tags)} file(s).\n\nDo you want to continue?"
        )
        if not confirm:
            return

        count = len(self.tags)
        self.tags = {}
        self.save_tags()
        self._refresh_after_move()
        self.log(f"Remove all tags: removed tags from {count} file(s).")

if __name__ == "__main__":
    if os.name == "posix":
        # Tk crashes on startup ("X connection to :0 broken") when the ibus XIM bridge
        # misbehaves. The app has no text input that needs an input method, so turn XIM off.
        os.environ["XMODIFIERS"] = "@im=none"
    root = tk.Tk()
    # Window/taskbar icon; in the executable the assets folder is unpacked to sys._MEIPASS
    base_dir = getattr(sys, '_MEIPASS', os.path.dirname(os.path.abspath(__file__)))
    try:
        root.iconphoto(True, tk.PhotoImage(file=os.path.join(base_dir, 'assets', 'icon.png')))
    except tk.TclError:
        pass  # missing icon is not worth failing over
    app = ImageBrowserApp(root)
    root.mainloop()
