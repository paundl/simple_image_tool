"""The library: one central folder that holds every image (the source of truth).

Its files are indexed (path, size, mtime, hash, resolution, date) in a database that is
never stored on the library itself, so "is this file already in the library?" is answered
from the index alone, without touching the (possibly slow, network) library share.

The index lives in one of two interchangeable backends with the same schema:
SQLite (a local file, default) or PostgreSQL (a server shared by several computers).
No UI code here: the app runs these functions in background threads.
"""
import hashlib
import io
import json
import os
import sqlite3
import stat
import threading
import time
from dataclasses import asdict, dataclass, field
from typing import Callable, Dict, Iterable, List, Optional, Tuple

from PIL import Image, ImageOps

import fileops

BACKEND_SQLITE = "sqlite"
BACKEND_POSTGRES = "postgres"
CONNECT_TIMEOUT = 3          # seconds, for reachability checks and database connects
SCAN_BATCH = 50              # files per commit while scanning: an interrupted scan resumes here
KEYRING_SERVICE = "simple_image_tool"


class StoreError(Exception):
    """The index database cannot be used (not reachable, wrong password, driver missing...)."""


def _one_line(error) -> str:
    """Driver messages can span several indented lines; the UI shows one."""
    return " ".join(str(error).split())


class LibraryFileError(Exception):
    """A single library file cannot be loaded."""


class LibraryUnreachable(LibraryFileError):
    """The library folder itself cannot be reached."""


@dataclass
class LibraryFile:
    path: str                 # relative to the library folder, "/" separators
    size: int
    mtime: float
    hash: str
    width: Optional[int] = None
    height: Optional[int] = None
    taken: str = ""           # capture date from EXIF ("2026-07-14 10:31"), "" if unknown

    @property
    def resolution(self) -> str:
        return f"{self.width}x{self.height}" if self.width and self.height else ""


# ---------- index database ----------

COLUMNS = ("path", "size", "mtime", "hash", "width", "height", "taken")
SCHEMA = (
    "CREATE TABLE IF NOT EXISTS library_files ("
    " path TEXT PRIMARY KEY, size BIGINT NOT NULL, mtime DOUBLE PRECISION NOT NULL,"
    " hash TEXT NOT NULL, width INTEGER, height INTEGER, taken TEXT)",
    "CREATE INDEX IF NOT EXISTS library_files_size ON library_files (size)",
    "CREATE TABLE IF NOT EXISTS library_meta (key TEXT PRIMARY KEY, value TEXT)",
)


class IndexStore:
    """The index, the same for both backends. SQL is written with "?" placeholders;
    a backend with another parameter style overrides `placeholder`.
    A store belongs to the thread that opened it."""
    placeholder = "?"
    errors: Tuple[type, ...] = (sqlite3.Error,)

    def __init__(self, conn, description: str):
        self.conn = conn
        self.description = description
        self._run(lambda: [self._execute(sql) for sql in SCHEMA])
        self.commit()

    # -- plumbing --

    def _sql(self, sql: str) -> str:
        return sql if self.placeholder == "?" else sql.replace("?", self.placeholder)

    def _execute(self, sql: str, params: Iterable = ()):
        cur = self.conn.cursor()
        cur.execute(self._sql(sql), tuple(params))
        return cur

    def _run(self, fn):
        """Run a database call, turning driver errors into StoreError."""
        try:
            return fn()
        except self.errors as e:
            try:
                self.conn.rollback()
            except self.errors:
                pass
            raise StoreError(f"{self.description}: {_one_line(e)}") from e

    def commit(self):
        self._run(self.conn.commit)

    def close(self):
        try:
            self.conn.close()
        except self.errors:
            pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    # -- meta --

    def get_meta(self, key: str, default: str = "") -> str:
        row = self._run(lambda: self._execute(
            "SELECT value FROM library_meta WHERE key = ?", (key,)).fetchone())
        return row[0] if row else default

    def set_meta(self, key: str, value: str):
        self._run(lambda: self._execute(
            "INSERT INTO library_meta (key, value) VALUES (?, ?) "
            "ON CONFLICT (key) DO UPDATE SET value = excluded.value", (key, value)))

    # -- files --

    def count(self) -> int:
        return self._run(lambda: self._execute("SELECT COUNT(*) FROM library_files").fetchone()[0])

    def stats(self) -> Dict[str, Tuple[int, float]]:
        """path -> (size, mtime) of every indexed file."""
        rows = self._run(lambda: self._execute("SELECT path, size, mtime FROM library_files").fetchall())
        return {path: (size, mtime) for path, size, mtime in rows}

    def upsert(self, files: Iterable[LibraryFile]):
        sql = (f"INSERT INTO library_files ({', '.join(COLUMNS)}) VALUES ({', '.join('?' * len(COLUMNS))}) "
               "ON CONFLICT (path) DO UPDATE SET "
               + ", ".join(f"{c} = excluded.{c}" for c in COLUMNS[1:]))
        rows = [tuple(getattr(f, c) for c in COLUMNS) for f in files]
        if rows:
            self._run(lambda: self.conn.cursor().executemany(self._sql(sql), rows))

    def remove(self, paths: Iterable[str]):
        rows = [(p,) for p in paths]
        if rows:
            self._run(lambda: self.conn.cursor().executemany(
                self._sql("DELETE FROM library_files WHERE path = ?"), rows))

    def clear(self):
        self._run(lambda: (self._execute("DELETE FROM library_files"),
                           self._execute("DELETE FROM library_meta")))

    def get(self, path: str) -> Optional[LibraryFile]:
        row = self._run(lambda: self._execute(
            f"SELECT {', '.join(COLUMNS)} FROM library_files WHERE path = ?", (path,)).fetchone())
        return LibraryFile(*row) if row else None

    def by_sizes(self, sizes: Iterable[int]) -> Dict[int, List[LibraryFile]]:
        """Indexed files with one of the given sizes, grouped by size."""
        sizes = sorted(set(sizes))
        found: Dict[int, List[LibraryFile]] = {}
        for start in range(0, len(sizes), 500):  # keep the parameter list short
            chunk = sizes[start:start + 500]
            rows = self._run(lambda: self._execute(
                f"SELECT {', '.join(COLUMNS)} FROM library_files "
                f"WHERE size IN ({', '.join('?' * len(chunk))})", chunk).fetchall())
            for row in rows:
                f = LibraryFile(*row)
                found.setdefault(f.size, []).append(f)
        return found


class SQLiteStore(IndexStore):

    @classmethod
    def open(cls, path: str) -> "SQLiteStore":
        try:
            os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
            conn = sqlite3.connect(path, timeout=10)
        except (OSError, sqlite3.Error) as e:
            raise StoreError(f"Cannot open the index file {path}: {e}") from e
        return cls(conn, f"Index file {path}")


def _psycopg():
    try:
        import psycopg
    except ImportError as e:
        raise StoreError("PostgreSQL support is missing (pip install \"psycopg[binary]\")") from e
    return psycopg


class PostgresStore(IndexStore):
    placeholder = "%s"

    @classmethod
    def open(cls, host: str, port: int, dbname: str, user: str, password: str,
             timeout: float = CONNECT_TIMEOUT) -> "PostgresStore":
        psycopg = _psycopg()
        try:
            conn = psycopg.connect(host=host, port=port, dbname=dbname, user=user,
                                   password=password or None, connect_timeout=max(1, int(timeout)))
        except psycopg.Error as e:
            # the message names host/user but never contains the password
            raise StoreError(f"Database {dbname} on {host}:{port}: {_one_line(e)}") from e
        cls.errors = (psycopg.Error,)
        return cls(conn, f"Database {dbname} on {host}:{port}")


# ---------- settings ----------

@dataclass
class LibrarySettings:
    path: str = ""                        # the library folder; local or a network share
    backend: str = BACKEND_SQLITE
    sqlite_path: str = ""                 # "" = index.db in the config folder
    pg_host: str = ""
    pg_port: int = 5432
    pg_db: str = "images"
    pg_user: str = ""
    config_dir: str = field(default="", repr=False, compare=False)

    FILENAME = "library.json"

    @classmethod
    def load(cls, config_dir: str) -> "LibrarySettings":
        settings = cls(config_dir=config_dir)
        try:
            with open(os.path.join(config_dir, cls.FILENAME)) as f:
                data = json.load(f)
        except (OSError, ValueError):
            return settings
        if isinstance(data, dict):
            for key, default in asdict(cls()).items():
                value = data.get(key)
                if key != "config_dir" and isinstance(value, type(default)):
                    setattr(settings, key, value)
        return settings

    def save(self):
        """Write the settings (raises OSError). The password is never written here."""
        os.makedirs(self.config_dir, exist_ok=True)
        data = {k: v for k, v in asdict(self).items() if k != "config_dir"}
        with open(os.path.join(self.config_dir, self.FILENAME), "w") as f:
            json.dump(data, f, indent=2)

    @property
    def index_file(self) -> str:
        return self.sqlite_path or os.path.join(self.config_dir, "index.db")

    @property
    def configured(self) -> bool:
        return bool(self.path)

    def database_label(self) -> str:
        if self.backend == BACKEND_POSTGRES:
            return f"{self.pg_db} on {self.pg_host}:{self.pg_port}"
        return self.index_file

    def open_store(self, password: str = "", timeout: float = CONNECT_TIMEOUT) -> IndexStore:
        if self.backend == BACKEND_POSTGRES:
            if not self.pg_host:
                raise StoreError("No database server configured")
            return PostgresStore.open(self.pg_host, self.pg_port, self.pg_db, self.pg_user,
                                      password, timeout)
        return SQLiteStore.open(self.index_file)


class PasswordStore:
    """The database password: in the OS keyring when one is available, otherwise in a
    settings file only the user can read. Never written to a log."""

    FILENAME = "library_secret.json"

    def __init__(self, config_dir: str, use_keyring: bool = True):
        self.path = os.path.join(config_dir, self.FILENAME)
        self.keyring = None
        if use_keyring:
            try:
                import keyring
                keyring.get_keyring()
                self.keyring = keyring
            except Exception:  # not installed, or no usable backend
                self.keyring = None

    @staticmethod
    def _account(user: str, host: str) -> str:
        return f"{user}@{host}"

    def get(self, user: str, host: str) -> str:
        if self.keyring is not None:
            try:
                return self.keyring.get_password(KEYRING_SERVICE, self._account(user, host)) or ""
            except Exception:
                pass
        try:
            with open(self.path) as f:
                value = json.load(f).get(self._account(user, host), "")
            return value if isinstance(value, str) else ""
        except (OSError, ValueError, AttributeError):
            return ""

    def set(self, user: str, host: str, password: str):
        """Store the password (raises OSError if the fallback file cannot be written)."""
        if self.keyring is not None:
            try:
                self.keyring.set_password(KEYRING_SERVICE, self._account(user, host), password)
                return
            except Exception:
                pass
        try:
            with open(self.path) as f:
                data = json.load(f)
            if not isinstance(data, dict):
                data = {}
        except (OSError, ValueError):
            data = {}
        data[self._account(user, host)] = password
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        # created user-only (0600) before anything is written into it
        fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, stat.S_IRUSR | stat.S_IWUSR)
        os.chmod(self.path, stat.S_IRUSR | stat.S_IWUSR)
        with os.fdopen(fd, "w") as f:
            json.dump(data, f)

    @property
    def location(self) -> str:
        return "the system keyring" if self.keyring is not None else self.path


# ---------- reachability (never call these on the UI thread) ----------

def run_with_timeout(fn: Callable, timeout: float):
    """Run fn in a daemon thread and wait at most `timeout` seconds.
    Returns (finished, result); a hanging call (dead network share) is left behind.
    Exceptions of fn are raised."""
    box = {}

    def target():
        try:
            box["result"] = fn()
        except BaseException as e:  # handed to the caller
            box["error"] = e

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    thread.join(timeout)
    if thread.is_alive():
        return False, None
    if "error" in box:
        raise box["error"]
    return True, box.get("result")


def path_reachable(path: str, timeout: float = CONNECT_TIMEOUT) -> bool:
    if not path:
        return False
    finished, result = run_with_timeout(lambda: os.path.isdir(path), timeout)
    return bool(finished and result)


@dataclass
class ConnectionState:
    library: Optional[bool] = None    # None = no library configured
    database: bool = False
    db_message: str = ""
    count: int = 0
    last_scan: str = ""


def check_connections(settings: LibrarySettings, password: str,
                      timeout: float = CONNECT_TIMEOUT, probe_db: bool = True) -> ConnectionState:
    """Test the library folder and (with probe_db) the index database, each with a timeout."""
    state = ConnectionState()
    if settings.configured:
        state.library = path_reachable(settings.path, timeout)
    if not probe_db:
        return state

    def probe():
        with settings.open_store(password, timeout) as store:
            return store.count(), store.get_meta("last_scan")
    try:
        finished, result = run_with_timeout(probe, timeout + 2)
        if finished:
            state.database = True
            state.count, state.last_scan = result
        else:
            state.db_message = f"no answer within {timeout + 2:.0f} s"
    except StoreError as e:
        state.db_message = str(e)
    except Exception as e:  # e.g. a driver bug: report it, never crash
        state.db_message = f"{type(e).__name__}: {e}"
    return state


# ---------- scanning the library ----------

def media_info(path: str) -> Tuple[Optional[int], Optional[int], str]:
    """(width, height, capture date) of an image, read from its header; Nones for others."""
    if not path.lower().endswith(fileops.IMAGE_EXTENSIONS) or fileops.is_raw(path):
        return None, None, ""
    try:
        with Image.open(path) as img:
            width, height = img.size
            exif = img.getexif()
            taken = exif.get_ifd(0x8769).get(0x9003) or exif.get(0x0132) or ""
            if exif.get(0x0112) in (5, 6, 7, 8):  # shown rotated by 90 degrees
                width, height = height, width
    except Exception:
        return None, None, ""
    taken = str(taken).strip()
    if len(taken) >= 16 and taken[4] == ":" and taken[7] == ":":  # "2026:07:14 10:31:05"
        taken = f"{taken[0:4]}-{taken[5:7]}-{taken[8:10]} {taken[11:16]}"
    return width, height, taken


@dataclass
class ScanResult:
    hashed: int = 0
    removed: int = 0
    unchanged: int = 0
    errors: List[str] = field(default_factory=list)
    cancelled: bool = False
    total: int = 0


def scan_library(root: str, store: IndexStore, cancel: threading.Event,
                 progress: Callable[[int, int, str], None] = lambda done, total, msg: None,
                 full: bool = False, batch: int = SCAN_BATCH) -> ScanResult:
    """Bring the index up to date with the library folder.
    Incremental: only new or changed files (size/mtime) are hashed, deleted ones are removed.
    full=True forgets the old index first. The index is committed every `batch` files,
    so a cancelled or interrupted scan continues where it stopped the next time."""
    result = ScanResult()
    if not os.path.isdir(root):
        raise LibraryUnreachable(f"Library folder not reachable: {root}")
    if full:
        store.clear()
        store.commit()
    progress(0, 0, "Listing library files…")
    found = {}
    for rel, size, mtime in fileops.walk_media(root, cancel.is_set):
        found[rel] = (size, mtime)
        if len(found) % 500 == 0:
            progress(0, 0, f"Listing library files… {len(found)}")
    if cancel.is_set():
        result.cancelled = True
        return result

    to_hash, to_remove = fileops.plan_rescan(found, store.stats())
    store.remove(to_remove)
    store.commit()
    result.removed = len(to_remove)
    result.unchanged = len(found) - len(to_hash)
    result.total = len(to_hash)

    pending: List[LibraryFile] = []
    for i, rel in enumerate(to_hash):
        if cancel.is_set():
            result.cancelled = True
            break
        progress(i, len(to_hash), rel)
        full_path = os.path.join(root, *rel.split("/"))
        digest = fileops.file_hash(full_path)
        if not digest:
            result.errors.append(rel)
            continue
        size, mtime = found[rel]
        width, height, taken = media_info(full_path)
        pending.append(LibraryFile(rel, size, mtime, digest, width, height, taken))
        if len(pending) >= batch:
            store.upsert(pending)
            store.commit()
            result.hashed += len(pending)
            pending = []
    store.upsert(pending)
    result.hashed += len(pending)
    if not result.cancelled:
        store.set_meta("last_scan", time.strftime("%Y-%m-%d %H:%M"))
        progress(len(to_hash), len(to_hash), "done")
    store.commit()
    return result


# ---------- duplicate check of a workspace ----------

def classify_workspace(folder: str, filenames: List[str], store: IndexStore
                       ) -> Dict[str, Optional[LibraryFile]]:
    """name -> library copy (or None) for the files of a workspace folder.
    Uses only the index: no library file is opened."""
    sizes = {}
    for name in filenames:
        try:
            sizes[name] = os.path.getsize(os.path.join(folder, name))
        except OSError:
            continue
    candidates = store.by_sizes(sizes.values())
    return fileops.classify_files(sizes, candidates,
                                  lambda name: fileops.file_hash(os.path.join(folder, name)))


# ---------- library files (compare mode only) ----------

def library_file_path(root: str, entry: LibraryFile) -> Tuple[str, bool]:
    """Full path of a library file and whether its size still matches the index.
    A cheap check for videos, which are played (streamed) instead of read whole.
    Raises LibraryFileError."""
    if not os.path.isdir(root):
        raise LibraryUnreachable(f"Library not reachable: {root}")
    path = os.path.join(root, *entry.path.split("/"))
    try:
        size = os.path.getsize(path)
    except FileNotFoundError as e:
        raise LibraryFileError(f"No longer in the library: {entry.path}") from e
    except OSError as e:
        raise LibraryFileError(f"Cannot read {entry.path}: {e}") from e
    return path, size == entry.size


EXIF_ORIENTATION = 0x0112
SIDEWAYS = {5, 6, 7, 8}     # EXIF orientations that swap width and height


def open_scaled(img: Image.Image, max_side: int) -> Tuple[Image.Image, Tuple[int, int]]:
    """An opened image, decoded at reduced size where the format allows it (JPEG: 1/2, 1/4 or
    1/8 – much faster than decoding 24 megapixels and scaling down), turned upright (EXIF) and
    at most max_side on its longest side. Returns (image, full upright size)."""
    w, h = img.size
    try:
        sideways = img.getexif().get(EXIF_ORIENTATION) in SIDEWAYS
    except Exception:
        sideways = False
    full = (h, w) if sideways else (w, h)
    scale = max_side / max(w, h)
    if scale < 1:
        img.draft(None, (max(1, int(w * scale)), max(1, int(h * scale))))  # same aspect: no-op if not JPEG
    img = ImageOps.exif_transpose(img)
    img.load()
    if max(img.size) > max_side:
        img.thumbnail((max_side, max_side))
    return img, full


def load_library_image(root: str, entry: LibraryFile, max_px: int = 1600
                       ) -> Tuple[Image.Image, bool]:
    """Read a library image once over the network, check it against the index and scale it
    down for the preview. Returns (image, unchanged); unchanged is False when the file's
    content differs from the indexed hash. Raises LibraryFileError."""
    if not os.path.isdir(root):
        raise LibraryUnreachable(f"Library not reachable: {root}")
    path = os.path.join(root, *entry.path.split("/"))
    try:
        with open(path, "rb") as f:
            data = f.read()
    except FileNotFoundError as e:
        raise LibraryFileError(f"No longer in the library: {entry.path}") from e
    except OSError as e:
        raise LibraryFileError(f"Cannot read {entry.path}: {e}") from e
    unchanged = hashlib.sha1(data).hexdigest() == entry.hash
    try:
        img, _ = open_scaled(Image.open(io.BytesIO(data)), max_px)
    except Exception as e:
        raise LibraryFileError(f"Cannot show {entry.path}: {e}") from e
    return img, unchanged
