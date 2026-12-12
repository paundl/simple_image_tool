import os

import pytest

import fileops
from fileops import TAG_DELETE, TAG_OUTTAKE


def write(path, content=b"data"):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(content)


def read(path):
    with open(path, "rb") as f:
        return f.read()


# ---------- tags ----------

def test_load_tags_missing_file_is_not_an_error(tmp_path):
    assert fileops.load_tags(str(tmp_path / "nope.json")) == ({}, "")


def test_load_tags_reports_corrupt_file(tmp_path):
    path = tmp_path / ".image_tags.json"
    path.write_text("{not json")
    tags, error = fileops.load_tags(str(path))
    assert tags == {}
    assert ".image_tags.json" in error


def test_load_tags_rejects_wrong_structure(tmp_path):
    path = tmp_path / "t.json"
    path.write_text("[1, 2]")
    tags, error = fileops.load_tags(str(path))
    assert tags == {} and error


def test_save_and_load_roundtrip_drops_empty(tmp_path):
    path = str(tmp_path / "t.json")
    fileops.save_tags(path, {"a.jpg": [TAG_OUTTAKE], "b.jpg": []})
    assert fileops.load_tags(path) == ({"a.jpg": [TAG_OUTTAKE]}, "")


def test_toggle_tag_tags_jpg_and_raw_together():
    tags = {}
    files = ["IMG_1.jpg", "IMG_1.NEF", "IMG_2.jpg"]
    group = fileops.toggle_tag(tags, files, "IMG_1.jpg", TAG_OUTTAKE)
    assert group == ["IMG_1.jpg", "IMG_1.NEF"]
    assert tags == {"IMG_1.jpg": [TAG_OUTTAKE], "IMG_1.NEF": [TAG_OUTTAKE]}

    fileops.toggle_tag(tags, files, "IMG_1.jpg", TAG_OUTTAKE)
    assert tags == {}


def test_toggle_tag_handles_brackets_in_names():
    tags = {}
    files = ["photo [edit].jpg", "photo.jpg"]
    fileops.toggle_tag(tags, files, "photo [edit].jpg", TAG_OUTTAKE)
    assert tags == {"photo [edit].jpg": [TAG_OUTTAKE]}


# ---------- move_verified ----------

def test_move_verified_moves_and_keeps_content(tmp_path):
    src, dst = tmp_path / "a.jpg", tmp_path / "out" / "a.jpg"
    write(str(src), b"pixels")
    os.makedirs(dst.parent)
    assert fileops.move_verified(str(src), str(dst)) is True
    assert not src.exists() and read(dst) == b"pixels"


def test_move_verified_never_overwrites(tmp_path):
    src, dst = tmp_path / "a.jpg", tmp_path / "b.jpg"
    write(str(src), b"new")
    write(str(dst), b"old")
    with pytest.raises(FileExistsError):
        fileops.move_verified(str(src), str(dst))
    assert read(src) == b"new" and read(dst) == b"old"


def test_move_verified_keeps_original_on_hash_mismatch(tmp_path, monkeypatch):
    src, dst = tmp_path / "a.jpg", tmp_path / "b.jpg"
    write(str(src), b"pixels")
    hashes = iter(["aaa", "bbb"])
    monkeypatch.setattr(fileops, "file_hash", lambda p: next(hashes))
    assert fileops.move_verified(str(src), str(dst)) is False
    assert src.exists() and not dst.exists()


# ---------- move_outtakes ----------

def test_move_outtakes_moves_tagged_only(tmp_path):
    folder = str(tmp_path)
    write(os.path.join(folder, "bad.jpg"), b"bad")
    write(os.path.join(folder, "good.jpg"), b"good")
    tags = {"bad.jpg": [TAG_OUTTAKE]}

    report = fileops.move_outtakes(folder, tags)

    assert report.moved == ["bad.jpg"] and not report.failed
    assert read(os.path.join(folder, "OUTTAKES", "bad.jpg")) == b"bad"
    assert os.path.exists(os.path.join(folder, "good.jpg"))
    assert tags == {}


def test_move_outtakes_does_not_overwrite_existing_outtake(tmp_path):
    folder = str(tmp_path)
    write(os.path.join(folder, "OUTTAKES", "IMG_1.jpg"), b"earlier outtake")
    write(os.path.join(folder, "IMG_1.jpg"), b"new photo")
    tags = {"IMG_1.jpg": [TAG_OUTTAKE]}

    report = fileops.move_outtakes(folder, tags)

    assert report.existing == ["IMG_1.jpg"] and report.moved == []
    assert read(os.path.join(folder, "OUTTAKES", "IMG_1.jpg")) == b"earlier outtake"
    assert read(os.path.join(folder, "IMG_1.jpg")) == b"new photo"
    assert tags == {"IMG_1.jpg": [TAG_OUTTAKE]}  # still tagged for a retry


def test_move_outtakes_keeps_tag_on_mismatch(tmp_path, monkeypatch):
    folder = str(tmp_path)
    write(os.path.join(folder, "a.jpg"))
    monkeypatch.setattr(fileops, "move_verified", lambda src, dst: False)
    tags = {"a.jpg": [TAG_OUTTAKE]}

    report = fileops.move_outtakes(folder, tags)

    assert report.mismatch == ["a.jpg"]
    assert tags == {"a.jpg": [TAG_OUTTAKE]}


def test_move_outtakes_drops_tags_of_missing_files(tmp_path):
    tags = {"gone.jpg": [TAG_OUTTAKE]}
    report = fileops.move_outtakes(str(tmp_path), tags)
    assert report.missing == ["gone.jpg"] and tags == {}


def test_move_outtakes_nothing_tagged_creates_no_folder(tmp_path):
    report = fileops.move_outtakes(str(tmp_path), {})
    assert report.moved == [] and not (tmp_path / "OUTTAKES").exists()


# ---------- RAW ----------

def test_raw_files_lists_only_nef_files(tmp_path):
    for name in ["a.NEF", "b.nef", "c.jpg"]:
        write(str(tmp_path / name))
    os.makedirs(tmp_path / "dir.nef")
    assert fileops.raw_files(str(tmp_path)) == ["a.NEF", "b.nef"]


def test_move_raw_files_does_not_overwrite(tmp_path):
    folder = str(tmp_path)
    write(os.path.join(folder, "RAW", "a.nef"), b"old")
    write(os.path.join(folder, "a.nef"), b"new")
    write(os.path.join(folder, "b.nef"), b"b")

    report = fileops.move_raw_files(folder, ["a.nef", "b.nef"])

    assert report.moved == ["b.nef"] and report.existing == ["a.nef"]
    assert read(os.path.join(folder, "RAW", "a.nef")) == b"old"
    assert read(os.path.join(folder, "a.nef")) == b"new"
    assert read(os.path.join(folder, "RAW", "b.nef")) == b"b"


# ---------- navigation ----------

FILES = ["a.jpg", "a.NEF", "b.nef", "c.jpg", "d.nef"]


@pytest.mark.parametrize("idx, last_idx, expected", [
    (0, -1, 0),   # first file is viewable
    (3, 0, 3),    # click on a viewable file
    (1, 0, 3),    # arrow down onto RAW: skip all RAW files below
    (2, 3, 0),    # arrow up onto RAW: skip all RAW files above
    (4, 3, 3),    # arrow down onto the last RAW: stay where we were
])
def test_viewable_index(idx, last_idx, expected):
    assert fileops.viewable_index(FILES, idx, last_idx) == expected


def test_viewable_index_only_raw_files():
    assert fileops.viewable_index(["a.nef", "b.NEF"], 0, -1) == -1


def test_viewable_index_raw_at_start():
    assert fileops.viewable_index(["a.nef", "a.jpg"], 0, -1) == 1



# ---------- delete tag ----------

def test_toggle_tag_replaces_other_move_tag():
    tags = {"IMG_1.jpg": [TAG_OUTTAKE, "keep"], "IMG_1.NEF": [TAG_OUTTAKE]}
    files = ["IMG_1.jpg", "IMG_1.NEF"]
    fileops.toggle_tag(tags, files, "IMG_1.jpg", TAG_DELETE, replaces=[TAG_OUTTAKE])
    assert tags == {"IMG_1.jpg": ["keep", TAG_DELETE], "IMG_1.NEF": [TAG_DELETE]}


def test_move_tagged_delete_goes_to_delete_folder(tmp_path):
    folder = str(tmp_path)
    write(os.path.join(folder, "a.jpg"))
    write(os.path.join(folder, "b.jpg"))
    tags = {"a.jpg": [TAG_DELETE], "b.jpg": [TAG_OUTTAKE]}

    report = fileops.move_tagged(folder, tags, TAG_DELETE)

    assert report.moved == ["a.jpg"]
    assert os.listdir(os.path.join(folder, "DELETE")) == ["a.jpg"]
    assert tags == {"b.jpg": [TAG_OUTTAKE]}
    assert not os.path.exists(os.path.join(folder, "OUTTAKES"))


def test_move_tagged_removes_only_its_own_tag(tmp_path):
    folder = str(tmp_path)
    write(os.path.join(folder, "a.jpg"))
    tags = {"a.jpg": [TAG_DELETE, "other"]}
    fileops.move_tagged(folder, tags, TAG_DELETE)
    assert tags == {"a.jpg": ["other"]}



# ---------- file browser ----------

@pytest.fixture
def popen_calls(monkeypatch):
    calls = []
    monkeypatch.setattr(fileops.subprocess, "Popen", lambda cmd, **kw: calls.append((cmd, kw)))
    return calls


def test_open_in_file_browser_linux(monkeypatch, popen_calls):
    monkeypatch.setattr(fileops.sys, "platform", "linux")
    fileops.open_in_file_browser("/photos")
    assert popen_calls[0][0] == ["xdg-open", "/photos"]


def test_open_in_file_browser_macos(monkeypatch, popen_calls):
    monkeypatch.setattr(fileops.sys, "platform", "darwin")
    fileops.open_in_file_browser("/photos")
    assert popen_calls[0][0] == ["open", "/photos"]


def test_open_in_file_browser_restores_library_path_when_frozen(monkeypatch, popen_calls):
    monkeypatch.setattr(fileops.sys, "platform", "linux")
    monkeypatch.setattr(fileops.sys, "frozen", True, raising=False)
    monkeypatch.setenv("LD_LIBRARY_PATH", "/tmp/_MEIxyz")
    monkeypatch.setenv("LD_LIBRARY_PATH_ORIG", "/usr/local/lib")
    fileops.open_in_file_browser("/photos")
    env = popen_calls[0][1]["env"]
    assert env["LD_LIBRARY_PATH"] == "/usr/local/lib" and "LD_LIBRARY_PATH_ORIG" not in env


# ---------- set_tag ----------

def test_set_tag_adds_without_toggling_and_replaces():
    tags = {"a.jpg": [TAG_OUTTAKE], "b.jpg": [TAG_DELETE]}
    added = fileops.set_tag(tags, ["a.jpg", "b.jpg", "c.jpg"], TAG_DELETE, replaces=[TAG_OUTTAKE])
    assert tags == {"a.jpg": [TAG_DELETE], "b.jpg": [TAG_DELETE], "c.jpg": [TAG_DELETE]}
    assert added == ["a.jpg", "c.jpg"]


# ---------- library index ----------

class Entry:
    def __init__(self, hash, path=""):
        self.hash, self.path = hash, path


def test_walk_media_lists_media_recursively_and_skips_hidden(tmp_path):
    write(str(tmp_path / "a.jpg"), b"1")
    write(str(tmp_path / "2026" / "07" / "b.NEF"), b"22")
    write(str(tmp_path / "2026" / "clip.mp4"), b"333")
    write(str(tmp_path / "notes.txt"))
    write(str(tmp_path / ".hidden" / "c.jpg"))
    write(str(tmp_path / ".d.jpg"))
    found = {rel: size for rel, size, mtime in fileops.walk_media(str(tmp_path))}
    assert found == {"a.jpg": 1, "2026/07/b.NEF": 2, "2026/clip.mp4": 3}


def test_walk_media_can_be_cancelled(tmp_path):
    for i in range(5):
        write(str(tmp_path / f"d{i}" / "x.jpg"))
    assert list(fileops.walk_media(str(tmp_path), cancelled=lambda: True)) == []


def test_walk_media_missing_root_yields_nothing(tmp_path):
    assert list(fileops.walk_media(str(tmp_path / "gone"))) == []


def test_plan_rescan_finds_new_changed_and_removed():
    found = {"same.jpg": (10, 1.0), "grown.jpg": (11, 1.0), "touched.jpg": (5, 9.0),
             "new.jpg": (1, 1.0), "rounded.jpg": (7, 2.0004)}
    indexed = {"same.jpg": (10, 1.0), "grown.jpg": (10, 1.0), "touched.jpg": (5, 1.0),
               "gone.jpg": (3, 1.0), "rounded.jpg": (7, 2.0)}
    to_hash, to_remove = fileops.plan_rescan(found, indexed)
    assert to_hash == ["grown.jpg", "new.jpg", "touched.jpg"]
    assert to_remove == ["gone.jpg"]


def test_file_units_groups_jpg_and_raw():
    assert fileops.file_units(["IMG_1.jpg", "IMG_1.NEF", "IMG_2.jpg"]) == {
        "IMG_1": ["IMG_1.jpg", "IMG_1.NEF"], "IMG_2": ["IMG_2.jpg"]}


def test_classify_files_size_first_then_hash():
    hashed = []

    def hash_of(name):
        hashed.append(name)
        return {"dup.jpg": "h1", "same_size.jpg": "other"}[name]

    lib = Entry("h1", "ALL/dup.jpg")
    result = fileops.classify_files({"dup.jpg": 100, "same_size.jpg": 100, "unique.jpg": 7},
                                    {100: [lib]}, hash_of)
    assert result == {"dup.jpg": lib, "same_size.jpg": None, "unique.jpg": None}
    assert sorted(hashed) == ["dup.jpg", "same_size.jpg"]  # no size match: never hashed


def test_classify_files_unreadable_file_is_not_a_duplicate():
    assert fileops.classify_files({"a.jpg": 1}, {1: [Entry("")]}, lambda n: "") == {"a.jpg": None}


def test_unit_statuses_treat_jpg_and_raw_as_one():
    names = ["IMG_1.jpg", "IMG_1.NEF", "IMG_2.jpg", "IMG_2.NEF", "IMG_3.jpg"]
    matches = {"IMG_1.jpg": Entry("a"), "IMG_1.NEF": Entry("b"), "IMG_2.jpg": Entry("c"),
               "IMG_2.NEF": None, "IMG_3.jpg": None}
    assert fileops.unit_statuses(names, matches) == {
        "IMG_1.jpg": fileops.DUP, "IMG_1.NEF": fileops.DUP,
        "IMG_2.jpg": fileops.PARTIAL, "IMG_2.NEF": fileops.PARTIAL,
        "IMG_3.jpg": fileops.NEW}


# ---------- rotation (view only) ----------

def test_rotate_turns_and_forgets_upright():
    rotations = {}
    assert fileops.rotate(rotations, "a.jpg", 90) == 90
    assert fileops.rotate(rotations, "a.jpg", 90) == 180
    assert fileops.rotate(rotations, "b.jpg", -90) == 270
    assert rotations == {"a.jpg": 180, "b.jpg": 270}
    fileops.rotate(rotations, "a.jpg", 180)
    assert rotations == {"b.jpg": 270}


def test_rotations_roundtrip_and_file_removed_when_empty(tmp_path):
    path = str(tmp_path / fileops.ROTATION_FILENAME)
    assert fileops.load_rotations(path) == ({}, "")
    fileops.save_rotations(path, {"b.jpg": 270, "a.jpg": 90})
    assert fileops.load_rotations(path) == ({"a.jpg": 90, "b.jpg": 270}, "")
    fileops.save_rotations(path, {})
    assert not os.path.exists(path)


def test_load_rotations_ignores_bad_entries(tmp_path):
    path = tmp_path / "r.json"
    path.write_text('{"a.jpg": 450, "b.jpg": 45, "c.jpg": "90", "d.jpg": true, "e.jpg": 0}')
    assert fileops.load_rotations(str(path)) == ({"a.jpg": 90}, "")
    path.write_text("{broken")
    rotations, error = fileops.load_rotations(str(path))
    assert rotations == {} and "r.json" in error


def test_carry_rotations_into_target_folder(tmp_path):
    target = tmp_path / "OUTTAKES"
    target.mkdir()
    fileops.save_rotations(str(target / fileops.ROTATION_FILENAME), {"old.jpg": 180})
    rotations = {"a.jpg": 90, "b.jpg": 270}
    assert fileops.carry_rotations(rotations, ["a.jpg", "c.jpg"], str(target)) == ""
    assert rotations == {"b.jpg": 270}
    assert fileops.load_rotations(str(target / fileops.ROTATION_FILENAME))[0] == {"old.jpg": 180, "a.jpg": 90}
