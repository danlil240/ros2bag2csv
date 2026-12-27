# Windows support

Date: 2026-12-27. Status: approved and built on 2026-12-27.

## Why

ros2bag2csv is used on Linux. On Windows most of it works already, but nothing installs it, there is no desktop app, and two things are wrong. It should work there the way it does on Linux.

Checked on 2026-12-27 on Windows 11 with Python 3.12, version 1.1.0: 335 tests passed, 62 failed, 43 were skipped.

## Goal

- `install.ps1` sets it up for the user, without admin rights, and updates and removes it: the command `ros2bag2csv`, a Start menu entry, "Open with" for `.db3` and `.mcap` files, and the skill for AI agents.
- The desktop app has a real window with the page of Linux in it: file dialogs of the system, bags dropped on the window, a question before closing during an export, and the size, bags and export folder of the last time.
- The terminal and the page in the browser still need only Python.
- If the window cannot start, the page opens in the browser.
- Bags in subfolders are named with `/` everywhere, so that `--without "monday/test_*"` means the same on both systems.
- Two exports never write to the same folder at the same time, also on Windows.
- Commands that are shown can be pasted into PowerShell.
- The tests pass on both systems, and GitHub runs them on both for every push.

## Not included

- A single `.exe` or a release to download.
- Taking over the double-click for `.db3` and `.mcap`. The app is only offered under "Open with", and the user decides.
- Compressed bags without more software: Python before 3.14 still needs `zstandard`. The message says how to install it.

## Approaches

**A. A window from pywebview (chosen).** It shows the page with WebView2, which is part of Windows 11. The installer downloads it into a Python environment of its own. It gives all of the goal above.

**B. A window of Edge without browser bars.** Nothing to download, but the page cannot learn the path of a dropped bag.

**C. A single `.exe`.** No Python needed, but it has to be built for each release, and Windows may warn about an unknown publisher.

## How it works

- **Window and page.** The page has a strict security policy that blocks the JavaScript bridge of pywebview. So the page talks to the window through the local server: `POST /api/window`, protected by the same key as everything else. The messages are the same as on Linux.
- **One process per window.** "New window", and a bag that is opened from a list, start the app again.
- **Dropped files.** The page hands them to WebView2, which tells the app their paths.
- **Files on disk**, below `%LOCALAPPDATA%\ros2bag2csv`: `venv` (Python environment with the program and pywebview), `bin` (the command, on the user's `PATH`), `app.json` (what the app remembers).
- **The commands** are normal `.exe` starters that pip makes from a small package built by the installer. A `.cmd` file would break on names such as `R&D`.
- **Lock.** A named mutex of Windows, with a name made from the folder. Windows ends it with the program, also after a crash.
- **Linux** keeps its app. Only what both apps remember moves to a shared place.
