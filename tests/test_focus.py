import json
import os

import pytest

import focus
import focus_html


def write(root, rel, data):
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)
    return p


@pytest.fixture
def big(tmp_path):
    b = tmp_path / "2026"
    write(b, "Greece/g1.jpg", b"greece-one")
    write(b, "Greece/g2.jpg", b"greece-two")
    write(b, "Greece/g3.jpg", b"greece-three-unique")
    write(b, "Greece/g2_again.jpg", b"greece-two")            # duplicate inside the subfolder
    write(b, "Summer/IMG_1.jpg", b"greece-one")               # copy elsewhere
    write(b, "Summer/other.jpg", b"something else")
    write(b, "Backup/Greece/g1.jpg", b"greece-one")           # second copy elsewhere
    write(b, "Spring/s.jpg", b"greece-twoXX")                 # same size as g2? no, different content
    return b


def test_trace_finds_copies(big):
    r = focus.trace_subfolder(str(big), str(big / "Greece"))
    by = {f.path: f for f in r.focus_files}
    g1 = by[os.path.join("Greece", "g1.jpg")]
    assert sorted(g1.copies) == sorted([os.path.join("Summer", "IMG_1.jpg"),
                                        os.path.join("Backup", "Greece", "g1.jpg")])
    assert by[os.path.join("Greece", "g3.jpg")].copies == []
    assert by[os.path.join("Greece", "g2.jpg")].inside == [os.path.join("Greece", "g2_again.jpg")]
    assert r.internal_duplicates == 2
    assert len(r.with_copies) == 1 and r.only_here == 3 and r.copy_files == 2
    assert dict(r.folders) == {"Summer": 1, os.path.join("Backup", "Greece"): 1}
    assert "1 of 4" in r.verdict


def test_unique_subfolder_verdict(big):
    r = focus.trace_subfolder(str(big), str(big / "Spring"))
    assert r.verdict.startswith("Unique")


def test_statuses(big):
    r = focus.trace_subfolder(str(big), str(big / "Greece"))
    st = {f.path: f.status for f in r.files}
    assert st[os.path.join("Greece", "g1.jpg")] == focus.SHARED
    assert st[os.path.join("Greece", "g3.jpg")] == focus.ONLY_HERE
    assert st[os.path.join("Summer", "IMG_1.jpg")] == focus.ECHO
    assert st[os.path.join("Summer", "other.jpg")] == focus.OTHER


def test_subfolder_must_be_inside(big, tmp_path):
    with pytest.raises(ValueError):
        focus.trace_subfolder(str(big), str(tmp_path))
    with pytest.raises(ValueError):
        focus.trace_subfolder(str(big), str(big))


def test_does_not_hash_unrelated_sizes(big, monkeypatch):
    seen = []
    real = focus.fileops.file_hash
    monkeypatch.setattr(focus.fileops, "file_hash", lambda p: seen.append(os.path.basename(p)) or real(p))
    focus.trace_subfolder(str(big), str(big / "Greece"))
    assert "other.jpg" not in seen


def test_collect_copies_unique_only_and_leaves_sources(big, tmp_path):
    r = focus.trace_subfolder(str(big), str(big / "Greece"))
    before = sorted(p.relative_to(big).as_posix() for p in big.rglob("*") if p.is_file())
    target = tmp_path / "collected"
    c = focus.collect_unique(r, str(target))
    after = sorted(p.relative_to(big).as_posix() for p in big.rglob("*") if p.is_file())
    assert before == after                                   # sources untouched
    names = sorted(p.name for p in target.iterdir() if p.name != focus.MANIFEST)
    contents = sorted((target / n).read_bytes() for n in names)
    # unique contents: greece-one, greece-two, greece-three-unique, something else (Summer is a copy folder)
    assert contents == sorted([b"greece-one", b"greece-two", b"greece-three-unique", b"something else"])
    assert c.skipped_duplicates == 3 and not c.errors
    manifest = json.loads((target / focus.MANIFEST).read_text())
    assert set(manifest["files"]) == set(names)


def test_collect_prefers_non_backup_original(big, tmp_path):
    r = focus.trace_subfolder(str(big), str(big / "Greece"))
    target = tmp_path / "c"
    focus.collect_unique(r, str(target))
    manifest = json.loads((target / focus.MANIFEST).read_text())["files"]
    origin = [v for v in manifest.values() if v.endswith("g1.jpg") or v.endswith("IMG_1.jpg")]
    assert len(origin) == 1 and "Backup" not in origin[0]


def test_collect_name_collisions_never_overwrite(tmp_path):
    b = tmp_path / "all"
    write(b, "A/x.jpg", b"one")
    write(b, "B/x.jpg", b"two")
    write(b, "B/y.jpg", b"one")
    r = focus.trace_subfolder(str(b), str(b / "A"))
    c = focus.collect_unique(r, str(tmp_path / "out"))
    # B holds a copy (y.jpg), so its files are collected too: x.jpg (A), x.jpg (B, other content) -> renamed
    assert sorted(c.copied) == ["x.jpg", "x_2.jpg"]
    assert c.skipped_duplicates == 1


def test_collect_only_matches(big, tmp_path):
    r = focus.trace_subfolder(str(big), str(big / "Greece"))
    c = focus.collect_unique(r, str(tmp_path / "m"), whole_folders=False)
    assert b"something else" not in [(tmp_path / "m" / n).read_bytes() for n in c.copied]


def test_collect_target_rules(big, tmp_path):
    r = focus.trace_subfolder(str(big), str(big / "Greece"))
    with pytest.raises(ValueError):
        focus.collect_unique(r, str(big / "new"))            # inside the searched folder
    full = tmp_path / "full"
    write(full, "a.txt", b"x")
    with pytest.raises(ValueError):
        focus.collect_unique(r, str(full))                   # not empty


def test_html_report(big):
    r = focus.trace_subfolder(str(big), str(big / "Greece"))
    page = focus_html.render(r)
    assert "Subfolder trace" in page and "Summer" in page
    assert "Photos with copies" in page and "only here" in page
