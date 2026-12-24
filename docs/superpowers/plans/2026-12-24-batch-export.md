# Batch Export Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A remembered target folder for exports, and exporting every bag below a folder in one go.

**Architecture:** `ros2bag2csv.py` gets a section "Many bags" that finds bags, decides where each export goes and exports one bag into a result dict. The command line and the page's server each loop over it. The page gets a second view (list of bags) that shares the form fields with the bag view. The app only stores the target.

**Tech Stack:** Python standard library, plain HTML/JS, GTK 3 / WebKitGTK, pytest.

**Spec:** docs/superpowers/specs/2026-12-24-batch-export-design.md

## Global Constraints

- Python 3.8 or newer, no pip packages, no ROS.
- Recordings are never changed.
- Bag text reaches the page as text, never as HTML.
- Tests use synthetic bags from `tests/bagkit.py` only.
- The `.mcap` work happens in parallel in the same files: keep changes to existing functions small.

## Review Focus

- Two bags with the same name in one place (`run_1/`, `run_1.db3`): both are exported, to different folders. (Task 1)
- The disk fills up during a run: the run ends and says so. (Task 1)
- Stop, then run again: finished bags are skipped, the unfinished one is done again. (Tasks 1, 3)
- Folders with `.mcap` bags or without read permission: named, not left out silently. (Tasks 1, 2)
- A second window opens while a batch runs: progress and Stop still work in the first. (Task 3)

### Task 1: Find bags and export one of many (`ros2bag2csv.py`, `tests/test_batch.py`)

**Produces:**
- `is_bag_folder(folder, names) -> bool`, `bag_name(path) -> str`
- `Found(path, title, size, files, changed)` and `Search(root, bags, unsupported, unreadable)`, `find_bags(folder) -> Search`
- `export_places(search, target=None) -> [Path]`, in the order of `search.bags`
- `Choices(formats, topics, exclude, start, end, binary, array_columns, guess, msgs)` with `.record() -> dict` and `.options(bag, out, force, missing) -> Options`
- `earlier_export(out, found, choices) -> ('' | 'same' | 'unfinished' | 'other', report or None)`
- `export_found(found, out, choices, force=False) -> {path, title, out, state, complete, notes, messages, report, full}`, state one of `done incomplete failed before taken nothing`
- `shortcomings(report) -> [str]`, `Stopped`

- [ ] Tests: which folders and files count as bags; places next to the bag and in a target; same names; skip, redo, other settings, changed bag, force; a broken bag gives `failed`; a full disk sets `full`; saved field names are used
- [ ] Implement, run, commit

### Task 2: `export --all` (`ros2bag2csv.py`, `tests/test_batch.py`)

**Produces:** `export --all FOLDER [-o TARGET] [--without BAG ...]`, `command_export_all(args) -> exit code`

- [ ] Tests: exit codes 0, 1 and 3; the table with one line per bag; `--without`; `-t` that only some bags have; `.mcap` and unreadable folders are named; single exports are unchanged
- [ ] Implement, run, commit

### Task 3: Server (`ros2bag2csv_ui.py`, `tests/test_ui.py`)

**Produces:**
- `GET bag?target=DIR`: `out` lies in DIR
- `POST find {path}`; `POST open` with a folder of bags: job result `{found: {root, bags, unsupported, unreadable}}`; `GET state` has `found`
- `POST batch-command {bags, target, formats, binary, array_columns, guess, msgs, force}` gives `{command, earlier: {path: ...}, outs: {path: ...}}`
- `POST batch` (same body): job with `step {number, count, title, size, before, all}` and `result {bags, count, folder, command}`, filled while it runs and kept after Stop

- [ ] Tests for each, the shown command does the same export, Stop and continue, and two sessions at once
- [ ] Implement, run, commit

### Task 4: Page and app (`ros2bag2csv_ui.html`, `ros2bag2csv_app.py`, `tests/test_app.py`)

**Produces:** app message `{what: 'target', target?: {on, folder}}` answering the stored target; `{what: 'open', path}`; `app.json` key `target`

- [ ] Tests: the target is remembered for the next bag and after a restart; dropping a folder shows the list; the export writes every bag and shows a line for each; a broken state file does no harm
- [ ] Implement, look at it in light and dark, narrow and wide, commit

### Task 5: README, skill, launcher

- [ ] README (app, terminal, commands, exit codes), `skills/ros2bag2csv/SKILL.md`, usage text of `ros2bag2csv`
- [ ] Whole test suite, real app, review
