"""Image library index and folder analysis, kept free of any UI code so it can be tested.

The library (the "source of truth") is indexed once into a local sqlite file: size and hash of
every media file. Comparing a folder with the library only needs this index, so no library image
is read again and a network share is not touched.
"""
import json
import os
import re
import sqlite3
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Set, Tuple

import fileops

IMAGE_EXTENSIONS = ('.png', '.jpg', '.jpeg', '.gif', '.bmp', '.webp', '.nef')
VIDEO_EXTENSIONS = ('.mp4', '.mov', '.m4v', '.avi', '.mkv', '.webm', '.mts', '.m2ts',
                    '.mpg', '.mpeg', '.wmv', '.3gp')
MEDIA_EXTENSIONS = IMAGE_EXTENSIONS + VIDEO_EXTENSIONS
# folders the tool creates itself: not counted as "subfolders" when a folder is checked for mixed content
TOOL_DIRS = (fileops.OUTTAKES_DIRNAME, fileops.DELETE_DIRNAME, fileops.RAW_DIRNAME)
ROOT_LABEL = "(this folder)"

# folder or file name parts that mark a backup copy: of two identical new files the one that does
# not look like a backup is kept as "new", the other one is the "extra copy"
BACKUP_WORDS = {"backup", "bak", "copy", "kopie", "sicherung", "sicherheitskopie", "duplicate", "dup", "old", "alt"}

def config_dir() -> str:
    """Config folder shared with the main app (settings, library index, reports)."""
    base = os.environ.get("APPDATA") if os.name == "nt" else None
    base = base or os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
    return os.path.join(base, "simple_image_tool")


Progress = Callable[[int, int], None]
Cancel = Callable[[], bool]


class Cancelled(Exception):
    pass


def iter_media(folder: str, skip_dirs=(fileops.DELETE_DIRNAME,)) -> List[str]:
    """All media files below a folder (recursive), sorted; hidden folders and skip_dirs are left out."""
    found = []
    for root, dirs, files in os.walk(folder):
        dirs[:] = sorted(d for d in dirs if d not in skip_dirs and not d.startswith('.'))
        for name in sorted(files):
            if name.lower().endswith(MEDIA_EXTENSIONS):
                found.append(os.path.join(root, name))
    return found


def keep_rank(rel_path: str) -> Tuple[bool, int, str]:
    """Sort key deciding which of several identical files counts as the original:
    not named like a backup, then the shallowest path, then alphabetical."""
    parts = rel_path.split(os.sep)
    tokens = set()
    for part in parts:
        tokens.update(re.split(r"[^0-9a-zA-Z]+", part.lower()))
    return (bool(tokens & BACKUP_WORDS), len(parts), rel_path.lower())


def find_mixed_folders(folder: str) -> List[str]:
    """Folders that hold media files and also subfolders (relative paths, '.' = the folder itself).
    The tool's own OUTTAKES / DELETE / RAW folders do not count as subfolders."""
    mixed = []
    for root, dirs, files in os.walk(folder):
        dirs[:] = sorted(d for d in dirs if not d.startswith('.') and d != fileops.DELETE_DIRNAME)
        has_media = any(f.lower().endswith(MEDIA_EXTENSIONS) for f in files)
        has_subfolders = any(d not in TOOL_DIRS for d in dirs)
        if has_media and has_subfolders:
            mixed.append(os.path.relpath(root, folder))
    return mixed


# ---------- settings ----------

class Settings:
    """Small json file with the library folder."""

    def __init__(self, path: str):
        self.path = path
        self.library_path = ""
        self.load()

    def load(self):
        try:
            with open(self.path, 'r') as f:
                self.library_path = str(json.load(f).get("library_path", ""))
        except (OSError, ValueError, AttributeError):
            self.library_path = ""

    def save(self):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        with open(self.path, 'w') as f:
            json.dump({"library_path": self.library_path}, f, indent=2)


# ---------- library index ----------

@dataclass
class ScanResult:
    total: int = 0
    added: int = 0
    updated: int = 0
    removed: int = 0
    unreadable: List[str] = field(default_factory=list)


class LibraryIndex:
    """sqlite index of the library: path, size, mtime and hash of every media file."""

    def __init__(self, db_path: str):
        self.db_path = db_path

    def _connect(self) -> sqlite3.Connection:
        folder = os.path.dirname(self.db_path)
        if folder:
            os.makedirs(folder, exist_ok=True)
        db = sqlite3.connect(self.db_path)
        db.execute("CREATE TABLE IF NOT EXISTS files (path TEXT PRIMARY KEY, size INTEGER, "
                   "mtime REAL, hash TEXT)")
        db.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)")
        return db

    def info(self) -> Dict[str, object]:
        with self._connect() as db:
            files = db.execute("SELECT COUNT(*) FROM files").fetchone()[0]
            meta = dict(db.execute("SELECT key, value FROM meta").fetchall())
        return {"files": files, "library_path": meta.get("library_path", ""),
                "last_scan": float(meta.get("last_scan", 0) or 0)}

    def snapshot(self) -> Set[Tuple[int, str]]:
        """All (size, hash) pairs of the library."""
        with self._connect() as db:
            return set(db.execute("SELECT size, hash FROM files").fetchall())

    def scan(self, library_folder: str, progress: Optional[Progress] = None,
             cancel: Optional[Cancel] = None) -> ScanResult:
        """Index a library folder. Only new or changed files (size / mtime) are hashed; files that
        are gone are removed. A different library folder than last time starts from scratch."""
        library_folder = os.path.normpath(library_folder)
        result = ScanResult()
        paths = iter_media(library_folder, skip_dirs=())
        result.total = len(paths)
        with self._connect() as db:
            known = {p: (size, mtime) for p, size, mtime in db.execute("SELECT path, size, mtime FROM files")}
            previous = db.execute("SELECT value FROM meta WHERE key='library_path'").fetchone()
            if previous and os.path.normpath(previous[0]) != library_folder:
                db.execute("DELETE FROM files")
                known = {}
            seen = set()
            for i, path in enumerate(paths):
                if cancel and cancel():
                    db.commit()
                    raise Cancelled()
                if progress:
                    progress(i, len(paths))
                try:
                    st = os.stat(path)
                except OSError:
                    result.unreadable.append(path)
                    continue
                seen.add(path)
                if known.get(path) == (st.st_size, st.st_mtime):
                    continue
                digest = fileops.file_hash(path)
                if not digest:
                    result.unreadable.append(path)
                    seen.discard(path)
                    continue
                db.execute("INSERT OR REPLACE INTO files VALUES (?, ?, ?, ?)",
                           (path, st.st_size, st.st_mtime, digest))
                if path in known:
                    result.updated += 1
                else:
                    result.added += 1
                if i % 200 == 199:
                    db.commit()  # an interrupted scan continues instead of starting over
            for path in set(known) - seen:
                db.execute("DELETE FROM files WHERE path=?", (path,))
                result.removed += 1
            db.execute("INSERT OR REPLACE INTO meta VALUES ('library_path', ?)", (library_folder,))
            db.execute("INSERT OR REPLACE INTO meta VALUES ('last_scan', ?)", (str(time.time()),))
            db.commit()
        if progress:
            progress(len(paths), len(paths))
        return result


# ---------- folder analysis ----------

@dataclass
class DuplicateGroup:
    size: int
    paths: List[str]  # relative to the analysed folder

    @property
    def extra_copies(self) -> int:
        return len(self.paths) - 1


@dataclass
class FileEntry:
    path: str      # relative to the analysed folder
    size: int
    status: str    # "new", "copy" (extra copy inside the folder) or "lib" (already in the library)


@dataclass
class SubfolderStat:
    name: str
    files: int = 0
    new: int = 0
    in_library: int = 0
    copies: int = 0
    size: int = 0


@dataclass
class FolderReport:
    folder: str
    library_path: str = ""
    library_files: int = 0
    in_library: int = 0
    in_library_bytes: int = 0
    new: int = 0
    new_bytes: int = 0
    copies: int = 0           # not in the library, identical to another file of the folder
    copies_bytes: int = 0
    groups: List[DuplicateGroup] = field(default_factory=list)  # identical files inside the folder
    unreadable: List[str] = field(default_factory=list)
    mixed_folders: List[str] = field(default_factory=list)
    subfolders: List[SubfolderStat] = field(default_factory=list)
    files: List[FileEntry] = field(default_factory=list)   # every counted file, for the treemap
    first_time: float = 0.0
    last_time: float = 0.0

    @property
    def total(self) -> int:
        return self.in_library + self.new + self.copies

    @property
    def total_bytes(self) -> int:
        return self.in_library_bytes + self.new_bytes + self.copies_bytes

    @property
    def extra_copies(self) -> int:
        """Redundant copies inside the folder (also those that are in the library)."""
        return sum(g.extra_copies for g in self.groups)

    @property
    def wasted_bytes(self) -> int:
        return sum(g.extra_copies * g.size for g in self.groups)

    def percent(self, count: int) -> float:
        return 100.0 * count / self.total if self.total else 0.0

    @property
    def verdict(self) -> str:
        if self.total == 0:
            return "No media files found in this folder"
        share = self.in_library / self.total
        if self.in_library == self.total:
            return "Already in the library: every file exists there"
        if self.in_library == 0:
            return "Completely new: nothing of it is in the library yet"
        if share >= 0.75:
            return f"Mostly in the library: {share * 100:.0f} % of the files exist there"
        if share >= 0.25:
            return f"Partly in the library: {share * 100:.0f} % of the files exist there"
        return f"Mostly new: {100 - share * 100:.0f} % of the files are not in the library yet"


def analyze_folder(folder: str, library: Set[Tuple[int, str]], library_path: str = "",
                   progress: Optional[Progress] = None, cancel: Optional[Cancel] = None) -> FolderReport:
    """Compare a folder with the library index. Reads only the files of `folder` and moves nothing.

    Every readable file is counted once: already in the library / new / extra copy of a file of the
    same folder. A hash is only computed where it can matter: the size exists in the library or
    another file of the folder has the same size."""
    folder = os.path.normpath(folder)
    report = FolderReport(folder=folder, library_path=library_path, library_files=len(library))
    paths = iter_media(folder)
    sizes: Dict[str, int] = {}
    mtimes: List[float] = []
    for p in paths:
        try:
            st = os.stat(p)
        except OSError:
            report.unreadable.append(os.path.relpath(p, folder))
            continue
        sizes[p] = st.st_size
        mtimes.append(st.st_mtime)
    if mtimes:
        report.first_time, report.last_time = min(mtimes), max(mtimes)
    library_sizes = {size for size, _ in library}
    size_count = Counter(sizes.values())

    hashes: Dict[str, str] = {}
    todo = [p for p in sizes if sizes[p] in library_sizes or size_count[sizes[p]] > 1]
    for i, p in enumerate(todo):
        if cancel and cancel():
            raise Cancelled()
        if progress:
            progress(i, len(todo))
        digest = fileops.file_hash(p)
        if digest:
            hashes[p] = digest
        else:
            report.unreadable.append(os.path.relpath(p, folder))
            sizes.pop(p)
    if progress:
        progress(len(todo), len(todo))

    # identical files inside the folder (independent of the library)
    by_content: Dict[Tuple[int, str], List[str]] = defaultdict(list)
    for p, digest in hashes.items():
        by_content[(sizes[p], digest)].append(p)
    report.groups = sorted(
        (DuplicateGroup(size, sorted(os.path.relpath(p, folder) for p in group))
         for (size, _), group in by_content.items() if len(group) > 1),
        key=lambda g: (-g.extra_copies * g.size, g.paths[0]))

    stats: Dict[str, SubfolderStat] = {}
    seen_content = set()
    for p in sorted(sizes, key=lambda q: keep_rank(os.path.relpath(q, folder))):
        rel = os.path.relpath(p, folder)
        top = rel.split(os.sep)[0] if os.sep in rel else ROOT_LABEL
        stat = stats.setdefault(top, SubfolderStat(top))
        size = sizes[p]
        key = (size, hashes.get(p, ""))
        stat.files += 1
        stat.size += size
        if key in library and p in hashes:
            report.files.append(FileEntry(rel, size, "lib"))
            report.in_library += 1
            report.in_library_bytes += size
            stat.in_library += 1
        elif p in hashes and key in seen_content:
            report.files.append(FileEntry(rel, size, "copy"))
            report.copies += 1
            report.copies_bytes += size
            stat.copies += 1
        else:
            report.files.append(FileEntry(rel, size, "new"))
            report.new += 1
            report.new_bytes += size
            stat.new += 1
            if p in hashes:
                seen_content.add(key)
    report.subfolders = sorted(stats.values(), key=lambda s: (s.name != ROOT_LABEL, s.name.lower()))
    report.mixed_folders = find_mixed_folders(folder)
    return report
