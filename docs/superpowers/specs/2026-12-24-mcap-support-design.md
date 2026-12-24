# Support for .mcap bags

Date: 2026-12-24. Status: approved and built on 2026-12-24.

## Why

ROS 2 records `.mcap` by default since Iron. ros2bag2csv refuses these files, so it cannot open a default recording from a current ROS 2.

## Goal

Everything the tool does with a `.db3` bag also works with an `.mcap` bag: the app, the page, the guided mode and the commands `info`, `export`, `recover` and `metadata`.

What stays as it is:

- The recording is never changed.
- Python 3.8 or newer, no ROS and no pip packages.
- The export files, options and exit codes. Exports of `.db3` bags do not change.

## Not included

- Converting between `.db3` and `.mcap`.
- Writing compressed `.mcap` files.
- Data that is not ROS 2 (message encoding other than `cdr`, such as JSON, Protobuf or ROS 1). A file with nothing else is refused with a message that names the encoding. In a mixed file these topics are named and left out, and the exit code is 3.
- MCAP attachments. `info` mentions them if there are any.

## What ROS 2 writes

Checked on 2026-12-24 with synthetic recordings by ROS 2 Lyrical (rosbag2 0.33.5, libmcap 2.1.3), including one stopped with SIGKILL.

| Finding | What it means here |
|---|---|
| Messages are stored in chunks of about 0.8 MB. The recorder keeps a chunk in memory until it is full. | A crash loses the last, unfinished chunk. A recording that crashed before the first chunk was full holds no messages at all. |
| The checksum of a chunk is 0 (not set) by default, also with the zstd presets. | Garbage inside a message is usually not recognizable, the same as in `.db3`. Checksums only help if someone turned them on. |
| The number of each message is always 0. | Lost messages cannot be counted from the messages themselves. |
| Topic names and definitions are written once, before the first message of the topic, and again at the end of the file. | If a crashed file also has a damaged first chunk, the names must be worked out, as for `.db3` today. |
| The preset `fastwrite` writes no chunks and no message index. | The tool must also read files without an index. |
| Files are called `0_<name>_<date>.mcap`. | Finding the files of a split bag by `_0`, `_1` at the end of the name is not enough. |
| LZ4 is only used if someone sets it in a storage config file. | Rare, but it must work. |

## Approaches

**A. A small index, messages stay in the file (chosen).** On opening, the tool builds a temporary SQLite index with the topic, time and position of each message. A view gives it the same `topics` and `messages` tables as a `.db3` bag, and a function fetches a message's bytes from the `.mcap` file when a query asks for them.
Tested in a trial: the queries the tool uses today, including the two in `ros2bag2csv_ui.py`, run on it unchanged. It needs about 21 bytes per message, and 2 million messages were indexed in 1.2 s. An error in a damaged chunk arrives as a database error, which already starts the repair.

**B. Convert to a temporary `.db3` when opening.** Least new code for reading. But every bag would be copied in full first: slow, and a 50 GB bag needs 50 GB of free space.

**C. A separate reader without SQLite.** No index database, but sorting by time, stepping, sampling and the timeline would all have to be written a second time and kept in step.

This replaces the earlier idea of moving the two queries out of the page: with A they can stay.

## How it works

### Reading

- `McapFile` extends `DbFile` and replaces how a file is prepared, loaded and repaired. `Bag`, `resolve`, `export` and the page keep using the same interface.
- The index is a private temporary SQLite database (`sqlite3.connect('')`), which SQLite moves to disk by itself when it gets large.
- If the file has a sound end, the index comes from its chunk and message indexes, without unpacking anything. Otherwise the file is walked from the start.
- Messages are numbered in file order, which is the order of recording.
- Channels with the same topic name, type and encoding become one topic.
- Messages in uncompressed chunks are read directly. Of compressed chunks, the last few stay unpacked in memory, up to a fixed size.
- `.mcap.zstd` files (compressed as a whole) are unpacked to a temporary copy first, as `.db3.zstd` files are today.
- Compressed files need what `.db3.zstd` needs today: Python 3.14, `zstandard` or the `zstd` program. LZ4 needs the `lz4` package or program. If it is missing, the error says what to install.

### Finding the files

- Files are recognized by their first bytes or by the ending `.mcap` / `.mcap.zstd`.
- In a folder with both kinds, `metadata.yaml` decides. Without it, the tool asks for one of the files.
- The page's file list, the guided mode, the app's file dialog and "Open with" include `.mcap`.

### Damaged files

A file counts as damaged if its end is missing, its index does not match the file, or a chunk cannot be read. `info --check` unpacks every chunk, reads every record, and compares checksums where they are set.

To repair, the tool walks the file record by record:

- Where a record makes no sense, it searches for the next place where believable records follow each other, and counts the bytes it skipped.
- From a compressed chunk that is broken, it takes the messages before the break.
- Messages with an impossible time are left out, as for `.db3`.
- Lost topic names come from the end of the file, then from `metadata.yaml` or the other files of the bag, then from the data, with the code that does this for `.db3`.

For reading, this only makes a new index. No copy of the bag is needed.

What the tool says about losses:

- If the end of the file or `metadata.yaml` is there, it compares the counts and says how many messages are missing.
- If the recorder crashed, it says that the last moments of the recording were never written, and that their number is not known. The exit code is 3.
- If no chunk was finished, it says that the file holds no messages because the recorder stopped before writing any.

### recover and metadata

- `recover` on an `.mcap` bag writes `.mcap` files, `metadata.yaml` and `recovery_report.json`.
- Sound chunks are copied byte for byte, so they stay compressed. Other messages go into new, uncompressed chunks. The indexes and the end of the file are written new.
- `metadata` rebuilds `metadata.yaml` with `storage_identifier: mcap`, in the version that the recording itself uses.

## Tests

- `tests/bagkit.py` gets its own `.mcap` writer that shares no code with the tool, as for `.db3`. It covers files with and without chunks, with and without an index, zstd, LZ4, checksums, several channels for one topic, split bags and encodings other than `cdr`.
- The same messages in a `.db3` and an `.mcap` bag must give the same export files.
- Damage: cut at many places, zeros or garbage in the first, a middle and the last chunk, a broken compressed chunk, a missing end, an empty recording.
- The page and the app open, step through, plot, export and repair an `.mcap` bag.
- With ROS 2 sourced: files written by rosbag2 with each preset are read correctly, and ROS 2 opens and reads the bags that `recover` and `metadata` write.
- All existing tests stay green without changes, except those that expect `.mcap` to be refused.
- Only synthetic bags are used. No bags on this PC are searched for or opened.

## Order of work

1. Read, `info` and `export` in the terminal.
2. Damaged files, `recover` and `metadata`.
3. The guided mode, the page and the app.
4. `install.sh`, README, the agent skill and `.gitignore`.

Each step ends with its tests passing.

## Left to the builder

The size of the unpacked-chunk memory, the exact wording of messages, and how a believable record is recognized, as long as the damage tests pass.
