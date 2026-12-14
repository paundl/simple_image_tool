"""core.Session: the app's logic as the Flet view uses it, without a display.
Background work runs synchronously here (core.sync_runner)."""
import json
import os
import shutil
import threading

import pytest
from PIL import Image

import core
import library
from fileops import DUP, NEW, PARTIAL, TAG_DELETE, TAG_OUTTAKE


def make_image(path, color="red", size=(40, 30)):
    Image.new("RGB", size, color).save(path)


@pytest.fixture
def folder(tmp_path):
    ws = tmp_path / "photos"
    ws.mkdir()
    for name, color in (("IMG_1.jpg", "red"), ("IMG_2.jpg", "green"), ("IMG_3.jpg", "blue"),
                        ("photo [edit].jpg", "yellow")):
        make_image(ws / name, color)
    (ws / "IMG_1.NEF").write_bytes(b"raw1")
    (ws / "IMG_2.NEF").write_bytes(b"raw2")
    return ws


@pytest.fixture
def config(tmp_path):
    return str(tmp_path / "config" / "simple_image_tool")


@pytest.fixture
def session(config):
    events = []
    s = core.Session(config, notify=lambda *what: events.extend(what))
    s.events = events
    return s


def messages(s):
    return s.console.text()


# ---------- workspace, list, selection ----------

def test_open_workspace_lists_files_selects_first_and_remembers(session, folder, config):
    session.open_workspace(str(folder))
    assert session.filenames == ["IMG_1.jpg", "IMG_1.NEF", "IMG_2.jpg", "IMG_2.NEF", "IMG_3.jpg",
                                 "photo [edit].jpg"]
    assert session.selected == "IMG_1.jpg" and "workspace" in session.events
    assert core.WorkspaceStore(os.path.join(config, "workspaces.json")).folders == [str(folder)]


def test_moving_down_and_up_skips_raw_files(session, folder):
    session.open_workspace(str(folder))
    session.move(1)
    assert session.selected == "IMG_2.jpg"           # IMG_1.NEF skipped
    session.move(1)
    assert session.selected == "IMG_3.jpg"
    session.move(-1)
    assert session.selected == "IMG_2.jpg"
    session.last()
    assert session.selected == "photo [edit].jpg"
    session.first()
    assert session.selected == "IMG_1.jpg"


def test_search_filters_names_and_keeps_the_selection(session, folder):
    session.open_workspace(str(folder))
    session.move(1)                                   # IMG_2.jpg
    session.set_search("img_2")
    assert session.filenames == ["IMG_2.jpg", "IMG_2.NEF"] and session.selected == "IMG_2.jpg"
    session.set_search("edit")
    assert session.filenames == ["photo [edit].jpg"] and session.selected == "photo [edit].jpg"
    session.set_search("nothing like this")
    assert session.filenames == [] and session.selected is None
    session.set_search("")
    assert len(session.filenames) == 6 and session.selected == "IMG_1.jpg"


def test_empty_folder_is_reported_quietly(session, tmp_path):
    empty = tmp_path / "empty"
    empty.mkdir()
    session.open_workspace(str(empty))
    assert session.filenames == [] and "No supported image" in messages(session)
    assert not session.console.visible and session.console.unread == 1


# ---------- tags and moving ----------

def test_tags_cover_jpg_and_raw_and_replace_each_other(session, folder):
    session.open_workspace(str(folder))
    session.toggle_tag(TAG_DELETE)
    assert session.tags == {"IMG_1.jpg": [TAG_DELETE], "IMG_1.NEF": [TAG_DELETE]}
    assert session.chip("IMG_1.NEF") == TAG_DELETE
    session.toggle_tag(TAG_OUTTAKE)                   # a file goes to one folder only
    assert session.tags == {"IMG_1.jpg": [TAG_OUTTAKE], "IMG_1.NEF": [TAG_OUTTAKE]}
    assert json.loads((folder / core.TAGS_FILENAME).read_text())["IMG_1.jpg"] == [TAG_OUTTAKE]
    assert session.counts() == {"files": 6, "shown": 6, "outtakes": 2, "deletes": 0}
    session.toggle_tag(TAG_OUTTAKE)
    assert session.tags == {} and session.chip("IMG_1.jpg") == ""


def test_move_files_moves_outtakes_and_deletes_hash_verified(session, folder):
    session.open_workspace(str(folder))
    session.toggle_tag(TAG_DELETE)                    # IMG_1.jpg + NEF
    session.last()
    session.move(-1)                                  # IMG_3.jpg
    session.toggle_tag(TAG_OUTTAKE)
    session.move_files()
    assert sorted(os.listdir(folder / "DELETE")) == ["IMG_1.NEF", "IMG_1.jpg"]
    assert os.listdir(folder / "OUTTAKES") == ["IMG_3.jpg"]
    assert session.filenames == ["IMG_2.jpg", "IMG_2.NEF", "photo [edit].jpg"]
    assert session.tags == {} and session.selected is not None
    assert "Move to DELETE: 2 file(s) moved and verified" in messages(session)


def test_move_outtakes_only_and_without_tags(session, folder):
    session.open_workspace(str(folder))
    session.move_outtakes()
    assert "no files are currently tagged" in messages(session)
    session.toggle_tag(TAG_DELETE)
    session.move_outtakes()
    assert not (folder / "DELETE").exists() and session.tags


def test_move_raw_and_remove_all_tags(session, folder):
    session.open_workspace(str(folder))
    session.toggle_tag(TAG_OUTTAKE)
    session.remove_all_tags()
    assert session.tags == {} and "removed tags from 2 file(s)" in messages(session)
    files = session.raw_files()
    assert files == ["IMG_1.NEF", "IMG_2.NEF"]
    session.move_raw(files)
    assert sorted(os.listdir(folder / "RAW")) == ["IMG_1.NEF", "IMG_2.NEF"]
    assert "NEF" not in " ".join(session.filenames)


def test_actions_need_an_open_folder(session):
    session.move_files()
    assert session.raw_files() == []
    session.tag_duplicates_for_delete()
    assert messages(session).count("Please open a folder first.") == 3
    assert not session.console.visible                # expected: no popup


# ---------- rotation and previews ----------

def test_rotation_is_view_only_and_remembered(session, folder):
    before = (folder / "IMG_1.jpg").read_bytes()
    session.open_workspace(str(folder))
    session.rotate(90)
    assert session.rotations == {"IMG_1.jpg": 90}
    data, size = core.load_preview(str(folder / "IMG_1.jpg"), 90)
    assert size == (30, 40) and data[:2] == b"\xff\xd8"     # JPEG, shown upright
    assert "rotated 90°" in session.rotation_text("IMG_1.jpg")
    assert (folder / "IMG_1.jpg").read_bytes() == before
    session.open_workspace(str(folder))
    assert session.rotations == {"IMG_1.jpg": 90}
    session.rotate(-90)
    assert session.rotations == {} and not (folder / ".image_rotation.json").exists()


def test_rotating_raw_files_is_refused(session, folder):
    session.open_workspace(str(folder))
    session.select(1, previous=1)                     # IMG_1.NEF itself
    session.index = 1
    session.rotate(90)
    assert session.rotations == {} and "images only" in messages(session)


def test_large_previews_are_scaled_down(tmp_path):
    make_image(tmp_path / "big.jpg", size=(6000, 4000))
    data, size = core.load_preview(str(tmp_path / "big.jpg"))
    assert size == (6000, 4000)
    with Image.open(__import__("io").BytesIO(data)) as img:
        assert max(img.size) == core.PREVIEW_MAX


def test_previews_for_a_smaller_screen_keep_the_real_size_and_orientation(tmp_path):
    path = tmp_path / "sideways.jpg"
    img = Image.new("RGB", (6000, 4000), (200, 50, 50))
    exif = img.getexif()
    exif[0x0112] = 6                                  # the camera was held upright
    img.save(path, exif=exif.tobytes())
    data, size = core.load_preview(str(path), 0, 1280)
    assert size == (4000, 6000)                       # the caption shows the real, upright size
    with Image.open(__import__("io").BytesIO(data)) as shown:
        assert shown.size == (853, 1280)
    data, size = core.load_preview(str(path), 90, 1280)
    assert size == (6000, 4000)
    with Image.open(__import__("io").BytesIO(data)) as shown:
        assert shown.size == (1280, 853)


# ---------- console ----------

def test_console_opens_on_errors_but_not_on_expected_warnings(session, config):
    session.log("all fine")
    assert not session.console.visible
    session.log("library away", "warning", popup=False)
    assert not session.console.visible and session.console.unread == 1
    session.log("disk full", "error")
    assert session.console.visible and session.console.unread == 0
    assert session.console.last.message == "disk full"
    with open(os.path.join(config, core.LOG_FILENAME), encoding="utf-8") as f:
        log = f.read()
    assert "WARNING library away" in log and "ERROR   disk full" in log
    session.console.clear()
    assert session.console.text() == ""


def test_log_file_is_trimmed(config, monkeypatch):
    os.makedirs(config)
    with open(os.path.join(config, core.LOG_FILENAME), "w") as f:
        f.write("old line\n" * 50)
    monkeypatch.setattr(core, "LOG_MAX_BYTES", 100)
    core.Console(config)
    assert os.path.getsize(os.path.join(config, core.LOG_FILENAME)) <= 50


# ---------- window state ----------

def test_window_state_round_trip_and_bad_values(config):
    state = core.WindowState(width=1200, height=800, left=10, top=20, maximized=True, list_width=400,
                             console_height=150, theme="dark")
    state.save(config)
    assert core.WindowState.load(config) == state
    with open(os.path.join(config, core.WindowState.FILENAME), "w") as f:
        json.dump({"width": "wide", "theme": "purple", "left": True, "maximized": 1, "list_width": 300}, f)
    assert core.WindowState.load(config) == core.WindowState(list_width=300)


# ---------- library ----------

def copy_into_library(lib, folder, name, rel):
    os.makedirs(os.path.dirname(os.path.join(lib, rel)), exist_ok=True)
    shutil.copy2(folder / name, os.path.join(lib, rel))


@pytest.fixture
def lib(tmp_path, folder, config):
    """A library holding IMG_1.jpg + IMG_1.NEF and IMG_2.jpg (not IMG_2.NEF), indexed."""
    path = str(tmp_path / "library")
    copy_into_library(path, folder, "IMG_1.jpg", "2026/07/IMG_1.jpg")
    copy_into_library(path, folder, "IMG_1.NEF", "2026/07/IMG_1.NEF")
    copy_into_library(path, folder, "IMG_2.jpg", "2025/IMG_2.jpg")
    settings = library.LibrarySettings(path=path, config_dir=config)
    settings.save()
    with settings.open_store() as store:
        library.scan_library(path, store, threading.Event())
    return path


@pytest.fixture
def lib_session(lib, config):
    s = core.Session(config)
    s.check_library()
    return s


def test_duplicates_from_the_index_with_jpg_raw_as_one_unit(lib_session, folder):
    s = lib_session
    s.open_workspace(str(folder))
    assert s.statuses == {"IMG_1.jpg": DUP, "IMG_1.NEF": DUP, "IMG_2.jpg": PARTIAL, "IMG_2.NEF": PARTIAL,
                          "IMG_3.jpg": NEW, "photo [edit].jpg": NEW}
    assert "Already in library: identical (hash) – 2026/07/IMG_1.jpg" in s.duplicate_text("IMG_1.jpg")
    assert "of this pair is" in s.duplicate_text("IMG_2.NEF")
    assert s.duplicate_text("IMG_3.jpg") == "New: not in library"
    assert s.library_status() == ("3 files in library index", False)


def test_filter_and_next_duplicate(lib_session, folder):
    s = lib_session
    s.open_workspace(str(folder))
    s.last()
    s.move(-1)                                        # IMG_3.jpg
    s.set_filter("new")
    assert s.filenames == ["IMG_2.jpg", "IMG_2.NEF", "IMG_3.jpg", "photo [edit].jpg"]
    assert s.selected == "IMG_3.jpg"
    s.set_filter("dup")
    assert s.filenames == ["IMG_1.jpg", "IMG_1.NEF"] and s.selected == "IMG_1.jpg"
    s.set_filter("all")
    s.last()
    s.next_duplicate()                                # wraps around
    assert s.selected == "IMG_1.jpg"
    s.next_duplicate()                                # skips the RAW of the same unit, partial counts
    assert s.selected == "IMG_2.jpg"


def test_filter_is_ignored_without_duplicate_check(session, folder):
    session.open_workspace(str(folder))
    session.set_filter("dup")
    assert len(session.filenames) == 6
    session.next_duplicate()
    assert "Duplicate check is off" in messages(session) and not session.console.visible


def test_compare_loads_the_library_image_lazily_with_cache(lib_session, folder, monkeypatch):
    s = lib_session
    loads = []
    real = library.load_library_image
    monkeypatch.setattr(library, "load_library_image", lambda root, entry: loads.append(entry.path) or
                        real(root, entry))
    s.open_workspace(str(folder))
    s.toggle_compare()
    assert s.compare_on and s.compare.filename == "IMG_1.jpg"
    assert s.compare.library_preview[:2] == b"\xff\xd8" and s.compare.info == "Identical (hash)"
    assert loads == ["2026/07/IMG_1.jpg", "2025/IMG_2.jpg"]     # the next duplicate is preloaded
    s.move(1)                                                   # IMG_2.jpg: from the cache
    assert s.compare.filename == "IMG_2.jpg" and s.compare.library_preview
    assert loads == ["2026/07/IMG_1.jpg", "2025/IMG_2.jpg"]
    s.move(1)                                                   # IMG_3.jpg is new: no compare view
    assert s.compare is None
    s.toggle_compare()
    assert not s.compare_on


def test_compare_captions_show_both_full_paths(lib_session, lib, folder):
    s = lib_session
    s.open_workspace(str(folder))
    s.toggle_compare()
    own, lib_caption = s.compare_captions("IMG_1.jpg", s.compare.entry, "64x48", "2026-07-01")
    own_path, own_details = own.split("\n")
    lib_path, lib_details = lib_caption.split("\n")
    assert own_path == os.path.join(str(folder), "IMG_1.jpg")
    assert lib_path == os.path.join(lib, "2026", "07", "IMG_1.jpg") and os.path.isfile(lib_path)
    assert "64x48" in own_details and "2026-07-01" in own_details and "B" in own_details  # size
    assert "B" in lib_details


def test_compare_reports_a_missing_library_file(lib_session, lib, folder):
    os.remove(os.path.join(lib, "2026", "07", "IMG_1.jpg"))
    s = lib_session
    s.open_workspace(str(folder))
    s.toggle_compare()
    assert "Rescan" in s.compare.message and s.compare.library_preview is None


def test_unreachable_library_keeps_flags_but_disables_compare(lib, config, folder):
    os.rename(lib, lib + "_offline")
    s = core.Session(config)
    s.check_library()
    s.open_workspace(str(folder))
    assert s.statuses["IMG_1.jpg"] == DUP
    assert s.compare_unavailable_reason() == "library not reachable"
    assert s.library_status()[1] and "Library not reachable" in s.library_status()[0]
    s.toggle_compare()
    assert not s.compare_on and "Compare mode is not available" in messages(s)
    assert not s.console.visible                      # away from home is normal: no popup


def test_compare_switches_off_when_the_library_goes_away(lib_session, lib, folder):
    s = lib_session
    s.open_workspace(str(folder))
    s.toggle_compare()
    os.rename(lib, lib + "_offline")
    s.watch_library()
    assert not s.compare_on and "compare mode switched off" in messages(s)


def test_database_unreachable_original_features_still_work(tmp_path, config, folder):
    library.LibrarySettings(path=str(tmp_path), backend=library.BACKEND_POSTGRES, pg_host="127.0.0.1",
                            pg_port=9, pg_user="imagetool", config_dir=config).save()
    s = core.Session(config)
    s.CHECK_TIMEOUT = 1
    s.check_library()
    s.open_workspace(str(folder))
    assert s.statuses == {} and "duplicate check off" in s.library_status()[0]
    s.toggle_tag(TAG_DELETE)
    s.move_files()
    assert sorted(os.listdir(folder / "DELETE")) == ["IMG_1.NEF", "IMG_1.jpg"]


def test_tag_duplicates_for_delete(lib_session, folder):
    s = lib_session
    s.open_workspace(str(folder))
    s.tag_duplicates_for_delete()
    assert s.tags == {"IMG_1.jpg": [TAG_DELETE], "IMG_1.NEF": [TAG_DELETE]}
    assert "only partly in the library" in messages(s)


def test_change_library_path_scans_and_persists(tmp_path, config, folder):
    lib = tmp_path / "ALL"
    copy_into_library(str(lib), folder, "IMG_3.jpg", "x/IMG_3.jpg")
    s = core.Session(config)
    s.check_library(force_db=True)
    assert s.library_status() == ("No library set", False)
    s.open_workspace(str(folder))
    s.change_library_path(str(lib))
    assert s.lib_state.count == 1 and s.statuses["IMG_3.jpg"] == DUP
    assert library.LibrarySettings.load(config).path == str(lib)
    copy_into_library(str(lib), folder, "photo [edit].jpg", "y/photo.jpg")
    s.start_scan()
    assert s.lib_state.count == 2 and "Library scan finished: 1 new/changed" in messages(s)


def test_apply_library_settings_rechecks_only_on_change(lib_session):
    s = lib_session
    same = library.LibrarySettings.load(s.config)
    assert s.apply_library_settings(same)
    other = library.LibrarySettings.load(s.config)
    other.sqlite_path = os.path.join(s.config, "other.db")
    assert s.apply_library_settings(other)
    assert s.lib_settings.sqlite_path.endswith("other.db") and s.lib_state.count == 0
