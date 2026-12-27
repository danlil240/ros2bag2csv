<img src="ros2bag2csv.svg" width="96" alt="">

# ros2bag2csv

Exports ROS 2 bags (`.mcap` and `.db3`) to CSV or JSON Lines, repairs damaged bags and rebuilds `metadata.yaml`.

The script needs only Python: no ROS, no pip packages, and no source of custom message types. It is written for Python 3.8 or newer. It is tested on Linux with 3.10, 3.12 and 3.14, and on Windows 11 with 3.8 and 3.12. Recordings are never changed: repairs are written to a new folder.

There are three ways to use it: a desktop app, a page in your browser, or the terminal. All do the same work and write the same files.

## Install

Get the project:

```bash
git clone https://github.com/danlil240/ros2bag2csv.git
```

### Linux

Run the installer. It needs no sudo:

```bash
./ros2bag2csv/install.sh
```

It installs for your user only:

- the command `ros2bag2csv`, in `~/.local/bin`
- the app with its icon in the app menu, and under "Open with" for `.db3` and `.mcap` files
- a [skill](skills/ros2bag2csv/SKILL.md) that teaches AI agents to use the command, in `~/.agents/skills` (Codex, OpenCode, Cursor and others) and `~/.claude/skills` (Claude Code)

| Command | What it does |
|---|---|
| `ros2bag2csv` | Opens the desktop app. Add bags to open them. |
| `ros2bag2csv browser` | Opens the page in the browser. |
| `ros2bag2csv guided` | Asks what to do, in the terminal. |
| `ros2bag2csv export my_run` | Runs one of the [commands](#commands) below. |
| `ros2bag2csv export --all field_day` | Exports every bag in a folder and its subfolders. |

The files are copied to `~/.local/share/ros2bag2csv/app`, so you can move or delete the project folder afterwards. To update, run `git pull` and `install.sh` again. `install.sh --uninstall` removes everything.

### Windows

Run the installer in PowerShell or in a command prompt. It needs no admin rights:

```powershell
powershell -ExecutionPolicy Bypass -File ros2bag2csv\install.ps1
```

It needs Python from [python.org](https://www.python.org/downloads/) or `winget`. The Python from the Microsoft Store cannot be used to install it. It installs for your user only:

- the command `ros2bag2csv`, with the same commands as in the table above. Open a new terminal to use it.
- the app, in the Start menu and under "Open with" for `.db3` and `.mcap` files
- the same skill for AI agents, in `.agents\skills` and `.claude\skills` of your user folder

The installer downloads the package [pywebview](https://pywebview.flowrl.com) for the window of the app, into a Python environment of its own. Without an internet connection everything else is installed, and the app opens in the browser.

The files are in `%LOCALAPPDATA%\ros2bag2csv`, so you can move or delete the project folder afterwards. To update, close the app, run `git pull` and the installer again. The same command with `-Uninstall` at the end removes everything except what the app remembers.

### Without installing

You can also use it without installing, as shown below. On Windows, write `py` instead of `python3`.

## Desktop app

```bash
python3 ros2bag2csv_app.py
```

On Linux, `install.sh` adds it to the app menu. After that, a double-click on a `.db3` or `.mcap` file opens it in the app too.

To add only the menu entry, without the command and the skill, use `python3 ros2bag2csv_app.py --install`. `--uninstall` removes it again. This entry points to the project folder, so run `--install` again if you move it.

Open a bag with the Open button or Ctrl+O, or drop its folder or file on the window. Each bag gets its own window. Ctrl+N opens an empty window, Ctrl+W closes one, Ctrl+Q closes all of them (on Windows only this one). If an export is still running, the app asks before it closes.

What you can do in the window:

- **Timeline:** every topic has a strip that shows when messages were recorded, so gaps stand out. Drag across it to export only a part.
- **Messages:** click a topic to step through its messages, see images and plot any number over time.
- **Damaged bags:** they are repaired when you open them, without touching the original, and the window says what was lost. "Save the repaired bag" writes a clean copy that ROS 2 can play.
- **Custom types:** if a layout had to be guessed, click the topic and choose "Name the fields". The names are stored as `.msg` files in `<bag>_definitions` next to the bag, and they are used again the next time. In the terminal, pass that folder with `--msgs`.
- **Export:** choose "Next to the bag" (the default) or "In one folder". The app remembers the folder for the next bags. The window also shows the same export as a command, for scripts.
- **Many bags:** see [below](#many-bags-at-once).

On Windows the app needs the package `pywebview` and Microsoft's WebView2, which is part of Windows 11. The installer takes care of the package. If one of them is missing, the page opens in the browser instead.

On Linux the app uses GTK 3 and WebKitGTK, which Ubuntu's desktop often has already. If something is missing, the app says so. On Ubuntu and Debian this installs it:

```bash
sudo apt install python3-gi gir1.2-gtk-3.0 gir1.2-webkit2-4.1
```

## Many bags at once

Go to a folder on the start page and press "Export all bags in this folder", or drop a folder with bags in its subfolders on the window. You see a list of all `.db3` and `.mcap` bags in it and in its subfolders. Untick those you do not want, choose the format, and export. Every topic of each bag is exported in full.

| Where to | `field_day/monday/run_1` goes to |
|---|---|
| Next to each bag | `field_day/monday/run_1_export` |
| In one folder | `<folder>/monday/run_1_export` |

- A bag that fails does not stop the rest. The list says for each bag whether its export is done, incomplete or failed, and why.
- Several files in one folder are one bag if there is a `metadata.yaml`, or if they are numbered as ROS 2 does it: `run_0`, `run_1`, ... Otherwise each file is a bag.
- If a folder has the same recording as `.db3` and as `.mcap`, both are in the list.
- Bags that already have the same export are skipped, so after Stop just export again. For new recordings, open the folder again first. An export with other settings stays as it is, unless you tick "Replace earlier exports". That also removes tables and pictures of the old export that the new one does not have. Your own files in the folder stay.
- The export of another bag with the same name is never replaced. The new one goes to `run_1_export_2`.
- An export with a guessed layout is offered again once the definition is known, for example after you installed the package.
- Two exports never write to the same folder at the same time. The second one says so and stops.
- Names you gave to the fields of a guessed type are used if their folder `<bag>_definitions` is next to the bag.

The same works in the browser page and in the terminal:

```bash
python3 ros2bag2csv.py export --all field_day -o csv --without "monday/test_*"
```

Without `-o`, each export goes next to its bag. All other options of `export` work too. A topic given with `-t` only has to be in some of the bags.

## In the browser

```bash
python3 ros2bag2csv_ui.py
```

This opens the same view as a page, also on computers where the app does not run. Choose a bag there, or give it as an argument: `python3 ros2bag2csv_ui.py my_run`. Ctrl-C in the terminal stops the program.

The page is served by your computer for your computer only, and works without an internet connection. To use it for bags on another computer, start it there with `--no-browser --port 8765`, forward the port, and open the printed address, including the part after `#`:

```bash
ssh -L 8765:127.0.0.1:8765 user@robot
```

Keep these files in the same folder. The terminal needs only the first, the page the first three, the app all four: [ros2bag2csv.py](ros2bag2csv.py), [ros2bag2csv_ui.py](ros2bag2csv_ui.py), [ros2bag2csv_ui.html](ros2bag2csv_ui.html) and [ros2bag2csv_app.py](ros2bag2csv_app.py). On Windows the app also needs [ros2bag2csv_windows.py](ros2bag2csv_windows.py) and [ros2bag2csv.ico](ros2bag2csv.ico).

## In the terminal

```bash
python3 ros2bag2csv.py
```

This opens the guided mode. It lists the bags in the current folder, shows what is inside and asks what to do. You can also type or drop a path. At the end of an export it prints the command that does the same without questions.

```
my_run
  2 files   1.2 GB   91,129 messages   2023-05-31 07:55:05 UTC, 16.4 s   ROS 2 humble

  Topic          Type                          Messages       Rate  Layout from
  /imu           sensor_msgs/msg/Imu             34,530  2306.8 Hz  built-in
  /wheel_state   my_robot_msgs/msg/WheelState     3,454   230.6 Hz  unknown, can be guessed

What do you want to do?
  > Export                          to CSV or JSON Lines
    Look at messages
    Rebuild metadata.yaml           it is missing or wrong
    Add message definitions         1 topic without one
    Check every message for damage
    Open another bag
    Quit
```

## Commands

`BAG` is a bag folder, a `.db3` or `.mcap` file, or one of them compressed as `.zstd`.

| Command | What it does |
|---|---|
| `ros2bag2csv.py info BAG` | Topics, times, health. `--check` reads every message. |
| `ros2bag2csv.py export BAG` | One CSV per topic in `<bag>_export`. |
| `ros2bag2csv.py export --all FOLDER` | The same for [every bag](#many-bags-at-once) in a folder and its subfolders. |
| `ros2bag2csv.py recover BAG` | Writes a clean copy of a damaged bag to `<bag>_recovered`, in the same format and with `metadata.yaml`. |
| `ros2bag2csv.py metadata BAG` | Rebuilds `metadata.yaml` in the bag folder. A wrong old one is kept as `.bak`. |

Some exports:

```bash
python3 ros2bag2csv.py export my_run -t /imu "/camera/*" --start 10 --end 25
```

```bash
python3 ros2bag2csv.py export my_run -f jsonl --binary skip -o out
```

`export --help` lists all options.

## What an export contains

- `<topic>.csv`: the time in the bag in three forms, then one column per field (`pose.position.x`). Arrays of up to 32 elements get one column per element, longer ones one JSON cell (`--array-columns` changes that).
- `<topic>.jsonl`: one JSON object per message, with the nested structure.
- A folder per topic for binary data: images as `.png` or `.jpg`, point clouds as `.pcd`, everything else as `.bin`. The table holds the file name.
- `export_report.json`: how many messages of each topic were written, where each layout came from, and the settings of the export. It is written last, so a folder without it is not complete.
- `undecoded_messages.csv`: only if messages did not match their type. Their raw bytes are kept here.
- `message_definitions/`: only if a layout was guessed.

## Custom types without their source

For each topic the first definition that fits the recorded bytes is used, in this order:

1. folders given with `--msgs` (`.msg`, `.srv`, `.action` or `.idl`; a whole workspace works)
2. definitions stored in the bag (`.mcap` files, and `.db3` files from ROS 2 Iron and newer)
3. built-in definitions of the standard ROS 2 packages, for Foxy up to today
4. an installed ROS 2

If none fits, the layout is **guessed from the bytes**. The tool compares messages and looks for the most ordinary explanation: texts and arrays with a length that fits, time stamps that run with the clock, numbers in a normal range.

The field names cannot be recovered, so guessed fields are called `field_3` or `orientation_5`. A draft `.msg` file is written to `message_definitions/`, with the range of values of each field as a comment. Rename the fields there and export again:

```bash
python3 ros2bag2csv.py export my_run --msgs my_run_export/message_definitions -o named
```

Guessing has limits, so check the result:

- A few messages with constant values are not enough. Around 20 messages that change are.
- Fields that never change can be split or joined wrongly: two constant `int16` may appear as one `int32`.
- Signed and unsigned integers look the same, and a `bool` looks like a `uint8`.
- Large lists of complex objects, such as Autoware's `DetectedObjects`, may be explained only in part. The unexplained end of each message is then kept as hex text and the topic is marked "partly guessed". You can rename the explained part too.

`--no-guess` writes raw bytes instead.

## Damaged bags

`export` works with what can be saved by itself. `recover` writes a clean bag that ROS 2 can play.

For `.db3` files the repair reads the database pages directly, so it also works when SQLite refuses the file:

- the file is cut off, or parts are zeros or garbage
- the start of the file, the topic table or the index is destroyed
- the recorder crashed and left a `-wal` or `-journal` file
- some files of a split bag are damaged or missing

If the topic table is lost, names and types come from `metadata.yaml` or the other files of the bag. Otherwise standard types are recognized from the data and the topic is called `/unknown_topic_3`.

For `.mcap` files it looks for every message that is still complete:

- the file is cut off, for example because the recorder crashed or the disk was full
- parts are zeros or garbage; if the recording is compressed, the damaged block is lost from there on
- the index is destroyed or missing

ROS 2 collects `.mcap` data in blocks of about 0.8 MB and writes a block when it is full. After a crash the last block was never written, so nothing can bring it back. With only small messages that can be many seconds. The file does not say how much is missing, and then the tool says so too.

Garbage inside the bytes of a message cannot be recognized if the values are still possible ones, so be careful with single odd values from a damaged file. `.db3` files have no checksums. `.mcap` files can have them, but ROS 2 leaves them out by default. Where a block has one, the tool checks it when it reads the block and says if some values may be wrong. `info --check` also checks a checksum of the whole recording.

## Exit codes

| Code | Meaning |
|---|---|
| 0 | done, complete |
| 1 | error, nothing useful was written |
| 3 | done, but something is missing: lost messages, a file of the recording that is gone, a repaired file, topics that are not ROS 2 data, raw bytes where no layout was found, or with `--all` a bag that was not exported |
| 130 | stopped with Ctrl-C; unfinished files end in `.part` |

## Not supported

- Topics in an `.mcap` file that are not ROS 2 data, such as JSON or Protobuf. They are named and left out, and an export of all topics then ends with code 3.
- Attachments in `.mcap` files. They are mentioned, but not exported.
- Turning `.db3` into `.mcap` or back. `ros2 bag convert` does that.

Zstandard compression needs Python 3.14, the `zstandard` package or the `zstd` program. On Windows, the message about it shows the command that installs the package in the right place. LZ4, which ROS 2 uses only on request, needs the `lz4` package or program.

## Tests

```bash
python3 -m pytest tests
```

On Linux the tests of the app run on an invisible screen and need `xvfb`; without it they are skipped. On Windows they need `pywebview` and open windows for a moment. The tests of the installers use folders and registry keys of their own.

GitHub runs the tests on Linux and Windows for every push.

With a ROS 2 installation sourced, `tests/test_against_ros.py` also compares the decoder with ROS itself for every installed message type, and `tests/test_mcap_against_ros.py` exchanges `.mcap` bags with it in both directions.

The built-in layouts (field names and types only) come from the Apache-2.0 and BSD licensed packages at [github.com/ros2](https://github.com/ros2).
