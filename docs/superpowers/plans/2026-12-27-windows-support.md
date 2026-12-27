# Windows Support Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** ros2bag2csv works on Windows as it does on Linux, with a desktop app and an installer.

**Architecture:** `ros2bag2csv_windows.py` shows the page of `ros2bag2csv_ui.py` in a pywebview window. The page talks to it through `POST /api/window` of the local server. `install.ps1` finds Python and runs `install_windows.py`, which does the work.

**Tech Stack:** Python standard library; pywebview 6.2.1 for the window only; pytest.

**Spec:** [2026-12-27-windows-support-design.md](../specs/2026-12-27-windows-support-design.md)

## Global Constraints

- Python 3.8 or newer. The terminal and the browser page need no pip packages.
- Nothing needs admin rights. Nothing changes for Linux users.
- Tests never touch the real settings, PATH or registry entries of the user.
- Only synthetic bags. No bags on this PC are searched for or opened.
- Test suites run through `~/tools/jobq/jobq`, in parts side by side. Windows runs with `--on windows`.
- Nothing is committed until Daniel asks for it.

## Review Focus

- A user name or folder with spaces, `&` or letters outside ASCII: install, command and Start menu entry work (Task 3).
- `PATH` of the user contains `%VARIABLES%`: they stay as they are, and nothing else in it changes (Task 3).
- Install while the app is open: a clear message, and the old version still works (Task 3).
- Started without a console (`pythonw`): there is no `sys.stdout`, and nothing may fail because of it (Task 2).
- The same folder written in another way (upper case, trailing `\`): the lock still holds (Task 1).

---

### Task 1: The two bugs, and commands for PowerShell

**Files:** Modify `ros2bag2csv.py`, `ros2bag2csv_ui.py`, `tests/`.

**Interfaces produced:** `held_by_windows(folder) -> handle or None` (raises `BlockingIOError` if another export has it), `quoted_for_powershell(word) -> str`, `Found.title` always with `/`.

- [x] Tests: `--without monday\run_*` and `monday/run_*` leave out the same bags; `claimed()` refuses a folder that is claimed already, also in upper case, and frees it afterwards; words with a space, `&`, `$`, `'`, `,` and a leading `-` survive PowerShell itself; `file:///C:/x` is `C:\x`.
- [x] See them fail on Windows, implement, see them pass on both.

### Task 2: The window

**Files:** Create `ros2bag2csv_windows.py`, `ros2bag2csv.ico`, `tests/test_windows_app.py`. Modify `ros2bag2csv_ui.py`, `ros2bag2csv_ui.html`, `ros2bag2csv_app.py`.

**Interfaces produced:**
- `ros2bag2csv_ui`: `data_home()`, `state_file()`, `load_state()`, `save_state(**changes)`, `whole_bag(path)`, `start_folder(path)`, moved from the Linux app. `Server.window`: None, or an object with `given() -> dict` and `message(dict) -> value for JSON`.
- `ros2bag2csv_windows`: `Window(paths)`, `main(argv=None)`, `command(argv=None)`, `USAGE`.

- [x] Tests on both systems, with a stand-in for the window: without a window `POST /api/window` is refused and the page is unchanged; with one, the page gets what is remembered, and folder, bag, recent and target do what they do on Linux.
- [x] Tests on Windows with the real window: a bag opens and its name is the title; the folder dialog's answer reaches the page; a dropped path opens; closing during an export asks; size and target are remembered; without pywebview the page opens in a console of its own.
- [x] Implement, see them pass.

### Task 3: The installer

**Files:** Create `install.ps1`, `install_windows.py`, `tests/test_install_windows.py`.

**Interfaces produced:** `Installer(home, programs, profile, classes, environment, say)` with `install()` and `uninstall()`.

- [x] Tests on Windows in folders and registry keys of their own: install, use, update, uninstall; the review focus above; a foreign `ros2bag2csv` command is kept; without an internet connection the command and the page still work.
- [x] Implement, see them pass.

### Task 4: The rest of the tests, GitHub and texts

**Files:** Modify `tests/`, `README.md`, `skills/ros2bag2csv/SKILL.md`. Create `.github/workflows/tests.yml`.

- [x] Sort each of the 62 failures: fix the program if it is wrong, the test if it only expects Linux.
- [x] Workflow: Ubuntu and Windows, with the oldest and newest Python that GitHub has for them.
- [x] Texts. Version `1.2.0`. All tests on both systems.
