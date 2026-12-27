#!/usr/bin/env python3
"""A web page to operate ros2bag2csv: open a bag, look at it, repair it and export it.

  python3 ros2bag2csv_ui.py                opens the page in your browser
  python3 ros2bag2csv_ui.py my_bag         opens it with this bag

The page is served by this computer, for this computer only. It works without an internet connection. To use it from
another computer, forward the port with SSH. Needs ros2bag2csv.py and ros2bag2csv_ui.html in the same folder.
"""
import argparse
import contextlib
import getpass
import http.server
import json
import math
import os
import re
import secrets
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import traceback
import webbrowser
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

PAGE = Path(__file__).resolve().with_name('ros2bag2csv_ui.html')
for needed in (PAGE.with_name('ros2bag2csv.py'), PAGE):
    if not needed.exists():
        sys.exit('ros2bag2csv_ui.py needs %s in the same folder. It is not in %s.' % (needed.name, needed.parent))

import ros2bag2csv as core  # noqa: E402

NAME = 'ros2bag2csv'
PORT = 8765
SAMPLES = 200        # messages behind the small charts of a topic
SAMPLE_BYTES = 64e6  # fewer samples when the messages are large
BINS = 240           # steps of the timeline
SHORT_ARRAY = 9      # arrays up to this length get one row per element, if the values change
MAX_TEXT = 5000      # characters of a value that are sent to the page
MAX_ENTRIES = 1000   # shown in one folder
FORMATS = {'csv': 'csv', 'jsonl': 'jsonl'}
FIELD_NAME = re.compile(r'(?!.*__)(?!.*_$)[a-z][a-z0-9_]*$')
DRAFT_FIELD = re.compile(r'^([\w/]+(?:\[\d*\])?)\s+(\w+)\s*(?:# (.*))?$')
BagError, Stopped, explain = core.BagError, core.Stopped, core.explain


class Taken(BagError):
    """The folder for the export has files in it. The page offers to replace them."""


class Busy(Exception):
    """Something else is still running."""


# ---------------------------------------------------------------------------------------------
# Folders
# ---------------------------------------------------------------------------------------------

def databases(folder):
    """Sizes and times of the bag files in a folder."""
    found = []
    with contextlib.suppress(OSError), os.scandir(str(folder)) as entries:
        for entry in entries:
            if core.BAG_FILE.search(entry.name):
                with contextlib.suppress(OSError):
                    if entry.is_file():
                        found.append(entry.stat())
    return found


def list_folder(text):
    """The bags and folders in a folder."""
    folder = Path(os.path.abspath(str(core.typed_path(text) if text else Path.cwd())))
    if not folder.exists():
        raise BagError('%s does not exist.' % folder)
    folder = folder if folder.is_dir() else folder.parent
    entries = []
    for path in folder.iterdir():
        if path.name.startswith('.'):
            continue
        try:
            is_folder = path.is_dir()
            parts = databases(path) if is_folder else [path.stat()] if core.BAG_FILE.search(path.name) else []
        except OSError:
            continue
        if parts:
            entries.append({'name': path.name, 'path': str(path), 'kind': 'bag', 'files': len(parts), 'folder': is_folder,
                            'size': sum(p.st_size for p in parts), 'changed': max(p.st_mtime for p in parts)})
        elif is_folder:
            entries.append({'name': path.name, 'path': str(path), 'kind': 'folder', 'folder': True})
    files = [e['name'] for e in entries if not e['folder']]
    is_bag = bool(files) and core.is_bag_folder(folder, files)
    entries.sort(key=lambda e: core.natural_key(Path(e['name'])))
    if not is_bag:
        entries.sort(key=lambda e: -e.get('changed', 0))  # bags first, the newest on top
    parent = str(folder.parent) if folder.parent != folder else None
    return {'path': str(folder), 'parent': parent, 'is_bag': is_bag, 'entries': entries[:MAX_ENTRIES], 'more': max(0, len(entries) - MAX_ENTRIES)}


def can_show_folders():
    return os.name == 'nt' or sys.platform == 'darwin' or bool(
        (os.environ.get('DISPLAY') or os.environ.get('WAYLAND_DISPLAY')) and shutil.which('xdg-open'))


def show_folder(path):
    """Opens a folder in the file manager."""
    if os.name == 'nt':
        os.startfile(path)
    else:
        subprocess.Popen(['open' if sys.platform == 'darwin' else 'xdg-open', path], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True)


# ---------------------------------------------------------------------------------------------
# What the desktop apps remember between starts
# ---------------------------------------------------------------------------------------------

def data_home():
    if os.name == 'nt':
        return Path(os.environ.get('LOCALAPPDATA') or Path.home() / 'AppData' / 'Local')
    return Path(os.environ.get('XDG_DATA_HOME') or Path.home() / '.local' / 'share')


def state_file():
    return data_home() / NAME / 'app.json'


def load_state():
    """{recent: paths, size: [width, height], maximized, target: {on, folder}}. Anything strange in the file is ignored."""
    try:
        got = json.loads(state_file().read_text('utf-8'))
    except (OSError, ValueError):
        got = {}
    got = got if isinstance(got, dict) else {}
    recent, size, target = got.get('recent'), got.get('size'), got.get('target')
    target = target if isinstance(target, dict) else {}
    folder = target.get('folder') if isinstance(target.get('folder'), str) else ''
    good_size = isinstance(size, list) and len(size) == 2 and all(type(n) is int and 300 <= n <= 10000 for n in size)
    return {'recent': [p for p in recent if isinstance(p, str)][:8] if isinstance(recent, list) else [],
            'size': size if good_size else [1240, 820], 'maximized': got.get('maximized') is True,
            'target': {'on': target.get('on') is True and bool(folder), 'folder': folder}}  # where exports go; off: next to the bag


SAVING = threading.Lock()


@contextlib.contextmanager
def saving(folder):
    """One at a time. On Windows every window is a program of its own, so there the others wait too, but not for long."""
    with SAVING:
        release, end = None, time.monotonic() + 2
        while os.name == 'nt' and not release and time.monotonic() < end:
            try:
                release = core.held_by_windows(folder)
            except BlockingIOError:
                time.sleep(0.02)
        try:
            yield
        finally:
            if release:
                release()


def save_state(**changes):
    path = state_file()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with saving(path.parent):
            part = path.with_name('%s.%d.part' % (path.name, os.getpid()))
            old = load_state()
            new = {k: v(old[k]) if callable(v) else v for k, v in changes.items()}
            part.write_text(json.dumps(dict(old, **new), indent=2, ensure_ascii=False) + '\n', 'utf-8')
            for tries in range(20, -1, -1):
                try:
                    os.replace(str(part), str(path))
                    break
                except PermissionError:  # on Windows, while another window reads it
                    if not tries:
                        raise
                    time.sleep(0.02)
    except OSError as e:
        core.warn('The settings of the app could not be saved: %s' % e)


def remember_bag(path):
    save_state(recent=lambda old: [path] + [p for p in old if p != path][:7])


def whole_bag(path):
    """The folder of the bag if this is one of its files, else the path itself."""
    path = Path(os.path.abspath(path))
    if core.BAG_FILE.search(path.name) and path.is_file():
        with contextlib.suppress(core.BagError, OSError):
            parts = [p.name for p in core.bag_files(path.parent)[1]]  # a converted copy in the same folder is not part of the bag
            if list_folder(str(path.parent))['is_bag'] and (path.name in parts or path.name.rsplit('.', 1)[0] in parts):
                return str(path.parent)
    return str(path)


def start_folder(path=None):
    """Where dialogs and the list of bags begin: beside the last bag, unless the app was started in some folder."""
    if path:
        return os.path.dirname(path)
    recent = [os.path.dirname(p) for p in load_state()['recent']]
    return recent[0] if recent and os.path.isdir(recent[0]) and Path.cwd() in (Path.home(), Path(Path.cwd().anchor)) else str(Path.cwd())


# ---------------------------------------------------------------------------------------------
# What the page shows of a topic
# ---------------------------------------------------------------------------------------------

class View:
    """The rows of one topic: one per field, or per element of a short array."""

    def __init__(self, resolved, samples):
        """samples: [(place, time, data)]"""
        self.resolved = resolved
        self.places, self.times, self.messages = [], [], []
        for place, ts, data in samples if resolved.layout else ():
            with contextlib.suppress(core.DecodeError):
                self.messages.append(resolved.decode(data))
                self.places.append(place)
                self.times.append(ts)
        self.uneven = set()  # lists that turned out to change their length
        self.arrange()

    def arrange(self):
        """Fills self.rows: [(path, type, kind, function that picks the value out of a message)]"""
        self.rows = []
        self.lengths = {}  # leaf number: length of a list that is shown element by element
        leaves = self.resolved.layout.leaves if self.resolved.layout else []
        k = 0
        while k < len(leaves):
            leaf, n = leaves[k], 1
            array = re.match(r'(.*)\[0\]$', leaf.path)
            if array:  # a fixed array of plain values
                while k + n < len(leaves) and leaves[k + n].path == '%s[%d]' % (array.group(1), n):
                    n += 1
            if n > SHORT_ARRAY or n > 4 and all(m[k:k + n] == self.messages[0][k:k + n] for m in self.messages):
                self.rows.append((array.group(1), '%s[%d]' % (leaf.base, n), 'array', lambda m, a=k, b=k + n: m[a:b], leaf.base))
                k += n
                continue
            if leaf.kind == 'list' and k not in self.uneven:
                lengths = {len(m[k]) for m in self.messages}
                if len(lengths) == 1 and 0 < min(lengths) <= SHORT_ARRAY:
                    self.lengths[k] = min(lengths)
                    kind = 'text' if leaf.base in core.STRINGS else 'number'
                    self.rows += [('%s[%d]' % (leaf.path, i), leaf.base, kind, lambda m, a=k, b=i: m[a][b], leaf.base) for i in range(min(lengths))]
                    k += 1
                    continue
            kind = {'value': 'number', 'float32': 'number', 'string': 'text', 'list': 'array'}.get(leaf.kind, leaf.kind)
            type_name = {'list': leaf.base + '[]', 'bytes': leaf.base + '[]', 'messages': leaf.base + '[]', 'hex': 'bytes'}.get(leaf.kind, leaf.base)
            self.rows.append((leaf.path, type_name, kind, lambda m, a=k: m[a], leaf))
            k += 1

    def fields(self):
        """The rows with the values of the samples, for the charts."""
        out = []
        for path, type_name, kind, pick, _ in self.rows:
            field = {'path': path, 'type': type_name, 'kind': kind, 'values': None}
            if kind == 'number' and self.messages:
                values = [float(pick(m)) for m in self.messages]
                finite = [v for v in values if math.isfinite(v)]
                field['values'] = [v if math.isfinite(v) else None for v in values]
                field['low'], field['high'] = (min(finite), max(finite)) if finite else (None, None)
            out.append(field)
        return out

    def fits(self, message):
        """False if a list has another length than in the samples. The rows are arranged again then."""
        odd = {k for k, n in self.lengths.items() if len(message[k]) != n}
        if odd:
            self.uneven |= odd
            self.arrange()
        return not odd

    def values(self, message):
        return [self.show(kind, pick(message), about) for _, _, kind, pick, about in self.rows]

    @staticmethod
    def show(kind, value, about):
        """One value as {text, block}. The block is the long form."""
        base = about if isinstance(about, str) else about.base
        if kind == 'text':
            return {'text': value[:MAX_TEXT] + ('...' if len(value) > MAX_TEXT else '')}
        if kind == 'number':
            return {'text': str(value).lower() if base == 'bool' else core.dump_json(core.json_value(value, base)).strip('"')}
        if kind == 'hex':
            return {'text': value.hex()[:MAX_TEXT] or '-'}
        if kind == 'bytes':
            return {'text': core.plural(len(value), 'byte'), 'block': value[:256].hex(' ') + (' ...' if len(value) > 256 else '')}
        if kind == 'messages':
            items = [core.to_json(about.sub.tree, item, lambda p, b: '<%d bytes>' % len(b)) for item in value[:20]]
            lines = [line for i, item in enumerate(items) for line in core.readable(item, '[%d]' % i, 1)]
            text = '\n'.join(line[2:] for line in lines) + ('\n...' if len(value) > 20 else '')
        else:
            text = ', '.join(v if isinstance(v, str) else core.dump_json(core.json_value(v, base)).strip('"') for v in value[:500])
            text += ', ...' if len(value) > 500 else ''
        return {'text': core.plural(len(value), 'element'), 'block': text[:4 * MAX_TEXT]}


# ---------------------------------------------------------------------------------------------
# The open bag and the work on it
# ---------------------------------------------------------------------------------------------

def has_files(folder):
    return folder.is_dir() and any(folder.iterdir())


class Job:
    """Work that may take long. The page asks for its progress."""
    count = 0

    def __init__(self, kind):
        Job.count += 1
        self.id, self.kind, self.state = Job.count, kind, 'running'
        self.label, self.done, self.total, self.unit = '', 0, 0, ''
        self.result = self.error = self.thread = None
        self.step = None  # the bag that is exported now, if there are many
        self.stop = self.taken = False
        self.begin, self.end = time.monotonic(), None

    def as_dict(self):
        return dict({k: getattr(self, k) for k in ('id', 'kind', 'state', 'label', 'done', 'total', 'unit', 'result', 'error', 'taken', 'step')},
                    seconds=round((self.end or time.monotonic()) - self.begin, 1))


def watch(*progress):
    """Progress goes to the session whose job it is. The app has a session for each window."""
    session = getattr(threading.current_thread(), 'session', None)
    if session:
        session.watch(*progress)


class Session:
    """One open bag. Jobs run one at a time, and nothing else touches the bag while one is running."""

    def __init__(self):
        self.lock = threading.RLock()      # held by whoever uses the bag
        self.starting = threading.Lock()
        self.job = None
        self.bag = self.path = self.library = self.overview = None
        self.msgs, self.known, self.views, self.guesses = [], {}, {}, {}
        self.digests = {}                  # of the definitions in use, as they were when they were read
        self.checked = False
        self.written = set()               # folders this program wrote
        self.found = None                  # the bags below a folder, if the page shows them
        core.Progress.watch = watch

    # Jobs

    def watch(self, label, done, total, unit):
        job = self.job
        if job.stop:
            raise Stopped
        job.label, job.done, job.total, job.unit = label, min(done, total) if total else done, total, unit

    def start(self, kind, work, *args):
        with self.starting:
            if self.job and self.job.state == 'running':
                raise Busy
            self.job = job = Job(kind)
            job.thread = threading.Thread(target=self._run, args=(job, work, args), daemon=True)
            job.thread.session = self
            job.thread.start()
        return job.as_dict()

    def _run(self, job, work, args):
        state = 'failed'
        with self.lock:
            try:
                job.result = work(*args)
                if self.bag:
                    self.overview = self._look_over()
                state = 'done'
            except Stopped:
                state = 'stopped'
                if self.bag:
                    self.overview = self._look_over()
            except (BagError, OSError, sqlite3.Error, MemoryError) as e:
                job.error, job.taken = explain(e), isinstance(e, Taken)
            except Exception as e:  # a bug: show it on the page and in the terminal
                traceback.print_exc()
                job.error = 'Unexpected problem: %s: %s' % (type(e).__name__, e)
        job.end, job.state = time.monotonic(), state

    @contextlib.contextmanager
    def using_bag(self):
        if self.job and self.job.state == 'running':
            raise Busy
        with self.lock:
            if not self.bag:
                raise BagError('No bag is open.')
            yield self.bag

    def close(self):
        if self.job and self.job.state == 'running':
            self.job.stop = True
            self.job.thread.join(5)
        if self.bag:
            self.bag.close()
        self.bag = None

    # Opening and repairing

    def open(self, text):
        """Opens a bag. A folder that is no bag itself but has some in its subfolders gives a list of them, as find() does."""
        path = Path(os.path.abspath(str(core.typed_path(text))))
        if path.is_dir() and not core.is_bag_folder(path, [n for n in os.listdir(str(path)) if core.BAG_FILE.search(n)]):
            found = core.find_bags(path)
            if any(b.path.is_dir() or b.path.parent != path for b in found.bags):
                return self._list(found)
            if not found.bags and core.left_out(found):
                raise BagError(core.nothing_found(found))
        bag = core.Bag(path)
        old = self.__dict__.copy()
        try:
            self.bag, self.path, self.checked = bag, path, False
            self.msgs, self.known, self.views, self.guesses = [], {}, {}, {}
            if bag.damaged:
                core.repair_for_reading(bag)
            with contextlib.suppress(BagError):  # names given to guessed fields earlier
                self._use([str(self.names_folder())])
            if not self.library or not self.known:
                self._use([])
        except BaseException:
            bag.close()
            for name in ('bag', 'path', 'checked', 'msgs', 'known', 'views', 'guesses', 'library', 'digests'):
                setattr(self, name, old[name])
            raise
        self.found = None
        if old['bag']:
            old['bag'].close()

    def _use(self, msgs):
        """Takes these folders with definitions, and finds out which types are known."""
        digests = {os.path.abspath(m): core.definitions_digest(m) for m in msgs}
        library = core.Library(msgs, self.bag.definitions())
        library.guesses = self.guesses
        self.library, self.msgs, self.views, self.digests = library, msgs, {}, digests
        self.known = self._reading(lambda: {t.key: core.resolve(self.bag, t, library, guess=False) for t in self.bag.topics.values() if t.count})

    def _reading(self, work):
        """Runs work(). Damage that only shows when a message is read is repaired first."""
        try:
            return work()
        except sqlite3.DatabaseError:
            core.repair_for_reading(self.bag, [f for f in self.bag.files if not f.salvaged and not f.verify()])
            self.views = {}
            return work()

    def check(self):
        for f in self.bag.files:
            if not f.salvaged:
                f.verify()
        if self.bag.damaged:
            core.repair_for_reading(self.bag)
            self._use(self.msgs)
        self.checked = True

    def _beside(self):
        """Where new folders go: next to the bag, or in the current folder if that is not possible."""
        return core.beside(self.bag.root), Path.cwd()

    def names_folder(self):
        beside, here = self._beside()
        return (beside if os.access(str(beside), os.W_OK) else here) / (self.bag.name + '_definitions')

    def _look_over(self):
        """Everything the page shows about the bag as a whole."""
        bag = self.bag
        damage = ['%s: %s' % (f.path.name, f.damage) for f in bag.files if f.damage]
        topics = []
        for t in bag.topics.values():
            known = self.known.get(t.key)
            guess = self.guesses.get(t.key)
            source = '' if not known else ('guessed' if guess.complete else 'partly guessed') if not known.layout and guess else known.source
            topics.append({
                'name': t.name, 'type': t.type, 'messages': t.count, 'rate': t.rate, 'source': source, 'note': known.note if known else '',
                'binary': bool(known) and core.has_binary(bag, t, known.layout),
                'start': (t.start - bag.start) / core.NS if t.count else None, 'end': (t.end - bag.start) / core.NS if t.count else None})
        return {
            'path': str(self.path), 'name': bag.name, 'files': [f.path.name for f in bag.files], 'size': bag.size, 'messages': bag.count,
            'start': core.iso_time(bag.start) if bag.count else '', 'seconds': (bag.end - bag.start) / core.NS, 'distro': bag.distro,
            'notes': [n for f in bag.files for n in f.notes if n not in f.remarks], 'remarks': [n for f in bag.files for n in f.remarks] + bag.conflicts(), 'damage': damage, 'repair': core.repair_summary(bag), 'lost': core.has_losses(bag),
            'checked': self.checked, 'metadata': [] if damage else core.metadata_problems(bag), 'topics': topics, 'definitions': self.msgs,
            'out': str(core.fresh_folder(bag.name + '_export', self._beside())),
            'repaired_out': str(core.fresh_folder(bag.name + '_recovered', self._beside()))}

    def recover(self, out):
        report = core.recover_bag(self.bag, out)
        self.written.add(str(out))
        return {'out': str(out), 'messages': report['messages'], 'files': len(self.bag.files), 'lost': core.has_losses(self.bag)}

    def rebuild_metadata(self):
        done, checked, msgs = core.rebuild_metadata(self.bag), self.checked, self.msgs
        self.open(str(self.path))  # the messages are the same, so what is known about them stays
        self._use(msgs)
        self.checked = checked
        if done:
            self.written.add(str(done[0].parent))
        return {'file': str(done[0]) if done else None, 'backup': str(done[1]) if done and done[1] else None}

    # Definitions

    def add_definitions(self, text):
        path = os.path.abspath(str(core.typed_path(text)))
        before, old = self._unknown(), self.msgs
        self._use(old + [path])
        after = self._unknown()
        if not set(before) - set(after):
            self._use(old)
        return {'found': sorted(set(before) - set(after)), 'missing': [after[t] for t in sorted(after)]}

    def _unknown(self):
        """{type: why it is unknown}"""
        return {key[1]: r.note for key, r in self.known.items() if not r.layout}

    def _drafts(self, key):
        """The draft definitions of a guessed type: {path below the folder with definitions: text}"""
        view = self._view(key)
        if view.resolved.guess:
            return view.resolved.guess.draft()
        found, waiting = {}, [key[1]]
        while waiting:
            name = waiting.pop(0) + '.msg'
            path = self.names_folder() / name
            if name in found or not path.is_file():
                continue
            text = path.read_text('utf-8', 'replace')
            if text.startswith(core.GUESSED):
                found[name] = text
                waiting += [f.base for fields in core.parse_definition(text, name[:-4]).values() for f in fields if '/' in f.base]
        return found

    @staticmethod
    def _names(drafts):
        """The fields that can be renamed: [{type, field, base, note}]"""
        out = []
        for name, text in drafts.items():
            for line in text.splitlines():
                m = DRAFT_FIELD.match(line)
                if m and m.group(2) != 'header':  # recognized, so that is its real name
                    out.append({'type': name[:-4], 'field': m.group(2), 'base': m.group(1), 'note': m.group(3) or ''})
        return out

    def plan_names(self, key, names):
        """Checks new names of guessed fields. Returns the new drafts."""
        drafts = self._drafts(key)
        if not drafts:
            raise BagError('The layout of %s was not guessed, so its fields already have their names.' % key[0])
        for name, text in drafts.items():
            new = names.get(name[:-4], {})
            lines, used = [], set()
            for line in text.splitlines():
                m = DRAFT_FIELD.match(line)
                if m:
                    field = new.get(m.group(2), m.group(2))
                    if not isinstance(field, str) or not FIELD_NAME.match(field):
                        raise BagError('"%s" cannot be a field name. Use lower case letters, digits and single underscores, and start with a letter.' % field)
                    if field in core.PRIMITIVES or field in core.STRINGS:
                        raise BagError('"%s" is reserved for a type. Choose another name.' % field)
                    if field in used:
                        raise BagError('The name "%s" is used twice.' % field)
                    used.add(field)
                    line = ('%s %s ' % (m.group(1), field)).ljust(44) + ('# ' + m.group(3) if m.group(3) else '')
                lines.append(line)
            drafts[name] = '\n'.join(lines) + '\n'
            path = self.names_folder() / name
            if path.exists() and not path.read_text('utf-8', 'replace').startswith(core.GUESSED):
                raise BagError('%s was not written by this program, so it stays as it is. Edit the names there.' % path)
        return drafts

    def save_names(self, drafts):
        folder = self.names_folder()
        for name, text in drafts.items():
            path = folder / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, 'utf-8')
        self.written.add(str(folder))
        self._use([str(folder)] + [m for m in self.msgs if m != str(folder)])
        return {'folder': str(folder)}

    # Looking at messages

    def _topic(self, key):
        topic = self.bag.topics.get(tuple(key))
        if not topic:
            raise BagError('The bag has no topic %s.' % key[0])
        if not topic.count:
            raise BagError('%s has no messages.' % key[0])
        return topic

    def _view(self, key):
        if key not in self.views:
            topic = self._topic(key)
            resolved = core.resolve(self.bag, topic, self.library)
            self.views[key] = View(resolved, self._spread(topic))
            self.overview = self._look_over()  # a guess may be ready now
        return self.views[key]

    def _parts(self, topic):
        return [p for p in topic.parts if p[4]]

    @staticmethod
    def _find(part, condition, value):
        """The message next to an id: (id, time, data) or None"""
        f, topic_id, first, last, _ = part
        order = 'DESC' if '<' in condition else 'ASC'
        return f.conn.execute('SELECT id,timestamp,data FROM messages WHERE id%s? AND id BETWEEN ? AND ? AND topic_id=? ORDER BY id %s LIMIT 1'
                              % (condition, order), (value, first, last, topic_id)).fetchone()

    def _at(self, topic, share):
        """The message at a share (0 to 1) of all messages: (part number, id, time, data)"""
        parts = self._parts(topic)
        left = min(max(share, 0.0), 1.0) * (topic.count - 1)
        for n, part in enumerate(parts):
            if left <= part[4] - 1 or n == len(parts) - 1:
                at = part[2] + round((part[3] - part[2]) * min(1.0, left / max(1, part[4] - 1)))
                return (n,) + tuple(self._find(part, '>=', at))
            left = max(0.0, left - part[4])

    def _spread(self, topic):
        """Messages from all over the recording: [((part number, id), time, data)]"""
        found, room, count = {}, SAMPLE_BYTES, min(SAMPLES, topic.count)
        k = 0
        while k < count:
            n, number, ts, data = self._at(topic, k / max(1, count - 1))
            data = core.unpack(data)
            if not k:
                count = max(2, min(count, int(room / (len(data) + 1))))
            found[n, number] = (ts, data)
            k += 1
        return sorted(((place,) + v for place, v in found.items()), key=lambda s: s[1])

    def topic(self, key):
        def look():
            view, topic = self._view(key), self._topic(key)
            return {
                'name': topic.name, 'type': topic.type, 'messages': topic.count, 'source': view.resolved.source, 'note': view.resolved.note,
                'fields': view.fields(), 'times': [(t - self.bag.start) / core.NS for t in view.times], 'places': view.places,
                'names': self._names(self._drafts(key))}
        return self._reading(look)

    def message(self, key, at=None, file=None, id=None, step=None):
        def look():
            view, topic = self._view(key), self._topic(key)
            parts = self._parts(topic)
            if file is None:
                n, number, ts, data = self._at(topic, float(at or 0))
            else:
                n, found = int(file), None
                condition = {'next': '>', 'previous': '<', None: '='}[step]
                value = int(id)
                while found is None and 0 <= n < len(parts):
                    found = self._find(parts[n], condition, value)
                    if found is None:
                        n += 1 if step == 'next' else -1
                        condition, value = ('>=', 0) if step == 'next' else ('<=', 2 ** 62)
                    if step is None:
                        break
                if found is None:
                    raise BagError('There is no such message.')
                number, ts, data = found
            data = core.unpack(data)
            before = sum(p[4] for p in parts[:n]) + (number - parts[n][2]) / max(1, parts[n][3] - parts[n][2]) * (parts[n][4] - 1)
            out = {'file': n, 'id': number, 'first': n == 0 and number == parts[0][2], 'last': n == len(parts) - 1 and number == parts[-1][3],
                   'time': (ts - self.bag.start) / core.NS, 'iso': core.iso_time(ts), 'position': before / max(1, topic.count - 1), 'size': len(data),
                   'values': [], 'error': '', 'hex': '', 'image': False, 'fields_changed': False}
            try:
                if view.resolved.layout:
                    message = view.resolved.decode(data)
                    out['fields_changed'] = not view.fits(message)
                    out['values'] = view.values(message)
                    out['image'] = self._picture(topic, view, message, check=True)
                else:
                    out['hex'] = data[:MAX_TEXT].hex()
            except core.DecodeError as e:
                out['error'], out['hex'] = str(e), data[:MAX_TEXT].hex()
            return out
        return self._reading(look)

    @staticmethod
    def _picture(topic, view, message, check=False):
        """The image in a message as (ending, bytes) or None. check=True only tells whether there may be one."""
        layout = view.resolved.layout
        for leaf, value in zip(layout.leaves, message):
            if leaf.kind == 'bytes' and value and (topic.type == 'sensor_msgs/msg/Image' or value[:3] == b'\xff\xd8\xff' or value[:4] in (b'\x89PNG', b'RIFF')):
                if check:
                    return True
                writer = core.BinaryWriter('files', None, None, topic)
                writer.begin(0, 0, lambda: core.to_json(layout.tree, message, lambda p, b: None))
                made = writer.convert(leaf.path, value)
                return made if made[0] in ('.png', '.jpg', '.webp') else None
        return False if check else None

    def image(self, key, file, id):
        def look():
            view, topic = self._view(key), self._topic(key)
            found = self._find(self._parts(topic)[int(file)], '=', int(id))
            made = found and self._picture(topic, view, view.resolved.decode(core.unpack(found[2])))
            if not made:
                raise BagError('This kind of image has no preview. The export saves its data as a file.')
            return made
        return self._reading(look)

    def activity(self):
        """Messages per step of the timeline for every topic."""
        bag = self.bag

        def count():
            width = max(1, math.ceil((bag.end - bag.start + 1) / BINS))
            counts = {key: [0] * BINS for key in bag.topics}
            for f in bag.files:
                if f.stats:
                    for tid, step, n in f.conn.execute('SELECT topic_id,(timestamp-?)/?,count(*) FROM messages NOT INDEXED GROUP BY 1,2', (bag.start, width)):
                        if tid in f.topics:
                            counts[f.topics[tid][:2]][min(BINS - 1, max(0, step))] += n
            return {'bins': BINS, 'width': width / core.NS, 'topics': [counts[key] for key in bag.topics]}
        return self._reading(count)

    # Exporting

    def overview_for(self, target):
        """The overview, with an export folder inside the target if there is one."""
        if not target or not self.overview:
            return self.overview
        out = Path(os.path.abspath(str(core.typed_path(target)))) / (self.overview['name'] + '_export')
        with contextlib.suppress(OSError):  # the export will say what is wrong with this place
            out = core.unused(out)
        return dict(self.overview, out=str(out))

    @staticmethod
    def _check(formats, binary, array_columns):
        if not formats or not set(formats) <= set(FORMATS):
            raise BagError('Choose a format: CSV or JSON Lines.')
        if binary not in ('files', 'skip', 'hex'):
            raise BagError('Choose what to do with binary data.')
        if not isinstance(array_columns, int) or not 0 <= array_columns <= core.MAX_EXPANDED:
            raise BagError('The longest array with columns of its own must be a number from 0 to %d.' % core.MAX_EXPANDED)

    @staticmethod
    def _words(formats, binary, array_columns, msgs, guess, force):
        """The options that are the same for one bag and for many, for the command line."""
        words = ['-f', 'both' if len(set(formats)) == 2 else 'jsonl'] if set(formats) != {'csv'} else []
        words += ['--binary', binary] if binary != 'files' else []
        words += ['--array-columns', str(array_columns)] if array_columns != 32 else []
        for path in msgs:
            words += ['--msgs', path]
        return words + ([] if guess else ['--no-guess']) + (['--force'] if force else [])

    def plan_export(self, bag, topics=(), formats=(), out='', start='', end='', binary='files', array_columns=32, guess=True, force=False):
        """Checks the settings of the page. Returns (options, the same as words for the command line)."""
        topics = [self._topic(tuple(t)) for t in topics]
        if not topics:
            raise BagError('Choose at least one topic.')
        self._check(formats, binary, array_columns)
        if not str(out).strip():
            raise BagError('Choose a folder for the export.')
        start, end = str(start or '').strip(), str(end or '').strip()
        first, last = core.parse_time(start or None, bag), core.parse_time(end or None, bag)
        if first is not None and last is not None and last < first:
            raise BagError('The end is before the start.')
        out = os.path.abspath(str(core.typed_path(out)))
        words = ['python3', str(Path(core.__file__).resolve()), 'export', str(self.path), '-o', out]
        chosen, others = {t.name for t in topics}, [t.name for t in bag.topics.values() if t.count and t not in topics]
        choices = core.Choices(formats, None, None, start or None, end or None, binary, array_columns, bool(guess), self.msgs)
        choices.digests = dict(self.digests)
        if others and len(others) < len(topics) and not chosen & set(others):
            choices.exclude = others
            words += ['-x'] + others
            topics = [t for t in bag.topics.values() if t.name not in others]  # with the empty ones, for the report
        elif others:
            choices.topics = [t.name for t in topics]
            words += ['-t'] + choices.topics
        else:
            topics = list(bag.topics.values())
        words += ['--start', start] if start else []
        words += ['--end', end] if end else []
        words += self._words(formats, binary, array_columns, self.msgs, guess, force)
        options = core.Options(out, topics, tuple(f for f in FORMATS if f in formats), first, last, binary, array_columns, bool(force),
                               self.library, bool(guess), choices.record(), core.missed_topics(bag, choices.topics, choices.exclude))
        return options, core.shell_command(words[1:])

    def export(self, options, command):
        out = options.out_dir
        if has_files(out) and not options.force:
            raise Taken('%s already has files in it. Choose another folder, or replace the files of the same name.' % out)
        self.written.add(str(out))
        report = core.export(self.bag, options)
        done = [t for t in report['topics'] if t['files']]
        return {
            'out': str(options.out_dir), 'command': command, 'messages': sum(t['exported'] for t in done), 'topics': done,
            'undecoded': sum(t['undecoded'] for t in done), 'repaired': report['repaired'],
            **{name: [t['topic'] for t in done if t['layout_source'] == source] for name, source in (
                ('guessed', 'guessed'), ('partly', 'partly guessed'), ('raw', 'raw bytes'))}}

    # Many bags

    def find(self, text):
        found = core.find_bags(core.typed_path(text))
        if not found.bags:
            raise BagError(core.nothing_found(found))
        return self._list(found)

    def _list(self, found):
        if self.bag:  # the page shows the list instead of it
            self.bag.close()
        self.bag = self.path = self.library = self.overview = None
        self.found = found
        return {'found': self.list_found()}

    def list_found(self):
        return self.found and {'root': str(self.found.root), 'left_out': core.left_out(self.found), 'bags': [
            dict(b._asdict(), path=str(b.path), place=core.export_name(b, self.found.root).as_posix()) for b in self.found.bags]}

    def plan_batch(self, bags=(), target=None, formats=(), binary='files', array_columns=32, guess=True, msgs=(), force=False):
        """Checks the settings of the page. Returns ([(bag, folder for its export)], choices, force, target, the same as a command)."""
        found, bags = self.found, set(bags)
        plan = [(b, out) for b, out in zip(found.bags, core.export_places(found)) if str(b.path) in bags] if found else []
        if not plan:
            raise BagError('Choose at least one bag.')
        self._check(formats, binary, array_columns)
        words = ['export', '--all', str(found.root)]
        if target is not None:
            if not target.strip():
                raise BagError('Choose a folder for the exports.')
            target = os.path.abspath(str(core.typed_path(target)))
            if os.path.isfile(target):
                raise BagError('%s is a file, not a folder.' % target)
            plan = [(b, out) for b, out in zip(found.bags, core.export_places(found, target)) if str(b.path) in bags]
            words += ['-o', target]
        others = [b.title for b in found.bags if str(b.path) not in bags]
        plain = [t for t in others if not t.startswith('-')]
        words += (['--without'] + plain if plain else []) + ['--without=' + t for t in others if t.startswith('-')]
        choices = core.Choices(formats, None, None, None, None, binary, array_columns, bool(guess), msgs)
        words += self._words(formats, binary, array_columns, choices.msgs, guess, force)
        return plan, choices, bool(force), target or str(found.root), core.shell_command([str(Path(core.__file__).resolve())] + words)

    @staticmethod
    def earlier(plan, choices, *_):
        """What is in the folders for the exports already: {path of the bag: (kind, why or what to know, is it complete?)}"""
        seen = {}
        for found, out in plan:
            try:
                kind, why, report = core.earlier_export(out, found, choices)
            except OSError as e:  # the others can still be looked at
                kind, why, report = 'taken', explain(e), None
            if kind:
                missing = core.shortcomings(report) if report else []
                seen[str(found.path)] = kind, why or ' '.join(missing + core.guesses(report) if report else ()), not missing
        return seen

    def export_batch(self, settings, plan, choices, force, folder, command):
        """Exports many bags. The result grows while this runs, so that it is there after Stop too. The page finds its settings in it again."""
        job, lines, before = self.job, [], 0
        core.Library(choices.msgs)  # so that a wrong path is reported once, and not for every bag
        self.written.add(folder)
        full, everything = False, sum(b.size for b, _ in plan)
        for number, (found, out) in enumerate(plan, 1):
            if job.stop:
                raise Stopped
            job.label, job.done, job.total = '', 0, 0
            job.step = {'number': number, 'count': len(plan), 'title': found.title, 'path': str(found.path), 'size': found.size, 'before': before, 'all': everything}
            r = core.export_found(found, out, choices, force)
            before, full = before + found.size, r['full']
            if r['report']:
                self.written.add(str(out))
            lines = lines + [{k: str(r[k]) if k in ('path', 'out') else r[k] for k in ('path', 'title', 'out', 'state', 'complete', 'notes', 'messages')}]
            job.result = {'bags': lines, 'count': len(plan), 'folder': folder, 'command': command, 'full': full, 'settings': settings}
            if full:
                break
        return job.result

    def show(self, path):
        if path not in self.written:
            raise BagError('Only folders that were written here can be opened.')
        show_folder(path)


# ---------------------------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------------------------

class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'
    server_version, sys_version = 'ros2bag2csv', ''
    timeout = 120

    def log_message(self, *_):
        pass

    def do_GET(self):
        self.answer(self.read)

    def do_POST(self):
        self.answer(self.act)

    def answer(self, work):
        length = self.headers.get('Content-Length', '0')
        body = self.rfile.read(min(int(length), 10 ** 7)) if length.isdigit() else b''
        host = re.sub(r':\d+$', '', self.headers.get('Host', ''))
        address = urlsplit(self.path)
        try:
            if host not in ('127.0.0.1', 'localhost', '[::1]'):  # a web site that points its own name at this computer
                return self.send(403, {'error': 'This page can only be opened as http://127.0.0.1 or http://localhost.'})
            if address.path == '/' and work == self.read:
                return self.send_page()
            if not address.path.startswith('/api/'):
                return self.send(404, {'error': 'There is no such page.'})
            if not secrets.compare_digest(self.headers.get('X-Key', '').encode(), self.server.key.encode()):
                return self.send(403, {'error': 'Open the address that is shown in the terminal. It contains the key of this session.'})
            try:
                work(address.path[5:], dict(parse_qsl(address.query)) if work == self.read else json.loads(body or b'{}'))
            except Busy:
                self.send(409, {'error': 'Something else is still running.', 'busy': True})
            except (BagError, OSError, sqlite3.Error, MemoryError) as e:
                if isinstance(e, ConnectionError):
                    raise
                self.send(400, {'error': explain(e)})
            except (KeyError, TypeError, ValueError, AttributeError, IndexError) as e:
                if os.environ.get('ROS2BAG2CSV_DEBUG'):
                    traceback.print_exc()
                self.send(400, {'error': 'The request makes no sense (%s: %s).' % (type(e).__name__, e)})
        except ConnectionError:  # the page was closed
            self.close_connection = True

    def read(self, what, q):
        session = self.server.session
        if what == 'state':
            job = session.job
            return self.send(200, {'version': core.__version__, 'folder': str(Path.cwd()), 'home': str(Path.home()), 'can_show': can_show_folders(),
                                   'bag': session.overview, 'found': session.list_found(), 'job': job and job.as_dict(),
                                   'given': self.server.window and self.server.window.given()})
        if what == 'job':
            return self.send(200, session.job.as_dict() if session.job else None)
        if what == 'folder':
            return self.send(200, list_folder(q.get('path')))
        if what == 'bag':
            if not session.overview:
                raise BagError('No bag is open.')
            return self.send(200, session.overview_for(q.get('target')))
        if what in ('activity', 'topic', 'message', 'image'):
            with session.using_bag():
                if what == 'activity':
                    return self.send(200, session.activity())
                key = q.pop('name'), q.pop('type')
                got = getattr(session, what)(key, **q)
            if what == 'image':
                return self.send(200, got[1], {'.png': 'image/png', '.jpg': 'image/jpeg', '.webp': 'image/webp'}[got[0]])
            return self.send(200, got)
        self.send(404, {'error': 'There is no such request.'})

    def act(self, what, q):
        session = self.server.session
        if what == 'open':
            return self.send(200, session.start('open', session.open, q['path'] + ''))
        if what == 'find':
            return self.send(200, session.start('find', session.find, q['path'] + ''))
        if what in ('batch', 'batch-command'):
            plan = session.plan_batch(**q)
            if what == 'batch-command':
                return self.send(200, {'command': plan[-1], 'earlier': session.earlier(*plan)})
            return self.send(200, session.start('batch', session.export_batch, {k: v for k, v in q.items() if k not in ('bags', 'force')}, *plan))
        if what == 'window' and self.server.window:
            return self.send(200, self.server.window.message(q))
        if what == 'stop':
            if session.job:
                session.job.stop = True
            return self.send(200, {})
        if what == 'show':
            session.show(q['path'])
            return self.send(200, {})
        if what not in ('check', 'metadata', 'definitions', 'recover', 'names', 'export', 'command'):
            return self.send(404, {'error': 'There is no such request.'})
        with session.using_bag() as bag:
            if what == 'check':
                work = (session.check,)
            elif what == 'metadata':
                work = (session.rebuild_metadata,)
            elif what == 'definitions':
                work = (session.add_definitions, q['path'] + '')
            elif what == 'recover':
                options = core.Options(os.path.abspath(str(core.typed_path(q['out']))))
                if has_files(options.out_dir):
                    raise BagError('%s already has files in it. Choose another folder.' % options.out_dir)
                core.check_out_dir(options)
                work = (session.recover, options.out_dir)
            elif what == 'names':
                work = (session.save_names, session.plan_names((q['name'], q['type']), q['names']))
            else:
                plan = session.plan_export(bag, **q)
                if what == 'command':
                    return self.send(200, {'command': plan[1]})
                work = (session.export,) + plan
        self.send(200, session.start(what, *work))

    def send_page(self):
        nonce = secrets.token_urlsafe(16)
        page = PAGE.read_text('utf-8').replace('<script>', '<script nonce="%s">%s' % (nonce, 'window.ros2bag2csv = {};' if self.server.window else ''))
        self.server.shown.set()
        self.send(200, page.encode(), 'text/html; charset=utf-8', {'Content-Security-Policy': (
            "default-src 'none'; script-src 'nonce-%s'; style-src 'unsafe-inline'; img-src blob: data:; connect-src 'self'; "
            "base-uri 'none'; form-action 'none'; frame-ancestors 'none'" % nonce)})

    def send(self, status, content, kind='application/json', headers=()):
        data = content if isinstance(content, bytes) else core.dump_json(content).encode('utf-8', 'backslashreplace')  # a file name need not be text
        self.send_response(status)
        for name, value in dict({'Content-Type': kind, 'Content-Length': str(len(data)), 'Cache-Control': 'no-store', 'Referrer-Policy': 'no-referrer',
                                 'X-Content-Type-Options': 'nosniff'}, **dict(headers)).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(data)


class Server(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = os.name != 'nt'  # on Windows this would let two programs share the port


def make_server(port=PORT):
    """The server, listening on the port or the next free one."""
    for candidate in list(range(port, min(port + 20, 65536)) if port else []) + [0]:
        try:
            server = Server(('127.0.0.1', candidate), Handler)
            break
        except OSError:
            if not candidate:
                raise
    server.key = secrets.token_urlsafe(16)
    server.session = Session()
    server.window = None  # what shows the page, if that is the app for Windows
    server.shown = threading.Event()  # is the page there?
    return server


def main(argv=None):
    parser = argparse.ArgumentParser(prog='ros2bag2csv_ui.py', description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('bag', nargs='?', metavar='BAG', help='bag folder, .db3 file or .mcap file to open')
    parser.add_argument('--port', type=int, default=PORT, help='default: %d, or the next free one' % PORT)
    parser.add_argument('--no-browser', action='store_true', help='only print the address')
    args = parser.parse_args(argv)
    server = make_server(args.port)
    port = server.server_address[1]
    address = 'http://127.0.0.1:%d/#%s' % (port, server.key)
    remote = bool(os.environ.get('SSH_CONNECTION'))
    core.say('ros2bag2csv is ready at  %s' % address)
    if remote:
        core.say('To open it on your own computer, run this there first:  ssh -L %d:127.0.0.1:%d %s@%s' % (port, port, getpass.getuser(), socket.gethostname()))
    core.say('Ctrl-C stops it.')
    if args.bag:
        server.session.start('open', server.session.open, args.bag)
    screen = os.name == 'nt' or sys.platform == 'darwin' or os.environ.get('DISPLAY') or os.environ.get('WAYLAND_DISPLAY')
    if screen and not remote and not args.no_browser:
        webbrowser.open(address)
    for name in ('SIGTERM', 'SIGBREAK'):  # the second one is from Windows
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), lambda *_: sys.exit(0))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        core.say()
    finally:
        server.server_close()
        server.session.close()
    return 0


if __name__ == '__main__':
    sys.exit(main())
