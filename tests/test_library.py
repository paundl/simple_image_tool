import os

import pytest

import fileops
import library
import report_html


def write(path, data=b"x"):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(data)


@pytest.fixture
def lib(tmp_path):
    """A library with three files and an index of it."""
    root = tmp_path / "library"
    write(str(root / "2025" / "a.jpg"), b"AAAA")
    write(str(root / "2025" / "b.jpg"), b"BBBBBB")
    write(str(root / "c.mp4"), b"CCCCCCCC")
    index = library.LibraryIndex(str(tmp_path / "cfg" / "index.db"))
    index.scan(str(root))
    return root, index


def test_scan_indexes_media_files_only(tmp_path):
    root = tmp_path / "library"
    write(str(root / "a.jpg"), b"1")
    write(str(root / "notes.txt"), b"2")
    index = library.LibraryIndex(str(tmp_path / "i.db"))
    result = index.scan(str(root))
    assert (result.total, result.added) == (1, 1)
    assert index.info()["files"] == 1


def test_rescan_is_incremental(lib):
    root, index = lib
    write(str(root / "new.jpg"), b"NEW")
    os.remove(root / "c.mp4")
    hashed = []
    original = fileops.file_hash
    fileops.file_hash = lambda p: hashed.append(p) or original(p)
    try:
        result = index.scan(str(root))
    finally:
        fileops.file_hash = original
    assert (result.added, result.updated, result.removed) == (1, 0, 1)
    assert [os.path.basename(p) for p in hashed] == ["new.jpg"]  # unchanged files are not read again
    assert index.info()["files"] == 3


def test_new_library_folder_forgets_the_old_index(lib, tmp_path):
    root, index = lib
    other = tmp_path / "other"
    write(str(other / "z.jpg"), b"ZZ")
    index.scan(str(other))
    assert index.info()["files"] == 1
    assert index.info()["library_path"] == str(other)


def test_scan_can_be_cancelled(lib):
    root, index = lib
    with pytest.raises(library.Cancelled):
        index.scan(str(root), cancel=lambda: True)


def test_report_counts_every_file_once(lib, tmp_path):
    root, index = lib
    folder = tmp_path / "import"
    write(str(folder / "a_copy.jpg"), b"AAAA")                    # in library
    write(str(folder / "trip" / "n1.jpg"), b"NEW1")               # new
    write(str(folder / "trip" / "n1_backup.jpg"), b"NEW1")        # extra copy of a new file
    write(str(folder / "trip" / "n2.jpg"), b"NEW22")              # new
    write(str(folder / "same_size.jpg"), b"XXXX")                 # same size as a library file, other content
    report = library.analyze_folder(str(folder), index.snapshot(), str(root))
    assert (report.in_library, report.new, report.copies) == (1, 3, 1)
    assert report.total == 5
    assert report.in_library + report.new + report.copies == report.total
    assert len(report.groups) == 1 and report.groups[0].extra_copies == 1
    assert report.wasted_bytes == 4
    by_name = {s.name: s for s in report.subfolders}
    assert by_name["trip"].files == 3 and by_name["trip"].copies == 1
    assert by_name[library.ROOT_LABEL].files == 2
    assert "Mostly new" in report.verdict


def test_duplicate_inside_folder_that_is_also_in_library(lib, tmp_path):
    root, index = lib
    folder = tmp_path / "import"
    write(str(folder / "a1.jpg"), b"AAAA")
    write(str(folder / "sub" / "a2.jpg"), b"AAAA")
    report = library.analyze_folder(str(folder), index.snapshot())
    assert report.in_library == 2 and report.copies == 0
    assert report.extra_copies == 1  # the backup copy is still reported as clutter
    assert "Already in the library" in report.verdict


def test_verdicts(lib, tmp_path):
    root, index = lib
    empty = tmp_path / "empty"
    empty.mkdir()
    assert "No media" in library.analyze_folder(str(empty), index.snapshot()).verdict
    new = tmp_path / "new"
    write(str(new / "n.jpg"), b"unique content")
    assert "Completely new" in library.analyze_folder(str(new), index.snapshot()).verdict


def test_analysis_never_reads_library_files(lib, tmp_path):
    root, index = lib
    folder = tmp_path / "import"
    write(str(folder / "a_copy.jpg"), b"AAAA")
    read = []
    original = fileops.file_hash
    fileops.file_hash = lambda p: read.append(p) or original(p)
    try:
        library.analyze_folder(str(folder), index.snapshot())
    finally:
        fileops.file_hash = original
    assert read and all(not p.startswith(str(root)) for p in read)


def test_files_with_a_unique_size_are_not_hashed(lib, tmp_path):
    root, index = lib
    folder = tmp_path / "import"
    write(str(folder / "u.jpg"), b"a size nobody else has")
    read = []
    original = fileops.file_hash
    fileops.file_hash = lambda p: read.append(p) or original(p)
    try:
        report = library.analyze_folder(str(folder), index.snapshot())
    finally:
        fileops.file_hash = original
    assert read == [] and report.new == 1


def test_unreadable_file_is_reported_not_counted(lib, tmp_path, monkeypatch):
    root, index = lib
    folder = tmp_path / "import"
    write(str(folder / "a_copy.jpg"), b"AAAA")
    monkeypatch.setattr(fileops, "file_hash", lambda p: "")
    report = library.analyze_folder(str(folder), index.snapshot())
    assert report.unreadable == ["a_copy.jpg"] and report.total == 0


def test_mixed_folders_are_found_but_tool_folders_are_ignored(tmp_path):
    write(str(tmp_path / "clean" / "a.jpg"))
    write(str(tmp_path / "clean" / "OUTTAKES" / "b.jpg"))
    write(str(tmp_path / "mixed" / "c.jpg"))
    write(str(tmp_path / "mixed" / "inner" / "d.jpg"))
    assert library.find_mixed_folders(str(tmp_path)) == ["mixed"]


def test_delete_folder_is_not_analysed(lib, tmp_path):
    root, index = lib
    folder = tmp_path / "import"
    write(str(folder / "DELETE" / "gone.jpg"), b"AAAA")
    assert library.analyze_folder(str(folder), index.snapshot()).total == 0


def test_html_report_shows_the_findings_and_escapes(lib, tmp_path):
    root, index = lib
    folder = tmp_path / "import <b>"
    write(str(folder / "a_copy.jpg"), b"AAAA")
    write(str(folder / "x<script>" / "n.jpg"), b"NEW1")
    write(str(folder / "x<script>" / "n2.jpg"), b"NEW1")
    report = library.analyze_folder(str(folder), index.snapshot(), str(root))
    page = report_html.render(report)
    assert "x<script>" not in page and "&lt;script&gt;" in page   # names are escaped, also inside the treemap data
    assert "\\u003cscript\\u003e" in page
    assert "Library report" in page and report.verdict in page
    assert "Per subfolder" in page and "Identical files inside the folder" in page
    assert report_html.human_size(1536) == "1.5 KB"


def test_settings_roundtrip(tmp_path):
    s = library.Settings(str(tmp_path / "cfg" / "settings.json"))
    assert s.library_path == ""
    s.library_path = "/mnt/share/photos"
    s.save()
    assert library.Settings(s.path).library_path == "/mnt/share/photos"


def test_every_file_is_in_the_treemap_data(lib, tmp_path):
    root, index = lib
    folder = tmp_path / "import"
    write(str(folder / "a_copy.jpg"), b"AAAA")
    write(str(folder / "trip" / "n1.jpg"), b"NEW1")
    write(str(folder / "trip" / "n1_backup.jpg"), b"NEW1")
    report = library.analyze_folder(str(folder), index.snapshot(), str(root))
    assert sorted((f.path, f.status) for f in report.files) == [
        ("a_copy.jpg", "lib"), (os.path.join("trip", "n1.jpg"), "new"),
        (os.path.join("trip", "n1_backup.jpg"), "copy")]
    tree = report_html.build_tree(report)
    names = {c["n"] for c in tree["c"]}
    assert names == {library.ROOT_LABEL, "trip"}
    trip = next(c for c in tree["c"] if c["n"] == "trip")
    assert sorted(c["t"] for c in trip["c"]) == ["copy", "new"]


def test_treemap_groups_files_of_big_folders(lib, tmp_path, monkeypatch):
    root, index = lib
    monkeypatch.setattr(report_html, "MAX_TILES", 3)
    folder = tmp_path / "import"
    for i in range(6):
        write(str(folder / "big" / f"n{i}.jpg"), f"unique-{i}".encode() * (i + 1))
    report = library.analyze_folder(str(folder), index.snapshot(), str(root))
    leaves = next(c for c in report_html.build_tree(report)["c"] if c["n"] == "big")["c"]
    assert len(leaves) == 1 and leaves[0]["k"] == 6 and leaves[0]["t"] == "new"


def test_mixed_folder_is_marked_in_the_treemap(lib, tmp_path):
    root, index = lib
    folder = tmp_path / "import"
    write(str(folder / "mixed" / "a.jpg"), b"one")
    write(str(folder / "mixed" / "inner" / "b.jpg"), b"two2")
    report = library.analyze_folder(str(folder), index.snapshot(), str(root))
    tree = report_html.build_tree(report)
    assert next(c for c in tree["c"] if c["n"] == "mixed").get("m") == 1


def test_backup_folder_holds_the_extra_copies(lib, tmp_path):
    root, index = lib
    folder = tmp_path / "import"
    write(str(folder / "Backup" / "n1.jpg"), b"NEW1")   # sorts first alphabetically, but looks like a backup
    write(str(folder / "Split" / "n1.jpg"), b"NEW1")
    write(str(folder / "Split" / "n2_copy.jpg"), b"NEW22")
    write(str(folder / "Split" / "n2.jpg"), b"NEW22")
    report = library.analyze_folder(str(folder), index.snapshot(), str(root))
    status = {f.path: f.status for f in report.files}
    assert status[os.path.join("Backup", "n1.jpg")] == "copy"
    assert status[os.path.join("Split", "n1.jpg")] == "new"
    assert status[os.path.join("Split", "n2_copy.jpg")] == "copy"
    assert status[os.path.join("Split", "n2.jpg")] == "new"
