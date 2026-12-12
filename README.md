# AI generated image tool

## current feature set
* workspaces
  * on start a list of remembered workspace folders is shown (✔ exists / ✘ not found)
  * open with double-click or Enter, add with "Add folder…", forget with "Remove from list" (the folder itself is not touched)
  * back to the list via File -> Workspaces…
  * stored in `~/.config/simple_image_tool/workspaces.json` (`%APPDATA%` on Windows), next to `library.json`
    (library settings) and `index.db` (the local library index)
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
* library: flag files that are already in your central image folder (the source of truth)
  * Settings -> Library…: set the library folder (a local folder or a network share) and build its index once;
    "Rescan" afterwards only reads new or changed files, "Change path" forgets the index and builds a new one
  * the index (path, size, date, SHA-1 hash, resolution) is stored in a database, never on the library itself:
    a local SQLite file (default) or a PostgreSQL server shared by several computers (see below)
  * scans run in the background, can be cancelled and continue where they stopped
  * after opening a workspace its files are compared with the index (size first, then hash):
    `=` already in the library, `≈` partly (e.g. the JPG is, its RAW is not), no mark = new.
    A JPG and its RAW count as one unit. Only identical files count, similar images do not
  * filter the list with Show: All / New / Duplicates, jump to the next duplicate with [d]
  * compare mode ([c] or the "Compare" button, off at every start): shows the workspace file and its library copy
    side by side. Library files are only read in compare mode, one at a time in the background, with a small cache
  * Actions -> Tag duplicates as delete, then Move files: duplicates go to DELETE (hash-verified, nothing is deleted)
  * all of this is optional: without the database (e.g. away from home) the duplicate check is off, without the
    library share compare mode is off, and everything else works as before. The status bar shows the state;
    "Check again" reconnects without a restart

## requirements
* `pip install pillow mpv`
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

<img width="2004" height="1304" alt="image" src="https://github.com/user-attachments/assets/c9495ec2-625f-413c-bd39-e9af500d430d" />
