# AI generated image tool

## current feature set
* workspaces
  * on start a list of remembered workspace folders is shown (✔ exists / ✘ not found)
  * open with double-click or Enter, add with "Add folder…", forget with "Remove from list" (the folder itself is not touched)
  * back to the list via File -> Workspaces…
  * stored in `~/.config/simple_image_tool/workspaces.json` (`%APPDATA%` on Windows)
* select outtakes and move to OUTTAKES folder
  * select a folder with images (File -> Open Folder…), "Open folder" in the menu bar shows it in the file browser
  * Navigate images with arrow keys
  * Tag outtake images with key [1], images to delete with key [2] (press again to untag)
  * a JPG and its RAW (same name) are tagged together; a file has either tag, not both
  * Actions -> Move files (outtakes and delete): outtakes go to folder OUTTAKES, delete-tagged files to folder DELETE
    (nothing is actually deleted, empty DELETE yourself)
  * Actions -> Move to OUTTAKES moves only the outtakes
  * Hash check for moved files before deleting the originals
  * a file already in the target folder is never overwritten; it is skipped and stays tagged
* videos (mp4, mov, mkv, avi, webm, mts, ...) are listed next to images
  * played inside the app: [space] play/pause, [←]/[→] seek 5 s, seek bar below the video
  * tagged and moved to OUTTAKES the same way as images

## requirements
* `pip install pillow mpv`
* video playback needs libmpv on the system (e.g. `sudo apt install libmpv2`); without it images still work

## simple image analysis (separate tool, `AnalyseApp.py`)
A second, read-only program next to the image tool; it never moves or changes files in the folders it looks at. Run `python AnalyseApp.py`.
* library report: Library folder… / Rescan library / Compare folder with library… compare a folder with your image library (the index of size + hash is a local sqlite file in the config folder, so the library is only read when scanned) and open a visual HTML report with a treemap
* subfolder trace: Find copies of a subfolder… takes a big folder and a subfolder inside it (e.g. all photos of 2026 and the subfolder Greece), searches the rest of the big folder for copies of the subfolder's photos and opens a report that shows where they are. Afterwards it offers to **copy** the subfolder and the folders that hold copies into one new empty folder, one copy per identical photo (originals and library untouched, `collection_sources.json` lists where each file came from)
* separate executable: `pyinstaller --noconfirm --clean simple_image_analysis.spec` -> `dist/simple_image_analysis`

## tests
* `pip install pytest` and run `pytest` in the project folder
* file operations (tagging, moving, hash check, RAW skipping) live in `fileops.py` and are tested in `tests/`
* `tests/test_gui.py` drives the real app on a temporary folder; it needs a display and is skipped without one (headless: `xvfb-run -a pytest`)

## executables
* prebuilt Linux and Windows executables: run the "Build executables" GitHub Action (or push a `v*` tag to attach them to a release)
* build locally (only for the OS you are on):
  * `pip install -r requirements.txt`
  * `pyinstaller --noconfirm --clean simple_image_tool.spec` -> `dist/simple_image_tool` (`.exe` on Windows)
  * Linux: libmpv from the system is bundled; Windows: put `libmpv-2.dll` next to the spec to get video playback

<img width="2004" height="1304" alt="image" src="https://github.com/user-attachments/assets/c9495ec2-625f-413c-bd39-e9af500d430d" />
