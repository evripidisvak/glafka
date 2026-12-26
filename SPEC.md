# Glafka: Specification (draft 3)

A lightweight, GNOME-native ebook library manager. *Glafka*: γλαύκα, the owl, bird of wisdom; spelled the way Greek says it (rhymes with Kafka). Called Grammata until 2026-10-31.

- Package / command name: `glafka`
- App ID: `io.github.evripidisvak.Glafka`
- License: GPL-3.0-or-later

Status and task breakdown: see `PLAN.md`.

## Goals
- Manage an ebook library: import, browse, search, edit metadata.
- Send books to an e-reader by USB and by email.
- Convert books, most importantly PDF to EPUB.
- Native GTK4 + libadwaita UI following the current GNOME HIG.
- Standalone: no Calibre required. Calibre is an optional enhancer.

## Non-goals (v1)
Built-in reader, RSS/news, content server, plugins, DRM handling (never), OCR for scanned PDFs.

Deferred to v1.1: online metadata lookup.

## Target user
Fedora/GNOME user, mostly EPUB plus some PDF, one e-reader (first target: PocketBook Era Lite), existing Calibre library.

## Features

### 1. Library
- Library folder chosen by the user on first run (default `~/Books/Glafka`), changeable in Preferences. Changing it opens or creates a library at the new location; books are not moved.
- Layout: `<library>/Author/Title/Title.ext` plus `cover.jpg|png`. SQLite index in hidden `<library>/.glafka/library.db`.
- File paths are stored relative to the library root, so the library folder can be moved or backed up as a whole.
- One book entry, many formats: a book (metadata, cover, tags) links one file per format (e.g. EPUB and PDF).
- Import by drag-and-drop, file picker, or whole folder. Imports run in the background with progress.
- Formats: EPUB (full metadata), PDF (title and first author from the document info, first page as cover; via poppler-utils `pdfinfo`/`pdftoppm`; junk titles like "Microsoft Word - x.docx" fall back to the file name), others (MOBI, AZW3, FB2, TXT, HTML, Markdown) stored with filename-derived metadata. HTML and Markdown are only taken when picked or dropped as files, not from a folder (web pages, READMEs).
- Deleting a book, or one of its formats, moves the files to the Trash; on a drive without a Trash the question says they are deleted permanently.
- Duplicate detection by content hash, then title+author. A title+author match in a new format is attached to the existing book. A title+author match in a format the book already has is skipped and reported.
- An import never overwrites an existing file. A new book whose folder name is already taken gets a numbered suffix: `Title (2)`.
- Preference "Move Files Into the Library" (off by default): after a successful import the original goes to the Trash, also when an identical copy was already in the library. Never for skipped (different edition) or failed files, Calibre libraries, or files that are already inside the library.
- A book without a cover gets a generated cover: title and author on a tile tinted per book.
- Import from an existing Calibre library by walking its folders and reading each `metadata.opf` and `cover.jpg`. Calibre's `metadata.db` is never read or written. Source library is left untouched.
- Optimize for e-readers: an EPUB with a text file over 260 KB (Calibre's split size; readers parse a whole file per open, so one huge file makes every open slow) gets its oversized files split between blocks, preferably at a heading or print-page marker. Links (contents, page list, NCX, guide, footnotes, SVG links) follow the moved ids and `<a name>` anchors; the size budget counts the `<head>` every part repeats; manifest and spine list the new files; book details, identifier (the font-obfuscation key), fonts, images and CSS stay byte-identical. Never for DRM books, nor for text files with read-along audio (media overlays point into them). A chapter that can't be cut (one huge paragraph, loose text between blocks), can't be read, or declares entities in its own header stays whole (`&nbsp;` from a public header like XHTML 1.1's is fine); the others are still split. A file with nothing to cut is left as is and its content hash is remembered (schema v11 `unsplittable`), so it is no longer offered or warned about: found when optimizing is tried (import with Optimize, Optimize in the details, Optimize and Send), or when a file is still too big after optimizing (one huge table). A changed file is checked again.
  - On import: the search checks sizes and fingerprints only the slow files (fast); when it finds slow books, one dialog lists them before anything is imported (Optimize / Don't Optimize / Cancel; no other import starts meanwhile). Optimizing happens per book during the import (progress, Cancel); one that turns out impossible to cut is imported as is and reported ("could not be optimized"). Only the library copy is optimized; with "Move Files Into the Library" on, the original of a book whose library copy was optimized is kept where it was, being the only copy as bought (also on a later re-import), and the summary says so ("kept 1 original(s) as bought"). With Don't Optimize, or when optimizing fails, the library copy is as bought and the setting applies as usual. Already-imported copies and files known to be uncuttable are not listed. Text files are read in their own encoding (byte-order mark or XML declaration, e.g. UTF-16) and written back the same way; parts are UTF-8 and their charset declarations say so. Links are rewritten only inside tags, never in text such as code samples.
  - Book details: a slow EPUB inside the library says "opens slowly on e-readers" with **Optimize**; the current library file goes to the Trash.
  - Sending a slow EPUB warns first: Cancel / Send as Is / Optimize and Send; the text says that optimizing moves the current file to the Trash, and, when that USB reader has a copy at the very path the send writes to, replaces it (reading position resets); Optimize and Send then replaces it without a second prompt, and never sends a file it couldn't optimize. Send as Is is remembered per book (schema v11 `send_as_is`).

### 2. Browse and search
- Cover grid, with a list-view toggle.
- Sidebar: All, Recently added, Authors, Series, Tags, On reader (books on a USB reader at its last check; their covers carry a small e-reader badge), History. A book emailed but not found by a scan yet carries an envelope badge instead (one badge at a time).
- Grouped categories: Authors, Series and Tags separate the books into one section per group, with a header showing the group name (not just a sort order). Series sections are ordered by series index. A book with several tags appears under each of its tags.
- Instant search over title, author, series: every word must be found somewhere, case and accents don't matter (also Greek). Typing anywhere starts a search.
- Sort by title, author, date added, series index.

### 3. Metadata
- Read from EPUB OPF: title, authors, series, index, language, description, tags, cover.
- Edit in a details pane; write back to the file (EPUB) and the index. Only the package document (OPF) changes, in place and atomically; DRM-protected EPUBs are never modified. The hash of each file as imported is kept, so the original download is still recognised as already in the library.
- Covers: "Set Cover…" on the details pane's cover takes an image file (anything GdkPixbuf reads, e.g. JPEG, PNG, WebP), turned upright, scaled down to at most 1600 px tall; an image wider than 0.8 of its height asks first, with previews: Crop (the middle, 2:3), Fit (the whole image centred on a 2:3 cover in its own darkened average colour; the default) or Use as Is; prepared as JPEG and PNG in the background; each EPUB gets the format of its own cover, and the library cover is the same file the EPUB keeps. It becomes the library cover and is written into each of the book's EPUBs at once: the existing cover image is replaced in place when it is a declared cover (`<meta name="cover">` or `cover-image`, both agreeing) of the same format (`image/jpg` counts as JPEG), and cover pages that draw it in a fixed SVG box (`viewBox`) get its new size (numbers and px follow, percentages are kept, a page in other units is left as it is; empty elements keep their end tags); otherwise (no declared cover, an image only guessed from its name, markers that disagree, another format) a new image becomes the cover with both markers and the old one stays. Only on this action: a metadata save never rewrites an EPUB's cover. PDFs get the library cover only. "Remove Cover" goes back to the generated cover in the library; the EPUB keeps its image. The details pane shows covers in the same portrait frame as the tiles (tiles and pane are exactly that size whatever the image's shape; the rest is cropped). "Use Generated Cover" draws the generated cover (same colour and layout, scaled up to 1067x1600; refused while title or author have unsaved edits) and sets it like a picked image, so the reader shows it too; it is then a fixed image and does not follow later title or author edits.
- When title or author change, the book's folder and files are renamed to match.
- Series index: whole numbers, unique within a series. 0 in the editor means no index. Fractional values in source metadata are truncated (1.5 becomes 1). On import, a book whose series slot is already taken keeps its series but loses the index.

### 4. Send to reader
- Preferences → Sending → "Send Books To": the ways books reach a reader, each a USB drive or an email address, with a name (shown on its button) and preferred formats. Editable; the drive of a USB entry stays as added. Generic: any USB mass-storage reader, any send-to-email address. (In the code: `Destination`, table `destinations`.)
- Send buttons in the details pane are plain pills (Save stays the one suggested action).
- USB: drives are added from the plugged-in ones and recognised by their drive ID (volume UUID), never by name. While one is plugged in, the details pane offers "Copy to <reader>" (USB icon).
- On the device, books go into its books folder in Calibre's layout, `<books folder>/<Last, First>/<Title> - <Author>.<ext>`, so books sent by Calibre and by Glafka share names. Copies are written to a hidden `.part` file, swapped in, and synced; the toast offers Eject.
- An identical file already there is reported, not copied. A different file at that path is replaced only when the user chooses Replace (it can reset the reading position).
- Never written on a device: anything outside the books folder, including Calibre's `metadata.calibre` and `driveinfo.calibre`, the Send-to-PocketBook `SendToPb/` folder and the trash. The scan below reads the whole drive.
- Email: SMTP with a Gmail preset and a custom server option; app password in the system keyring (Secret Service), never in the config file. For PocketBook, use its Send-to-PocketBook address (`username@pbsync.com`); the address registered with the service is approved by default, other senders must be approved from an email PocketBook sends (checked 2026-10-31). Outlook.com is not offered: it no longer accepts app passwords for SMTP, only OAuth2.
- Email readers are their own reader profiles (kind `email`, an address, formats); "Email to <reader>" (mail icon) is always offered for them. The book goes as one attachment named like on USB (`<Title> - <Author>.<ext>`). Encrypted connections only (STARTTLS or SSL/TLS).
- Sent by email means the SMTP server accepted it; delivery problems arrive later as a bounce email. The size is checked against the limit the server advertises; each click sends another copy.
- Emailed books land in the reader's Send-to-PocketBook folder, USB books in its books folder: a book sent both ways is on the device twice.
- Toasts for queued/sent/failed.
- History of what Glafka did, per book and destination: copied to (USB), emailed to, already on, deleted from (by Glafka), marked as removed; with format, time, and the hash and size of each copy sent. Only Glafka's own actions; what a scan notices is not recorded. Each entry keeps the book's title and author and the destination's name as they were, so it outlives renames and deleted books.
- History page in the sidebar: newest first, grouped by day, filter by All / Copied by USB / Emailed / one destination, search by title, author or destination; a row opens its book (if still in the library). The details pane shows the book's own history in a collapsible row.
- What is on each USB reader: scanned in the background each time it is plugged in (system and hidden folders skipped). A file is a library book when its content matches the library file or a copy that was sent, or, for EPUBs, when title and first author match a book that has an EPUB (catches copies Calibre edited). The scan replaces what was known for that reader. Copying to it records the copy right away; an emailed book counts once a scan finds it (in `SendToPb/`). Until then it waits with the envelope badge: a scan that finds it swaps in the e-reader badge, a later scan without it leaves no badge, and a USB copy also ends the wait.
- Details pane, "On Your Readers": per USB reader on it / not on it and when it was checked. Plugged in: **Delete** removes the copies in the books folder (confirmed; copies elsewhere are reported, never deleted). Unplugged: **Mark as Removed** until the next scan. Email destinations show the last email sent; while it waits for a scan and the book is not on a reader, with **Mark as Removed** (for an email that never arrived).
- Deleting a file Calibre sent leaves Calibre's `metadata.calibre` out of date; Glafka never edits it (Calibre is expected to notice on its next connection; not verified).
- Warn when a book's format is unsupported by the reader.

### 5. Convert
Pluggable backends behind a `Converter` interface in `glafka.core`. The app picks the best available backend per format pair.

| Conversion | Built-in (Python) | Optional `ebook-convert` |
|---|---|---|
| TXT / HTML / Markdown / FB2 to EPUB | yes | yes |
| PDF (real text, one column) to EPUB | yes, best effort | later, for difficult ones |
| MOBI / AZW3 / others | no | yes |

Built-in PDF to EPUB (done), with poppler-utils only (`pdftohtml -xml` for the place, font and size of the text, `pdftoppm` to draw):
- Running headers, footers and page numbers are removed: only where most lines at that spot are such lines, as the text of a page can end there too.
- Lines are joined into paragraphs by indent, gap, or a last line with room for the next word; also across pages, captions and footnotes. A hyphen at a line's end stays when the book spells the word so elsewhere.
- Chapters from the bookmarks, else at "Chapter 1" / "Κεφάλαιο Α΄", else at the largest repeated headings. The printed table of contents is left out: only under its heading, or on pages at the front with little else. Rising numbers anywhere else are a table and stay.
- Code (fonts named so, or with letters of one width) becomes `<pre>` with its indentation.
- Images, diagrams and tables are kept as pictures of that part of the page, with their words as the alt text. Formulas are not handled: inline ones come out as plain text.
- A first page with few words is taken as the cover, unless it has a chapter heading or running text.
- Refused with a clear message: scans, text in columns, password, copying not allowed.

Behavior rules:
- If `ebook-convert` is missing, the UI says what is unavailable and why, instead of failing.
- After converting a PDF the message says that its layout was guessed, with an Open button to check it.
- Conversion runs in the background with progress; the original file is never modified.

Built-in text formats to EPUB (done):
- **Convert to EPUB** on the file's row in the details, or **Convert and Send** when a destination takes EPUB but not the book's format. The EPUB joins the same book; the original stays. A book that has an EPUB is not converted.
- Details and cover come from the library; an FB2's own cover is used when the book has none.
- Chapters: TXT by headings such as "Chapter 1" / "Κεφάλαιο Α΄" or form feeds; HTML and Markdown by headings; FB2 by sections, with its notes linked.
- TXT without an encoding mark: UTF-8, else a guess between Western, Greek and Cyrillic code pages.
- Images: those inside the file, only. Images next to an HTML or Markdown file are not in the library: left out, and counted in the message.
- Scripts, styles and forms are dropped. Markdown needs `python3-markdown`; without it the message says so.

## UI (GNOME HIG)
- `AdwNavigationSplitView`: sidebar, content, details. Under 860sp the details slide over the books; under 620sp the sidebar is its own page.
- Edits left unsaved (another book opened, details closed) are kept behind a toast with Save, and come back with the book; closing the window asks.
- `GtkGridView` with list model for covers; thumbnails cached on disk and loaded asynchronously.
- `AdwToastOverlay`, `AdwPreferencesDialog`, `AdwStatusPage` for the empty state.
- Follows system light/dark and accent color.
- UI is built in Python code, not Blueprint. May move to Blueprint widget by widget later.
- Errors are shown to the user (toast or status page), never only logged.

## Architecture
Python package `glafka`, installed with Meson so GNOME Builder can build and run it (`python3 -m glafka` runs it from the source tree):
- `glafka.core`: no GTK (`gi`) imports. Modules: `library`, `metadata`, `importer`, `grouping`, `text`, `send` (USB), `mail` (email), `convert`.
- `glafka.ui`: GTK4/libadwaita app, thin layer over `core`.
- Long-running work (import, hashing, conversion, sending) runs off the main thread.
- Database schema is versioned with `PRAGMA user_version`; every schema change ships a migration.
- Tests with `pytest` (core only); lint and format with `ruff`.

Stack: Python 3.11+, PyGObject (GTK 4, libadwaita), standard library `sqlite3`, `zipfile` + `xml.etree`, `smtplib` + `email`; libsecret through GObject introspection for the keyring; `Gio.VolumeMonitor` for USB. `lxml` (Fedora `python3-lxml`) for rewriting OPF files, because `xml.etree` renames namespace prefixes. Other third-party packages only when needed, Fedora-packaged ones preferred. No virtual environment (PyGObject is a system package).

## Open decisions
- Distribution: Meson install from source first; Flatpak later (needs removable-media permission for USB; `ebook-convert` backend unavailable in sandbox unless via `flatpak-spawn --host`).
- PDF library: decided 2026-12-26, none. poppler-utils (already used for covers) gives position and font data good enough; `pdfminer.six` (MIT) is the fallback if that changes. Still no AGPL dependency (PyMuPDF).
- Name availability: `glafka` checked 2026-10-31: free on PyPI and Flathub, two small unrelated GitHub repos. Re-check before publishing.

## Milestones
1. Workspace skeleton and empty libadwaita window.
2. `core`: SQLite library, EPUB metadata reader, import (files and Calibre library).
3. UI: grid, sidebar with grouped categories, search, details pane.
4. Send by USB, then by email.
5. Converters: `ebook-convert` backend, built-in text formats.
6. Polish: empty states, error messages, packaging.
