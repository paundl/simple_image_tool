"""The app's logic without any UI toolkit: workspaces, the file list with filter and search,
selection, tags, rotation, moving, the console log, the library (connection check, duplicate
check, scan) and compare mode. The Flet view (app.py) only renders this state and forwards
user input; the tests drive it directly.

Slow work (network share, database, hashing, image decoding) goes through `runner`:
runner(work, done, error) runs work() somewhere else and later calls done(result) or
error(exception) on the thread that owns this object. Tests use a synchronous runner.
"""
import dataclasses
import io
import json
import os
import threading
import time
from collections import OrderedDict
from dataclasses import asdict, dataclass
from typing import Callable, Dict, List, Optional, Tuple

from PIL import Image, ImageOps

import fileops
import library

Runner = Callable[[Callable, Callable, Callable], None]

TAG_OUTTAKE = fileops.TAG_OUTTAKE
TAG_DELETE = fileops.TAG_DELETE
TAG_LABELS = {TAG_OUTTAKE: "outtake", TAG_DELETE: "delete"}
TAGS_FILENAME = ".image_tags.json"
FILTERS = (("all", "All"), ("new", "New"), ("dup", "Duplicates"))
DUP_MARKERS = {fileops.DUP: "=", fileops.PARTIAL: "≈"}
# degrees clockwise -> PIL transpose (PIL's ROTATE_* turn counter-clockwise)
TURNS = {90: Image.Transpose.ROTATE_270, 180: Image.Transpose.ROTATE_180, 270: Image.Transpose.ROTATE_90}
SEEK_STEP_SECONDS = 5
LOG_FILENAME = "console.log"
LOG_MAX_BYTES = 1_000_000
PREVIEW_MAX = 2560          # longest side of a preview sent to the UI
LIBRARY_CACHE_SIZE = 8      # library previews kept in memory (compare mode)

SHORTCUTS = (
    ("Culling", (("1", "Tag as outtake (again: untag)"), ("2", "Tag to delete (again: untag)"),
                 ("R  /  Shift+R", "Rotate the view right / left (the file is not changed)"))),
    ("Moving around", (("↑  /  ↓", "Previous / next file"), ("Home  /  End", "First / last file"),
                       ("D", "Next file already in the library"),
                       ("Ctrl+F", "Search file names (Esc clears)"))),
    ("Videos", (("Space", "Play / pause"), ("←  /  →", f"Back / forward {SEEK_STEP_SECONDS} seconds"),
                ("Enter", "Play in a separate window"))),
    ("Library", (("C", "Compare with library (side by side)"),)),
    ("Window", (("?  /  F1", "Keyboard shortcuts"), ("F12", "Show / hide the console"))),
)


def config_dir() -> str:
    base = os.environ.get("APPDATA") if os.name == "nt" else None
    base = base or os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
    return os.path.join(base, "simple_image_tool")


def format_size(size: Optional[int]) -> str:
    if size is None:
        return ""
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024


def is_video(name: str) -> bool:
    return name.lower().endswith(fileops.VIDEO_EXTENSIONS)


def sync_runner(work: Callable, done: Callable, error: Callable):
    """Runs the work right away (tests, scripts)."""
    try:
        result = work()
    except Exception as e:
        error(e)
        return
    done(result)


# ---------- images ----------

def turn(img: Image.Image, degrees: int) -> Image.Image:
    return img.transpose(TURNS[degrees]) if degrees in TURNS else img


def encode_preview(img: Image.Image, degrees: int = 0, max_side: int = PREVIEW_MAX) -> bytes:
    """A turned, size-limited JPEG of an image for the UI."""
    img = turn(img, degrees)
    if max(img.size) > max_side:
        img = img.copy()
        img.thumbnail((max_side, max_side))
    if img.mode not in ("RGB", "L"):
        img = img.convert("RGB")
    out = io.BytesIO()
    img.save(out, "JPEG", quality=85)   # for the screen: 85 looks the same and is much smaller
    return out.getvalue()


def load_preview(path: str, degrees: int = 0, max_side: int = PREVIEW_MAX) -> Tuple[bytes, Tuple[int, int]]:
    """(JPEG bytes at most max_side on the longest side, original size as shown, i.e. after
    EXIF and the user's turn). Decodes at reduced size where possible (see library.open_scaled)."""
    with Image.open(path) as src:
        img, (w, h) = library.open_scaled(src, max_side)
    shown = (h, w) if degrees % 180 == 90 else (w, h)
    return encode_preview(img, degrees, max_side), shown


# ---------- remembered state ----------

class WorkspaceStore:
    """Remembered workspace folders, most recently opened first."""

    def __init__(self, path: str = ""):
        self.path = path or os.path.join(config_dir(), "workspaces.json")
        self.folders: List[str] = []
        self.error = ""
        self.load()

    def load(self):
        try:
            with open(self.path) as f:
                data = json.load(f)
            self.folders = [p for p in data.get("workspaces", []) if isinstance(p, str)]
        except FileNotFoundError:
            self.folders = []
        except (OSError, ValueError, AttributeError) as e:
            self.error = f"Could not load the workspace list: {e}"
            self.folders = []

    def save(self):
        """Raises OSError."""
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        with open(self.path, "w") as f:
            json.dump({"workspaces": self.folders}, f, indent=2)

    def touch(self, folder: str):
        folder = os.path.normpath(folder)
        if folder in self.folders:
            self.folders.remove(folder)
        self.folders.insert(0, folder)
        self.save()

    def remove(self, folder: str):
        if folder in self.folders:
            self.folders.remove(folder)
            self.save()


THEMES = ("system", "light", "dark")


@dataclass
class WindowState:
    """Window size/position, list width, console height and theme (ui.json)."""
    width: int = 0
    height: int = 0
    left: Optional[int] = None
    top: Optional[int] = None
    maximized: bool = False
    list_width: int = 360
    console_height: int = 180
    theme: str = "system"

    FILENAME = "ui.json"

    @classmethod
    def load(cls, folder: str) -> "WindowState":
        state = cls()
        try:
            with open(os.path.join(folder, cls.FILENAME)) as f:
                data = json.load(f)
        except (OSError, ValueError):
            return state
        if not isinstance(data, dict):
            return state
        for f in dataclasses.fields(cls):
            value = data.get(f.name)
            if f.name in ("left", "top"):
                if isinstance(value, int) and not isinstance(value, bool):
                    setattr(state, f.name, value)
            elif isinstance(value, type(getattr(state, f.name))) and not (
                    isinstance(value, bool) and f.name != "maximized"):
                setattr(state, f.name, value)
        if state.theme not in THEMES:
            state.theme = "system"
        return state

    def save(self, folder: str):
        """Raises OSError."""
        os.makedirs(folder, exist_ok=True)
        with open(os.path.join(folder, self.FILENAME), "w") as f:
            json.dump(asdict(self), f, indent=2)


# ---------- console ----------

@dataclass
class LogEntry:
    time: str
    level: str      # info, warning, error
    message: str


class Console:
    """Messages for the console panel and the status bar, also written to console.log.
    Warnings and errors open the console, unless popup is False (expected situations,
    e.g. the library is away from home): then they only count as unread."""

    def __init__(self, folder: str):
        self.folder = folder
        self.entries: List[LogEntry] = []
        self.visible = False
        self.unread = 0
        self._trim()

    @property
    def path(self) -> str:
        return os.path.join(self.folder, LOG_FILENAME)

    @property
    def last(self) -> Optional[LogEntry]:
        return self.entries[-1] if self.entries else None

    def add(self, message: str, level: str = "info", popup: bool = True):
        entry = LogEntry(time.strftime("%H:%M:%S"), level, message.rstrip())
        self.entries.append(entry)
        try:
            os.makedirs(self.folder, exist_ok=True)
            with open(self.path, "a", encoding="utf-8") as f:
                f.write(f"{time.strftime('%Y-%m-%d')} {entry.time} {level.upper():7} {entry.message}\n")
        except OSError:
            pass  # the log file is a convenience, never a reason to fail
        if level in ("warning", "error") and not self.visible:
            if popup:
                self.show()
            else:
                self.unread += 1

    def show(self):
        self.visible = True
        self.unread = 0

    def hide(self):
        self.visible = False

    def toggle(self):
        self.hide() if self.visible else self.show()

    def clear(self):
        self.entries = []

    def text(self) -> str:
        return "\n".join(f"{e.time} {e.message}" for e in self.entries)

    def _trim(self):
        """Keep the log file small: drop the older half when it grew too big."""
        try:
            if os.path.getsize(self.path) > LOG_MAX_BYTES:
                with open(self.path, "rb") as f:
                    f.seek(-LOG_MAX_BYTES // 2, os.SEEK_END)
                    tail = f.read()
                with open(self.path, "wb") as f:
                    f.write(tail[tail.find(b"\n") + 1:])
        except OSError:
            pass


# ---------- the session ----------

@dataclass
class Compare:
    """What the compare view shows for the selected file."""
    filename: str
    entry: library.LibraryFile
    library_preview: Optional[bytes] = None   # None while loading
    library_video: Optional[str] = None       # path of the library copy of a video
    message: str = ""                         # an error instead of the library file
    info: str = ""


class Session:
    CHECK_TIMEOUT = library.CONNECT_TIMEOUT

    def __init__(self, folder: str = "", runner: Runner = sync_runner,
                 notify: Optional[Callable[..., None]] = None):
        self.config = folder or config_dir()
        self.runner = runner
        self._notify = notify or (lambda *what: None)
        self.workspaces = WorkspaceStore(os.path.join(self.config, "workspaces.json"))
        self.window = WindowState.load(self.config)
        self.console = Console(self.config)

        self.folder = ""
        self.tags: Dict[str, List[str]] = {}
        self.rotations: Dict[str, int] = {}
        self.all_files: List[str] = []
        self.filenames: List[str] = []     # shown: filter and search applied
        self.filter = "all"
        self.search = ""
        self.index = -1                    # selected row in filenames

        self.lib_settings = library.LibrarySettings.load(self.config)
        self.passwords = library.PasswordStore(self.config)
        self.lib_state = library.ConnectionState()
        self.lib_checking = False
        self._recheck = False
        self.matches: Dict[str, Optional[library.LibraryFile]] = {}
        self.statuses: Dict[str, str] = {}
        self.dup_checking = False
        self._check_gen = 0
        self.compare_on = False            # never persisted: OFF at every start
        self.compare: Optional[Compare] = None
        self.lib_cache: "OrderedDict[str, object]" = OrderedDict()
        self.lib_loading = set()
        self.scan_cancel: Optional[threading.Event] = None
        self.scan_text = ""
        self.scan_fraction = 0.0
        if self.workspaces.error:
            self.log(self.workspaces.error, "error")

    def notify(self, *what: str):
        self._notify(*what)

    # -- console --

    def log(self, message: str, level: str = "info", popup: bool = True):
        self.console.add(message, level, popup)
        self.notify("log")

    # -- workspaces --

    def open_workspace(self, folder: str):
        folder = os.path.normpath(folder)
        try:
            self.workspaces.touch(folder)
        except OSError as e:
            self.log(f"Could not save the workspace list: {e}", "error")
        self.folder = folder
        self.tags, error = fileops.load_tags(self.tags_file)
        if error:
            self.log(error, "error")
        self.rotations, error = fileops.load_rotations(self.rotation_file)
        if error:
            self.log(error, "error")
        self._check_gen += 1  # duplicate results belong to the previous folder
        self.matches, self.statuses, self.dup_checking = {}, {}, False
        self.compare = None
        self.filter, self.search = "all", ""
        self.index = -1
        self.load_files()
        if self.filenames:
            self.select(0)
        self.notify("workspace")
        self.run_duplicate_check()

    def close_workspace(self):
        self.folder = ""
        self.all_files, self.filenames, self.index = [], [], -1
        self.compare = None
        self.notify("workspace")

    @property
    def tags_file(self) -> str:
        return os.path.join(self.folder, TAGS_FILENAME)

    @property
    def rotation_file(self) -> str:
        return os.path.join(self.folder, fileops.ROTATION_FILENAME)

    def load_files(self):
        self.all_files = []
        try:
            files = [f for f in os.listdir(self.folder)
                     if f.lower().endswith(fileops.MEDIA_EXTENSIONS)
                     and os.path.isfile(os.path.join(self.folder, f))]
        except OSError as e:
            self.log(f"Could not load images: {e}", "error")
            files = []
        files.sort(key=str.casefold)
        if self.folder and not files:
            self.log("No supported image or video files found.", "warning", popup=False)
        self.all_files = files
        if self.matches:  # e.g. after moving files: the others keep their result
            self.statuses = fileops.unit_statuses(files, self.matches)
        self.filenames = self._visible_files()

    # -- list: filter, search, selection --

    def _visible_files(self) -> List[str]:
        mode = self.filter if self.statuses else "all"
        files = self.all_files
        if mode == "dup":
            files = [f for f in files if self.statuses.get(f) == fileops.DUP]
        elif mode == "new":  # a partly known unit still holds something new
            files = [f for f in files if self.statuses.get(f) != fileops.DUP]
        needle = self.search.strip().casefold()
        if needle:
            files = [f for f in files if needle in f.casefold()]
        return list(files)

    def set_filter(self, mode: str):
        self.filter = mode
        self._refilter()

    def set_search(self, text: str):
        self.search = text
        self._refilter()

    def _refilter(self):
        """Apply filter and search; the selected file stays selected if it is still shown."""
        keep = self.selected
        self.filenames = self._visible_files()
        self.index = -1
        if keep in self.filenames:
            self.index = self.filenames.index(keep)
            self.notify("list")
        elif self.filenames:
            self.notify("list")
            self.select(0)
        else:
            self.compare = None
            self.notify("list", "selection")

    @property
    def selected(self) -> Optional[str]:
        return self.filenames[self.index] if 0 <= self.index < len(self.filenames) else None

    def select(self, index: int, previous: Optional[int] = None):
        """Select a row. RAW files have no preview: they are skipped in the direction of
        travel (from `previous`, default: the current row)."""
        if not self.filenames or not 0 <= index < len(self.filenames):
            return
        previous = self.index if previous is None else previous
        target = fileops.viewable_index(self.filenames, index, previous)
        if target < 0 or target == self.index:
            if target < 0:
                self.index = -1
                self.compare = None
                self.notify("selection")
            return
        self.index = target
        self._update_compare()
        self.notify("selection")

    def move(self, step: int):
        if not self.filenames:
            return
        start = self.index if self.index >= 0 else (-1 if step > 0 else len(self.filenames))
        self.select(max(0, min(len(self.filenames) - 1, start + step)))

    def first(self):
        self.select(0, previous=-1)

    def last(self):
        self.select(len(self.filenames) - 1, previous=len(self.filenames))

    # -- tags --

    def toggle_tag(self, tag: str):
        """Tag/untag the selected file with its JPG/RAW sister files; a move tag replaces
        the other one (a file can only go to one folder)."""
        name = self.selected
        if name is None:
            return
        others = [t for t in fileops.TAG_FOLDERS if t != tag]
        fileops.toggle_tag(self.tags, self.filenames, name, tag, replaces=others)
        self.save_tags()
        self.notify("list")

    def save_tags(self):
        try:
            fileops.save_tags(self.tags_file, self.tags)
        except OSError as e:
            self.log(f"Could not save tags: {e}", "error")

    def chip(self, name: str) -> str:
        """The move tag shown as a chip ("" = none)."""
        return next((t for t in self.tags.get(name, []) if t in TAG_LABELS), "")

    def counts(self) -> Dict[str, int]:
        return {"files": len(self.all_files), "shown": len(self.filenames),
                "outtakes": len(fileops.tagged_files(self.tags, TAG_OUTTAKE)),
                "deletes": len(fileops.tagged_files(self.tags, TAG_DELETE))}

    # -- rotation --

    def rotate(self, degrees: int):
        name = self.selected
        if name is None:
            return
        if fileops.is_raw(name) or is_video(name):
            self.log("Rotating works for images only.", "warning", popup=False)
            return
        fileops.rotate(self.rotations, name, degrees)
        try:
            fileops.save_rotations(self.rotation_file, self.rotations)
        except OSError as e:
            self.log(f"Could not save the rotation: {e}", "error")
        self.notify("selection")

    # -- details of the selected file --

    def compare_captions(self, name: str, entry: "library.LibraryFile", resolution: str = "",
                         taken: str = "") -> Tuple[str, str]:
        """The captions of the two compare panes: full path, then size · resolution · date.
        The library path is put together from the settings: the share is not touched."""
        try:
            size = format_size(os.path.getsize(os.path.join(self.folder, name)))
        except OSError:
            size = ""
        own = os.path.join(self.folder, name) + "\n" + "   ·   ".join(p for p in (size, resolution, taken) if p)
        lib_path = os.path.join(self.lib_settings.path, *entry.path.split("/"))
        lib = lib_path + "\n" + "   ·   ".join(
            p for p in (format_size(entry.size), entry.resolution, entry.taken) if p)
        return own, lib

    def file_line(self, name: str, resolution: str = "") -> str:
        try:
            size = format_size(os.path.getsize(os.path.join(self.folder, name)))
        except OSError:
            size = ""
        return "   ·   ".join(p for p in (name, size, resolution) if p)

    def duplicate_text(self, name: str) -> str:
        """What the index says about the file (no library file is opened for this)."""
        if not self.statuses:
            return "Duplicate check running…" if self.dup_checking else ""
        entry = self.matches.get(name)
        unit = fileops.file_units(self.all_files).get(os.path.splitext(name)[0], [name])
        if entry is not None:
            text = f"Already in library: identical (hash) – {entry.path}"
            missing = [m for m in unit if self.matches.get(m) is None]
            if missing:
                text += f"\nNot in library: {', '.join(missing)}"
            return text
        if self.statuses.get(name) == fileops.PARTIAL:
            found = [m for m in unit if self.matches.get(m) is not None]
            return f"Not in library (but {', '.join(found)} of this pair is)"
        return "New: not in library"

    def rotation_text(self, name: str) -> str:
        angle = self.rotations.get(name, 0)
        return f"rotated {angle}° (view only, R / Shift+R)" if angle else ""

    # -- moving --

    def move_files(self):
        self._move_tagged("Move files", list(fileops.TAG_FOLDERS))

    def move_outtakes(self):
        self._move_tagged("Move to OUTTAKES", [TAG_OUTTAKE])

    def _need_folder(self) -> bool:
        if not self.folder:
            self.log("Please open a folder first.", "warning", popup=False)
        return bool(self.folder)

    def _move_tagged(self, action: str, tag_list: List[str]):
        if not self._need_folder():
            return
        pending = [t for t in tag_list if fileops.tagged_files(self.tags, t)]
        if not pending:
            self.log(f"{action}: no files are currently tagged as {' or '.join(tag_list)}.")
            return
        self.notify("release")  # the view stops a playing video
        try:
            for tag in pending:
                target_dir = fileops.TAG_FOLDERS[tag]
                step = f"Move to {target_dir}"
                try:
                    report = fileops.move_tagged(self.folder, self.tags, tag)
                except OSError as e:
                    self.log(f"{step} failed: {e}", "error")
                    continue
                self.log(f"{step}: {len(report.moved)} file(s) moved and verified (SHA-1).")
                self._log_move_problems(step, report, target_dir)
                error = fileops.carry_rotations(self.rotations, report.moved,
                                                os.path.join(self.folder, target_dir))
                if error:
                    self.log(f"{step}: rotations not carried over: {error}", "warning")
                if report.failed:
                    self.log(f"{len(report.failed)} file(s) stay tagged as {tag}, "
                             f"fix the problem and run again.", "warning")
        finally:
            self.save_tags()
            try:
                fileops.save_rotations(self.rotation_file, self.rotations)
            except OSError as e:
                self.log(f"Could not save the rotations: {e}", "error")
            self._reload()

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

    def _reload(self):
        keep = self.selected
        self.load_files()
        self.index = -1
        self.compare = None
        if keep in self.filenames:
            self.select(self.filenames.index(keep), previous=-1)
        elif self.filenames:
            self.select(0, previous=-1)
        self.notify("list", "selection")

    def raw_files(self) -> List[str]:
        """NEF files for "Move RAW files" (the view asks before moving)."""
        if not self._need_folder():
            return []
        try:
            files = fileops.raw_files(self.folder)
        except OSError as e:
            self.log(f"Could not scan folder: {e}", "error")
            return []
        if not files:
            self.log("Move RAW: no NEF files found in this folder.")
        return files

    def move_raw(self, nef_files: List[str]):
        raw_dir = os.path.join(self.folder, fileops.RAW_DIRNAME)
        self.notify("release")
        try:
            report = fileops.move_raw_files(self.folder, nef_files)
        except OSError as e:
            self.log(f"Move RAW failed: {e}", "error")
            return
        finally:
            self._reload()
        self.log(f"Move RAW: moved {len(report.moved)} NEF file(s) to {raw_dir}.")
        self._log_move_problems("Move RAW", report, fileops.RAW_DIRNAME)

    def remove_all_tags(self):
        count = len(self.tags)
        self.tags = {}
        self.save_tags()
        self.log(f"Remove all tags: removed tags from {count} file(s).")
        self.notify("list")

    # -- library: connection, duplicate check, scan --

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
        password, timeout = self._password(settings), self.CHECK_TIMEOUT
        self.notify("library")
        self.runner(lambda: library.check_connections(settings, password, timeout, probe_db),
                    self._library_checked,
                    lambda e: self._library_checked(library.ConnectionState(db_message=str(e))))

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
                self.log(f"Database not reachable: {state.db_message} – duplicate check is off.",
                         "warning", popup=False)
        if self.compare_on and not state.library:
            self.library_lost()
        if self.lib_settings.configured and state.database:
            if self.folder and not self.dup_checking:
                self.run_duplicate_check()
        else:
            self.duplicate_check_off()
        self.notify("library")

    def duplicate_check_off(self):
        """Forget duplicate results: the list looks exactly like without a library."""
        self._check_gen += 1
        self.dup_checking = False
        self.compare_on = False
        self.compare = None
        if self.statuses or self.matches:
            self.matches, self.statuses = {}, {}
            self.filter = "all"
            if self.folder:
                self._refilter()
        self.notify("library", "selection")

    def run_duplicate_check(self):
        """Classify the open workspace NEW / DUPLICATE from the index (background)."""
        if not (self.lib_settings.configured and self.lib_state.database and self.folder and self.all_files):
            return
        self._check_gen += 1
        gen, folder, names = self._check_gen, self.folder, list(self.all_files)
        settings = dataclasses.replace(self.lib_settings)
        password = self._password(settings)
        self.dup_checking = True

        def work():
            with settings.open_store(password) as store:
                return library.classify_workspace(folder, names, store)
        self.notify("library")
        self.runner(work, lambda matches: self._duplicate_check_done(gen, matches),
                    lambda error: self._duplicate_check_failed(gen, error))

    def _duplicate_check_done(self, gen: int, matches):
        if gen != self._check_gen:
            return  # another folder was opened meanwhile
        self.dup_checking = False
        self.matches = matches
        self.statuses = fileops.unit_statuses(self.all_files, matches)
        found = sum(1 for m in matches.values() if m is not None)
        self.log(f"Duplicate check: {found} of {len(matches)} files already in library.")
        self._refilter()
        self._update_compare()
        self.notify("library", "list", "selection")

    def _duplicate_check_failed(self, gen: int, error: Exception):
        if gen != self._check_gen:
            return
        self.dup_checking = False
        self.lib_state.database = False
        self.lib_state.db_message = str(error)
        self.log(f"Duplicate check off: {error}", "warning", popup=False)
        self.duplicate_check_off()

    def start_scan(self, full: bool = False):
        """Index the library in the background: incremental, or (full) forgetting the old index."""
        if self.scan_cancel is not None:
            return
        cancel = threading.Event()
        self.scan_cancel = cancel
        settings = dataclasses.replace(self.lib_settings)
        password = self._password(settings)
        last = [0.0]

        def progress(done, total, message):
            now = time.monotonic()
            if now - last[0] > 0.1 or (total and done == total):
                last[0] = now
                self.runner(lambda: None, lambda _: self._scan_progress(done, total, message), lambda e: None)

        def work():
            with settings.open_store(password) as store:
                return library.scan_library(settings.path, store, cancel, progress, full=full)
        self.scan_text, self.scan_fraction = "Scanning library…", 0.0
        self.log(f"Library scan started ({'full' if full else 'new and changed files'}): {settings.path}")
        self.notify("library")
        self.runner(work, self._scan_done, self._scan_failed)

    def cancel_scan(self):
        if self.scan_cancel is not None:
            self.scan_cancel.set()
            self.scan_text = "Cancelling scan…"
            self.notify("library")

    def _scan_progress(self, done: int, total: int, message: str):
        if self.scan_cancel is None:
            return
        if total:
            self.scan_text, self.scan_fraction = f"Scanning library: {done} / {total}", done / total
        else:
            self.scan_text = message
        self.notify("library")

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

    def apply_library_settings(self, new: library.LibrarySettings, password: str = "") -> bool:
        """Save changed database settings (and a newly entered password); False on error."""
        old = self.lib_settings
        keys = ("backend", "sqlite_path", "pg_host", "pg_port", "pg_db", "pg_user")
        changed = any(getattr(new, k) != getattr(old, k) for k in keys) or bool(password)
        if password:
            try:
                self.passwords.set(new.pg_user, new.pg_host, password)
            except OSError as e:
                self.log(f"Could not store the password: {e}", "error")
                return False
        if changed:
            self.lib_settings = new
            self.save_library_settings()
            self.duplicate_check_off()
            self.lib_state = library.ConnectionState(library=self.lib_state.library)
            self.check_library(force_db=True)
        return True

    def change_library_path(self, path: str):
        """Use another library folder: forget the index and build it again."""
        self.lib_settings.path = os.path.normpath(path)
        self.save_library_settings()
        self.lib_state.library = None
        self.start_scan(full=True)
        self.check_library(force_db=True)

    def save_library_settings(self):
        try:
            self.lib_settings.save()
        except OSError as e:
            self.log(f"Could not save the library settings: {e}", "error")

    def library_status(self) -> Tuple[str, bool]:
        """(short text for the status bar, whether something is wrong)."""
        s, st = self.lib_settings, self.lib_state
        if not s.configured:
            return "No library set", False
        if self.lib_checking and (st.library is None or not st.database):
            return "Library: checking…", False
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
        return "  ·  ".join(parts), not (st.library and st.database)

    def library_details(self) -> str:
        s, st = self.lib_settings, self.lib_state
        if not s.configured:
            return "No library folder set: Settings → Library…"
        lib = "reachable" if st.library else "checking…" if self.lib_checking else "not reachable"
        db = (f"connected, {st.count} files indexed" if st.database
              else "checking…" if self.lib_checking else f"not reachable {st.db_message}".strip())
        dup = "running…" if self.dup_checking else "on" if self.statuses else "off"
        return f"Library: {s.path} ({lib})\nDatabase: {s.database_label()} ({db})\nDuplicate check: {dup}"

    # -- duplicates --

    def next_duplicate(self):
        """Jump to the next file that is (partly) in the library, wrapping around."""
        if not self.statuses:
            self.log("Duplicate check is off: no library flags to jump to.", "warning", popup=False)
            return
        count = len(self.filenames)
        order = [(self.index + step) % count for step in range(1, count + 1)]
        known = [i for i in order if self.statuses.get(self.filenames[i]) in DUP_MARKERS]
        viewable = [i for i in known if not fileops.is_raw(self.filenames[i])]
        target = (viewable or known or [None])[0]
        if target is None:
            self.log("No files of this list are in the library.")
            return
        self.select(target, previous=-1)

    def tag_duplicates_for_delete(self):
        if not self._need_folder():
            return
        if not self.statuses:
            self.log("Duplicate check is off: nothing to tag.", "warning", popup=False)
            return
        dups = [f for f in self.all_files if self.statuses.get(f) == fileops.DUP]
        partial = [f for f in self.all_files if self.statuses.get(f) == fileops.PARTIAL]
        added = fileops.set_tag(self.tags, dups, TAG_DELETE, replaces=[TAG_OUTTAKE])
        self.save_tags()
        self.notify("list")
        self.log(f"Tagged {len(added)} file(s) already in the library as delete "
                 f"({len(dups)} in total). “Move tagged files” moves them to DELETE.")
        if partial:
            self.log(f"{len(partial)} file(s) are only partly in the library and were not tagged: "
                     f"{', '.join(partial)}", "warning")

    # -- compare mode --

    def compare_unavailable_reason(self) -> str:
        if not self.lib_settings.configured:
            return "no library set (Settings → Library…)"
        if self.lib_checking and self.lib_state.library is None:
            return "checking the library…"
        if not self.lib_state.library:
            return "library not reachable"
        if not self.lib_state.database:
            return "duplicate check off (database not reachable)"
        return ""

    def toggle_compare(self):
        reason = self.compare_unavailable_reason()
        if not self.compare_on and reason:
            self.log(f"Compare mode is not available: {reason}.", "warning", popup=False)
            self.notify("library")
            return
        self.compare_on = not self.compare_on
        self._update_compare()
        self.notify("library", "selection")

    def library_lost(self):
        """The library cannot be reached (any more): compare mode switches off."""
        self.lib_state.library = False
        if self.compare_on:
            self.compare_on = False
            self.compare = None
            self.log("Library not reachable any more – compare mode switched off.", "warning")
            self.notify("selection")
        self.notify("library")

    def watch_library(self):
        """Called every half minute: while compare mode is on, notice when the share goes away."""
        if self.compare_on and not self.lib_checking:
            path, timeout = self.lib_settings.path, self.CHECK_TIMEOUT
            self.runner(lambda: library.path_reachable(path, timeout),
                        lambda ok: None if ok else self.library_lost(), lambda e: None)

    def _update_compare(self):
        """Prepare the compare view of the selected file (the library side loads lazily)."""
        name = self.selected
        entry = self.matches.get(name) if name else None
        if not (self.compare_on and entry is not None):
            self.compare = None
            return
        if self.compare is not None and self.compare.filename == name:
            return
        self.compare = Compare(name, entry)
        if is_video(name):
            self.compare.info = "Identical (hash, from the index) – opening the library file…"
            root = self.lib_settings.path
            self.runner(lambda: library.library_file_path(root, entry),
                        lambda result: self._library_video_ready(entry, result),
                        lambda error: self._library_video_ready(entry, error))
            return
        cached = self.lib_cache.get(entry.path)
        if cached is None:
            self.compare.info = "Identical (hash, from the index) – loading the library file…"
            self._request_library_image(entry)
        else:
            self.lib_cache.move_to_end(entry.path)
            self._show_library_result(cached)
            self._preload_next(name)

    def _request_library_image(self, entry: library.LibraryFile):
        key = entry.path
        if key in self.lib_cache or key in self.lib_loading:
            return
        self.lib_loading.add(key)
        root = self.lib_settings.path
        self.runner(lambda: library.load_library_image(root, entry),
                    lambda result: self._library_image_done(entry, result),
                    lambda error: self._library_image_done(entry, error))

    def _library_image_done(self, entry: library.LibraryFile, result):
        self.lib_loading.discard(entry.path)
        if isinstance(result, library.LibraryUnreachable):
            self.library_lost()
            return
        self.lib_cache[entry.path] = result
        while len(self.lib_cache) > LIBRARY_CACHE_SIZE:
            self.lib_cache.popitem(last=False)
        c = self.compare
        if self.compare_on and c is not None and c.entry.path == entry.path:
            self._show_library_result(result)
            self._preload_next(c.filename)
            self.notify("compare")

    def _show_library_result(self, result):
        c = self.compare
        if isinstance(result, Exception):
            c.message = f"{result}\n\nRun Settings → Library… → Rescan."
            c.info = "The library file could not be shown."
            return
        img, unchanged = result
        # identical content: the library copy needs the same turn as the workspace file
        c.library_preview = encode_preview(img, self.rotations.get(c.filename, 0))
        c.info = "Identical (hash)" if unchanged else (
            "The library file changed since the last scan (hash differs) – run Settings → Library… → Rescan.")

    def _preload_next(self, name: str):
        """Load the next duplicate's library image ahead of time (only that one)."""
        if name not in self.filenames:
            return
        for other in self.filenames[self.filenames.index(name) + 1:]:
            entry = self.matches.get(other)
            if entry is not None and not fileops.is_raw(other) and not is_video(other):
                self._request_library_image(entry)
                return

    def _library_video_ready(self, entry: library.LibraryFile, result):
        c = self.compare
        if not (self.compare_on and c is not None and c.entry.path == entry.path):
            return  # the selection moved on meanwhile
        if isinstance(result, library.LibraryUnreachable):
            self.library_lost()
            return
        if isinstance(result, Exception):
            c.message = f"{result}\n\nRun Settings → Library… → Rescan."
            c.info = "The library file could not be shown."
        else:
            path, same_size = result
            c.library_video = path
            c.info = ("Identical (hash, from the index) – library copy muted" if same_size else
                      "The library file changed since the last scan (size differs) – "
                      "run Settings → Library… → Rescan.")
        self.notify("compare")

    # -- leaving --

    def save_window(self):
        try:
            self.window.save(self.config)
        except OSError:
            pass

    def shutdown(self):
        if self.scan_cancel is not None:
            self.scan_cancel.set()  # progress up to the last batch is already saved
        self.save_window()
