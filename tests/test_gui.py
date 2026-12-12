"""Drive the real Tk app on a temporary folder.

Needs a display. In CI they run under `xvfb-run`; without a usable display they are skipped.
"""
import gc
import json
import os
import shutil
import subprocess
import sys
import time
import tkinter as tk
import tkinter.font as tkfont

import pytest
from PIL import Image

import library
import main
from fileops import DUP, NEW, PARTIAL, TAG_DELETE, TAG_OUTTAKE

# Same as main.py's __main__: the ibus XIM bridge can crash Tk on startup.
os.environ["XMODIFIERS"] = "@im=none"


def _display_works() -> bool:
    # Probe in a subprocess: a broken X connection kills the process instead of raising.
    probe = subprocess.run([sys.executable, "-c", "import tkinter; tkinter.Tk().destroy()"],
                           capture_output=True, timeout=30)
    return probe.returncode == 0


pytestmark = pytest.mark.skipif(not _display_works(), reason="no usable display for Tk")


def make_image(path, color="red"):
    Image.new("RGB", (40, 30), color).save(path)


@pytest.fixture
def folder(tmp_path):
    ws = tmp_path / "photos"
    ws.mkdir()
    for name in ["IMG_1.jpg", "IMG_2.jpg", "IMG_3.jpg", "photo [edit].jpg"]:
        make_image(ws / name)
    for name in ["IMG_1.NEF", "IMG_2.NEF"]:
        (ws / name).write_bytes(b"raw")
    return ws


@pytest.fixture
def app(tmp_path, monkeypatch):
    # keep the real workspace list untouched
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("APPDATA", str(tmp_path / "config"))
    monkeypatch.setattr(main.messagebox, "askyesno", lambda *a, **k: True)
    root = tk.Tk()
    application = main.ImageBrowserApp(root)
    yield application
    application.quit()
    root.destroy()
    gc.collect()  # free Tk objects here, not later in some background thread


def select(app, idx):
    """Select an entry like a click or arrow key does."""
    app.file_list.select(idx)
    app.on_image_select(None)


def selected(app):
    idx = app.file_list.selected_index()
    return app.filenames[idx] if idx >= 0 else None


def shown(app, filename, tag=""):
    """The list entry for a file: icon column (blank without tag) + name."""
    icon = app.TAG_ICONS.get(tag, "")
    entry = app.file_list.row_text(app.filenames.index(filename))
    assert entry.startswith(icon) and entry.endswith(filename)
    return app._icon_prefixes()[tag] + filename


def entries(app):
    return [app.file_list.row_text(i) for i in range(app.file_list.size())]


def console(app):
    return app.console.get("1.0", tk.END)


# ---------- opening a workspace ----------

def test_open_workspace_lists_files_and_remembers_folder(app, folder):
    app.open_workspace(str(folder))
    assert app.filenames == ["IMG_1.jpg", "IMG_1.NEF", "IMG_2.jpg", "IMG_2.NEF",
                             "IMG_3.jpg", "photo [edit].jpg"]
    assert entries(app) == [shown(app, f) for f in app.filenames]
    assert selected(app) == "IMG_1.jpg"
    assert app.workspaces.folders == [str(folder)]
    assert main.WorkspaceStore().folders == [str(folder)]


def test_folder_with_only_raw_files(app, tmp_path):
    (tmp_path / "a.nef").write_bytes(b"raw")
    app.open_workspace(str(tmp_path))
    assert selected(app) is None
    assert "Only RAW files" in app.preview_label.cget("text")


def test_corrupt_tags_file_is_reported(app, folder):
    (folder / ".image_tags.json").write_text("{broken")
    app.open_workspace(str(folder))
    assert "Could not read .image_tags.json" in console(app)


# ---------- navigation ----------

def test_arrow_down_and_up_skip_raw_files(app, folder):
    app.open_workspace(str(folder))
    select(app, 1)                         # down from IMG_1.jpg onto IMG_1.NEF
    assert selected(app) == "IMG_2.jpg"
    select(app, 3)                         # down onto IMG_2.NEF
    assert selected(app) == "IMG_3.jpg"
    select(app, 3)                         # up onto IMG_2.NEF
    assert selected(app) == "IMG_2.jpg"
    assert app.preview_label.cget("image")  # a preview is shown


# ---------- tagging ----------

def test_tagging_marks_jpg_and_raw_and_keeps_selection(app, folder):
    app.open_workspace(str(folder))
    select(app, 2)                         # IMG_2.jpg
    app.toggle_tag(TAG_OUTTAKE)

    assert app.tags == {"IMG_2.jpg": [TAG_OUTTAKE], "IMG_2.NEF": [TAG_OUTTAKE]}
    assert app.file_list.row_text(2) == shown(app, "IMG_2.jpg", TAG_OUTTAKE)
    assert app.file_list.row_text(3) == shown(app, "IMG_2.NEF", TAG_OUTTAKE)
    assert app.filenames[2] == "IMG_2.jpg"  # display text does not leak into names
    assert selected(app) == "IMG_2.jpg"

    app.toggle_tag(TAG_OUTTAKE)                   # pressing [1] again removes the tag
    assert app.tags == {}
    assert app.file_list.row_text(2) == shown(app, "IMG_2.jpg")


def test_tags_survive_reopening_the_folder(app, folder):
    app.open_workspace(str(folder))
    select(app, 5)                         # photo [edit].jpg
    app.toggle_tag(TAG_OUTTAKE)
    app.open_workspace(str(folder))
    assert app.file_list.row_text(5) == shown(app, "photo [edit].jpg", TAG_OUTTAKE)


# ---------- actions ----------

def test_move_outtakes_moves_files_and_refreshes_list(app, folder):
    (folder / "OUTTAKES").mkdir()
    make_image(folder / "OUTTAKES" / "IMG_3.jpg", "blue")  # name clash
    app.open_workspace(str(folder))
    for name in ["IMG_1.jpg", "IMG_3.jpg", "photo [edit].jpg"]:
        select(app, app.filenames.index(name))
        app.toggle_tag(TAG_OUTTAKE)

    app.move_outtakes()

    assert app.filenames == ["IMG_2.jpg", "IMG_2.NEF", "IMG_3.jpg"]
    assert sorted(os.listdir(folder / "OUTTAKES")) == ["IMG_1.NEF", "IMG_1.jpg", "IMG_3.jpg",
                                                       "photo [edit].jpg"]
    with Image.open(folder / "OUTTAKES" / "IMG_3.jpg") as kept:
        r, g, b = kept.getpixel((0, 0))
        assert b > 200 and r < 50  # still the blue earlier outtake, not overwritten (JPEG is lossy)
    assert app.tags == {"IMG_3.jpg": [TAG_OUTTAKE]}
    assert app.file_list.row_text(2) == shown(app, "IMG_3.jpg", TAG_OUTTAKE)
    text = console(app)
    assert "3 file(s) moved" in text and "skipped" in text and "IMG_3.jpg" in text


def test_move_outtakes_without_tags(app, folder):
    app.open_workspace(str(folder))
    app.move_outtakes()
    assert "no files are currently tagged" in console(app)
    assert not (folder / "OUTTAKES").exists()


def test_move_raw_files(app, folder):
    app.open_workspace(str(folder))
    app.move_all_nef_to_raw_dir()
    assert sorted(os.listdir(folder / "RAW")) == ["IMG_1.NEF", "IMG_2.NEF"]
    assert app.filenames == ["IMG_1.jpg", "IMG_2.jpg", "IMG_3.jpg", "photo [edit].jpg"]
    assert "moved 2 NEF file(s)" in console(app)


def test_remove_all_tags(app, folder):
    app.open_workspace(str(folder))
    app.toggle_tag(TAG_OUTTAKE)
    app.remove_all_tags()
    assert app.tags == {}
    assert not any("😞" in e for e in entries(app))
    assert "removed tags from 2 file(s)" in console(app)


def test_actions_need_an_open_folder(app):
    app.move_outtakes()
    app.move_all_nef_to_raw_dir()
    app.remove_all_tags()
    assert console(app).count("Please open a folder first.") == 3


# ---------- delete tag and "Move files" ----------

def press(app, key):
    """Send a key press to the file list, like the user does."""
    app.file_list.focus_force()
    app.file_list.update()
    app.file_list.event_generate(f"<KeyPress-{key}>")
    app.file_list.update()


def test_keys_1_and_2_tag_outtake_and_delete(app, folder):
    app.open_workspace(str(folder))
    select(app, 2)                         # IMG_2.jpg
    press(app, "2")
    assert app.tags == {"IMG_2.jpg": [TAG_DELETE], "IMG_2.NEF": [TAG_DELETE]}
    assert app.file_list.row_text(3) == shown(app, "IMG_2.NEF", TAG_DELETE)
    assert app.file_list.row_tags(2) == ("tagged", TAG_DELETE)  # bold + red

    press(app, "1")                        # switching to outtake replaces delete
    assert app.tags == {"IMG_2.jpg": [TAG_OUTTAKE], "IMG_2.NEF": [TAG_OUTTAKE]}
    assert app.file_list.row_tags(2) == ("tagged", TAG_OUTTAKE)

    press(app, "1")                        # and pressing it again removes it
    assert app.tags == {}
    assert app.file_list.row_tags(2) == ()
    assert selected(app) == "IMG_2.jpg"


def test_move_files_moves_outtakes_and_deletes(app, folder):
    app.open_workspace(str(folder))
    select(app, 0)                         # IMG_1.jpg (+ NEF)
    app.toggle_tag(TAG_DELETE)
    select(app, 4)                         # IMG_3.jpg
    app.toggle_tag(TAG_OUTTAKE)

    app.move_files()

    assert sorted(os.listdir(folder / "DELETE")) == ["IMG_1.NEF", "IMG_1.jpg"]
    assert sorted(os.listdir(folder / "OUTTAKES")) == ["IMG_3.jpg"]
    assert app.filenames == ["IMG_2.jpg", "IMG_2.NEF", "photo [edit].jpg"]
    assert app.tags == {}
    text = console(app)
    assert "Move to DELETE: 2 file(s) moved" in text
    assert "Move to OUTTAKES: 1 file(s) moved" in text


def test_move_outtakes_leaves_delete_tags_alone(app, folder):
    app.open_workspace(str(folder))
    app.toggle_tag(TAG_DELETE)             # IMG_1.jpg (+ NEF)
    app.move_outtakes()
    assert not (folder / "DELETE").exists()
    assert app.tags == {"IMG_1.jpg": [TAG_DELETE], "IMG_1.NEF": [TAG_DELETE]}


def test_move_files_without_tags(app, folder):
    app.open_workspace(str(folder))
    app.move_files()
    assert "Move files: no files are currently tagged" in console(app)



# ---------- "Open folder" menu ----------

def test_open_folder_menu_opens_current_folder(app, folder, monkeypatch):
    opened = []
    monkeypatch.setattr(main.fileops, "open_in_file_browser", opened.append)
    menubar = app.root.nametowidget(app.root.cget("menu"))
    labels = [menubar.entrycget(i, "label") if menubar.type(i) != "tearoff" else None
              for i in range(menubar.index("end") + 1)]
    assert "Open folder" in labels

    menubar.invoke(labels.index("Open folder"))
    assert opened == [] and "Please open a folder first." in console(app)

    app.open_workspace(str(folder))
    menubar.invoke(labels.index("Open folder"))
    assert opened == [str(folder)]


def test_open_folder_reports_errors(app, folder, monkeypatch):
    def fail(path):
        raise FileNotFoundError("xdg-open not found")
    monkeypatch.setattr(main.fileops, "open_in_file_browser", fail)
    app.open_workspace(str(folder))
    app.show_in_file_browser()
    assert "Could not open the file browser: xdg-open not found" in console(app)



# ---------- icons ----------

def test_icons_in_front_and_names_aligned(app, folder):
    app.open_workspace(str(folder))
    app.toggle_tag(TAG_OUTTAKE)            # IMG_1.jpg + IMG_1.NEF
    select(app, 2)
    app.toggle_tag(TAG_DELETE)             # IMG_2.jpg + IMG_2.NEF

    rows = entries(app)
    assert rows[0].startswith("😞") and rows[2].startswith("🗑")
    assert not rows[4].lstrip().startswith(("😞", "🗑"))  # untagged: blank column

    fl = app.file_list
    widths = {(fl.bold_font if fl.row_tags(i) else fl.font).measure(e[:len(e) - len(f)])
              for i, (e, f) in enumerate(zip(rows, app.filenames))}
    assert max(widths) - min(widths) <= 3  # names start at (almost) the same x position



def test_tagged_rows_are_bold_and_coloured(app, folder):
    app.open_workspace(str(folder))
    app.toggle_tag(TAG_OUTTAKE)            # IMG_1.jpg + IMG_1.NEF
    fl = app.file_list
    assert fl.row_tags(0) == ("tagged", TAG_OUTTAKE) and fl.row_tags(2) == ()
    assert fl.bold_font.actual("weight") == "bold"
    assert str(fl.tag_configure("tagged", "font")) == str(fl.bold_font)
    assert str(fl.tag_configure(TAG_OUTTAKE, "foreground")) == app.TAG_COLORS[TAG_OUTTAKE]
    assert fl.bold_font.actual("size") == fl.font.actual("size")  # bold, not bigger
    assert str(fl.tag_configure(TAG_DELETE, "foreground")) == app.TAG_COLORS[TAG_DELETE]


def test_arrow_keys_move_through_list(app, folder):
    app.open_workspace(str(folder))
    press(app, "Down")                     # IMG_1.jpg -> (skip IMG_1.NEF) -> IMG_2.jpg
    assert selected(app) == "IMG_2.jpg"
    press(app, "Down")                     # skip IMG_2.NEF
    assert selected(app) == "IMG_3.jpg"
    press(app, "Up")
    assert selected(app) == "IMG_2.jpg"


# ---------- library: duplicate check and compare mode ----------

def wait_until(app, condition, timeout=10):
    """Let the Tk loop run (background results arrive through it) until condition() holds."""
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        app.root.update()
        if condition():
            return
        time.sleep(0.02)
    raise AssertionError("timed out waiting")


def copy_into_library(lib, folder, name, rel):
    os.makedirs(os.path.dirname(os.path.join(lib, rel)), exist_ok=True)
    shutil.copy2(folder / name, os.path.join(lib, rel))


@pytest.fixture
def lib_setup(tmp_path, folder, monkeypatch):
    """A library holding IMG_1.jpg + IMG_1.NEF and IMG_2.jpg (not IMG_2.NEF), indexed
    into the local SQLite file of a test config folder."""
    config = tmp_path / "config"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config))
    monkeypatch.setenv("APPDATA", str(config))
    lib = str(tmp_path / "library")
    # the plain fixture's files share content; make every one unique
    for name, color in (("IMG_2.jpg", "green"), ("IMG_3.jpg", "blue"), ("photo [edit].jpg", "yellow")):
        make_image(folder / name, color)
    (folder / "IMG_2.NEF").write_bytes(b"raw2")
    copy_into_library(lib, folder, "IMG_1.jpg", "2026/07/IMG_1.jpg")
    copy_into_library(lib, folder, "IMG_1.NEF", "2026/07/IMG_1.NEF")
    copy_into_library(lib, folder, "IMG_2.jpg", "2025/IMG_2.jpg")
    settings = library.LibrarySettings(path=lib, config_dir=os.path.join(config, "simple_image_tool"))
    settings.save()
    with settings.open_store() as store:
        library.scan_library(lib, store, threading_event())
    return lib


def threading_event():
    import threading
    return threading.Event()


@pytest.fixture
def lib_app(lib_setup, app_factory):
    return app_factory()


@pytest.fixture
def app_factory(monkeypatch):
    """Create the app after the test prepared its config (the plain `app` fixture is too early)."""
    monkeypatch.setattr(main.messagebox, "askyesno", lambda *a, **k: True)
    made = []

    def make():
        root = tk.Tk()
        made.append(main.ImageBrowserApp(root))
        return made[-1]
    yield make
    for application in made:
        application.quit()
        application.root.destroy()
    gc.collect()


def open_and_check(app, folder):
    app.open_workspace(str(folder))
    wait_until(app, lambda: app.statuses and not app.dup_checking)


def test_duplicates_marked_from_index_with_jpg_raw_as_one_unit(lib_app, folder):
    open_and_check(lib_app, folder)
    assert lib_app.statuses == {"IMG_1.jpg": DUP, "IMG_1.NEF": DUP, "IMG_2.jpg": PARTIAL,
                                "IMG_2.NEF": PARTIAL, "IMG_3.jpg": NEW, "photo [edit].jpg": NEW}
    rows = entries(lib_app)
    assert rows[0].lstrip().startswith("=") and rows[0].endswith("IMG_1.jpg")
    assert rows[2].lstrip().startswith("≈")
    assert not rows[4].strip().startswith(("=", "≈"))
    assert DUP in lib_app.file_list.row_tags(0)
    assert "Duplicate check: 3 of 6 files already in library" in console(lib_app)
    assert "Duplicate check: on" in lib_app.status_label.cget("text")
    assert "Already in library: identical (hash)" in lib_app.info_label.cget("text")
    assert "2026/07/IMG_1.jpg" in lib_app.info_label.cget("text")


def test_filter_and_next_duplicate(lib_app, folder):
    open_and_check(lib_app, folder)
    select(lib_app, 4)                                   # IMG_3.jpg
    lib_app.filter_var.set("new")
    lib_app.apply_filter()
    assert lib_app.filenames == ["IMG_2.jpg", "IMG_2.NEF", "IMG_3.jpg", "photo [edit].jpg"]
    assert selected(lib_app) == "IMG_3.jpg"              # selection kept
    lib_app.filter_var.set("dup")
    lib_app.apply_filter()
    assert lib_app.filenames == ["IMG_1.jpg", "IMG_1.NEF"]
    assert selected(lib_app) == "IMG_1.jpg"
    lib_app.filter_var.set("all")
    lib_app.apply_filter()

    select(lib_app, 4)                                   # IMG_3.jpg
    press(lib_app, "d")                                  # wraps to the first (partial counts)
    assert selected(lib_app) == "IMG_1.jpg"
    press(lib_app, "d")                                  # skips the RAW file of the same unit
    assert selected(lib_app) == "IMG_2.jpg"


def test_filter_is_disabled_without_duplicate_check(app, folder):
    app.open_workspace(str(folder))
    assert all(b.cget("state") == tk.DISABLED for b in app.filter_buttons)
    press(app, "d")
    assert "Duplicate check is off" in console(app)


def count_library_loads(monkeypatch):
    loads = []
    real = library.load_library_image

    def counting(root, entry, *a, **k):
        loads.append(entry.path)
        return real(root, entry, *a, **k)
    monkeypatch.setattr(main.library, "load_library_image", counting)
    return loads


def test_compare_off_never_opens_library_files(lib_setup, app_factory, folder, monkeypatch):
    loads = count_library_loads(monkeypatch)
    app = app_factory()
    assert app.compare_on is False
    open_and_check(app, folder)
    for i in range(len(app.filenames)):
        select(app, i)
    app.filter_var.set("dup")
    app.apply_filter()
    press(app, "d")
    app.root.update()
    assert loads == []
    with open(os.path.join(app.lib_settings.config_dir, "library.json")) as f:
        assert not any("compare" in key for key in json.load(f))  # never persisted


def test_compare_on_loads_library_image_lazily_with_cache(lib_setup, app_factory, folder, monkeypatch):
    loads = count_library_loads(monkeypatch)
    app = app_factory()
    open_and_check(app, folder)
    wait_until(app, lambda: app.lib_state.library)
    select(app, 0)                                       # IMG_1.jpg, a duplicate
    press(app, "c")
    assert app.compare_on and "ON" in app.compare_button.cget("text")
    image_label, caption = app.compare_panes["library"]
    wait_until(app, lambda: image_label.cget("image"))
    assert "2026/07/IMG_1.jpg" in caption.cget("text")
    assert app.compare_panes["workspace"][0].cget("image")
    assert app.info_label.cget("text") == "Identical (hash)"
    wait_until(app, lambda: "2025/IMG_2.jpg" in app.lib_cache)  # next duplicate pre-loaded
    assert loads == ["2026/07/IMG_1.jpg", "2025/IMG_2.jpg"]

    select(app, 2)                                       # IMG_2.jpg: from the cache
    select(app, 0)                                       # back: from the cache too
    app.root.update()
    assert loads == ["2026/07/IMG_1.jpg", "2025/IMG_2.jpg"]
    select(app, 4)                                       # IMG_3.jpg is new: normal preview
    assert not app.compare_frame.winfo_manager() and "New: not in library" in app.info_label.cget("text")


def test_compare_reports_changed_and_missing_library_files(lib_setup, lib_app, folder):
    make_image(os.path.join(lib_setup, "2026", "07", "IMG_1.jpg"), "yellow")  # changed after the scan
    os.remove(os.path.join(lib_setup, "2025", "IMG_2.jpg"))                   # gone after the scan
    open_and_check(lib_app, folder)
    wait_until(lib_app, lambda: lib_app.lib_state.library)
    select(lib_app, 0)
    lib_app.toggle_compare()
    wait_until(lib_app, lambda: "changed since the last scan" in lib_app.info_label.cget("text"))
    select(lib_app, 2)
    image_label = lib_app.compare_panes["library"][0]
    wait_until(lib_app, lambda: "No longer in the library" in image_label.cget("text"))
    assert "Rescan" in image_label.cget("text")


def test_library_unreachable_keeps_flags_but_disables_compare(lib_setup, app_factory, folder):
    os.rename(lib_setup, lib_setup + "_offline")
    app = app_factory()
    open_and_check(app, folder)                          # flags come from the index alone
    wait_until(app, lambda: not app.lib_checking)
    assert app.statuses["IMG_1.jpg"] == DUP
    assert app.compare_button.cget("state") == tk.DISABLED
    assert "library not reachable" in app.compare_reason.cget("text")
    assert "Library: not reachable" in app.status_label.cget("text")
    select(app, 0)
    press(app, "c")
    assert not app.compare_on and "Compare mode is not available" in console(app)


def test_compare_switches_off_when_library_goes_away(lib_setup, lib_app, folder):
    open_and_check(lib_app, folder)
    wait_until(lib_app, lambda: lib_app.lib_state.library)
    lib_app.toggle_compare()
    os.rename(lib_setup, lib_setup + "_offline")         # e.g. the network drops
    lib_app.lib_cache.clear()
    select(lib_app, 0)
    wait_until(lib_app, lambda: not lib_app.compare_on)
    assert "compare mode switched off" in console(lib_app)
    assert lib_app.compare_button.cget("state") == tk.DISABLED


def test_database_unreachable_original_features_still_work(tmp_path, folder, app_factory, monkeypatch):
    config = tmp_path / "config"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config))
    monkeypatch.setenv("APPDATA", str(config))
    library.LibrarySettings(path=str(tmp_path), backend=library.BACKEND_POSTGRES, pg_host="127.0.0.1",
                            pg_port=9, pg_user="imagetool",
                            config_dir=os.path.join(config, "simple_image_tool")).save()
    monkeypatch.setattr(main.ImageBrowserApp, "CHECK_TIMEOUT", 1)
    app = app_factory()
    app.open_workspace(str(folder))
    wait_until(app, lambda: not app.lib_checking)
    assert "Database: not reachable" in app.status_label.cget("text")
    assert "Duplicate check: off" in app.status_label.cget("text")
    assert "Database not reachable" in console(app)
    assert app.statuses == {} and entries(app) == [shown(app, f) for f in app.filenames]

    select(app, 0)                                       # the usual tag + move flow
    press(app, "2")
    select(app, 4)
    press(app, "1")
    app.move_files()
    assert sorted(os.listdir(folder / "DELETE")) == ["IMG_1.NEF", "IMG_1.jpg"]
    assert sorted(os.listdir(folder / "OUTTAKES")) == ["IMG_3.jpg"]
    assert "Move to DELETE: 2 file(s) moved and verified" in console(app)


def test_hanging_library_path_never_blocks(lib_setup, app_factory, folder, monkeypatch):
    real_isdir = os.path.isdir

    def hanging_isdir(path):
        if str(path).startswith(lib_setup):
            time.sleep(5)                                # a dead network mount
        return real_isdir(path)
    monkeypatch.setattr(library.os.path, "isdir", hanging_isdir)
    monkeypatch.setattr(main.ImageBrowserApp, "CHECK_TIMEOUT", 0.5)
    start = time.monotonic()
    app = app_factory()
    app.open_workspace(str(folder))
    assert time.monotonic() - start < 2                  # the workspace opened right away
    assert app.filenames and selected(app) == "IMG_1.jpg"
    assert "checking" in app.status_label.cget("text")
    wait_until(app, lambda: not app.lib_checking)
    assert "Library: not reachable" in app.status_label.cget("text")
    wait_until(app, lambda: app.statuses)                # the database is fine: flags still come


def test_check_again_enables_duplicate_check_without_restart(lib_setup, app_factory, folder, monkeypatch):
    real_open = library.LibrarySettings.open_store

    def down(self, *a, **k):
        raise library.StoreError("server down")
    monkeypatch.setattr(library.LibrarySettings, "open_store", down)
    app = app_factory()
    app.open_workspace(str(folder))
    wait_until(app, lambda: not app.lib_checking)
    assert app.statuses == {} and "server down" in console(app)

    monkeypatch.setattr(library.LibrarySettings, "open_store", real_open)
    app.retry_button.invoke()                            # "Check again"
    wait_until(app, lambda: app.statuses and not app.dup_checking)
    assert app.statuses["IMG_1.jpg"] == DUP


def test_tag_duplicates_for_delete_then_move(lib_app, folder):
    open_and_check(lib_app, folder)
    lib_app.tag_duplicates_for_delete()
    assert lib_app.tags == {"IMG_1.jpg": [TAG_DELETE], "IMG_1.NEF": [TAG_DELETE]}
    assert "only partly in the library and were not tagged" in console(lib_app)
    lib_app.move_files()
    assert sorted(os.listdir(folder / "DELETE")) == ["IMG_1.NEF", "IMG_1.jpg"]
    assert lib_app.statuses["IMG_2.jpg"] == PARTIAL      # remaining files keep their flags


def test_library_settings_change_path_scans_and_persists(tmp_path, folder, app_factory, monkeypatch):
    config = tmp_path / "config"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config))
    monkeypatch.setenv("APPDATA", str(config))
    lib = tmp_path / "ALL"
    copy_into_library(str(lib), folder, "IMG_3.jpg", "x/IMG_3.jpg")
    app = app_factory()
    wait_until(app, lambda: not app.lib_checking)
    assert "Library: not set" in app.status_label.cget("text")
    app.open_workspace(str(folder))

    app.open_library_settings()
    dialog = app.library_dialog
    assert dialog.rescan_button.cget("state") == tk.DISABLED
    dialog.path_var.set(str(lib))
    wait_until(app, lambda: dialog.change_button.cget("state") == tk.NORMAL)  # database probed
    dialog.change_button.invoke()
    wait_until(app, lambda: app.scan_cancel is None and not app.lib_checking and app.lib_state.count == 1)
    wait_until(app, lambda: app.statuses.get("IMG_3.jpg") == DUP)
    assert "1 files indexed" in dialog.count_label.cget("text")
    assert "Last scan: never" not in dialog.count_label.cget("text")
    assert dialog.rescan_button.cget("state") == tk.NORMAL
    dialog.close()
    assert library.LibrarySettings.load(app.lib_settings.config_dir).path == str(lib)

    copy_into_library(str(lib), folder, "photo [edit].jpg", "y/photo.jpg")
    app.open_library_settings()
    app.library_dialog.rescan_button.invoke()            # incremental: only the new file
    wait_until(app, lambda: app.scan_cancel is None and app.lib_state.count == 2)
    assert "1 new/changed file(s) indexed, 0 removed, 1 unchanged" in console(app)


def test_scan_runs_in_background_and_can_be_cancelled(lib_setup, lib_app, monkeypatch):
    started = threading_event()
    release = threading_event()
    real_hash = library.fileops.file_hash

    def slow_hash(path):
        started.set()
        release.wait(5)
        return real_hash(path)
    monkeypatch.setattr(library.fileops, "file_hash", slow_hash)
    for i in range(3):
        make_image(os.path.join(lib_setup, f"new{i}.jpg"), "white")
    wait_until(lib_app, lambda: not lib_app.lib_checking)
    begin = time.monotonic()
    lib_app.start_scan()
    assert time.monotonic() - begin < 1                  # returns at once, the UI keeps running
    assert started.wait(5)
    lib_app.cancel_scan()
    release.set()
    wait_until(lib_app, lambda: lib_app.scan_cancel is None)
    assert "Library scan cancelled" in console(lib_app)
