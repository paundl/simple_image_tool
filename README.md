# AI generated image tool

![The main window: toolbar, file list with tag chips, preview and status bar](docs/screenshot.png)

## current feature set
* workspaces
  * on start a list of remembered workspace folders is shown (✔ exists / ✘ not found)
  * open with double-click or Enter, add with "Add folder…", forget with "Remove from list" (the folder itself is not touched)
  * back to the list via File -> Workspaces…
  * stored in `~/.config/simple_image_tool/workspaces.json` (`%APPDATA%` on Windows), next to `library.json`
    (library settings), `index.db` (the local library index), `ui.json` (window size and position, list width,
    console height, theme) and `console.log` (the messages of the console, kept small)
* select outtakes and move to OUTTAKES folder
  * select a folder with images (File -> Open Folder…), "Open folder" in the toolbar shows it in the file browser
  * Navigate images with arrow keys, [Home]/[End]; search file names with the field above the list ([Ctrl+F])
  * Tag outtake images with key [1], images to delete with key [2] (press again to untag); tagged files get a
    coloured chip ("outtake" / "delete") in the list
  * a JPG and its RAW (same name) are tagged together; a file has either tag, not both
  * "Move tagged files" (toolbar or Actions): outtakes go to folder OUTTAKES, delete-tagged files to folder DELETE
    (nothing is actually deleted, empty DELETE yourself)
  * Actions -> Move outtakes only
  * Hash check for moved files before deleting the originals
  * a file already in the target folder is never overwritten; it is skipped and stays tagged
* videos (mp4, mov, mkv, avi, webm, mts, ...) are listed next to images
  * played inside the app: [space] play/pause, [←]/[→] seek 5 s, seek bar below the video
  * tagged and moved to OUTTAKES the same way as images
* library: flag files that are already in your central image folder (the source of truth)
  * Settings -> Library…: set the library folder (a local folder or a network share) and build its index once;
    "Rescan" afterwards only reads new or changed files, "Change path" forgets the index and builds a new one
  * the index (path, size, date, SHA-1 hash, resolution) is stored in a database, never on the library itself:
    a local SQLite file (default) or a PostgreSQL server shared by several computers (see below)
  * scans run in the background, can be cancelled and continue where they stopped
  * after opening a workspace its files are compared with the index (size first, then hash):
    `=` already in the library, `≈` partly (e.g. the JPG is, its RAW is not), no mark = new.
    A JPG and its RAW count as one unit. Only identical files count, similar images do not
  * filter the list with All / New / Duplicates (next to the search field), jump to the next duplicate with [d]
  * compare mode ([c] or "Compare with library" in the toolbar, off at every start; the button is only there when a
    library is set and greyed out while it cannot be reached): shows the workspace file and its library copy
    side by side. Library files are only read in compare mode, one at a time in the background, with a small cache
  * Actions -> Tag duplicates as delete, then Move files: duplicates go to DELETE (hash-verified, nothing is deleted)
  * all of this is optional: without the database (e.g. away from home) the duplicate check is off, without the
    library share compare mode is off, and everything else works as before. The status bar shows the state
    (hover it for details); "Check again" reconnects without a restart
* interface
  * toolbar with the main actions (icon, name, tooltip with the key); on a narrow window the buttons show only
    their icons. Clicking a button leaves the keyboard focus on the file list, so the keys keep working
  * status bar: folder, number of files, outtakes and files to delete, library state and the last message
    (click it to open the console)
  * console (F12, the Console button or Help -> Console): hidden until needed, opens by itself on errors;
    expected warnings (e.g. the library is not reachable away from home) only count on the Console button.
    Clear and Copy buttons; everything is also written to `console.log`
  * keyboard shortcuts: [?] or [F1] (Help -> Keyboard shortcuts)
  * Settings -> Theme: light, dark or the system's choice (default); the preview always sits on a dark background
  * window size and position, list width and console height are remembered

![Compare mode in the dark theme](docs/screenshot-dark-compare.png)

## requirements
* `pip install pillow mpv sv-ttk` (sv-ttk gives the modern look; without it the app uses the plain Tk theme)
* video playback needs libmpv on the system (e.g. `sudo apt install libmpv2`); without it images still work
* a PostgreSQL index server needs `pip install "psycopg[binary]"` (included in the executables)

## library index on a server (PostgreSQL in Docker)
Use this when several computers should share one index. On the home server:

```yaml
# docker-compose.yml, next to a .env file containing POSTGRES_PASSWORD=<your password>
services:
  imageindex-db:
    image: postgres:16-alpine
    restart: unless-stopped
    environment:
      POSTGRES_DB: images
      POSTGRES_USER: imagetool
      POSTGRES_PASSWORD: ${POSTGRES_PASSWORD}
    volumes:
      - ./pgdata:/var/lib/postgresql/data
    ports:
      - "5432:5432"   # restrict to the LAN / firewall it
```

`docker compose up -d`, then in Settings -> Library… choose "Server", enter host, port 5432, database `images`,
user `imagetool` and the password, and click "Test connection". The tool creates its tables on the first connect.
* the password is kept in the system keyring if the `keyring` package is installed, otherwise in
  `library_secret.json` in the config folder, readable only by you; it is never written to the log
* switching between local file and server does not copy the index: run "Change path…" (or Rescan) to fill the new one
* keep the local SQLite file on the local disk, not on a network share (file locking over SMB/NFS is unreliable)

## new interface (Flet, experimental)
* `app.py` is a second front end built with [Flet](https://flet.dev) (Flutter): same features, files, tags,
  library index and settings as `main.py`, with a fresh Material design (toolbar, file chips, dark preview,
  console drawer, light/dark theme)
* videos: on Linux/X11 libmpv draws them straight into the window (a child X window over the preview,
  GPU accelerated, as smooth as `main.py`); elsewhere Flet's own player is used, and Enter opens the
  video in a separate mpv window. Needs libmpv and `pip install mpv` (already in requirements.txt)
* run it with `python app.py` (after `pip install -r requirements.txt`); the first start downloads the
  Flet desktop client (~100 MB, kept in `~/.flet`)
* the logic shared by both interfaces is in `core.py` (tested in `tests/test_core.py`)
* single-file executable: `FLET_DESKTOP_FLAVOR=full flet pack app.py -n simple_image_tool -i assets/icon.png --add-data "$PWD/assets:assets" --hidden-import psycopg_binary`
  (Linux build is ~60 MB and tied to the distro it was built on; the release workflow still builds the Tk app)

## tests
* `pip install pytest` and run `pytest` in the project folder
* file operations (tagging, moving, hash check, RAW skipping) live in `fileops.py` and are tested in `tests/`
* `tests/test_gui.py` drives the real app on a temporary folder; it needs a display and is skipped without one (headless: `xvfb-run -a pytest`)
* `tests/test_library.py` runs the index tests against SQLite and, when a test database is configured, PostgreSQL:
  set `TEST_PG_HOST`, `TEST_PG_PORT`, `TEST_PG_DB`, `TEST_PG_USER`, `TEST_PG_PASSWORD`. The tests empty that
  database, so never point them at your real index. In CI they run against a throwaway PostgreSQL container

## executables
* prebuilt Linux and Windows executables: run the "Build executables" GitHub Action (or push a tag to attach them to a release)
* build locally (only for the OS you are on):
  * `pip install -r requirements.txt`
  * `pyinstaller --noconfirm --clean simple_image_tool.spec` -> `dist/simple_image_tool` (`.exe` on Windows)
  * Linux: libmpv from the system is bundled; Windows: put `libmpv-2.dll` next to the spec to get video playback
