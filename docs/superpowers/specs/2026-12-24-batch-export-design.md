# A target folder for exports, and exporting many bags at once

Date: 2026-12-24. Status: approved by Daniel ("Build it", with subfolders kept in the target folder).

## Why

A day of recording leaves a folder with many bags, often in subfolders. Today each one has to be opened and exported by hand, and the export folder has to be chosen again for every bag.

## Goals

- **Target:** the export form offers "Next to the bag" (default) or "In one folder". The choice and the folder are remembered. The path can still be edited for one export.
- **Many bags:** "Export all bags in this folder" on the start page. Opening or dropping a folder that only holds bags in subfolders does the same. A list shows the bags with a tick box, size and date.
- **Settings:** one format and one set of options for all bags. Every topic is exported in full.
- **Running:** one bag after another, with progress and Stop. A bag that fails does not stop the rest. Bags that are already exported are skipped unless "Replace" is ticked.
- **Result:** one line per bag: done, incomplete or failed, and why.
- **Terminal:** `export --all FOLDER [-o TARGET]`. Exporting a single bag stays as it is.

## Not included

- Choosing topics or times per bag in the list. That is what opening a single bag is for. `-t`, `-x`, `--start` and `--end` do work with `--all` in the terminal.
- Exporting several bags in parallel, and the guided mode.

## Where exports go

| Bag | Next to the bag | In the target folder |
|---|---|---|
| `field/monday/run_1/` | `field/monday/run_1_export` | `target/monday/run_1_export` |
| `field/monday/loose.db3` | `field/monday/loose_export` | `target/monday/loose_export` |

`monday` is the place below the folder that was searched. A single bag goes to `target/run_1_export`. If two bags would share a folder (`run_1/` and `run_1.db3`), the second gets `_2`.

## Approaches

- **Search and export in the shared exporter (chosen).** App, page and terminal behave the same, and the command the app shows is true.
- **One window per bag.** Less work, but every export is still started by hand.
- **The page exports one bag after another.** The terminal would not have it, and closing the page would end it.

## Rules

- `.db3` and `.mcap` bags are found and exported alike.
- A folder is one bag if it has a `metadata.yaml`, or if its files are parts of one recording by their names: numbered from 0 as ROS 2 does it, or numbered and called like the folder. Otherwise each file is a bag. If a folder has files of both kinds, those that are not part of its bag are listed on their own, and their exports go next to the folder. A folder with a `metadata.yaml` but no recording is named. So nothing is left out in silence.
- A bag with topics that are not ROS 2 data, or without some of the files that its `metadata.yaml` lists, is incomplete, and the list names them. A file that was only renamed or unpacked is not missing: the number of messages is still right. Hidden folders and links to folders are not followed.
- `export_report.json` also stores the settings, and the path, size and time of the bag. "Already exported" means: same bag, not changed since, same settings, same content of the definition files. An export with other settings is never replaced without asking, and the result says so. The same goes for one with a guessed layout or raw bytes when the definition is known by now.
- Another bag with the same name (two days exported to one folder) gets `_2`. Its export is not replaced, also not with "Replace".
- While an export runs, `export_report.json.part` says from which bag it is. If it is still there, the export was stopped, and it is done again. It also lists the tables, for the next rule.
- Replacing an export removes its tables and pictures that the new one does not have, after the new ones are written. Nothing else in the folder is touched. A single export with `--force` only replaces files of the same name, as before.
- An export holds a lock on its folder (`flock`, not on Windows). A second one for the same folder ends with an error. Before writing, an export also checks that nobody else has written there since it looked.
- Names given to guessed fields (`<bag>_definitions` next to the bag) are used, as when the bag is opened.
- A full disk ends the whole run, because every other bag would fail too.
- Exit codes keep their meaning: 0 all complete, 3 something is missing or a bag failed, 1 nothing was written.
