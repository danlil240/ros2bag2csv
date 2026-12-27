---
name: ros2bag2csv
description: Use when a task involves a ROS 2 bag recording (a rosbag2 folder, .mcap, .db3, .mcap.zstd or .db3.zstd file) - reading its topics or messages, getting the data into CSV, JSON Lines or pandas, extracting images or point clouds, exporting many bags at once, looking at a bag in a window or over SSH, decoding custom message types without their source, or when a bag is damaged, truncated, has a missing metadata.yaml, or fails with "database disk image is malformed" or an MCAP read error. Works without ROS installed.
---

# ros2bag2csv

The `ros2bag2csv` command inspects, exports and repairs ROS 2 bags, both `.mcap` and `.db3`. It needs no ROS and no pip packages, and it never changes the recorded data. Use it instead of writing a CDR decoder or installing rosbag2.

**Always give a subcommand from this table.** Without one, `ros2bag2csv` and `ros2bag2csv BAG` open a window on the user's screen and, on Linux, block until it is closed. See [For the user](#for-the-user).

| Command | What it does |
|---|---|
| `ros2bag2csv info BAG` | topics, types, message counts, rates, damage. `--check` reads every message to find hidden damage. `-m PATH` shows if your definitions fit |
| `ros2bag2csv export BAG` | one table per topic, in `<bag>_export` in the current folder |
| `ros2bag2csv export --all FOLDER` | every bag in a folder and its subfolders |
| `ros2bag2csv recover BAG` | a clean copy of a damaged bag, in `<bag>_recovered` in the current folder or in `-o DIR`. `--force` also copies a healthy bag, for example to turn a `.db3.zstd` file into a plain `.db3`, and allows a folder with files in it |
| `ros2bag2csv metadata BAG` | rebuilds `metadata.yaml` in the bag folder. `-o FILE` writes it elsewhere, for example if the folder is read-only |

`BAG` is the bag folder, or one `.mcap`, `.db3`, `.mcap.zstd` or `.db3.zstd` file. If a folder has `.db3` and `.mcap` files and no `metadata.yaml`, give the file.

## Workflow

1. Look first:

   ```bash
   ros2bag2csv info BAG
   ```

2. If `info` says the bag is damaged, repair a copy and use the copy from here on. Ignore the counts of the damaged bag: it can show "0 messages" while thousands can be saved.

   ```bash
   ros2bag2csv recover BAG -o BAG_recovered
   ```

   Tell the user what was lost, see [Damaged bags](#damaged-bags). Later exports of the copy end with 0 and do not mention it.

3. Export only what you need, to a new folder:

   ```bash
   ros2bag2csv export BAG -t /imu "/camera/*" --start 10 --end 25 -o out
   ```

4. Check the exit code and `out/export_report.json` before you use the data.

| Exit code | Meaning |
|---|---|
| 0 | complete. A guessed layout and a time range without messages also end with 0, so check `layout_source` and `exported` in the report |
| 1 | error, nothing useful written; the message says why. With `--all`: no bag was exported |
| 2 | wrong options. Put `BAG` first: after `-t`, `-x` or `--without` it is taken for one more name |
| 3 | `info`: the bag is damaged. Other commands: written, but something is missing (lost messages, a file of the recording that is gone, see `missing_files` in the report, a repaired file, raw bytes, topics that are not ROS 2 data, see `left_out`, or with `--all` a bag that was not exported). Tell the user what |
| 130 | stopped with Ctrl-C. Files ending in `.part` are unfinished: do not use them, export again |

An export folder without `export_report.json` is not complete.

## Export options

| Option | Effect |
|---|---|
| `-o DIR` | output folder. One with files in it is refused unless you add `--force`, which replaces files of the same name |
| `-t TOPIC ...` / `-x TOPIC ...` | only these topics / all but these. Quote patterns: `"/camera/*"`. In Git Bash on Windows, put `MSYS_NO_PATHCONV=1` before the command, or it turns `/camera` into a path |
| `--start T`, `--end T` | seconds from the start of the bag, Unix time, or `2024-05-31T14:00:00` (UTC, unless it ends with a zone such as `+02:00`). Both ends are included |
| `-f csv\|jsonl\|both` | the format, default `csv`. JSON Lines keeps the nested structure |
| `--binary files\|skip\|hex` | images, point clouds and other data over 256 bytes: files (default), left out, which is faster and smaller, or hex text in the table |
| `--array-columns N` | arrays up to N elements (default 32) get a column each, longer ones are one JSON cell |
| `-m PATH` | definitions of custom types: a file, a folder or a whole ROS workspace with `.msg`, `.srv`, `.action` or `.idl` files. Repeat it for more paths |
| `--no-guess` | raw bytes instead of a guessed layout |

## Many bags

Use one command instead of a loop. All export options work for it:

```bash
ros2bag2csv export --all FOLDER -o out --without "monday/test_*"
```

- Each bag goes to `out/<subfolder>/<bag>_export`. Without `-o`, each export goes next to its bag.
- `--without BAG ...` leaves bags out, by path below the folder (`monday/run_1`) or by pattern. For a whole subfolder write `"monday/*"`, its name alone is an error.
- Numbered files (`run_0`, `run_1`) or files with a `metadata.yaml` are one bag, other files one bag each. The same recording as `.db3` and as `.mcap` is exported twice.
- A topic of `-t` only has to be in some of the bags.
- Run the same command again after an interruption or a full disk: finished bags are skipped.

The table at the end has a line for each bag:

| Result | Meaning |
|---|---|
| `done`, `incomplete`, `failed` | the last two say why |
| `done before` | skipped, the same export is there |
| `not replaced` | the folder has something else: an export with other settings, from before the bag changed, or other files. `--force` replaces it |
| `left out` | none of the topics of `-t` is in this bag |

An export of another bag with the same name is never replaced, not even with `--force`: the new one goes to `<bag>_export_2`.

## Reading the result

- `/robot/pose` becomes `robot__pose.csv`. Take file names from `topics[].files` in `export_report.json`.
- Every table starts with `bag_time_ns`, `bag_time_iso` (UTC) and `elapsed_s` (seconds from the start of the bag). Then one column per field: `pose.position.x`, `header.stamp.sec`, `covariance[0]`.
- Keep `bag_time_ns` as an integer. As a float it loses precision.
- A `.jsonl` line is `{"bag_time_ns": ..., "bag_time_iso": ..., "msg": {...}}`, with the message nested in `msg`. NaN and infinity are the texts `"NaN"`, `"Infinity"` and `"-Infinity"`.
- Images, point clouds and other large data are files in a folder per topic. The column of the field, usually `data`, has the path below the output folder: `camera__image/000004_<bag_time_ns>.png`. Images are `.png` or `.jpg` (`.webp` and `.tiff` if recorded so), point clouds `.pcd`, everything else `.bin`. With `--binary skip` the cell says `<900 bytes>`.
- A topic without any layout has the columns `size_bytes` and `raw_cdr_hex` after the times.

```python
import json, pandas as pd
report = json.load(open('out/export_report.json'))
files = {t['topic']: t['files'] for t in report['topics']}
imu = pd.read_csv('out/' + files['/imu'][0])
```

`export_report.json` has these keys:

| Key | Meaning |
|---|---|
| `topics[]` | for each topic `topic`, `type`, `messages` (in the whole bag), `exported` (rows written), `undecoded`, `files`, `binary_files` (how many), `layout_source` and `note` |
| `topics[].undecoded` | messages that do not match their type. They are not in the topic's table, but in `undecoded_messages.csv`, with the reason and the raw bytes |
| `repaired` | damaged files that were read from a repaired copy. What was lost is only printed; `recover` also stores it |
| `left_out`, `missing_files`, `conflicts` | only there if needed: topics that are not ROS 2 data, files of the recording that are gone, and types with different definitions in this bag, so that some values may be wrong |
| `settings` | the options of this export |

## Custom types

"Layout from" in `info` and `layout_source` in the report say where a layout is from. The first one that fits the recorded bytes is used: `your files` (`-m`), `in the bag`, `built-in` (standard ROS 2 packages), `installed ROS`.

`info` shows "unknown, can be guessed" for a type without a definition. If its source is on this computer, pass it with `-m`, and check it first:

```bash
ros2bag2csv info BAG -m ~/ws_a -m ~/ws_b
```

Otherwise the layout is guessed: `layout_source` is `guessed` or `partly guessed` (the end of each message stays hex), and fields get names such as `field_3`. It needs about 20 messages with changing values. The values are usually right, but the names carry no meaning, and fields that never change can be split or joined wrongly. Tell the user that the layout is guessed, and do not present your reading of a field as fact.

To name fields, edit the draft in `out/message_definitions/`, then export again to another folder with `-m out/message_definitions`. Names that the user gave in the app or the browser page are in `<bag>_definitions` next to the bag. `export --all` uses that folder by itself. For one bag pass it: `ros2bag2csv export runs/my_run -m runs/my_run_definitions`.

With such a draft the report says `your files`, but the layout is still a guess. A `.msg` file that starts with `# GUESSED by ros2bag2csv` is one: only its names are from the user, and fields still called `field_3` have no known meaning.

## Damaged bags

`recover` handles files that are cut off, have zeros or garbage in them, or lost their index or topic table, and what a crashed recorder left behind. Its output is a clean bag that ROS 2 can play, with a new `metadata.yaml`. `export` of a damaged bag works too, from a repaired temporary copy, and ends with 3.

What was lost is printed and stored in `BAG_recovered/recovery_report.json`, in `files[]` for each file of the bag. `messages` is what was saved, `damage` says what is wrong with the file.

| Key | Meaning if it is not 0, false or empty |
|---|---|
| `missing` | this many messages could not be saved |
| `cut_bytes` | the end of the file is gone, with the messages in it. Their number is not known, also if `missing` is 0 |
| `unfinished`, `uncounted`, `skipped_bytes`, `damaged_rows` | messages may be lost, and the number is not known. Common for an `.mcap` file without its end |
| `doubtful` | values in this many messages may be wrong |
| `renamed_topics` | the name of a topic was lost. Name and type are from the metadata if possible. Otherwise the topic is now `/unknown_topic_3`, with a type recognized from the data: ask the user which topic it is |

`info --check` only says that all bytes can be read. Messages that do not match their type show up in an export, as `undecoded`.

If only `metadata.yaml` is missing or wrong, `ros2bag2csv metadata BAG` is enough. It keeps a wrong old file as `.bak`. It refuses a damaged recording: use `recover`.

## For the user

These are for a person. Most of them block until they are closed, so start them only when the user asks to look at a bag, and in the background.

| Command | What the user gets |
|---|---|
| `ros2bag2csv BAG` | the desktop app. Without a bag it starts empty |
| `ros2bag2csv browser BAG` | the same view as a page in the browser |
| `ros2bag2csv guided BAG` | questions and menus in the terminal. It needs the user's own terminal, so give them the command. Without a terminal it only prints what `info` prints |

The app and the page show a timeline of every topic with its gaps, single messages, images and plots of any number. They can export a part of the time, save a repaired bag, name the fields of a guessed type, and export all bags of a folder.

For a bag on another computer, start the page there:

```bash
ros2bag2csv browser BAG --no-browser --port 8765
```

It prints an address. The user runs `ssh -L 8765:127.0.0.1:8765 user@robot` on their own computer and opens that address there, including the part after `#`. If the port is taken, the next free one is used, so read it from the address. Ctrl-C on the robot stops it.

## Limits

- `recover` keeps the format. It does not turn `.mcap` into `.db3` or back; `ros2 bag convert` does that where ROS 2 is installed.
- Topics in an `.mcap` file that are not ROS 2 data (JSON, Protobuf) and attachments are not exported.
- If the command says that it needs `zstandard` or `lz4`, the recording is compressed. Ask the user before you install something.
- Large exports take time and disk space. Compare the size that `info` shows with the free space, and use `-t`, `--start`, `--end` and `--binary skip`. Damaged and `.zstd` files also need space for a temporary copy: set `TMPDIR` to a folder on a larger disk.
- If the command is not found, try `~/.local/bin/ros2bag2csv`, on Windows `%LOCALAPPDATA%\ros2bag2csv\bin\ros2bag2csv.exe`. If it is not installed, the user can get it with `git clone https://github.com/danlil240/ros2bag2csv.git` and `./ros2bag2csv/install.sh` (Linux, no sudo) or `powershell -ExecutionPolicy Bypass -File ros2bag2csv\install.ps1` (Windows, no admin rights). Ask before you install it for them.
- `ros2bag2csv --version` shows the version. If an option or `.mcap` is refused, it is an old one. To update, the user runs `git pull` and the installer again in their copy of the project.
