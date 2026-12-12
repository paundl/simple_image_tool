"""The library index: storage backends, scanning, duplicate check, settings.

Store and scan tests run against SQLite and, when a test database is configured,
against PostgreSQL. The PostgreSQL database is emptied by the tests, so never point
these variables at a real index:
    TEST_PG_HOST, TEST_PG_PORT (5432), TEST_PG_DB, TEST_PG_USER, TEST_PG_PASSWORD
"""
import os
import stat
import threading
import time

import pytest
from PIL import Image

import fileops
import library
from library import LibraryFile, LibrarySettings

PG = {k: os.environ.get(f"TEST_PG_{k.upper()}", "") for k in ("host", "port", "db", "user", "password")}


def pg_settings(tmp_path) -> LibrarySettings:
    return LibrarySettings(backend=library.BACKEND_POSTGRES, pg_host=PG["host"],
                           pg_port=int(PG["port"] or 5432), pg_db=PG["db"], pg_user=PG["user"],
                           config_dir=str(tmp_path / "config"))


@pytest.fixture(params=[library.BACKEND_SQLITE, library.BACKEND_POSTGRES])
def settings(request, tmp_path):
    if request.param == library.BACKEND_POSTGRES:
        if not PG["host"] or not PG["db"]:
            pytest.skip("no PostgreSQL test database (set TEST_PG_HOST, TEST_PG_DB, ...)")
        s = pg_settings(tmp_path)
        with s.open_store(PG["password"]) as store:  # start from an empty index
            store.clear()
            store.commit()
    else:
        s = LibrarySettings(config_dir=str(tmp_path / "config"))
    s.path = str(tmp_path / "library")
    return s


@pytest.fixture
def store(settings):
    with settings.open_store(PG["password"]) as s:
        yield s


def write(path, content=b"data"):
    os.makedirs(os.path.dirname(str(path)), exist_ok=True)
    with open(path, "wb") as f:
        f.write(content)


def make_image(path, color="red", size=(40, 30)):
    os.makedirs(os.path.dirname(str(path)), exist_ok=True)
    Image.new("RGB", size, color).save(path)


def entry(path, size=1, hash="h", mtime=1.0, **kw):
    return LibraryFile(path, size, mtime, hash, **kw)


# ---------- storage layer (both backends) ----------

def test_store_upsert_get_count_and_remove(store):
    assert store.count() == 0
    store.upsert([entry("a.jpg", 10, "ha", width=40, height=30, taken="2026-07-14 10:31"),
                  entry("b/c.jpg", 20, "hc")])
    store.commit()
    assert store.count() == 2
    assert store.get("a.jpg") == entry("a.jpg", 10, "ha", width=40, height=30, taken="2026-07-14 10:31")
    assert store.get("missing.jpg") is None
    assert store.stats() == {"a.jpg": (10, 1.0), "b/c.jpg": (20, 1.0)}

    store.upsert([entry("a.jpg", 11, "ha2", mtime=2.5)])  # same path: updated, not added
    store.remove(["b/c.jpg"])
    store.commit()
    assert store.stats() == {"a.jpg": (11, 2.5)}
    assert store.get("a.jpg").hash == "ha2"


def test_store_by_sizes(store):
    store.upsert([entry("a.jpg", 10, "1"), entry("b.jpg", 10, "2"), entry("c.jpg", 30, "3")])
    found = store.by_sizes([10, 99])
    assert sorted(f.path for f in found[10]) == ["a.jpg", "b.jpg"]
    assert 99 not in found and 30 not in found
    assert store.by_sizes([]) == {}


def test_store_by_sizes_many_sizes(store):
    store.upsert([entry(f"{i}.jpg", i, str(i)) for i in range(1200)])
    assert len(store.by_sizes(range(0, 1200, 2))) == 600


def test_store_meta_and_clear(store):
    store.set_meta("last_scan", "2026-12-12 07:10")
    store.set_meta("last_scan", "2026-12-12 08:00")
    store.upsert([entry("a.jpg")])
    store.commit()
    assert store.get_meta("last_scan") == "2026-12-12 08:00"
    store.clear()
    store.commit()
    assert store.count() == 0 and store.get_meta("last_scan") == ""


def test_store_keeps_data_across_connections(settings):
    with settings.open_store(PG["password"]) as s:
        s.upsert([entry("a.jpg")])
        s.commit()
    with settings.open_store(PG["password"]) as s:
        assert s.count() == 1


# ---------- scanning (both backends) ----------

@pytest.fixture
def lib(settings):
    root = settings.path
    make_image(os.path.join(root, "2026", "07", "IMG_1.jpg"), "red", (60, 40))
    write(os.path.join(root, "2026", "07", "IMG_1.NEF"), b"raw1")
    make_image(os.path.join(root, "2025", "IMG_9.jpg"), "blue")
    write(os.path.join(root, "notes.txt"), b"not media")
    return root


def scan(root, store, **kw):
    return library.scan_library(root, store, threading.Event(), **kw)


def test_scan_indexes_media_files_with_hash_and_info(lib, store):
    result = scan(lib, store)
    assert (result.hashed, result.removed, result.cancelled) == (3, 0, False)
    assert sorted(store.stats()) == ["2025/IMG_9.jpg", "2026/07/IMG_1.NEF", "2026/07/IMG_1.jpg"]
    img = store.get("2026/07/IMG_1.jpg")
    assert img.hash == fileops.file_hash(os.path.join(lib, "2026", "07", "IMG_1.jpg"))
    assert (img.width, img.height) == (60, 40)
    assert store.get("2026/07/IMG_1.NEF").width is None
    assert store.get_meta("last_scan")


def test_rescan_is_incremental(lib, store):
    scan(lib, store)
    changed = os.path.join(lib, "2025", "IMG_9.jpg")
    make_image(changed, "green")
    os.utime(changed, (time.time() + 10, time.time() + 10))
    write(os.path.join(lib, "new.mp4"), b"video")
    os.remove(os.path.join(lib, "2026", "07", "IMG_1.NEF"))

    hashed = []
    real_hash = fileops.file_hash
    library.fileops.file_hash = lambda p: hashed.append(os.path.basename(p)) or real_hash(p)
    try:
        result = scan(lib, store)
    finally:
        library.fileops.file_hash = real_hash
    assert sorted(hashed) == ["IMG_9.jpg", "new.mp4"]  # the unchanged file is not read again
    assert (result.hashed, result.removed, result.unchanged) == (2, 1, 1)
    assert store.get("2025/IMG_9.jpg").hash == real_hash(changed)
    assert "2026/07/IMG_1.NEF" not in store.stats()


def test_scan_is_cancellable_and_resumes(tmp_path, settings, store):
    root = settings.path
    for i in range(10):
        write(os.path.join(root, f"f{i:02}.jpg"), f"content {i}".encode())
    cancel = threading.Event()

    def progress(done, total, msg):
        if done == 5:
            cancel.set()

    result = library.scan_library(root, store, cancel, progress, batch=2)
    assert result.cancelled and result.hashed == 6  # the file in progress is finished and saved
    assert store.get_meta("last_scan") == ""        # not finished
    with settings.open_store(PG["password"]) as again:  # e.g. after a restart
        assert again.count() == 6
        result = scan(root, again)
        assert (result.hashed, result.unchanged) == (4, 6)  # continues instead of starting over
        assert again.count() == 10


def test_full_scan_forgets_old_index(lib, store):
    store.upsert([entry("old/elsewhere.jpg")])
    store.commit()
    scan(lib, store, full=True)
    assert "old/elsewhere.jpg" not in store.stats() and store.count() == 3


def test_scan_unreachable_library(tmp_path, store):
    with pytest.raises(library.LibraryUnreachable):
        scan(str(tmp_path / "gone"), store)


# ---------- duplicate check (both backends) ----------

def test_classify_workspace_uses_index_only(lib, store, tmp_path):
    scan(lib, store)
    ws = tmp_path / "workspace"
    ws.mkdir()
    with open(os.path.join(lib, "2026", "07", "IMG_1.jpg"), "rb") as f:
        write(ws / "copy_of_1.jpg", f.read())
    write(ws / "IMG_1.NEF", b"raw1")
    write(ws / "same_size.NEF", b"raw2")      # same size as a library file, other content
    make_image(ws / "new.jpg", "yellow")

    os.rename(lib, lib + "_offline")           # the library itself is not needed
    names = sorted(os.listdir(ws))
    result = library.classify_workspace(str(ws), names, store)
    assert result["copy_of_1.jpg"].path == "2026/07/IMG_1.jpg"
    assert result["IMG_1.NEF"].path == "2026/07/IMG_1.NEF"
    assert result["same_size.NEF"] is None and result["new.jpg"] is None


# ---------- library images (compare mode) ----------

def test_load_library_image_checks_hash(lib, tmp_path):
    path = os.path.join(lib, "2025", "IMG_9.jpg")
    e = entry("2025/IMG_9.jpg", os.path.getsize(path), fileops.file_hash(path))
    img, unchanged = library.load_library_image(lib, e, max_px=20)
    assert unchanged and max(img.size) <= 20
    make_image(path, "green")
    assert library.load_library_image(lib, e)[1] is False


def test_load_library_image_errors(lib, tmp_path):
    with pytest.raises(library.LibraryFileError, match="No longer in the library"):
        library.load_library_image(lib, entry("gone.jpg"))
    with pytest.raises(library.LibraryUnreachable):
        library.load_library_image(str(tmp_path / "offline"), entry("2025/IMG_9.jpg"))


# ---------- reachability ----------

def test_check_connections_sqlite(tmp_path):
    s = LibrarySettings(config_dir=str(tmp_path))
    state = library.check_connections(s, "")
    assert state.library is None and state.database  # no library configured, index file works
    s.path = str(tmp_path / "missing")
    assert library.check_connections(s, "").library is False
    s.path = str(tmp_path)
    assert library.check_connections(s, "").library is True


def test_check_connections_database_not_reachable(tmp_path):
    s = LibrarySettings(backend=library.BACKEND_POSTGRES, pg_host="127.0.0.1", pg_port=9,
                        pg_user="imagetool", config_dir=str(tmp_path))
    state = library.check_connections(s, "s3cret-pw", timeout=1)
    assert state.database is False and state.db_message
    assert "s3cret-pw" not in state.db_message


def test_check_connections_hanging_path_times_out(tmp_path, monkeypatch):
    real_isdir = os.path.isdir

    def hanging_isdir(path):
        if "share" in str(path):
            time.sleep(5)  # a dead network mount
        return real_isdir(path)
    monkeypatch.setattr(library.os.path, "isdir", hanging_isdir)
    s = LibrarySettings(path=str(tmp_path / "share"), config_dir=str(tmp_path))
    start = time.monotonic()
    state = library.check_connections(s, "", timeout=0.3)
    assert time.monotonic() - start < 2
    assert state.library is False and state.database


def test_check_connections_reports_store_errors(tmp_path, monkeypatch):
    def broken(*a, **k):
        raise library.StoreError("Index file x: disk I/O error")
    monkeypatch.setattr(LibrarySettings, "open_store", broken)
    state = library.check_connections(LibrarySettings(config_dir=str(tmp_path)), "")
    assert not state.database and "disk I/O error" in state.db_message


def test_postgres_without_server_configured(tmp_path):
    s = LibrarySettings(backend=library.BACKEND_POSTGRES, config_dir=str(tmp_path))
    with pytest.raises(library.StoreError, match="No database server"):
        s.open_store()


# ---------- settings and password ----------

def test_settings_roundtrip_without_password(tmp_path):
    s = LibrarySettings(path="/mnt/share/photos/ALL", backend=library.BACKEND_POSTGRES,
                        pg_host="homeserver", pg_user="imagetool", config_dir=str(tmp_path))
    s.save()
    loaded = LibrarySettings.load(str(tmp_path))
    assert loaded == s and loaded.config_dir == str(tmp_path)
    assert "password" not in (tmp_path / "library.json").read_text()


def test_settings_defaults_and_corrupt_file(tmp_path):
    (tmp_path / "library.json").write_text("{broken")
    s = LibrarySettings.load(str(tmp_path))
    assert s == LibrarySettings() and s.index_file == str(tmp_path / "index.db")
    (tmp_path / "library.json").write_text('{"path": 5, "pg_port": "x", "backend": "postgres"}')
    s = LibrarySettings.load(str(tmp_path))
    assert s.path == "" and s.pg_port == 5432 and s.backend == "postgres"


def test_password_file_fallback_is_user_only(tmp_path):
    pw = library.PasswordStore(str(tmp_path), use_keyring=False)
    assert pw.get("imagetool", "homeserver") == ""
    pw.set("imagetool", "homeserver", "s3cret")
    pw.set("other", "homeserver", "x")
    assert library.PasswordStore(str(tmp_path), use_keyring=False).get("imagetool", "homeserver") == "s3cret"
    if os.name == "posix":
        assert stat.S_IMODE(os.stat(pw.path).st_mode) == 0o600


def test_media_info_reads_exif_date_and_rotation(tmp_path):
    path = str(tmp_path / "a.jpg")
    img = Image.new("RGB", (60, 40))
    exif = img.getexif()
    exif[0x0112] = 6                                     # rotated 90 degrees
    exif.get_ifd(0x8769)[0x9003] = "2026:07:14 10:31:05"
    img.save(path, exif=exif)
    assert library.media_info(path) == (40, 60, "2026-07-14 10:31")
    write(tmp_path / "x.NEF", b"raw")
    assert library.media_info(str(tmp_path / "x.NEF")) == (None, None, "")
