# Look library and projects - plan (agreed 2026-11-28, built 2026-11-29)

Why: saving feels hard. Today "Save look" puts a look in a hidden folder (%APPDATA%\LumaTRX\presets) and on the one
and only playlist; Import only appends to it. There's no library apart from the playlist and no way to keep several
gigs side by side.

## What to build

1. **Looks library** - every saved look lives in `Documents\LumaTRX\Looks` (one file per look + thumbnail). A
   browsable panel of thumbnails, separate from the playlist; drag (or "Add to playlist") into the current project.
   Removing a tile from a playlist never deletes the look.
2. **Projects** - one gig / show = one `.lumatrx-project` file in `Documents\LumaTRX\Projects`, holding:
   the playlist in order, each look's transition / timing (look_meta), **copies** of its looks (self-contained: carry
   one file to another PC), the sources setup (Source 1-4 descriptions), tempo and transition settings.
   - File menu: New project, Open project..., Save project (Ctrl+S), Save project as..., Recent projects,
     Show in folder. "Save look..." moves to its own key (keep Ctrl+Shift+S?) and saves to the library + adds the
     tile to the current project.
   - Title bar shows the project name, with a dot while there are unsaved changes; ask before closing / opening
     another with unsaved changes.
   - Library changes don't reach projects by themselves (a prepared gig never changes behind the user's back);
     a project tile can offer "Update from library" when its copy differs.
3. **Kept global** (not per project): MIDI mappings, interface settings, AI detection settings.
4. **Migration** - on first start: the current playlist becomes the project "My looks" (opened), and every look in
   presets/ is copied into the library. Old `.lumatrx-look` / `.lumatrx-playlist` / `.lumoria-*` files still open
   (a playlist file opens as a new project; a look file goes into the library).
5. Session restore keeps working (it restores the open project + unsaved state).

## Notes for the build

- Code today: `app.save_preset`, `PRESET_DIR`, `PLAYLIST_FILE`, `look_meta`, `export_looks` / `import_looks`,
  `ui.file_menu`, the playlist panel in ui.py; thumbnails via `save_thumb` / `thumb_path`; `lookcheck.clean_look` /
  `clean_meta` for anything read from a file.
- Tests with a throwaway data folder (redirect the new Documents paths too - never touch the user's real ones).
- Then: build 0.13.0 for testers (also carries sources as layers + the AI detection note).

## As built (2026-11-29)

- projects.py (file format, folders, recent list, names); App: start_projects (first-start migration to "My looks"),
  save_project / open_project / new_project, project_action + "Save changes first?" (answer_project_question),
  add_to_library (Save look also writes the library copy), check_project (unsaved `*`, every few seconds).
- Closing doesn't ask: the working set and session are kept and reopen as they were, still marked unsaved.
- Not built (yet): deleting from the library inside the app (use Show in folder), "Update from library" for a
  project's copy, carrying MIDI mappings / settings in one export file.
