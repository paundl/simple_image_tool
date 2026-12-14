from ImageApp import WorkspaceStore, format_time


def test_format_time():
    assert format_time(None) == "--:--"
    assert format_time(65.9) == "01:05"
    assert format_time(3725) == "1:02:05"


def test_workspace_store_touch_remove_and_persist(tmp_path):
    path = str(tmp_path / "cfg" / "workspaces.json")
    store = WorkspaceStore(path)
    assert store.folders == []

    store.touch(str(tmp_path / "a"))
    store.touch(str(tmp_path / "b"))
    store.touch(str(tmp_path / "a"))  # moves to the top, no duplicate
    assert store.folders == [str(tmp_path / "a"), str(tmp_path / "b")]

    store.remove(str(tmp_path / "b"))
    assert WorkspaceStore(path).folders == [str(tmp_path / "a")]


def test_workspace_store_survives_corrupt_file(tmp_path):
    path = tmp_path / "workspaces.json"
    path.write_text("garbage")
    assert WorkspaceStore(str(path)).folders == []
