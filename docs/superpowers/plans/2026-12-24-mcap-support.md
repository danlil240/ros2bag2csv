# .mcap Support Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Everything ros2bag2csv does with a `.db3` bag also works with an `.mcap` bag.

**Architecture:** `McapReader` reads the records of an `.mcap` file. `McapFile`, a subclass of `DbFile`, builds a private SQLite index from it, with a `messages` view whose `data` column is fetched from the file by the SQL function `mcap_message`. All existing queries run on that view. `write_mcap` writes the clean copy for `recover`.

**Tech Stack:** Python standard library only. pytest for tests.

**Spec:** [2026-12-24-mcap-support-design.md](../specs/2026-12-24-mcap-support-design.md)

## Global Constraints

- Python 3.8 or newer, no ROS and no pip packages. All reading code stays in `ros2bag2csv.py`, because the terminal needs only that file.
- The recording is never changed.
- Exports of `.db3` bags do not change. Existing tests stay green without changes, except those that expect `.mcap` to be refused.
- Exit codes: 0 complete, 1 error, 3 something is missing, 130 stopped.
- Only synthetic bags. No bags on this PC are searched for or opened.
- Test suites run through `~/.agents/jobq`, with the test files side by side.
- Nothing is committed until Daniel asks for it.

## Review Focus

- A split recording whose last file is empty or has no finished chunk: the other files are still exported (Task 2).
- Two channels for the same topic: one topic, messages in time order, stepping works across both (Task 1, 3).
- A chunk whose length field is garbage: the rest of the file is not swallowed (Task 2).
- Message data that looks like records (long runs of zeros or small integers): no invented messages (Task 2).
- `recover` on a bag with topics that are not ROS 2 data: they are still in the copy (Task 2).

---

### Task 1: Read, info and export

**Files:** Modify `ros2bag2csv.py`, `tests/bagkit.py`, `tests/test_export.py`. Create `tests/test_mcap.py`.

**Interfaces produced:**
- `BAG_FILE`: regular expression for `.db3`, `.mcap` and their `.zst` / `.zstd` forms at the end of a name.
- `one_recording(names) -> bool`: are these the files of one split bag? Knows `run_0.db3`, `run_1.db3` and `0_run_2026_12_24-15_10_58.mcap`.
- `Unpacker`, with the instances `Zstd` and `Lz4`: `decompress(data) -> bytes`, `decompress_file(source, target)`, `partly(data) -> (bytes, problem or None)`.
- `McapReader(path)`: `end()`, `indexed(end)`, `scan(careful, counters)`, `message(chunk, offset, time)`, `close()`. Rows are `(channel, time, chunk, offset)`.
- `McapFile(DbFile)` with `storage = 'mcap'` and `left_out = [(topic, encoding)]`. `DbFile.storage = 'sqlite3'`, `DbFile.left_out = []`.
- `open_file(path, workspace) -> DbFile`.
- `bagkit.make_mcap(path, topics, messages, chunk=, compression=, index=, crc=, end=, definitions=, encodings=, distro=)`: takes the same `topics` and `messages` as `make_db`.

- [x] Write the tests: `test_an_mcap_bag_gives_the_same_export_as_a_db3_bag` (over chunked, unchunked, no index, zstd, LZ4, checksums), `test_definitions_in_the_file_decode_a_custom_type`, `test_two_channels_of_one_topic_become_one_topic`, `test_a_split_recording_with_the_new_file_names`, `test_other_encodings_are_left_out_and_named` (exit 3), `test_a_file_without_ros_2_data_is_refused` (exit 1, names the encoding), `test_a_folder_with_both_kinds_needs_metadata`, `test_a_compressed_file_is_read`, `test_a_missing_lz4_says_what_to_install`, `test_the_recording_is_left_byte_identical`.
- [x] Run them, see them fail with "is an MCAP bag".
- [x] Implement, run `tests/test_mcap.py` and `tests/test_export.py`, see them pass.

### Task 2: Repair, recover and metadata

**Files:** Modify `ros2bag2csv.py`, `tests/test_mcap.py`.

**Interfaces produced:**
- `McapFile.verify()`, `McapFile.repair(workspace)`; `salvaged` gets the extra keys `unfinished`, `skipped_bytes` and `doubtful`.
- `DbFile.write_clean(target, bag)` and `McapFile.write_clean(target, bag)`, used by `recover_bag`.
- `Bag.only(file) -> Bag`: the same bag with one file.
- `make_metadata`: `storage_identifier` from the files; for `.mcap` the version that the recording uses, from 5 to 9.

- [x] Write the tests: cut at many places, zeros and garbage in the first, a middle and the last chunk, a broken compressed chunk, a garbage chunk length, a wrong checksum, a missing end, no finished chunk, an empty last file of a split bag, lost topic names with and without `metadata.yaml`, message data full of zeros and small integers, garbage times, a kept copy of other encodings, an untouched source, `metadata` with version and `storage_identifier`. Every recovered message must equal a recorded one.
- [x] Run them, see them fail. Implement. See them pass.

### Task 3: Guided mode, page and app

**Files:** Modify `ros2bag2csv.py` (`nearby_bags`, `choose_bag`), `ros2bag2csv_ui.py` (`databases`, `list_folder`), `ros2bag2csv_ui.html` (texts), `ros2bag2csv_app.py` (`BAG_FILE`, file dialog, `KIND`, `ENTRY`), and their tests.

- [x] Write the tests: the page lists and opens `.mcap` bags, steps through two channels in time order, shows the timeline, exports, repairs and saves; the app opens the whole bag for one of its `.mcap` files; the menu entry is registered for `.mcap`; the guided mode finds `.mcap` bags.
- [x] Run them, see them fail. Implement. See them pass.

### Task 4: Installer, README, skill, and ROS 2 itself

**Files:** Modify `install.sh`, `README.md`, `skills/ros2bag2csv/SKILL.md`, `.gitignore`. Create `tests/test_mcap_against_ros.py`.

- [x] Write the test against ROS 2: files that rosbag2 writes with the presets `none`, `fastwrite`, `zstd_fast` and with LZ4 are exported completely; rosbag2 opens and reads what `recover` and `metadata` write.
- [x] Update the texts. Version `1.1.0`.
- [x] Run all tests, with and without ROS 2 sourced.
