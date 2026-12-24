---
name: ros2bag2csv
description: Use when a task involves a ROS 2 bag recording (a rosbag2 folder, .mcap, .db3 or .db3.zstd file) - reading its topics or messages, getting the data into CSV, JSON Lines or pandas, extracting images or point clouds, decoding custom message types without their source, or when a bag is damaged, truncated, has a missing metadata.yaml, or fails with "database disk image is malformed" or an MCAP read error. Works without ROS installed.
---

# ros2bag2csv

The `ros2bag2csv` command inspects, exports and repairs ROS 2 bags, both `.mcap` and `.db3`. It needs no ROS and no pip packages, and it never changes the recorded data. Use it instead of writing a CDR decoder or installing rosbag2.

**Always give a subcommand** (`info`, `export`, `recover`, `metadata`). Without one, `ros2bag2csv` and `ros2bag2csv BAG` open a window on the user's screen and block until it is closed. Only do that when the user wants to look at the bag themselves.

## Workflow

`BAG` is the bag folder, or one `.mcap`, `.db3`, `.mcap.zstd` or `.db3.zstd` file.

1. Look first. This prints the topics, types, message counts, rates and damage:

   ```bash
   ros2bag2csv info BAG
   ```

2. If `info` says the bag is damaged, repair a copy and use the copy from here on. Ignore the counts of the damaged bag: it can show "0 messages" while thousands can be saved.

   ```bash
   ros2bag2csv recover BAG -o BAG_recovered
   ```

   Tell the user how many messages were lost, or that the number is not known, which is common for an `.mcap` file without its end. This is printed here and stored in `BAG_recovered/recovery_report.json`. Later exports of the copy end with 0 and do not mention it.

3. Export only what you need, to a new folder:

   ```bash
   ros2bag2csv export BAG -t /imu "/camera/*" --start 10 --end 25 -o out
   ```

4. Check the exit code and `out/export_report.json` before you use the data.

For a folder with many bags, use one command instead of a loop:

```bash
ros2bag2csv export --all FOLDER -o out
```

It finds every bag in the folder and its subfolders and writes each to `out/<subfolder>/<bag>_export`. Without `-o`, each export goes next to its bag. The table at the end has a line for each bag: `done`, `incomplete`, `failed`, `done before` (skipped, the same export is there), `not replaced` (another export is there, see `--force`) or `left out` (none of the topics of `-t`). Run it again after an interruption: finished bags are skipped. The options below work for all bags.

| Exit code | Meaning |
|---|---|
| 0 | complete |
| 1 | error, nothing useful written; the message says why |
| 3 | `info`: the bag is damaged. Other commands: written, but something is missing (lost messages, a file of the recording that is gone, see `missing_files` in the report, a repaired file, raw bytes, topics that are not ROS 2 data, see `left_out`, or with `--all` a bag that was not exported). Tell the user what |

## Export options

| Option | Effect |
|---|---|
| `-o DIR` | output folder; the default is `<bag>_export` in the current folder. A folder with files in it is refused unless you add `--force`, which replaces files of the same name. With `--all`, `--force` replaces earlier exports of the same bags |
| `--all`, `--without BAG ...` | every bag below a folder; leave some out, by path or pattern: `"monday/test_*"` |
| `-t TOPIC ...` / `-x TOPIC ...` | only these topics / all but these. Quote patterns: `"/camera/*"` |
| `--start T`, `--end T` | seconds from the start of the bag, Unix time, or `2024-05-31T14:00:00`. Both ends are included |
| `-f csv\|jsonl\|both` | JSON Lines keeps the nested structure |
| `--binary files\|skip\|hex` | images and point clouds become files by default; `skip` leaves them out, which is faster and smaller |
| `--array-columns N` | arrays up to N elements (default 32) get a column each, longer ones are one JSON cell |
| `-m PATH` | folder with `.msg`/`.idl` files or a whole ROS workspace, for custom types |
| `--no-guess` | raw bytes instead of a guessed layout |

## Reading the result

- `/robot/pose` becomes `robot__pose.csv`. Take file names from `topics[].files` in `export_report.json`.
- Every table starts with `bag_time_ns`, `bag_time_iso` and `elapsed_s` (seconds from the start of the bag). Then one column per field: `pose.position.x`, `header.stamp.sec`.
- Keep `bag_time_ns` as an integer. As a float it loses precision.

```python
import json, pandas as pd
report = json.load(open('out/export_report.json'))
files = {t['topic']: t['files'] for t in report['topics']}
imu = pd.read_csv('out/' + files['/imu'][0])
```

## Custom types

`info` shows "unknown, can be guessed" for a type without a definition. If its source is on this computer, pass it with `-m`. Otherwise the layout is guessed: `layout_source` in the report is `guessed` or `partly guessed`, and fields get names such as `field_3`.

The values are usually right, but the names carry no meaning, and fields that never change can be split or joined wrongly. Tell the user that the layout is guessed, and do not present your reading of a field as fact. To name fields, edit the draft in `out/message_definitions/`, then export again to another folder with `-m out/message_definitions`.

## Bag that ROS 2 will not open

If only `metadata.yaml` is missing or wrong, `ros2bag2csv metadata BAG` rebuilds it. This writes into the bag folder and keeps a wrong old file as `.bak`. If the recording itself is damaged, use `recover`: its output folder is a clean bag with new metadata.

## Limits

- `recover` keeps the format. It does not turn `.mcap` into `.db3` or back; `ros2 bag convert` does that where ROS 2 is installed.
- Topics in an `.mcap` file that are not ROS 2 data (JSON, Protobuf) and attachments are not exported.
- If the command says that it needs `zstandard` or `lz4`, the recording is compressed. Ask the user before you install something.
- Large exports take time and disk space. Compare the size that `info` shows with the free space, and use `-t`, `--start`, `--end` and `--binary skip`.
- If the command is not found, try `~/.local/bin/ros2bag2csv`.
