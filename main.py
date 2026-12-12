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
import ui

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
        self.row_height = max(self.font.metrics("linespace"), self.bold_font.metrics("linespace")) + 6
        self.apply_style()
        self.column("#0", width=self.font.measure("0") * width_chars, stretch=True)

    def apply_style(self):
        """Row height for the bold font and the tag chips (again after a theme switch:
        style settings belong to the theme)."""
        ttk.Style(self).configure("FileList.Treeview", rowheight=self.row_height)

    def set_rows(self, rows: List[str]):
        self.delete(*self.get_children())
        for i, text in enumerate(rows):
            self.insert("", tk.END, iid=str(i), text=text)

    def set_row(self, index: int, text: str, tags=(), image=""):
        self.item(str(index), text=text, tags=tags, image=image)

    def row_image(self, index: int) -> str:
        image = self.item(str(index), "image")
        return str(image[0]) if image else ""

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

        body = ttk.Frame(self, padding=(16, 12))
        body.pack(fill=tk.BOTH, expand=True)
        body.columnconfigure(1, weight=1)
        ttk.Label(body, text="Library path:").grid(row=0, column=0, sticky="w", **pad)
        self.path_var = tk.StringVar(value=s.path)
        self.path_entry = ttk.Entry(body, textvariable=self.path_var, width=50)
        self.path_entry.grid(row=0, column=1, sticky="ew", **pad)
        ttk.Button(body, text="Browse…", command=self.browse).grid(row=0, column=2, sticky="ew", **pad)
        ttk.Label(body, text="Status:").grid(row=1, column=0, sticky="w", **pad)
        self.status_label = ttk.Label(body, anchor="w")
        self.status_label.grid(row=1, column=1, sticky="ew", **pad)
        ttk.Button(body, text="Check again", command=self.check_again).grid(row=1, column=2, sticky="ew", **pad)

        db = ttk.LabelFrame(body, text="Hash database (never stored on the library)", padding=(10, 6))
        db.grid(row=2, column=0, columnspan=3, sticky="ew", pady=(10, 4))
        db.columnconfigure(2, weight=1)
        self.backend_var = tk.StringVar(value=s.backend)
        ttk.Radiobutton(db, text="Local file", value=library.BACKEND_SQLITE, variable=self.backend_var,
                       command=self.refresh).grid(row=0, column=0, sticky="w")
        self.sqlite_var = tk.StringVar(value=s.index_file)
        self.sqlite_entry = ttk.Entry(db, textvariable=self.sqlite_var)
        self.sqlite_entry.grid(row=0, column=1, columnspan=4, sticky="ew", **pad)
        ttk.Label(db, text="on this computer's disk – not on a network share", foreground=app.colors["muted"],
                  font="AppCaptionFont").grid(row=1, column=1, columnspan=4, sticky="w", padx=6)
        ttk.Radiobutton(db, text="Server (PostgreSQL)", value=library.BACKEND_POSTGRES,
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
            ttk.Label(db, text=label).grid(row=row, column=column, sticky="e", padx=(6, 2))
            entry = ttk.Entry(db, textvariable=self.server_vars[key], width=16 if key != "pg_port" else 7)
            entry.grid(row=row, column=column + 1, sticky="ew", pady=2)
            self.server_entries.append(entry)
        ttk.Label(db, text="password").grid(row=4, column=1, sticky="e", padx=(6, 2))
        self.password_entry = ttk.Entry(db, textvariable=self.password_var, show="*", width=16)
        self.password_entry.grid(row=4, column=2, sticky="ew", pady=2)
        self.server_entries.append(self.password_entry)
        self.password_hint = ttk.Label(db, foreground=app.colors["muted"], font="AppCaptionFont", anchor="w")
        self.password_hint.grid(row=4, column=3, columnspan=2, sticky="w", padx=6)
        ttk.Button(db, text="Test connection", command=self.test_connection).grid(
            row=5, column=0, sticky="w", pady=(6, 0))
        self.db_label = ttk.Label(db, anchor="w", justify=tk.LEFT,
                                 wraplength=tkfont.nametofont("TkDefaultFont").measure("0") * 45)
        self.db_label.grid(row=5, column=1, columnspan=4, sticky="ew", padx=6, pady=(6, 0))

        index = ttk.Frame(body)
        index.grid(row=3, column=0, columnspan=3, sticky="ew", pady=(8, 0))
        index.columnconfigure(0, weight=1)
        self.count_label = ttk.Label(index, anchor="w")
        self.count_label.grid(row=0, column=0, columnspan=2, sticky="ew")
        self.progress = ttk.Progressbar(index, maximum=100)
        self.progress.grid(row=1, column=0, sticky="ew", pady=4)
        self.cancel_button = ttk.Button(index, text="Cancel scan", command=app.cancel_scan)
        self.cancel_button.grid(row=1, column=1, padx=(6, 0))
        self.scan_label = ttk.Label(index, anchor="w", foreground=app.colors["muted"])
        self.scan_label.grid(row=2, column=0, columnspan=2, sticky="ew")

        buttons = ttk.Frame(body)
        buttons.grid(row=4, column=0, columnspan=3, sticky="ew", pady=(10, 0))
        self.rescan_button = ttk.Button(buttons, text="Rescan (new/changed files)", command=self.rescan)
        self.rescan_button.pack(side=tk.TOP, anchor="w", pady=2)
        self.change_button = ttk.Button(buttons, text="Change path: forget index and rescan…",
                                       command=self.change_path)
        self.change_button.pack(side=tk.TOP, anchor="w", pady=2)
        self.hint_label = ttk.Label(buttons, foreground=app.colors["muted"], anchor="w", justify=tk.LEFT)
        self.hint_label.pack(side=tk.LEFT)
        ttk.Button(buttons, text="Close", width=10, command=self.close).pack(side=tk.RIGHT)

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
        c = app.colors
        if not s.configured:
            status, color = "no library set", c["muted"]
        elif app.lib_checking and st.library is None:
            status, color = "checking…", c["muted"]
        elif st.library:
            status, color = "reachable", c["ok"]
        else:
            status, color = "not reachable", c["error"]
        self.status_label.config(text=status, foreground=color)

        server = self.backend_var.get() == library.BACKEND_POSTGRES
        self.sqlite_entry.config(state=tk.DISABLED if server else tk.NORMAL)
        for entry in self.server_entries:
            entry.config(state=tk.NORMAL if server else tk.DISABLED)
        has_pw = bool(app.passwords.get(s.pg_user, s.pg_host)) if server and s.pg_host else False
        self.password_hint.config(text=f"stored in {app.passwords.location}" if has_pw else "")
        if app.lib_checking:
            self.db_label.config(text="checking…", foreground=app.colors["muted"])
        elif st.database:
            where = "" if s.backend == library.BACKEND_SQLITE else f" to {s.database_label()}"
            self.db_label.config(text=f"connected{where}", foreground=c["ok"])
        elif st.db_message:
            self.db_label.config(text=f"not reachable: {st.db_message}", foreground=c["error"])
        else:
            self.db_label.config(text="", foreground=app.colors["muted"])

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
        for label in (self.scan_label, self.hint_label):
            label.config(foreground=c["muted"])


class ImageBrowserApp:
    IMAGE_EXTENSIONS = fileops.IMAGE_EXTENSIONS
    VIDEO_EXTENSIONS = fileops.VIDEO_EXTENSIONS
    MEDIA_EXTENSIONS = fileops.MEDIA_EXTENSIONS
    SEEK_STEP_SECONDS = 5
    CHECK_TIMEOUT = library.CONNECT_TIMEOUT   # seconds for library/database reachability checks
    WATCH_INTERVAL_MS = 30000                  # re-check the library while compare mode is on
    LIBRARY_CACHE_SIZE = 8                     # library images kept in memory (compare mode)
    DUP_MARKERS = {fileops.DUP: "=", fileops.PARTIAL: "≈"}
    FILTERS = (("all", "All"), ("new", "New"), ("dup", "Duplicates"))
    # degrees clockwise -> PIL transpose (PIL's ROTATE_* turn counter-clockwise)
    TURNS = {90: Image.Transpose.ROTATE_270, 180: Image.Transpose.ROTATE_180, 270: Image.Transpose.ROTATE_90}
    TAG_OUTTAKE = fileops.TAG_OUTTAKE
    TAG_DELETE = fileops.TAG_DELETE
    TAG_LABELS = {fileops.TAG_OUTTAKE: "outtake", fileops.TAG_DELETE: "delete"}  # chips in the list
    TAGS_FILENAME = ".image_tags.json"
    EMPTY_HINT = ("Select a file on the left to preview it.\n\n"
                  "Tag with 1 (outtake) or 2 (delete), then “Move tagged files”.\n"
                  "Press ? for all keyboard shortcuts.")
    MIN_SIZE = (820, 520)
    LOG_FILENAME = "console.log"
    LOG_MAX_BYTES = 1_000_000

    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title("Image Browser")
        self.ui_state = ui.UiState.load(config_dir())
        self._restore_geometry()
        self.theme = ui.resolve_theme(self.ui_state.theme)
        self.themed = ui.apply_theme(root, self.theme)
        self.colors = ui.palette(self.theme)
        self._create_fonts()
        self.console_visible = False
        self.unread = 0                       # warnings/errors logged while the console was hidden
        self._chips: Dict[str, ImageTk.PhotoImage] = {}
        self._icons: Dict[str, ImageTk.PhotoImage] = {}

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
        self.file_list.bind('<question>', lambda e: self.show_shortcuts())
        self.file_list.bind('<Home>', lambda e: self._jump(0))
        self.file_list.bind('<End>', lambda e: self._jump(len(self.filenames) - 1))
        self.root.bind_all('<Control-f>', lambda e: self._focus_search())
        self.root.bind_all('<F1>', lambda e: self.show_shortcuts())
        self.root.bind_all('<F12>', lambda e: self.toggle_console())
        self.root.protocol("WM_DELETE_WINDOW", self.quit)
        self._apply_colors()
        self._trim_log_file()
        self._poll_video()
        self.show_workspace_screen()
        self._update_library_ui()
        self.check_library()  # in the background: never delays the start
        self.root.after(self.WATCH_INTERVAL_MS, self._watch_library)

    def _setup_ui(self):
        self._create_menu()

        # Not packed yet: the workspace screen is shown first
        self.browser_frame = ttk.Frame(self.root)
        self._create_toolbar()
        self._create_status_bar()

        # the console is a drawer under the main area, only added while shown
        self.v_paned = ttk.PanedWindow(self.browser_frame, orient=tk.VERTICAL)
        self.v_paned.pack(side=tk.TOP, fill=tk.BOTH, expand=True)
        self.paned_window = ttk.PanedWindow(self.v_paned, orient=tk.HORIZONTAL)
        self.v_paned.add(self.paned_window, weight=1)
        self._create_console()

        # Left column: search + filter, file list
        self.left_frame = ttk.Frame(self.paned_window)
        search = ttk.Frame(self.left_frame, padding=(8, 8, 8, 4))
        search.pack(side=tk.TOP, fill=tk.X)
        self.search_var = tk.StringVar()
        self.search_entry = ttk.Entry(search, textvariable=self.search_var, width=12)
        self.search_entry.pack(side=tk.LEFT, fill=tk.X, expand=True)
        ui.Tooltip(self.search_entry, "Show only files whose name contains this text (Esc clears)")
        self.search_var.trace_add("write", lambda *a: self.apply_filter(keep_focus=True))
        self.search_entry.bind("<Escape>", self._clear_search)
        for key in ("<Return>", "<Down>"):
            self.search_entry.bind(key, lambda e: self._focus_list())
        # All / New / Duplicates: only usable while the duplicate check is on
        self.filter_var = tk.StringVar(value="all")
        self.filter_label_var = tk.StringVar(value=dict(self.FILTERS)["all"])
        self.filter_box = ttk.Combobox(search, textvariable=self.filter_label_var, state="readonly",
                                       values=[label for _, label in self.FILTERS], width=10,
                                       takefocus=False)
        self.filter_box.pack(side=tk.LEFT, padx=(6, 0))
        self.filter_box.bind("<<ComboboxSelected>>", self._on_filter_selected)
        ui.Tooltip(self.filter_box, lambda: "" if self.statuses else
                   "Filtering by library needs the duplicate check (Settings → Library…)")

        list_frame = ttk.Frame(self.left_frame, padding=(8, 0, 0, 8))
        list_frame.pack(side=tk.TOP, fill=tk.BOTH, expand=True)
        # width in characters; the pane starts at this size
        self.file_list = FileList(list_frame, width_chars=30)
        self.file_list.tag_configure("tagged", font=self.file_list.bold_font)
        # the scrollbar sits next to the list; packed inside it, it shrank the list to its own size
        scrollbar = ttk.Scrollbar(list_frame, command=self.file_list.yview)
        scrollbar.pack(side=tk.RIGHT, fill=tk.Y)
        self.file_list.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        self.file_list.config(yscrollcommand=scrollbar.set)
        self.file_list.bind('<<TreeviewSelect>>', self.on_image_select)

        # Right column: preview on a neutral dark background, caption below
        self.right_frame = tk.Frame(self.paned_window, bg=ui.PREVIEW_BG)
        # file details and duplicate information of the selected file
        self.info_label = tk.Label(self.right_frame, bg=ui.PREVIEW_BG, fg=ui.PREVIEW_FG, justify=tk.LEFT,
                                   anchor="w", padx=12, pady=6)
        self.info_label.pack(side=tk.BOTTOM, fill=tk.X)
        self.content_frame = tk.Frame(self.right_frame, bg=ui.PREVIEW_BG)
        self.content_frame.pack(fill=tk.BOTH, expand=True)
        self.preview_label = tk.Label(self.content_frame, text=self.EMPTY_HINT, bg=ui.PREVIEW_BG,
                                      fg=ui.PREVIEW_FG, justify=tk.CENTER)
        self.preview_label.pack(fill=tk.BOTH, expand=True)

        # Compare mode: workspace and library image side by side (instead of preview_label)
        self.compare_frame = tk.Frame(self.content_frame, bg=ui.PREVIEW_BG)
        self.compare_frame.rowconfigure(0, weight=1)
        self.compare_panes = {}
        self.compare_videos = {}
        for column, (side, title) in enumerate((("workspace", "This workspace"), ("library", "Library"))):
            self.compare_frame.columnconfigure(column, weight=1, uniform="compare")
            pane = tk.Frame(self.compare_frame, bg=ui.PANE_BG)
            pane.grid(row=0, column=column, sticky="nsew", padx=4, pady=4)
            pane.pack_propagate(False)  # the image never resizes the pane
            tk.Label(pane, text=title, bg=ui.PANE_BG, fg=ui.PREVIEW_FG, pady=4,
                     font=self.bold_font).pack(side=tk.TOP, fill=tk.X)
            caption = tk.Label(pane, bg=ui.PANE_BG, fg=ui.PREVIEW_FG, justify=tk.LEFT, anchor="w",
                               padx=8, pady=4)
            caption.pack(side=tk.BOTTOM, fill=tk.X)
            image = tk.Label(pane, bg=ui.PANE_BG, fg=ui.PREVIEW_FG, wraplength=300)
            image.pack(fill=tk.BOTH, expand=True)
            self.compare_panes[side] = (image, caption)
            # shown instead of the image label when a video pair is compared
            self.compare_videos[side] = tk.Frame(pane, bg="black")

        # Video panel (shown instead of preview_label while a video is selected)
        self.video_panel = tk.Frame(self.content_frame, bg="black")
        self.video_frame = tk.Frame(self.video_panel, bg="black")
        self.video_frame.pack(side=tk.TOP, fill=tk.BOTH, expand=True)

        # playback controls: shared by the single video and a compared video pair
        controls = self.video_controls = ttk.Frame(self.right_frame, padding=(8, 4))
        self.play_button = ttk.Button(controls, text="Pause", width=7, takefocus=False,
                                      command=self._on_play_button)
        self.play_button.pack(side=tk.LEFT)
        self.time_label = ttk.Label(controls, text="--:-- / --:--", width=14, anchor="e")
        self.time_label.pack(side=tk.RIGHT)
        self.seek_scale = ttk.Scale(controls, orient=tk.HORIZONTAL, from_=0, to=1, takefocus=False)
        self.seek_scale.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=8)
        self.seek_scale.bind('<ButtonPress-1>', self._on_seek_press)
        self.seek_scale.bind('<ButtonRelease-1>', self._on_seek_release)

        self.paned_window.add(self.left_frame, weight=0)
        self.paned_window.add(self.right_frame, weight=1)
        self.paned_window.bind("<Configure>", self._restore_panes, add="+")

    def _focus_list(self):
        self.file_list.focus_set()
        if self.filenames and self.file_list.selected_index() < 0:
            self.file_list.select(0)
            self.on_image_select(None)
        return "break"

    def _jump(self, index: int):
        """Home / End: first / last viewable file."""
        if self.filenames:
            self.last_idx = -1 if index == 0 else len(self.filenames)  # direction for skipping RAW files
            self.file_list.select(index)
            self.on_image_select(None)
        return "break"

    def _focus_search(self):
        if self.browser_frame.winfo_manager():
            self.search_entry.focus_set()
            self.search_entry.select_range(0, tk.END)
        return "break"

    def _clear_search(self, event=None):
        self.search_var.set("")
        return self._focus_list()

    def _on_filter_selected(self, event=None):
        labels = {label: value for value, label in self.FILTERS}
        self.filter_var.set(labels.get(self.filter_label_var.get(), "all"))
        self.apply_filter()

    def _create_menu(self):
        """Menu bar built from menu buttons: unlike Tk's native menu bar it can put
        Settings at the right end of the window."""
        bar = self.menu_bar = tk.Frame(self.root, bd=0)
        bar.pack(side=tk.TOP, fill=tk.X)
        self.menus: Dict[str, tk.Menu] = {}
        self.menu_buttons: List[tk.Menubutton] = []

        def cascade(label: str, side=tk.LEFT) -> tk.Menu:
            button = tk.Menubutton(bar, text=label, relief=tk.FLAT, padx=10, pady=4)
            menu = tk.Menu(button, tearoff=0)
            button.config(menu=menu)
            button.pack(side=side)
            self.menus[label] = menu
            self.menu_buttons.append(button)
            return menu

        file_menu = cascade("File")
        file_menu.add_command(label="Workspaces…", command=self.show_workspace_screen)
        file_menu.add_command(label="Open Folder…", command=self.open_folder)
        file_menu.add_separator()
        file_menu.add_command(label="Exit", command=self.quit)

        action_menu = cascade("Actions")
        action_menu.add_command(label="Open folder", command=self.show_in_file_browser)
        action_menu.add_separator()
        action_menu.add_command(label="Tag as outtake", accelerator="1",
                                command=lambda: self.toggle_tag(self.TAG_OUTTAKE))
        action_menu.add_command(label="Tag to delete", accelerator="2",
                                command=lambda: self.toggle_tag(self.TAG_DELETE))
        action_menu.add_command(label="Move tagged files", command=self.move_files)
        action_menu.add_command(label="Move outtakes only", command=self.move_outtakes)
        action_menu.add_command(label="Move RAW files to folder RAW", command=self.move_all_nef_to_raw_dir)
        action_menu.add_separator()
        action_menu.add_command(label="Compare with library", accelerator="C", command=self.toggle_compare)
        action_menu.add_command(label="Tag duplicates (already in library) to delete",
                                command=self.tag_duplicates_for_delete)
        action_menu.add_separator()
        action_menu.add_command(label="Remove all tags", command=self.remove_all_tags)

        # right end: Settings last, Help just left of it
        settings_menu = cascade("Settings", side=tk.RIGHT)
        settings_menu.add_command(label="Library…", command=self.open_library_settings)
        settings_menu.add_separator()
        self.theme_var = tk.StringVar(value=self.ui_state.theme)
        for value, label in ((ui.THEME_SYSTEM, "Theme: follow the system"), (ui.THEME_LIGHT, "Theme: light"),
                             (ui.THEME_DARK, "Theme: dark")):
            settings_menu.add_radiobutton(label=label, value=value, variable=self.theme_var,
                                          command=lambda: self.set_theme(self.theme_var.get()))
        help_menu = cascade("Help", side=tk.RIGHT)
        help_menu.add_command(label="Keyboard shortcuts", accelerator="? / F1", command=self.show_shortcuts)
        help_menu.add_command(label="Console", accelerator="F12", command=self.toggle_console)

    def _create_toolbar(self):
        """The main actions as buttons (icon + name + shortcut). Clicking one leaves the
        keyboard focus on the file list, so the keys keep working."""
        bar = self.toolbar = ttk.Frame(self.browser_frame, padding=(8, 6))
        bar.pack(side=tk.TOP, fill=tk.X)
        ttk.Separator(self.browser_frame, orient=tk.HORIZONTAL).pack(side=tk.TOP, fill=tk.X)
        self.toolbar_buttons: Dict[str, ttk.Button] = {}

        def button(key, text, icon, command, tooltip, style="Toolbutton", side=tk.LEFT, cls=ttk.Button, **kw):
            def run():
                command()
                self.file_list.focus_set()
            widget = cls(bar, text=text, compound=tk.LEFT, takefocus=False, style=style, command=run, **kw)
            widget.pack(side=side, padx=2)
            widget.icon_name = icon
            widget.full_text = text
            self.toolbar_buttons[key] = widget
            ui.Tooltip(widget, tooltip)
            return widget

        def separator(side=tk.LEFT):
            sep = ttk.Separator(bar, orient=tk.VERTICAL)
            sep.pack(side=side, fill=tk.Y, padx=6, pady=2)
            return sep

        self.open_folder_button = button("open", "Open folder", "folder", self.show_in_file_browser,
                                         "Show this folder in the file manager")
        separator()
        button("outtake", "Tag as outtake", "outtake", lambda: self.toggle_tag(self.TAG_OUTTAKE),
               "Tag as outtake (1), moved to OUTTAKES – press again to untag")
        button("delete", "Tag to delete", "delete", lambda: self.toggle_tag(self.TAG_DELETE),
               "Tag to delete (2), moved to DELETE – press again to untag")
        button("move", "Move tagged files", "move", self.move_files,
               "Move all tagged files to their folders (OUTTAKES / DELETE), hash-verified",
               style="Accent.TButton")
        self.compare_separator = separator()
        self.compare_var = tk.BooleanVar(value=False)
        self.compare_button = button("compare", "Compare with library", "compare", self.toggle_compare,
                                     lambda: self.compare_unavailable_reason() or "Compare with library (C)",
                                     style="Toggle.TButton", cls=ttk.Checkbutton, variable=self.compare_var)
        self.console_button = button("console", "Console", "console", self.toggle_console,
                                     "Show console (F12)", side=tk.RIGHT)
        button("shortcuts", "Shortcuts", "keyboard", self.show_shortcuts, "Keyboard shortcuts (? / F1)",
               side=tk.RIGHT)
        bar.bind("<Configure>", self._fit_toolbar)

    TOOLBAR_SECONDARY = ("open", "shortcuts", "console")  # the first to lose their names

    def _measure_toolbar(self):
        """Widths of the toolbar with names, with names on the main buttons only, icons only."""
        full, icon = {}, {}
        for key, b in self.toolbar_buttons.items():
            if not b.winfo_manager():  # the compare toggle without a library
                continue
            b.config(compound=tk.LEFT)
            full[key] = b.winfo_reqwidth()
            b.config(compound="image")
            icon[key] = b.winfo_reqwidth()
        extra = 2 * 4 * len(full) + 3 * 14 + 16 + 40   # button padding, separators, frame padding, margin
        self._toolbar_widths = (
            sum(full.values()) + extra,
            sum(icon[k] if k in self.TOOLBAR_SECONDARY else full[k] for k in full) + extra)
        self._fit_toolbar()

    def _fit_toolbar(self, event=None):
        """On narrow windows the buttons show only their icons (tooltips keep the names):
        first the secondary ones, then all."""
        if not getattr(self, "_toolbar_widths", None):
            return
        width = self.toolbar.winfo_width()
        full, main_only = self._toolbar_widths
        for key, b in self.toolbar_buttons.items():
            named = width >= full or (width >= main_only and key not in self.TOOLBAR_SECONDARY)
            b.config(compound=tk.LEFT if named else "image")

    def _create_status_bar(self):
        """One slim line: counters and folder, library state (#2), the last message."""
        bar = self.status_bar = ttk.Frame(self.browser_frame, padding=(8, 2))
        bar.pack(side=tk.BOTTOM, fill=tk.X)
        ttk.Separator(self.browser_frame, orient=tk.HORIZONTAL).pack(side=tk.BOTTOM, fill=tk.X)
        self.counts_label = ttk.Label(bar, anchor="w")
        self.counts_label.pack(side=tk.LEFT)
        ttk.Separator(bar, orient=tk.VERTICAL).pack(side=tk.LEFT, fill=tk.Y, padx=8)
        self.status_label = ttk.Label(bar, anchor="w")
        self.status_label.pack(side=tk.LEFT)
        ui.Tooltip(self.status_label, self._library_details)
        self.retry_button = ttk.Button(bar, text="Check again", style="Toolbutton", takefocus=False,
                                       command=self.check_library)
        self.retry_button.pack(side=tk.LEFT, padx=4)
        ui.Tooltip(self.retry_button, "Test the library and the database again")
        self.last_message_label = ttk.Label(bar, anchor="e", cursor="hand2")
        self.last_message_label.pack(side=tk.RIGHT, fill=tk.X, expand=True)
        self.last_message_label.bind("<Button-1>", lambda e: self.show_console())
        ui.Tooltip(self.last_message_label, "Click to open the console")

    def _create_console(self):
        """The log as a drawer: hidden until needed (F12, the Console button, a warning)."""
        frame = self.console_frame = ttk.Frame(self.v_paned)
        head = ttk.Frame(frame, padding=(8, 4))
        head.pack(side=tk.TOP, fill=tk.X)
        ttk.Label(head, text="Console").pack(side=tk.LEFT)
        ttk.Button(head, text="✕", width=3, style="Toolbutton", takefocus=False,
                   command=self.hide_console).pack(side=tk.RIGHT)
        ttk.Button(head, text="Copy", style="Toolbutton", takefocus=False,
                   command=self.copy_console).pack(side=tk.RIGHT)
        ttk.Button(head, text="Clear", style="Toolbutton", takefocus=False,
                   command=self.clear_console).pack(side=tk.RIGHT)
        body = ttk.Frame(frame)
        body.pack(fill=tk.BOTH, expand=True)
        console_scroll = ttk.Scrollbar(body)
        console_scroll.pack(side=tk.RIGHT, fill=tk.Y)
        self.console = tk.Text(body, height=8, wrap=tk.WORD, state=tk.DISABLED, takefocus=0,
                               bg=ui.CONSOLE["bg"], fg=ui.CONSOLE["fg"], bd=0, padx=8, pady=4,
                               highlightthickness=0, font="TkFixedFont", yscrollcommand=console_scroll.set)
        self.console.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        console_scroll.config(command=self.console.yview)
        for tag in ("warning", "error", "time"):
            self.console.tag_configure(tag, foreground=ui.CONSOLE[tag])

    # ---------- workspace screen ----------

    def _setup_workspace_screen(self):
        self.workspace_screen = ttk.Frame(self.root, padding=(32, 24))
        ttk.Label(self.workspace_screen, text="Choose a workspace", font="AppTitleFont",
                  anchor="w").pack(fill=tk.X)
        self.ws_hint = ttk.Label(self.workspace_screen, anchor="w",
                                 text="Double-click or press Enter to open.   ✔ folder exists   ✘ folder not found")
        self.ws_hint.pack(fill=tk.X, pady=(4, 12))

        buttons = ttk.Frame(self.workspace_screen)
        buttons.pack(side=tk.BOTTOM, fill=tk.X, pady=(12, 0))
        self.ws_open_button = ttk.Button(buttons, text="Open", width=10, style="Accent.TButton",
                                         command=self.open_selected_workspace)
        self.ws_open_button.pack(side=tk.RIGHT)
        ttk.Button(buttons, text="Add folder…", command=self.open_folder).pack(side=tk.LEFT)
        self.ws_remove_button = ttk.Button(buttons, text="Remove from list", command=self.remove_selected_workspace)
        self.ws_remove_button.pack(side=tk.LEFT, padx=8)

        list_frame = ttk.Frame(self.workspace_screen)
        list_frame.pack(fill=tk.BOTH, expand=True)
        self.ws_listbox = tk.Listbox(list_frame, activestyle="none", exportselection=False, bd=0,
                                     highlightthickness=1, relief=tk.FLAT)
        ws_scroll = ttk.Scrollbar(list_frame, command=self.ws_listbox.yview)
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
            self.ws_listbox.itemconfig(0, fg=self.colors["muted"], selectbackground=self.colors["list_bg"],
                                       selectforeground=self.colors["muted"])
        for i, folder in enumerate(self.workspaces.folders):
            exists = os.path.isdir(folder)
            self.ws_listbox.insert(tk.END, f"  {'✔' if exists else '✘'}  {folder}")
            self.ws_listbox.itemconfig(i, fg=self.colors["ok"] if exists else self.colors["error"])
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
        if self.search_var.get():
            self.search_var.set("")  # (filters the old list once, before everything is reset)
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
            self.log("No supported image or video files found.", "warning", popup=False)
            return
        self.all_files = files
        if self.matches:  # e.g. after moving files: the others keep their result
            self.statuses = fileops.unit_statuses(files, self.matches)
        self._show_rows()

    def _visible_files(self) -> List[str]:
        mode = self.filter_var.get() if self.statuses else "all"
        files = self.all_files
        if mode == "dup":
            files = [f for f in files if self.statuses.get(f) == fileops.DUP]
        elif mode == "new":  # a partly known unit still holds something new
            files = [f for f in files if self.statuses.get(f) != fileops.DUP]
        needle = self.search_var.get().strip().casefold()
        if needle:
            files = [f for f in files if needle in f.casefold()]
        return list(files)

    def _show_rows(self):
        self.filenames = self._visible_files()
        self.file_list.set_rows(self.filenames)
        for i, file in enumerate(self.filenames):
            self._render_row(i, file)
        self._update_filter_buttons()
        self._update_counts()

    def _update_filter_buttons(self):
        if self.statuses:
            self.filter_box.config(state="readonly")
        else:
            self.filter_box.config(state="disabled")
            self.filter_label_var.set(dict(self.FILTERS)["all"])

    def _update_counts(self):
        """Status bar: folder, number of files (shown of all), tagged files."""
        if not self.current_folder:
            self.counts_label.config(text="")
            return
        total, shown = len(self.all_files), len(self.filenames)
        files = f"{shown} of {total} files" if shown != total else f"{total} files"
        outtakes = len(fileops.tagged_files(self.tags, self.TAG_OUTTAKE))
        deletes = len(fileops.tagged_files(self.tags, self.TAG_DELETE))
        name = os.path.basename(self.current_folder) or self.current_folder
        self.counts_label.config(text=f"{name}   ·   {files}   ·   {outtakes} outtakes   ·   {deletes} to delete")

    def apply_filter(self, keep_focus: bool = False):
        """Show All / New / Duplicates and the name search; the selected file stays
        selected if it is still shown. keep_focus: leave the keyboard focus where it is
        (typing in the search field)."""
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
            self.show_placeholder("No files match this filter." if self.all_files else self.EMPTY_HINT)
        if not keep_focus:
            self.file_list.focus_set()

    def _chip(self, tag: str) -> ImageTk.PhotoImage:
        """Row image: a coloured chip for a move tag ("" = transparent, same width,
        so the file names line up)."""
        if not self._chips:
            height = self.file_list.row_height - 4
            labels = list(self.TAG_LABELS.values())
            width = ui.chip_width(labels, height)
            self._chips[""] = ui.photo(ui.blank(width + 6, height), self.root)
            for t, label in self.TAG_LABELS.items():
                img = ui.blank(width + 6, height)
                img.paste(ui.tag_chip(label, ui.CHIP_COLORS[t], height, width), (0, 0))
                self._chips[t] = ui.photo(img, self.root)
        return self._chips.get(tag, self._chips[""])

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
        """Row text: library marker, name, tags without a chip in brackets."""
        file_tags = self.tags.get(filename, [])
        other = [t for t in file_tags if t not in self.TAG_LABELS]
        suffix = f" [{', '.join(other)}]" if other else ""
        return self._dup_prefix(filename, bool(file_tags)) + filename + suffix

    def _chip_tag(self, filename: str) -> str:
        return next((t for t in self.tags.get(filename, []) if t in self.TAG_LABELS), "")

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
        """Show a file's chip, name and style (bold + colour when tagged, tinted when in library)."""
        file_tags = self.tags.get(filename, [])
        row_tags = (["tagged"] if file_tags else []) + [t for t in file_tags if t in self.TAG_LABELS]
        status = self.statuses.get(filename)
        if status in self.DUP_MARKERS:
            row_tags.append(status)
        self.file_list.set_row(index, self.get_display_name(filename), row_tags,
                               self._chip(self._chip_tag(filename)))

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
        self._update_counts()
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

    def show_placeholder(self, text: str = ""):
        text = text or self.EMPTY_HINT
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
            self.log("Rotating works for images only.", "warning", popup=False)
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
            self.log(f"Compare mode is not available: {reason}.", "warning", popup=False)
            self._update_library_ui()  # the toggle button flipped itself back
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
                         "warning", popup=False)
            if not state.database:
                self.log(f"Database not reachable: {state.db_message} – duplicate check is off.", "warning",
                         popup=False)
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
            parts = ["No library set"]
        elif self.lib_checking and (st.library is None or not st.database):
            parts = ["Library: checking…"]
        else:
            parts = [] if st.library else ["Library not reachable"]
            if not st.database:
                parts.append("database not reachable, duplicate check off")
            elif self.dup_checking:
                parts.append("checking for duplicates…")
            else:
                parts.append(f"{st.count:,} files in library index".replace(",", " "))
            parts[0] = parts[0][0].upper() + parts[0][1:]
        if self.scan_text:
            parts.append(self.scan_text)
        problem = s.configured and not self.lib_checking and not (st.library and st.database)
        self.status_label.config(text="  ·  ".join(parts),
                                 foreground=self.colors["error"] if problem else self.colors["muted"])
        if problem and not self.retry_button.winfo_manager():
            self.retry_button.pack(side=tk.LEFT, padx=4, after=self.status_label)
        elif not problem:
            self.retry_button.pack_forget()

        # the compare toggle exists only with a library; greyed out while it cannot be used
        if s.configured and not self.compare_button.winfo_manager():
            self.compare_separator.pack(side=tk.LEFT, fill=tk.Y, padx=6, pady=2,
                                        after=self.toolbar_buttons["move"])
            self.compare_button.pack(side=tk.LEFT, padx=2, after=self.compare_separator)
            self._measure_toolbar()
        elif not s.configured and self.compare_button.winfo_manager():
            self.compare_button.pack_forget()
            self.compare_separator.pack_forget()
            self._measure_toolbar()
        reason = self.compare_unavailable_reason()
        self.compare_button.state(["disabled"] if reason and not self.compare_on else ["!disabled"])
        self.compare_var.set(self.compare_on)
        self._update_filter_buttons()
        if self.library_dialog is not None:
            self.library_dialog.refresh()

    def _library_details(self) -> str:
        """Tooltip of the library status: what is connected where."""
        s, st = self.lib_settings, self.lib_state
        if not s.configured:
            return "No library folder set: Settings → Library…"
        lib = "reachable" if st.library else "checking…" if self.lib_checking else "not reachable"
        db = (f"connected, {st.count} files indexed" if st.database
              else "checking…" if self.lib_checking else f"not reachable {st.db_message}".strip())
        dup = "running…" if self.dup_checking else "on" if self.statuses else "off"
        return (f"Library: {s.path} ({lib})\nDatabase: {s.database_label()} ({db})\n"
                f"Duplicate check: {dup}")

    def open_library_settings(self):
        if self.library_dialog is not None and self.library_dialog.winfo_exists():
            self.library_dialog.lift()
            return
        self.library_dialog = LibraryDialog(self)

    def next_duplicate(self, event=None):
        """Jump to the next file that is (partly) in the library, wrapping around."""
        if not self.statuses:
            self.log("Duplicate check is off: no library flags to jump to.", "warning", popup=False)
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
            self.log("Please open a folder first.", "warning", popup=False)
            return
        if not self.statuses:
            self.log("Duplicate check is off: nothing to tag.", "warning", popup=False)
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

    def log(self, message: str, level: str = "info", popup: bool = True):
        """Write a message to the console, the status bar and the log file (level: info,
        warning, error). Warnings and errors open the console, unless popup is False
        (expected situations, e.g. the library is away): then the Console button counts them."""
        message = message.rstrip()
        self.console.config(state=tk.NORMAL)
        self.console.insert(tk.END, time.strftime("%H:%M:%S "), "time")
        self.console.insert(tk.END, message + "\n", level)
        self.console.config(state=tk.DISABLED)
        self.console.see(tk.END)
        line = " ".join(message.split())
        self.last_message_label.config(text=line if len(line) <= 140 else line[:139] + "…",
                                       foreground=self._level_color(level))
        self._write_log_file(level, message)
        if level in ("warning", "error") and not self.console_visible:
            if popup:
                self.show_console()
            else:
                self.unread += 1
                self._update_console_button()

    def _level_color(self, level: str) -> str:
        return self.colors.get(level, self.colors["muted"]) if level != "info" else self.colors["muted"]

    def _log_path(self) -> str:
        return os.path.join(config_dir(), self.LOG_FILENAME)

    def _write_log_file(self, level: str, message: str):
        try:
            os.makedirs(config_dir(), exist_ok=True)
            with open(self._log_path(), "a", encoding="utf-8") as f:
                f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {level.upper():7} {message}\n")
        except OSError:
            pass  # the log file is a convenience, never a reason to fail

    def _trim_log_file(self):
        """Keep the log file small: drop the older half when it grew too big."""
        try:
            if os.path.getsize(self._log_path()) > self.LOG_MAX_BYTES:
                with open(self._log_path(), "rb") as f:
                    f.seek(-self.LOG_MAX_BYTES // 2, os.SEEK_END)
                    tail = f.read()
                with open(self._log_path(), "wb") as f:
                    f.write(tail[tail.find(b"\n") + 1:])
        except OSError:
            pass

    # ---------- console drawer ----------

    def show_console(self):
        if not self.console_visible:
            self.console_visible = True
            self.v_paned.add(self.console_frame, weight=0)
            self.root.after_idle(self._size_console)
        self.unread = 0
        self._update_console_button()

    def _size_console(self):
        if not self.console_visible:
            return
        self.root.update_idletasks()
        total = self.v_paned.winfo_height()
        if total <= 1:
            return
        default = tkfont.nametofont("TkFixedFont").metrics("linespace") * 8 + 40
        height = self.ui_state.console_height or default
        height = max(80, min(height, total - 150))
        try:
            self.v_paned.sashpos(0, total - height)
        except tk.TclError:
            pass

    def hide_console(self):
        if self.console_visible:
            self.ui_state.console_height = self._console_height() or self.ui_state.console_height
            self.v_paned.forget(self.console_frame)
            self.console_visible = False
            self.file_list.focus_set()
        self._update_console_button()

    def _console_height(self) -> int:
        try:
            return max(self.v_paned.winfo_height() - self.v_paned.sashpos(0), 0)
        except tk.TclError:
            return 0

    def toggle_console(self):
        if self.console_visible:
            self.hide_console()
        else:
            self.show_console()

    def _update_console_button(self):
        button = self.console_button
        button.full_text = f"Console ({self.unread})" if self.unread else "Console"
        button.config(text=button.full_text)

    def clear_console(self):
        self.console.config(state=tk.NORMAL)
        self.console.delete("1.0", tk.END)
        self.console.config(state=tk.DISABLED)
        self.last_message_label.config(text="")

    def copy_console(self):
        self.root.clipboard_clear()
        self.root.clipboard_append(self.console.get("1.0", "end-1c"))

    # ---------- shortcuts ----------

    SHORTCUTS = (
        ("Culling", (("1", "Tag as outtake (again: untag)"), ("2", "Tag to delete (again: untag)"),
                     ("r  /  Shift+R", "Rotate the view right / left (the file is not changed)"))),
        ("Moving around", (("↑  /  ↓", "Previous / next file"), ("Home  /  End", "First / last file"),
                           ("D", "Next file already in the library"),
                           ("Ctrl+F", "Search file names (Esc clears, Enter returns to the list)"))),
        ("Videos", (("Space", "Play / pause"), ("←  /  →", f"Back / forward {SEEK_STEP_SECONDS} seconds"))),
        ("Library", (("C", "Compare with library (side by side)"),)),
        ("Window", (("?  /  F1", "This list"), ("F12", "Show / hide the console"))),
    )

    def show_shortcuts(self):
        """Help → Keyboard shortcuts: every key on one page."""
        if getattr(self, "shortcuts_dialog", None) is not None and self.shortcuts_dialog.winfo_exists():
            self.shortcuts_dialog.lift()
            return "break"
        dialog = self.shortcuts_dialog = tk.Toplevel(self.root)
        dialog.title("Keyboard shortcuts")
        dialog.transient(self.root)
        body = ttk.Frame(dialog, padding=(20, 16))
        body.pack(fill=tk.BOTH, expand=True)
        row = 0
        for group, keys in self.SHORTCUTS:
            ttk.Label(body, text=group, font=self.bold_font).grid(row=row, column=0, columnspan=2, sticky="w",
                                                                pady=(10 if row else 0, 2))
            row += 1
            for key, text in keys:
                ttk.Label(body, text=key, font="TkFixedFont").grid(row=row, column=0, sticky="w", padx=(12, 16))
                ttk.Label(body, text=text).grid(row=row, column=1, sticky="w")
                row += 1
        ttk.Label(body, text="The keys work while the file list has the focus (it keeps it after "
                             "clicking a toolbar button).", foreground=self.colors["muted"],
                  wraplength=self.bold_font.measure("0") * 50).grid(row=row, column=0, columnspan=2,
                                                                     sticky="w", pady=(14, 0))
        close = ttk.Button(body, text="Close", style="Accent.TButton", command=self._close_shortcuts)
        close.grid(row=row + 1, column=1, sticky="e", pady=(12, 0))
        for key in ("<Escape>", "<Return>", "<F1>", "<question>"):
            dialog.bind(key, lambda e: self._close_shortcuts())
        dialog.protocol("WM_DELETE_WINDOW", self._close_shortcuts)
        close.focus_set()
        return "break"

    def _close_shortcuts(self):
        if getattr(self, "shortcuts_dialog", None) is not None:
            self.shortcuts_dialog.destroy()
            self.shortcuts_dialog = None
        self.root.after_idle(self.file_list.focus_set)
        return "break"

    # ---------- theme and window state ----------

    def _create_fonts(self):
        base = tkfont.nametofont("TkDefaultFont").configure()
        self.bold_font = tkfont.Font(root=self.root, **{**base, "weight": "bold"})
        size = base["size"]
        self._named_fonts = []  # a named font is deleted with its last Python reference
        for name, factor, weight in (("AppTitleFont", 1.6, "bold"), ("AppCaptionFont", 0.85, "normal")):
            options = {**base, "size": round(size * factor) or size, "weight": weight}
            if name in tkfont.names(self.root):  # a second app on the same Tk
                font = tkfont.nametofont(name)
                font.configure(**options)
            else:
                font = tkfont.Font(root=self.root, name=name, **options)
            self._named_fonts.append(font)

    def set_theme(self, choice: str):
        """Settings → Theme: light, dark or the system's (remembered)."""
        self.ui_state.theme = choice
        self.theme_var.set(choice)
        self.theme = ui.resolve_theme(choice)
        self.themed = ui.apply_theme(self.root, self.theme)
        self.colors = ui.palette(self.theme)
        self._apply_colors()
        self._save_ui_state()

    def _apply_colors(self):
        """Colours that ttk's theme does not cover: menu bar, list tags, icons, labels."""
        c = self.colors
        self.file_list.apply_style()
        style = ttk.Style(self.root)
        bg = style.lookup("TFrame", "background") or c["menu_bg"]
        self.menu_bar.config(bg=bg)
        for button in self.menu_buttons:
            button.config(bg=bg, fg=c["fg"], activebackground=c["menu_active"], activeforeground=c["fg"])
        for menu in self.menus.values():
            menu.config(bg=c["menu_bg"], fg=c["fg"], activebackground=c["menu_active"],
                        activeforeground=c["fg"], selectcolor=c["fg"])
        self.ws_listbox.config(bg=c["list_bg"], fg=c["fg"], highlightbackground=c["menu_active"],
                               highlightcolor=c["menu_active"])
        self.file_list.tag_configure(self.TAG_OUTTAKE, foreground=c["outtakes"])
        self.file_list.tag_configure(self.TAG_DELETE, foreground=c["delete"])
        self.file_list.tag_configure(fileops.DUP, background=c["dup"])
        self.file_list.tag_configure(fileops.PARTIAL, background=c["partial"])
        # toolbar icons in the text colour, about as tall as a line of text
        size = max(16, int(tkfont.nametofont("TkDefaultFont").metrics("linespace") * 0.8))
        for key, button in self.toolbar_buttons.items():
            self._icons[key] = ui.photo(ui.icon(button.icon_name, c["fg"], size), self.root)
            button.config(image=self._icons[key])
        self._measure_toolbar()
        self.last_message_label.config(foreground=c["muted"])
        if self.workspace_screen.winfo_manager():
            self._refresh_workspace_list()
        self._update_library_ui()

    def _restore_geometry(self):
        """Window size and position of the last session, adjusted to this screen."""
        root = self.root
        root.minsize(*self.MIN_SIZE)
        screen_w, screen_h = root.winfo_screenwidth(), root.winfo_screenheight()
        geometry = ui.fit_geometry(self.ui_state.geometry, screen_w, screen_h, *self.MIN_SIZE)
        if not geometry:
            win_w, win_h = int(screen_w * 0.75), int(screen_h * 0.75)
            geometry = f"{win_w}x{win_h}+{(screen_w - win_w) // 2}+{(screen_h - win_h) // 2}"
        root.geometry(geometry)
        if self.ui_state.zoomed:
            self._set_zoomed(True)
        self._panes_restored = False

    def _set_zoomed(self, zoomed: bool):
        try:
            if sys.platform.startswith("linux"):
                self.root.attributes("-zoomed", zoomed)
            else:
                self.root.state("zoomed" if zoomed else "normal")
        except tk.TclError:
            pass

    def _is_zoomed(self) -> bool:
        try:
            if sys.platform.startswith("linux"):
                return bool(int(self.root.attributes("-zoomed")))
            return self.root.state() == "zoomed"
        except (tk.TclError, ValueError):
            return False

    def _restore_panes(self, event=None):
        """The file list width of the last session, once the panes have their real size."""
        total = self.paned_window.winfo_width()
        if self._panes_restored or not self.ui_state.list_width or total <= 1:
            return
        self._panes_restored = True
        width = min(self.ui_state.list_width, max(total - 300, 150))
        try:
            self.paned_window.sashpos(0, width)
        except tk.TclError:
            pass

    def _save_ui_state(self):
        state = self.ui_state
        state.zoomed = self._is_zoomed()
        if not state.zoomed:
            state.geometry = self.root.geometry()
        if self.browser_frame.winfo_manager():
            try:
                state.list_width = self.paned_window.sashpos(0) or state.list_width
            except tk.TclError:
                pass
        if self.console_visible:
            state.console_height = self._console_height() or state.console_height
        try:
            state.save(config_dir())
        except OSError:
            pass

    def quit(self):
        self._save_ui_state()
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
            self.log("Please open a folder first.", "warning", popup=False)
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
            self.log("Please open a folder first.", "warning", popup=False)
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
            self.log("Please open a folder first.", "warning", popup=False)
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
            self.log("Please open a folder first.", "warning", popup=False)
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
