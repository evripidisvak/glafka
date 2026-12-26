# Glafka: Plan

Spec: `SPEC.md`. Updated 2026-12-26.

## Working agreement
- We build it together: Claude writes code in small, reviewable steps; Evripidis reviews, tests in GNOME Builder, steers.
- Bugs get a failing test first, then the fix.
- Done means: `pytest` green, `ruff check` clean, runs from GNOME Builder.
- New work happens on a `feature/<name>` branch; one commit at the end of each work day. `main` only gets released versions, which is what installs follow (`git pull`, `meson install -C _build`).
- Release: on the branch, bump the version in `meson.build`, `glafka/__init__.py`, a `<release>` in the metainfo and the README; commit; push the branch and open a PR into `main` (`Closes #N` in its description); optionally `/code-review`; **Squash and merge** with the message written at merge time; tag `vX.Y.Z` on that commit; release page; reply on the issue; delete the branch.

## Status

| Milestone | State |
|---|---|
| 1. Skeleton | Done (Python) |
| 2. Core | Done in core; Calibre import not reachable from the UI |
| 3. UI | Partial: grid, search, details pane, preferences done; see Phase 3 |
| 4. Send | Not started |
| 5. Convert | Text formats and simple PDFs done; MOBI, AZW3 not started |
| 6. Polish | Not started |

## Phase 0: Python port
- [x] Core and tests ported (`glafka/core`, `tests/`).
- [x] UI ported (`glafka/ui`).
- [x] Meson install and launcher, so Builder's Play works ("Install Before Running" ON). The launcher must be a `custom_target`: Builder only runs installed Meson targets.
- [x] Rust code removed from the tree (kept in git history, commit `fe837a3`); Rust toolchain uninstalled.
- [x] Verified in Builder against the real library.

## Phase 1: Clean-up
- [x] Git: `git init`, first commit.
- [x] Move the library out of the project folder.
- [x] Bug: importing a different file with the same title, author and format overwrote the existing file; DB got two rows for one path (`importer.py` `import_file` and `import_calibre_directory`). Also hits different books whose folder names collide (80-char cut). Regression test: `tests/test_importer.py::test_import_never_overwrites_existing_format`.
  - [x] `import_file`: decide before writing; skip + report when the format exists; copies and covers never overwrite (`copy_without_overwrite`).
  - [x] `import_file`: numbered folder suffix for new books whose folder is taken (`claim_book_dir`); new formats go into the existing book's folder; a failed import leaves no folder or file behind.
  - [x] `delete_book` also removes folders it leaves empty, so re-importing gets the plain folder name.
  - [x] `import_calibre_directory`: same rules (every file goes through the same path as `import_file`); `ImportSummary` counts per file.
  - [x] Report the outcome (`ImportResult`: imported / format added / already in library / format exists); one summary toast per import, including failures.
  - [x] Bug: attaching a format added a second tile for the same book (now updates the existing tile).
  - [x] DB backstop `UNIQUE(book_id, format)` on `book_files` (migration to version 2).
- [x] Show errors instead of a blank window (library open fails) or an empty grid (book load fails): error page with "Choose Library Folder…"; the library setting is saved only after the new library opens.
- [x] About dialog and metainfo: developer name Evripidis Vakalis.
- [x] Delete a book: "Delete Book" in the details pane, with a confirmation dialog. Index first, then files and cover; only paths inside the library; folders removed only when empty.
- [x] Bug: after closing the details pane, clicking the still-selected tile did not reopen it. Now the pane is open exactly while a book is selected: closing it unselects, nothing is selected automatically.

## Phase 2: Foundations
- [x] Schema versioning: `PRAGMA user_version` plus `MIGRATIONS` in `db.py` (SQL or Python steps, each all-or-nothing). Rust-era databases are stamped as version 1.
- [x] Store file and cover paths relative to the library root (migration to version 2). Paths of a moved or copied library are recovered by matching `Author/Title/file` under the new root.
- [x] Background work: one long-lived worker thread (`ui/worker.py`) with its own library connection (a `sqlite3` connection only works in the thread that created it). Results and progress return on the main thread via `GLib.idle_add`; core stays GTK-free. Rules:
  - Exactly one worker, jobs in order: import's check-then-write logic relies on it.
  - The worker commits per file, never per batch (the window's connection may need to write meanwhile).
  - A job remembers its library; switching library cancels it and its late results are dropped.
  - Closing the window cancels jobs; the current file finishes; late callbacks do nothing.
  - Unexpected errors in a job reach the UI as a failure and are logged, never lost in the thread.
  - Jobs never touch GTK; callbacks may.
  - Import progress: bar at the top of the grid ("Importing 12 of 300: Title") with Cancel.
  - Done for file import (`import_paths`); folder, drag-and-drop and Calibre import (Phase 3) reuse it.

## Phase 3: Finish milestones 2 and 3
- [x] Import from folder, drag-and-drop, Calibre library; on the background worker, with progress. One path (`plan_import` then `run_import`): a folder with `metadata.db` imports as a Calibre library, other folders are searched for ebooks (hidden folders and the library itself skipped). Entry points: + split button ("Add Folder or Calibre Library…"), empty-library page, dropping files or folders on the window.
- [x] Preference "Move Files Into the Library": originals go to the Trash after a successful import (also identical duplicates); never skipped/failed files, Calibre libraries, or files inside the library. Core takes a `remove_original` callback; the UI passes GIO's trash.
- [x] Thumbnails: 280x400 JPEGs in `~/.cache/glafka/thumbnails/` (keyed by cover path, size, mtime), made on 2 background threads (`ui/thumbnails.py`); tiles show a neutral placeholder until ready. 60-book test: 44 ms -> 1.3 ms per tile on the main thread, 8.6 MB -> 0.43 MB per cover.
  - [x] Unused thumbnails (deleted books, moved or changed covers) pruned in the background each time a library opens.
- [x] Grouped categories: Authors, Series, Tags show one section per group with a header and book count (`core/grouping.py`, `ui/group_view.py`); series sections ordered by index, unindexed last; a book appears under each of its tags; groups match case-insensitively.
  - GTK 4.22 `GridView` has no section headers, so sections are a `ListView` of groups, each wrapping its tiles (clamped to the grid's tile width).
- [x] Icons: `emblem-documents-symbolic` did not exist in the theme (missing-icon fallback was shown). All Books and the empty page now use `accessories-dictionary-symbolic`; books without a cover get a generated cover (`ui/style.py`, `generated_cover`).
- [x] Sort control: header menu (Title / Author / Date Added, ascending / descending), remembered in the config; applies to the grid and inside Authors/Tags sections; disabled in Recently Added and Series (fixed orders).
- [x] Grid / list toggle: header button, remembered in the config. List rows: small cover, title and author, series, formats. Flat views share one selection model (switching keeps the selected book); grouped views show rows inside their sections.
- [x] Write metadata edits back into the EPUB (`core/metadata/epub_writer.py`, lxml): only the OPF changes; other entries copied unchanged and streamed; mimetype first, stored; atomic replace; DRM refused; runs on the worker after Save. Schema v3 adds `source_sha256` so originals stay recognised.
- [x] Rename book folder and files when title or author change (`LibraryManager.sync_files`): `Title (n)` if taken; rolled back on failure; old folder removed when empty.
- [x] PDF basic metadata (`core/metadata/pdf.py`): title and first author from the document info, page 1 rendered as the cover; poppler-utils CLI (installed, no AGPL); falls back to the file name.
- [x] "Reload Details from File" (details pane, confirmed): EPUB first, else PDF; what the file says wins, gaps keep their values; series slot taken drops the index; cover swapped atomically (unchanged cover kept); then EPUB write-back and folder rename like a save (`LibraryManager.reload_metadata`).
- [x] Details pane follows its book's "changed" signal (0.2.1, PR #2 by karate, issue #1): the cover redraws after saves, reloads and file syncs (only when cover file, title or author changed); fields are not refilled (unsaved edits). Also fixed: reverting a description after a save. UI-only, no automated test.
- [x] Set Cover / Remove Cover (issue #3, decisions 2026-11-08): `core/metadata/epub_writer.py` embeds a cover (in place when the format matches, else a new `glafka-cover` item with the markers moved), `LibraryManager.set_cover` / `remove_cover`, `ui/cover_image.py` (GdkPixbuf: upright, at most 1600 px, JPEG or PNG; wide images: Crop / Fit / Use as Is dialog with previews), edit button on the details pane cover, details pane cover in the tiles' portrait frame. Deviation from the issue: the cover is embedded when it is set, not at the next sync, so a save never rewrites a Calibre-imported EPUB's cover.
- [x] Tiles with very narrow covers came out taller than their neighbours (measured: a 178x400 thumbnail showed at 140x219): `framed_picture` caps both width and height; the details pane uses it too.
- [x] "Use Generated Cover" (issue #3's related idea): `cover_image.generated` draws the tile's layout with Cairo and Pango at 1067x1600 in the book's colour (`style.cover_color`, shared with the tiles) and sets it like a picked image.
- [ ] Merge two entries of the same book (e.g. a PDF and an EPUB that end up with the same title and author): in the release after 0.5.0 (decision 2026-12-26; was planned with conversion).
- [x] Bug: EPUB3 series index read from the `content` attribute instead of the element text (fixed in the port).
- [x] Series names compare case-insensitively everywhere (conflict check, unique index via schema v4, grouping); slots taken twice by case variants resolved like imports (the later book loses the index).
- [x] Empty series name means no series (and no index): cleaned when reading metadata and in the database layer.
- [x] Bug: descriptions stored as HTML (common in Calibre-made EPUBs) showed as raw markup. Now shown as plain text (`core/text.py`); saving without touching it keeps the HTML, an edited description is saved as plain text.

## Phase 4: Send (milestone 4)
- [x] Reader status (`core/device.py`, schema v8 `on_device` + send hash/size): scan on plug-in (content, else EPUB title + first author), On Reader category, cover badge, details pane rows with Delete (books folder only) and Mark as Removed. Decisions 2026-10-31: scan reads `SendToPb/`, auto-scan, Delete built now, badge yes.
- [x] Destinations (ways to send to a reader): table `readers` (schema v5, stored per library), renamed `destinations` in v7 along with the code (`Reader` → `Destination`, `ui/readers.py` → `ui/drives.py`). Preferences → Sending page: "Send Books To" (Add USB Drive, Add Email Address, edit name/folder/address/formats, remove) and Email Account.
- [x] USB: `ui/drives.py` (`Gio.VolumeMonitor`, matched by volume UUID); `core/send.py` (Calibre layout, FAT-safe names, `.part` + fsync, identical/different copy checks, free space); Send button under the cover; Replace and Eject toasts.
- [x] Sent history (sent or found identical). Its "Sent to Reader" category became "On Reader" (what the last scan found).
- [x] History (decisions 2026-11-04: page and per book, Glafka's own actions only, kept for deleted books, Recently Added icon now `document-new-symbolic`): schema v9 `history` (from `sent_history`; book title and author kept, `book_id` set to NULL when the book is deleted), `core/history.py` records copies, emails, already-there, deletes from the reader and marks; `ui/history_view.py` (day sections, filter, search); details pane History row.
- [x] Email: SMTP (Gmail preset + custom server), app password in the keyring (libsecret). Outlook dropped: OAuth2 only (decision 2026-10-31).
  - `core/mail.py` (smtplib, CRLF message, server SIZE limit checked before login), `ui/secrets.py` (async libsecret), schema v6 (`email` column), Preferences: Email Account group and Add Email Address.
  - First real send 2026-10-31 (9.2 MB EPUB): arrived in `SendToPb/` under Glafka's file name, identical to the library file. Non-ASCII title emailed 2026-11-15: arrived, no issues.
  - Send buttons name the route: "Copy to <reader>" (USB icon) and "Email to <reader>" (mail icon); two "Send to" buttons were confusing.
- [x] Emailed badge (0.3.1, decisions 2026-11-15): schema v10 `email_pending` (per book and email destination, gone with either; set by a successful email; cleared when a scan finds the book or a USB copy lands; on upgrade, emails since the reader's last check that no scan found), envelope badge `mail-unread-symbolic` until then, details pane email row with Mark as Removed while waiting and not on a reader (the wait is still recorded, so the envelope returns if a scan misses the book). Reader badge is now the app's own e-reader icon (`data/icons/.../actions`), also on the On Reader category and the USB status rows. Deleting a destination now refreshes the badges (USB ones stayed until restart).
- [x] Optimize for e-readers (0.4.0, decisions 2026-11-28): `core/optimize.py` splits text files over 260 KB (descends into lone wrappers, cuts at headings or page markers, relinks nav/NCX/guide/footnotes, recomputes svg/mathml/scripted per file, checks the text is unchanged before writing); `rewrite_zip` can write elsewhere and compress added text. Import preview (`ImportPlan.slow`), slow originals never trashed, `LibraryManager.optimize_book` (current file to the Trash first), details pane Optimize, send warning with Send as Is (schema v11 `send_as_is`). Uncuttable files: found by the dry run during import (`split_verdict`) or a failed try, remembered by hash (v11 `unsplittable`) so the hint and warning stop. Files with media overlays are skipped (not relinked). `/code-review` round on PR #6: fixed Optimize and Send replacing the copy without a second prompt, `<a name>` anchors, head counted in the budget, uncuttable known from import, failures remembered, one dry run per file, a quiet second click. Second round: damaged EPUBs no longer stop an import (regression), trouble after a book is imported stays that book's, SVG `xlink:href` and `/`-rooted links follow, extension-less files in dotted folders, one chapter failing its check no longer blocks the rest, Calibre folders listed by the EPUB that gets imported. Third round: the import search only checks sizes (dry run per book during the import), no second import while the dialog is open, "will be replaced" only for a copy at the send's exact path (could overwrite another file before), chapters with their own entities, unreadable or missing chapters stay whole, commented-out package entries ignored and the new package checked, a failed swap keeps the optimized file, every result of an optimized Calibre book refreshed, `.EPUB` in capitals. Fourth round: a read error is "unknown", never "uncuttable" (`split_verdict`), the dry run reads the library copy, re-dropped originals kept only while the library can use them (and said in the summary), files outside the library not offered, an unreadable Calibre folder fails alone, a database hiccup after optimizing is not a failure, known-uncuttable files not listed, no optimize failure reported for Don't Optimize, slow checks cached per file hash in the UI. Fifth round: the new hash is recorded before the swap and undone if a later step fails (file and record always agree), `&nbsp;` under a public header (XHTML 1.1) no longer blocks a chapter, a file that can't be fingerprinted is left off the list instead of stopping the search, known-uncuttable files skipped when optimizing, Optimize and Send never sends a file it didn't optimize, warning says "If you optimize it" for the Trash too. Medium round: text files read in their own encoding (UTF-16 is valid EPUB), parts declare UTF-8, links rewritten only inside tags, originals kept only when the library copy was optimized (no dry run on Don't Optimize). Found with a bought Greek EPUB: one 8.7 MB file (InDesign), 45 parts after, "opens much faster" on the PocketBook.

## Phase 5: Convert (milestone 5)
- [ ] `Converter` interface in core: when there is a second backend; now `convert/__init__.py` has one reader per format.
- [x] Built-in PDF to EPUB for real text in one column (decision 2026-12-26, was v1.1): `convert/pdf_pages.py` (poppler output as lines, headers and footers, tables, figures) and `convert/from_pdf.py` (paragraphs, headings, chapters). Checked on nine PDFs from different tools (novel, technical books, the Greek Constitution, two made from known text): no line of text missing but one row of a printed contents, 97% (English) and 96 to 99% (Greek) of the paragraphs exactly as in the source, `epubcheck` clean.
- [ ] `ebook-convert` backend (MOBI, AZW3, difficult PDFs). Calibre is not installed at the moment.
- [x] Built-in TXT / HTML / Markdown / FB2 to EPUB: `core/convert/` (`from_*.py` read into a `Document`, `epub_builder.py` writes EPUB 3 plus NCX), `LibraryManager.convert_book`, details pane Convert to EPUB, Convert and Send. `epubcheck` 5.2.1: no errors (all four formats, Project Gutenberg books among them).

## Phase 6: Polish and packaging
- [x] App icon (decisions 2026-10-31): the Athenian coin owl stamped in gold on a blue book, red ribbon (`data/icons/hicolor/scalable/apps/…Glafka.svg`), and a 16 px symbolic coin owl (body in profile, face to the viewer, ringed eyes, beak notch, wing line), drawn on the 16 px grid (a scaled-down silhouette read as a duck). The two SVGs are the source; drafts were not kept. Installed by Meson; icon cache refreshed on install.
- [x] Metainfo: launchable, developer, OARS rating, branding colours, release 0.1.0, homepage and bug tracker (github.com/evripidisvak/glafka), description of what exists.
- [x] Before publishing: README (install into `~/.local` from a version tag, update, uninstall), GPL-3.0 `LICENSE`, desktop file with the launcher's full path (`desktop.in`, set by Meson), keyboard shortcuts (Ctrl+O, Ctrl+Shift+O, Ctrl+F, Ctrl+S, Ctrl+,, Ctrl+W, Ctrl+Q), About dialog icon, author and links (the app adds its own icon folder to GTK's search path, so the icon shows when run from the source tree or Builder too), empty On Reader page, the reader's drive ID kept out of the repo.
- Flatpak, local first (decision 2026-10-31; Flathub later, after conversions are designed for the sandbox): runtime `org.gnome.Platform//51`; bundle `lxml` and poppler-utils (`pdfinfo`, `pdftoppm`); libsecret uses the Secret portal (app password entered once more). Permissions: `xdg-documents` + `~/Books` (decision: not the whole home folder; a library elsewhere gets a clear error), `/run/media` for USB, network. Test in the sandbox: USB scan/copy/eject, Trash, keyring. Flatpak config starts fresh (library folder asked again).
- Optional check: run `epubcheck` on a few rewritten EPUBs.

## v1.1
- Online metadata lookup.

## Decisions log
- 2026-10-31: UI built in code, no Blueprint for now.
- 2026-10-31: EPUB write-back and folder rename on title/author change are in v1.
- 2026-10-31: built-in PDF to EPUB moves to v1.1; v1 uses `ebook-convert`.
- 2026-10-31: send by USB before email.
- 2026-10-31: series index: whole numbers, unique per series, 0 = none, fractions truncated, dropped on import conflict.
- 2026-10-31: Authors, Series and Tags categories group books into sections, not just sort them.
- 2026-10-31: import of a format a book already has is skipped and reported; a new book whose folder is taken gets `Title (2)`.
- 2026-10-31: switched from Rust to Python + PyGObject (Rust friction; Python needed soon). Rust version in git history, commit `fe837a3`. Same library format, so existing libraries keep working.
- 2026-10-31: no Claude/Evripidis task split; build together normally.
- 2026-10-31: background work: one serial worker thread with its own DB connection (not asyncio, not processes); import progress as a bar with Cancel at the top of the grid.
- 2026-10-31: EPUB write-back with lxml (keeps namespace prefixes); schema v3 keeps each file's hash as imported (`source_sha256`) for duplicate detection.
- 2026-10-31: renamed Grammata -> Glafka (γλαύκα, owl; spelled as pronounced). App ID `io.github.evripidisvak.Glafka`. Old config, library index folder (`.grammata` -> `.glafka`) and thumbnail cache migrate automatically on first start.
- 2026-10-31: USB sending: user's reader is a PocketBook (label `PB710`, FAT32, mounted at `/run/media/<user>/PB710`). Calibre managed it before (`metadata.calibre`, `driveinfo.calibre`; books in `Books/<Last, First>/<Title> - <Author>.epub`). Glafka uses the same `Books/` folder and Calibre's layout; never touches `metadata.calibre`, `driveinfo.calibre`, `SendToPb/` (Send-to-PocketBook cloud) or `.Trash-1000`. A different copy at the same path is replaced only after the user confirms (resets reading position).
- 2026-10-31: All Books icon: open book (`accessories-dictionary-symbolic`); books without a cover get a generated cover (title and author on a tinted tile).
- 2026-10-31: optional "move" import: originals go to the Trash (not deleted) after a successful import, including identical duplicates; never skipped, failed or Calibre files.
- 2026-11-15: emailed books get an envelope badge until a scan finds them on the reader (then the e-reader badge; a later scan without them, no badge); one badge at a time. Mark as Removed clears an email that never arrived. Reader badge: own e-reader icon instead of the USB drive icon.
- 2026-11-15: emailing a book already on a reader still starts the wait, but the details pane shows it only while the book is off the reader (no contradicting rows; a stale "on the reader" can't hide an email on its way).
- 2026-11-28: slow-opening EPUBs get optimized (split) on import after a preview, from the details, or when sending; the library holds only the optimized copy, the as-bought file stays where it was (never trashed); sending a slow book warns, Send as Is is remembered. Released alone as 0.4.0; conversion and merging duplicates move to 0.5.0.
- 2026-11-28: with Move Files Into the Library on, a slow book's original is kept only when the library copy was optimized (then it is the only copy as bought); with Don't Optimize or a failed optimize the setting applies as usual. Narrows the earlier "never trash a slow original" rule, which kept redundant copies.
- 2026-12-26: simple PDFs are converted without Calibre, in the next release instead of v1.1; no new library, poppler-utils is enough. Scans and columned pages are refused rather than converted badly. Tables become pictures.
- 2026-12-26: 0.5.0 is conversion plus the bug fix and UI round; merging duplicates moves to the next release.
