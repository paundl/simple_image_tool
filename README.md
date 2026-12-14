# AI generated image tool

![The main window: toolbar, file list with tag chips, preview and status bar](docs/screenshot.png)

A desktop tool to cull a folder of photos and videos: tag outtakes and files to delete, move them away
(hash-verified), and see which files are already in your central library. Built with Python and
[Flet](https://flet.dev) (Flutter).

## run it
* `pip install -r requirements.txt`, then `python app.py`
* the first start downloads the Flet desktop client (~100 MB, kept in `~/.flet`)
* video playback needs libmpv on the system (e.g. `sudo apt install libmpv2`); without it images still work

## current feature set
* workspaces
  * on start a list of remembered workspace folders is shown; click one to open it, "Add folder…" adds one,
    the ✕ forgets it (the folder itself is not touched)
  * back to the list with the arrow at the top left (or ⋮ → Workspaces…)
  * stored in `~/.config/simple_image_tool/workspaces.json` (`%APPDATA%` on Windows), next to `library.json`
    (library settings), `index.db` (the local library index), `ui.json` (window size and position, list width,
    console height, theme) and `console.log` (the messages of the console, kept small)
* select outtakes and move them away
  * navigate with [↑]/[↓], [Home]/[End]; search file names with the field at the top ([Ctrl+F], [Esc] clears)
  * tag outtakes with [1], files to delete with [2] (press again to untag); tagged files get a coloured chip
  * a JPG and its RAW (same name) are tagged together; a file has either tag, not both
  * [r] / [Shift+R] rotates the view (the file is not changed)
  * "Move tagged": outtakes go to folder OUTTAKES, delete-tagged files to folder DELETE (nothing is actually
    deleted, empty DELETE yourself); ⋮ → Move outtakes only, Move RAW files to folder RAW
  * a hash check runs before the originals are removed; a file already in the target folder is never
    overwritten, it is skipped and stays tagged
  * "Open folder" shows the workspace in the file manager
* videos (mp4, mov, mkv, avi, webm, mts, ...) are listed next to images and tagged and moved the same way
  * played inside the app with a play/pause, seek and time bar: [Space] play/pause, [←]/[→] seek 5 s
  * on Linux (X11) libmpv draws the video straight into the window on the GPU (`x11video.py`); elsewhere
    Flet's own player is used, and [Enter] opens the video in a separate mpv window
* library: flag files that are already in your central image folder (the source of truth)
  * Settings → Library…: set the library folder (a local folder or a network share) and build its index once;
    "Rescan" afterwards only reads new or changed files, "Change path" forgets the index and builds a new one
  * the index (path, size, date, SHA-1 hash, resolution) is stored in a database, never on the library itself:
    a local SQLite file (default) or a PostgreSQL server shared by several computers (see below)
  * scans run in the background, can be cancelled and continue where they stopped
  * after opening a workspace its files are compared with the index (size first, then hash):
    `=` already in the library (orange row), `≈` partly (e.g. the JPG is, its RAW is not), no mark = new.
    A JPG and its RAW count as one unit. Only identical files count, similar images do not
  * filter the list with All / New / Duplicates, jump to the next duplicate with [d]
  * compare mode ([c] or "Compare"; the button is only there when a library is set): the workspace file and its
    library copy side by side, videos too (both play in step, the library copy muted). Library files are only
    read in compare mode, one at a time in the background, with a small cache
  * ⋮ → Tag duplicates to delete, then "Move tagged": duplicates go to DELETE (hash-verified)
  * all of this is optional: without the database (e.g. away from home) the duplicate check is off, without the
    library share compare mode is off, and everything else works. The status bar shows the state (hover it for
    details); "Check again" reconnects without a restart
* interface
  * status bar: number of files, outtakes and files to delete, library state and the last message
    (click it to open the console)
  * console ([F12], the Console button or Help → Console): hidden until needed, opens by itself on errors;
    expected warnings only count on the Console button. Clear and Copy buttons; everything is also written to
    `console.log`
  * keyboard shortcuts: [?] or [F1] (Help → Keyboard shortcuts)
  * Settings → Theme: light, dark or the system's choice (default); the preview always sits on a dark background
  * window size and position, list width and console height are remembered

![Compare mode](docs/screenshot-dark-compare.png)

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

## project layout
* `app.py` – the Flet interface: renders the session state, forwards clicks and keys
* `core.py` – everything without a UI toolkit: workspace, tags, moves, library state, compare, console, settings
* `fileops.py` – tagging, hash-verified moves, RAW handling
* `library.py` – the library index (SQLite / PostgreSQL), scanning and duplicate check
* `x11video.py` – libmpv inside the window on Linux/X11

## tests
* `pip install pytest` and run `pytest` in the project folder; no display is needed
* `tests/test_core.py` covers the application logic, `tests/test_fileops.py` the file operations
* `tests/test_library.py` runs the index tests against SQLite and, when a test database is configured, PostgreSQL:
  set `TEST_PG_HOST`, `TEST_PG_PORT`, `TEST_PG_DB`, `TEST_PG_USER`, `TEST_PG_PASSWORD`. The tests empty that
  database, so never point them at your real index. In CI they run against a throwaway PostgreSQL container

## executables
* prebuilt Linux and Windows executables: run the "Build executables" GitHub Action (or push a tag to attach them
  to a release)
* Windows comes as a zip: unpack it once (e.g. to `C:\Tools`) and start `simple_image_tool\simple_image_tool.exe`.
  A folder starts much faster than a single .exe, which Windows Defender would scan again on every start.
  For an even faster start, add the folder as an exclusion in Windows Security (Virus & threat protection →
  Manage settings → Exclusions)
* build locally (only for the OS you are on), after `pip install -r requirements.txt`:
  `FLET_DESKTOP_FLAVOR=full flet pack app.py -n simple_image_tool -i assets/icon.png --add-data "$PWD/assets:assets" --hidden-import psycopg_binary -y`
  → `dist/simple_image_tool`; on Windows add `-D` (a folder, see above) and use `-i assets/icon.ico` and
  `--add-data "assets;assets"` → `dist\simple_image_tool\simple_image_tool.exe`
* Linux: the system libmpv is bundled; the executable is tied to the distribution family it was built on
  (the Flet client inside it is). Windows: add `--add-binary "libmpv-2.dll;."` to get mpv playback
