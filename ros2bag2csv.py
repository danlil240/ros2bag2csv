#!/usr/bin/env python3
"""ros2bag2csv - export, inspect and repair ROS 2 bags (.db3 and .mcap). No ROS and no pip packages needed.

  ros2bag2csv.py [BAG]                   guided mode: asks what to do
  ros2bag2csv.py info     BAG            what is in the bag, and is it healthy
  ros2bag2csv.py export   BAG            one CSV (or JSONL) file per topic
  ros2bag2csv.py export --all FOLDER     the same for every bag in a folder and its subfolders
  ros2bag2csv.py recover  BAG            write a clean copy of a damaged bag
  ros2bag2csv.py metadata BAG            rebuild a missing or broken metadata.yaml

BAG is a bag folder, or a .db3, .mcap, .db3.zstd or .mcap.zstd file. The bag itself is never changed.
"""
from __future__ import annotations

import argparse
import atexit
import collections
import contextlib
import copy
import csv
import datetime
import errno
import fnmatch
import glob
import hashlib
import heapq
import io
import itertools
import json
import math
import os
import re
import shlex
import shutil
import sqlite3
import struct
import subprocess
import sys
import tempfile
import time
import traceback
import urllib.parse
import zlib
try:
    import fcntl
except ImportError:  # Windows
    fcntl = None
from decimal import Decimal, InvalidOperation
from pathlib import Path

__version__ = '1.2.0'

EXIT_OK, EXIT_ERROR, EXIT_INCOMPLETE, EXIT_INTERRUPTED = 0, 1, 3, 130
NS = 10 ** 9


class BagError(Exception):
    """A problem the user can act on. Shown without a traceback."""


class Stopped(Exception):
    """The user stopped the work, through Progress.watch."""


class DecodeError(Exception):
    """The bytes of one message do not match the layout."""


class UnknownType(Exception):
    """No definition is known for a message type."""


# ---------------------------------------------------------------------------------------------
# Message definitions (.msg, .srv, .action and .idl text)
# ---------------------------------------------------------------------------------------------

# name -> (struct code, size)
PRIMITIVES = {
    'bool': ('?', 1), 'byte': ('B', 1), 'char': ('B', 1), 'uint8': ('B', 1), 'int8': ('b', 1),
    'uint16': ('H', 2), 'int16': ('h', 2), 'uint32': ('I', 4), 'int32': ('i', 4),
    'uint64': ('Q', 8), 'int64': ('q', 8), 'float32': ('f', 4), 'float64': ('d', 8),
}
BYTE_TYPES = ('uint8', 'byte', 'char')
STRINGS = ('string', 'wstring')
SEQUENCE = -1  # Field.count of an array without a fixed length

# base: a primitive, a string type, or a full type name (pkg/msg/Name)
# count: None = one value, SEQUENCE = variable length, n = fixed length
Field = collections.namedtuple('Field', 'name base count')

_ALIASES = {'time': 'builtin_interfaces/msg/Time', 'duration': 'builtin_interfaces/msg/Duration',
            'Header': 'std_msgs/msg/Header'}
_FIELD_RE = re.compile(r'^([A-Za-z][\w/]*)(?:<=\s*\d+)?(\[(?:<=)?\s*\d*\s*\])?\s+([A-Za-z]\w*)\s*(.*)$')


def full_type_name(name, package=''):
    """'Pose' in geometry_msgs -> 'geometry_msgs/msg/Pose'"""
    parts = name.split('/')
    if len(parts) == 1:
        return _ALIASES.get(name) or '%s/msg/%s' % (package, name)
    if len(parts) == 2:
        return '%s/msg/%s' % tuple(parts)
    return name


GUESSED = '# GUESSED by ros2bag2csv'                                   # starts every draft of a guessed type
UNEXPLAINED = '# ... the rest of the message could not be explained'  # stands for a last field with the remaining bytes


def parse_fields(text, package):
    fields = []
    for line in text.splitlines():
        if line.strip() == UNEXPLAINED:
            fields.append(Field('unknown_rest', 'rest', None))
        m = _FIELD_RE.match(line.split('#')[0].strip())
        if not m or m.group(4).startswith('='):  # blank, comment or constant
            continue
        base, array, name = m.group(1), m.group(2), m.group(3)
        if base not in PRIMITIVES and base not in STRINGS:
            base = full_type_name(base, package)
        count = None
        if array:
            inner = array[1:-1].strip()
            count = int(inner) if inner.isdigit() else SEQUENCE
        fields.append(Field(name, base, count))
    return fields


def parse_interface(text, name):
    """Parses the text of a .msg, .srv or .action file, with or without appended dependencies.

    Returns {full type name: [Field]}. Services and actions give their _Request, _Goal, ... parts.
    """
    chunks = re.split(r'(?m)^={20,}\s*$', text)
    types = {}
    names = [name]
    for chunk in chunks[1:]:
        m = re.match(r'\s*MSG:\s*(\S+)', chunk)
        names.append(full_type_name(m.group(1)) if m else None)
    for part_name, chunk in zip(names, chunks):
        if not part_name:
            continue
        package, kind, _ = part_name.split('/', 2)
        body = re.sub(r'^\s*MSG:.*', '', chunk, count=1)
        sections = re.split(r'(?m)^---\s*$', body)
        if kind == 'srv' and len(sections) >= 2:
            endings = ['_Request', '_Response']
        elif kind == 'action' and len(sections) >= 3:
            endings = ['_Goal', '_Result', '_Feedback']
        else:
            endings = ['']
        for ending, section in zip(endings, sections):
            types[part_name + ending] = parse_fields(section, package)
    return types


_IDL_TOKEN = re.compile(r'"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|[A-Za-z_]\w*|::|[0-9][\w.+-]*|[^\s\w]')
_IDL_PRIMITIVES = {
    'boolean': 'bool', 'octet': 'byte', 'char': 'char', 'float': 'float32', 'double': 'float64', 'short': 'int16',
    'long': 'int32', 'long long': 'int64', 'unsigned short': 'uint16', 'unsigned long': 'uint32',
    'unsigned long long': 'uint64', 'int8': 'int8', 'uint8': 'uint8', 'int16': 'int16', 'uint16': 'uint16',
    'int32': 'int32', 'uint32': 'uint32', 'int64': 'int64', 'uint64': 'uint64', 'string': 'string',
    'wstring': 'wstring', 'wchar': 'uint16',
}


class IdlParser:
    """Reads the subset of IDL that ROS 2 interface packages use."""

    def __init__(self, text):
        text = re.sub(r'/\*.*?\*/', ' ', text, flags=re.S)
        text = re.sub(r'(?m)^\s*(#.*|=+\s*|IDL:.*)$', '', text)
        text = re.sub(r'(?m)//(?=(?:[^"\n]*"[^"\n]*")*[^"\n]*$).*$', '', text)
        self.tokens = _IDL_TOKEN.findall(text)
        self.i = 0
        self.typedefs = {}
        self.types = {}

    def parse(self):
        self._body([])
        return self.types

    def _peek(self):
        return self.tokens[self.i] if self.i < len(self.tokens) else ''

    def _next(self):
        token = self._peek()
        self.i += 1
        return token

    def _skip_annotations(self):
        while self._peek() == '@':
            self.i += 2
            while self._peek() == '::':
                self.i += 2
            if self._peek() == '(':
                self._skip_block('(', ')')

    def _skip_block(self, opening, closing):
        depth = 0
        while self.i < len(self.tokens):
            token = self._next()
            depth += (token == opening) - (token == closing)
            if depth == 0:
                return

    def _skip_statement(self):
        while self.i < len(self.tokens) and self._peek() != ';':
            if self._peek() == '{':
                self._skip_block('{', '}')
            else:
                self.i += 1
        self.i += 1

    def _body(self, modules):
        while self.i < len(self.tokens) and self._peek() != '}':
            self._skip_annotations()
            word = self._peek()
            if word == 'module':
                self.i += 1
                name = self._next()
                self.i += 1
                self._body(modules + [name])
                self.i += 1
                if self._peek() == ';':
                    self.i += 1
            elif word == 'struct':
                self.i += 1
                self._struct(modules)
            elif word == 'typedef':
                self.i += 1
                base, count = self._type(modules)
                name, count = self._declarator(count)
                self.typedefs[name] = (base, count)
                self._skip_statement()
            elif word == 'enum':
                self.typedefs[self.tokens[self.i + 1]] = ('uint32', None)
                self._skip_statement()
            else:
                self._skip_statement()

    def _struct(self, modules):
        name = self._next()
        if self._next() != '{':
            return self._skip_statement()
        fields = []
        while self.i < len(self.tokens) and self._peek() != '}':
            self._skip_annotations()
            base, count = self._type(modules)
            field, count = self._declarator(count)
            fields.append(Field(field, base, count))
            self._skip_statement()
        self.i += 1
        self._skip_statement()
        self.types['/'.join(modules + [name])] = fields

    def _declarator(self, count):
        name = self._next()
        while self._peek() == '[':
            size = int(self.tokens[self.i + 1])
            count = size if count is None else count * size if count > 0 else count
            self.i += 3
        return name, count

    def _type(self, modules):
        word = self._next()
        if word == 'sequence':
            self.i += 1
            base, _ = self._type(modules)
            while self._next() != '>':
                pass
            return base, SEQUENCE
        while word in ('unsigned', 'long', 'unsigned long') and self._peek() in ('long', 'short'):
            word += ' ' + self._next()
        if word in _IDL_PRIMITIVES:
            if self._peek() == '<':
                self._skip_block('<', '>')
            return _IDL_PRIMITIVES[word], None
        path = [word]
        while self._peek() == '::':
            self.i += 1
            path.append(self._next())
        if path[-1] in self.typedefs:
            return self.typedefs[path[-1]]
        return '/'.join(path if len(path) > 1 else modules + path), None


def parse_definition(text, name, encoding=''):
    """Parses a definition of any kind. A text that makes no sense gives an empty dict."""
    try:
        if encoding == 'ros2idl' or re.search(r'(?m)^\s*(IDL: |module\s+\w+)', text):
            return IdlParser(text).parse()
        return parse_interface(text, name)
    except (ValueError, IndexError):
        return {}


# ---------------------------------------------------------------------------------------------
# Where definitions come from
# ---------------------------------------------------------------------------------------------

class DictSource:
    def __init__(self, label, types):
        self.label = label
        self.types = types

    def find(self, name):
        return self.types.get(name)


def definition_files(root):
    """The interface files below a folder, or the file itself."""
    return [root] if root.is_file() else sorted(p for e in ('idl', 'msg', 'srv', 'action') for p in root.rglob('*.' + e))


def definitions_digest(path):
    """A short text that changes when one of the interface files below a folder does. Where the folder is does not matter."""
    digest = hashlib.sha256()
    with contextlib.suppress(OSError):  # whoever reads the definitions says what is wrong
        for p in definition_files(Path(path)):
            name = '/'.join(p.parts[-3:]) if p.parent.name in ('msg', 'srv', 'action') else p.name  # with the package, as FolderSource reads it
            digest.update((name + '\0').encode('utf-8', 'surrogateescape') + hashlib.sha256(p.read_bytes()).digest())
    return digest.hexdigest()[:16]


class FolderSource:
    """All interface files below a folder (a workspace, a package, a git clone) or a single file."""

    def __init__(self, path):
        root = Path(path).expanduser()
        if not root.exists():
            raise BagError('The definitions path does not exist: %s' % root)
        self.label = 'your files'
        self.types = {}
        self.loose = {}
        files = definition_files(root)
        for p in files:
            kind = p.suffix[1:]
            text = p.read_text('utf-8', 'replace')
            package = p.parent.parent.name if p.parent.name in ('msg', 'srv', 'action') else ''
            if kind == 'msg' and package:
                kind = p.parent.name  # the draft of an event or another generated part of a service
            name = '%s/%s/%s' % (package or '?', kind if kind != 'idl' else 'msg', p.stem)
            types = parse_definition(text, name, 'ros2idl' if kind == 'idl' else '')
            self.types.update(types)
            if not package:
                self.loose.update({t.split('/')[-1]: f for t, f in types.items()})
        self.count = len(files)
        if not files:
            raise BagError('No .msg, .srv, .action or .idl files found in %s' % root)

    def find(self, name):
        return self.types.get(name) or self.loose.get(name.split('/')[-1])


class InstalledRosSource:
    """The interface files of an installed ROS 2 and of sourced workspaces."""
    label = 'installed ROS'
    places = '/opt/ros/*'

    def __init__(self):
        prefixes = os.environ.get('AMENT_PREFIX_PATH', '').split(os.pathsep) + sorted(glob.glob(self.places), reverse=True)
        self.shares = [Path(p, 'share') for p in dict.fromkeys(prefixes) if p]
        self.types = {}

    def find(self, name):
        if name in self.types:
            return self.types[name]
        parts = name.split('/')
        found = None
        if len(parts) == 3 and all(re.fullmatch(r'\w+', p) for p in parts):  # in a damaged bag the name can be anything
            package, kind, stem = parts
            stems = [stem] if kind == 'msg' else [stem.rsplit('_', 1)[0], stem]
            for path in (s / package / kind / ('%s.%s' % (st, e)) for s in self.shares for st in stems for e in (kind, 'idl')):
                try:
                    text = path.read_text('utf-8', 'replace')
                except OSError:
                    continue
                found = parse_definition(text, '/'.join((package, kind, path.stem)), path.suffix[1:].replace('idl', 'ros2idl')).get(name)
                if found is not None:
                    break
        self.types[name] = found
        return found


def builtin_sources():
    """Standard ROS 2 types, newest layout first, then the layouts older releases used."""
    sources = []
    types, prefix = {}, ''
    for line in BUILTIN_DEFINITIONS.strip().splitlines():
        if line.startswith('='):
            release = line[1:]
            types = {}
            sources.append(DictSource('built-in' if release == 'current' else 'built-in (%s layout)' % release, types))
        elif line.startswith('@'):
            prefix = line[1:]
        else:
            name, body = line.split(':', 1)
            types.update(parse_interface(body.replace('---', '\n---\n').replace(',', '\n'), prefix + '/' + name))
    return sources


_UUID = Field('goal_id', 'unique_identifier_msgs/msg/UUID', None)


def _derived_fields(name):
    """Types that ROS 2 generates from a .srv or .action file. Returns (fields, base type) or None."""
    for ending, make in (
            ('_FeedbackMessage', lambda b: [_UUID, Field('feedback', b + '_Feedback', None)]),
            ('_SendGoal_Request', lambda b: [_UUID, Field('goal', b + '_Goal', None)]),
            ('_SendGoal_Response', lambda b: [Field('accepted', 'bool', None), Field('stamp', 'builtin_interfaces/msg/Time', None)]),
            ('_GetResult_Request', lambda b: [_UUID]),
            ('_GetResult_Response', lambda b: [Field('status', 'int8', None), Field('result', b + '_Result', None)]),
            ('_Event', lambda b: [Field('info', 'service_msgs/msg/ServiceEventInfo', None),
                                  Field('request', b + '_Request', SEQUENCE), Field('response', b + '_Response', SEQUENCE)])):
        if name.endswith(ending) and '/msg/' not in name:
            return make(name[:-len(ending)])
    return None


class Library:
    """All definition sources, in order of preference."""

    def __init__(self, folders=(), bag_types=None):
        self.user = [FolderSource(f) for f in folders]
        self.bag = DictSource('in the bag', bag_types or {})
        self.others = builtin_sources() + [InstalledRosSource()]
        self.guesses = {}  # topic key: Guess or None, because guessing can take seconds

    @property
    def sources(self):
        return self.user + [self.bag] + self.others

    def layouts(self, name):
        """Yields (layout, label) for every distinct layout known for a type."""
        seen = set()
        for first in self.sources:
            scope = Scope([first] + [s for s in self.sources if s is not first])
            try:
                layout = Layout(name, scope)
            except UnknownType:
                continue
            if layout.signature not in seen:
                seen.add(layout.signature)
                yield layout, scope.origin(name)

    def missing(self, name):
        """The type whose definition is missing, or None."""
        try:
            Layout(name, Scope(self.sources))
        except UnknownType as e:
            return str(e)
        return None


class Scope:
    def __init__(self, sources):
        self.sources = sources
        self.labels = {}

    def get(self, name):
        for source in self.sources:
            fields = source.find(name)
            if fields is not None:
                self.labels[name] = source.label
                return fields
        fields = _derived_fields(name)
        if fields is None:
            raise UnknownType(name)
        return fields

    def origin(self, name):
        """Label of the source that defined the type, or its first part if ROS generated the type."""
        own = name.rsplit('_', 1)[0].replace('_SendGoal', '').replace('_GetResult', '')
        return self.labels.get(name) or next((v for k, v in self.labels.items() if k.startswith(own)), self.sources[0].label)


# ---------------------------------------------------------------------------------------------
# CDR decoding
# ---------------------------------------------------------------------------------------------

UNROLL = 64  # fixed arrays up to this length become one value per element
_HEX_NAME = re.compile(r'(^|_)(uuid|guid|gid)$')
# Leaf.kind: value, float32, string, hex, bytes, list (of plain values), messages (list of sub layouts)
Leaf = collections.namedtuple('Leaf', 'path kind base sub')


class Layout:
    """A message type flattened into a list of leaves plus the steps that read them."""

    def __init__(self, name, scope, fields=None, _stack=()):
        if name in _stack or len(_stack) > 40:
            raise UnknownType(name)
        self.name = name
        self.scope = scope
        self._stack = _stack + (name,)
        self.leaves = []
        self.steps = []   # ('run', [(code, size, is_bool)]), ('string', wide), ('list', count, code, size, sub)
        self._run = None
        self.fields = scope.get(name) if fields is None else fields
        self.tree = self._message(self.fields, '')
        self.signature = json.dumps(self._describe())
        self._decoders = {}

    def _describe(self):
        return [[s[0]] + [x._describe() if isinstance(x, Layout) else x for x in s[1:]] for s in self.steps] + [
            leaf.path for leaf in self.leaves]

    @property
    def has_lists(self):
        return any(leaf.sub is not None or leaf.kind in ('bytes', 'list') for leaf in self.leaves)

    def _fixed(self, code, size, is_bool=False):
        if self._run is None:
            self._run = []
            self.steps.append(('run', self._run))
        self._run.append((code, size, is_bool))

    def _step(self, *step):
        self._run = None
        self.steps.append(step)

    def _message(self, fields, prefix):
        if not fields:
            self._fixed('x', 1)  # an empty message still takes one byte
        return ('message', [(f.name, self._field(f, prefix + f.name)) for f in fields])

    def _field(self, f, path):
        if f.base == 'rest':  # the unexplained end of a guessed type
            self._step('rest')
            return self._leaf(path, 'hex', 'uint8')
        if f.count is None:
            return self._single(f.base, path)
        if f.count != SEQUENCE and f.base in BYTE_TYPES and _HEX_NAME.search(f.name):
            self._fixed('%ds' % f.count, 1)
            return self._leaf(path, 'hex', f.base)
        if f.count != SEQUENCE and f.count <= UNROLL:
            return ('array', [self._single(f.base, '%s[%d]' % (path, i)) for i in range(f.count)])
        if f.base in PRIMITIVES:
            code, size = PRIMITIVES[f.base]
            self._step('list', f.count, code, size, None)
            return self._leaf(path, 'bytes' if f.base in BYTE_TYPES else 'list', f.base)
        if f.base in STRINGS:
            self._step('list', f.count, f.base, 0, None)
            return self._leaf(path, 'list', f.base)
        sub = Layout(f.base, self.scope, _stack=self._stack)
        self._step('list', f.count, 'message', 0, sub)
        return self._leaf(path, 'messages', f.base, sub)

    def _single(self, base, path):
        if base in PRIMITIVES:
            code, size = PRIMITIVES[base]
            self._fixed(code, size, base == 'bool')
            return self._leaf(path, 'float32' if base == 'float32' else 'value', base)
        if base in STRINGS:
            self._step('string', base == 'wstring')
            return self._leaf(path, 'string', base)
        if base in self._stack:
            raise UnknownType(base)
        self._stack += (base,)
        node = self._message(self.scope.get(base), path + '.')
        self._stack = self._stack[:-1]
        return node

    def _leaf(self, path, kind, base, sub=None):
        self.leaves.append(Leaf(path, kind, base, sub))
        return ('leaf', self.leaves[-1])

    def decoder(self, endian, max_align, strict=False, wchar=4):
        key = (endian, max_align, strict, wchar)
        if key not in self._decoders:
            self._decoders[key] = Decoder(self, *key)
        return self._decoders[key]

    def decode(self, data, strict=False, wchar=4):
        """Decodes one serialized message (with its 4 byte header) into one value per leaf."""
        endian, max_align = encapsulation(data)
        return self.decoder(endian, max_align, strict, wchar).decode(data[4:])


def encapsulation(data):
    """Returns (byte order, largest alignment) from the 4 byte CDR header."""
    if len(data) < 4:
        raise DecodeError('only %d bytes long' % len(data))
    if data[0] != 0 or data[1] not in (0, 1, 6, 7):
        raise DecodeError('unsupported serialization header %s' % data[:4].hex())
    return '<' if data[1] & 1 else '>', 8 if data[1] < 2 else 4


class Decoder:
    def __init__(self, layout, endian, max_align, strict, wchar):
        self.endian = endian
        self.strict = strict
        self.wchar = wchar
        self.reserved = 0  # bytes ROS may have left unused behind the message
        self.rest = 0
        self.u32 = struct.Struct(endian + 'I')
        self.steps = []
        for step in layout.steps:
            if step[0] == 'run':
                bools = [i for i, c in enumerate(c for c in step[1] if c[0] != 'x') if c[2]] if strict else []
                self.steps.append(('run', [self._struct(step[1], start, max_align, strict) for start in range(8)], bools))
            elif step[0] == 'list':
                _, count, code, size, sub = step
                self.steps.append(('list', count, code, size, min(size, max_align) or 1,
                                   sub and sub.decoder(endian, max_align, strict, wchar)))
            else:
                self.steps.append(step)

    def _struct(self, run, start, max_align, strict):
        """The struct for a run of fixed size values that starts at offset 'start' (modulo 8)."""
        fmt, pos = self.endian, start
        for code, size, is_bool in run:
            pad = -pos % min(size, max_align)
            fmt += 'x' * pad + ('B' if is_bool and strict else code)
            pos += pad + (int(code[:-1]) if code[-1] == 's' else size)
        return struct.Struct(fmt)

    def decode(self, buf):
        out = []
        self.reserved = 0
        try:
            end = self._read(buf, 0, out)
        except struct.error:
            raise DecodeError('the message is shorter than its type') from None
        self.rest = len(buf) - end
        if self.rest:
            # ROS may pad a message to a multiple of 4 bytes. rclpy.serialize_message() also leaves up to 8 unused
            # bytes for every empty array of 8 byte numbers and 4 for every wide text.
            padding = 3 if len(buf) % 4 == 0 else 0
            if self.rest > self.reserved + padding:
                raise DecodeError('%d bytes more than its type' % self.rest)
        return out

    def _string(self, buf, pos, wide):
        pos = (pos + 3) & ~3
        n, = self.u32.unpack_from(buf, pos)
        pos += 4
        size = n * self.wchar if wide else n
        end = pos + size
        if end > len(buf):
            raise DecodeError('a text runs past the end of the message')
        if wide:
            self.reserved += 4
            codec = ('utf-32-' if self.wchar == 4 else 'utf-16-') + ('le' if self.endian == '<' else 'be')
            return buf[pos:end].decode(codec, 'replace').rstrip('\0'), end
        if n and buf[end - 1] == 0:
            return buf[pos:end - 1].decode('utf-8', 'replace'), end
        if n and self.strict:
            raise DecodeError('a text has no end mark')
        return buf[pos:end].decode('utf-8', 'replace'), end

    def _read(self, buf, pos, out):
        for step in self.steps:
            kind = step[0]
            if kind == 'run':
                st = step[1][pos & 7]
                values = st.unpack_from(buf, pos)
                for i in step[2]:
                    if values[i] > 1:
                        raise DecodeError('a bool is %d' % values[i])
                out.extend(values)
                pos += st.size
            elif kind == 'string':
                text, pos = self._string(buf, pos, step[1])
                out.append(text)
            elif kind == 'rest':
                out.append(buf[pos:])
                pos = len(buf)
            else:
                value, pos = self._list(buf, pos, *step[1:])
                out.append(value)
        return pos

    def _list(self, buf, pos, n, code, size, align, sub):
        if n == SEQUENCE:
            pos = (pos + 3) & ~3
            n, = self.u32.unpack_from(buf, pos)
            pos += 4
        if n > len(buf) - pos:  # every element takes at least one byte
            raise DecodeError('an array of %d elements does not fit in the message' % n)
        if size:
            if n:
                pos += -pos % align
            elif align == 8:
                self.reserved += 8
            end = pos + n * size
            if end > len(buf):
                raise DecodeError('an array runs past the end of the message')
            if code == 'B':
                return buf[pos:end], end
            return struct.unpack_from('%s%d%s' % (self.endian, n, code), buf, pos), end
        items = []
        if sub is None:
            for _ in range(n):
                text, pos = self._string(buf, pos, code == 'wstring')
                items.append(text)
            return items, pos
        single_run = len(sub.steps) == 1 and sub.steps[0][0] == 'run' and not sub.steps[0][2]
        sub.reserved = 0
        while len(items) < n:
            if single_run:
                st = sub.steps[0][1][pos & 7]
                if st.size % 8 == 0:  # the alignment repeats, so the rest can be read in one go
                    end = pos + (n - len(items)) * st.size
                    if end > len(buf):
                        raise DecodeError('an array runs past the end of the message')
                    items.extend(st.iter_unpack(buf[pos:end]))
                    return items, end
            item = []
            pos = sub._read(buf, pos, item)
            items.append(item)
        self.reserved += sub.reserved
        return items, pos


def fit(layout, samples):
    """How well a layout matches. Returns (share that decodes, share that leaves no bytes over, bytes per wide character)."""
    best = (0.0, 0.0, 4)
    for wchar in ((4, 2) if '"wstring"' in layout.signature or '["string", true]' in layout.signature else (4,)):
        good = exact = 0
        for data in samples:
            try:
                decoder = layout.decoder(*encapsulation(data), strict=True, wchar=wchar)
                decoder.decode(data[4:])
                good += 1
                exact += not decoder.rest
            except DecodeError:
                pass
        n = max(1, len(samples))
        best = max(best, (good / n, exact / n, wchar), key=lambda b: b[:2])
    return best


# ---------------------------------------------------------------------------------------------
# Values as text
# ---------------------------------------------------------------------------------------------

_F32 = struct.Struct('<f')


def short_float32(v):
    """The shortest decimal number that is still the same float32 (0.1 instead of 0.10000000149011612)."""
    if v != v or v in (math.inf, -math.inf) or v == 0:
        return v
    raw = _F32.pack(v)
    for digits in ('%.6g', '%.7g', '%.8g'):
        r = float(digits % v)
        try:
            if _F32.pack(r) == raw:
                return r
        except OverflowError:
            pass
    return float('%.9g' % v)


def json_value(v, base=''):
    """JSON has no NaN or infinity, so those become text."""
    if isinstance(v, float):
        if v != v:
            return 'NaN'
        if v in (math.inf, -math.inf):
            return 'Infinity' if v > 0 else '-Infinity'
        return short_float32(v) if base == 'float32' else v
    return v


def to_json(tree, values, binary):
    """Rebuilds the nested message from the flat list. 'binary' turns bytes into something JSON can hold."""
    it = iter(values)

    def build(node):
        kind, content = node
        if kind == 'message':
            return {name: build(child) for name, child in content}
        if kind == 'array':
            return [build(child) for child in content]
        v = next(it)
        if content.kind == 'hex':
            return v.hex()
        if content.kind == 'bytes':
            return binary(content.path, v)
        if content.kind == 'messages':
            return [to_json(content.sub.tree, item, binary) for item in v]
        if content.kind == 'list':
            return [json_value(x, content.base) for x in v]
        return json_value(v, content.base)
    return build(tree)


def dump_json(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'), allow_nan=False)


_iso_cache = {}


def iso_time(ns):
    sec, frac = divmod(ns, NS)
    if sec not in _iso_cache:
        if len(_iso_cache) > 10000:
            _iso_cache.clear()
        try:
            _iso_cache[sec] = datetime.datetime.fromtimestamp(sec, datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%S')
        except (ValueError, OverflowError, OSError):
            _iso_cache[sec] = None
    return '%s.%09dZ' % (_iso_cache[sec], frac) if _iso_cache[sec] else ''


def seconds_text(ns):
    return '%s%d.%09d' % ('-' if ns < 0 else '', abs(ns) // NS, abs(ns) % NS)


def human_size(n):
    for unit in ('B', 'KB', 'MB', 'GB'):
        if n < 1000 or unit == 'GB':
            return ('%d %s' if unit == 'B' else '%.1f %s') % (n, unit)
        n /= 1000


def human_duration(ns):
    s = ns / NS
    if s < 120:
        return '%.1f s' % s
    if s < 7200:
        return '%d min %02d s' % divmod(int(s), 60)
    return '%d h %02d min' % (s // 3600, s % 3600 // 60)


def plural(n, word):
    return '%s %s%s' % (format(n, ','), word, '' if n == 1 else 's')


def explain(error):
    """An error as a sentence."""
    if isinstance(error, OSError) and error.strerror:
        return '%s%s.' % (error.strerror, ': %s' % error.filename if error.filename else '')
    if isinstance(error, sqlite3.Error):
        return 'The bag could not be read (SQLite says "%s").' % error
    if isinstance(error, MemoryError):
        return 'There is not enough memory for this.'
    return str(error) or type(error).__name__


# ---------------------------------------------------------------------------------------------
# Terminal output
# ---------------------------------------------------------------------------------------------

_STYLES = {'bold': '1', 'dim': '2', 'red': '31', 'green': '32', 'yellow': '33', 'cyan': '36', 'invert': '7'}


def use_color(stream):
    return stream.isatty() and 'NO_COLOR' not in os.environ and os.environ.get('TERM') != 'dumb'


def paint(text, *styles, stream=None):
    if not styles or not use_color(stream or sys.stdout):
        return str(text)
    return '\x1b[%sm%s\x1b[0m' % (';'.join(_STYLES[s] for s in styles), text)


def say(text=''):
    print(text, flush=True)


def warn(text):
    print(paint('! ', 'yellow', stream=sys.stderr) + text, file=sys.stderr, flush=True)


def shorten(text, width):
    return text if len(text) <= width else text[:max(1, width - 1)] + '…'


def table(headers, rows, right=(), indent='  '):
    """Prints columns, narrowing the widest ones when the terminal is small."""
    rows = [[str(c) for c in r] for r in rows]
    widths = [max([len(h)] + [len(r[i]) for r in rows]) for i, h in enumerate(headers)]
    room = shutil.get_terminal_size((200, 24)).columns - len(indent) - 2 * (len(headers) - 1)
    if sys.stdout.isatty():
        while sum(widths) > room and max(widths) > 12:
            widths[widths.index(max(widths))] -= 1

    def line(cells):
        return indent + '  '.join((shorten(c, w).rjust(w) if i in right else shorten(c, w).ljust(w))
                                  for i, (c, w) in enumerate(zip(cells, widths))).rstrip()
    say(paint(line(headers), 'dim'))
    for r in rows:
        say(line(r))


class Progress:
    """One updating line on a terminal, nothing at all when the output goes to a file."""
    watch = None  # another interface can set a function(label, done, total, unit) here; what it raises stops the work
    pause = 0.1   # seconds between two updates

    def __init__(self, label, total, unit='messages'):
        self.label, self.total, self.unit = label, None if total is None else max(1, total), unit  # total None: nobody knows how much there is
        self.begin = self.last = time.monotonic()
        self.live = Progress.watch is None and sys.stderr is not None and sys.stderr.isatty()

    def update(self, done):
        now = time.monotonic()
        if now - self.last < self.pause or not self.live and not Progress.watch:
            return
        self.last = now
        if Progress.watch:
            return Progress.watch(self.label, done, self.total or 0, self.unit)
        if self.total is None:
            sys.stderr.write('\r  %s  %s %s' % (self.label, format(done, ','), self.unit))
            return sys.stderr.flush()
        share = min(1.0, done / self.total)
        spent = now - self.begin
        left = spent / share - spent if share > 0.01 and spent > 1 else None
        bar = '█' * int(share * 24) + '░' * (24 - int(share * 24))
        eta = '' if left is None else '  about %s left' % human_duration(int(left * NS))
        text = '  %s %s %3d%%  %s %s%s' % (self.label, bar, share * 100, format(done, ','), self.unit, eta)
        width = shutil.get_terminal_size().columns - 1
        sys.stderr.write('\r' + shorten(text, width).ljust(width))
        sys.stderr.flush()

    def close(self):
        if self.live:
            sys.stderr.write('\r' + ' ' * (shutil.get_terminal_size().columns - 1) + '\r')
            sys.stderr.flush()


# ---------------------------------------------------------------------------------------------
# Temporary files and compression
# ---------------------------------------------------------------------------------------------

class Workspace:
    """A temporary folder for copies, so that the original bag is never opened for writing."""

    def __init__(self):
        self.dirs = []
        self.unpacked = collections.OrderedDict()  # parts of the compressed files that are in use
        atexit.register(self.close)

    def file(self, name, size):
        bases = [tempfile.gettempdir()] + ([] if os.name == 'nt' else ['/var/tmp']) + [os.getcwd()]
        if size > 500e6 and os.name != 'nt':  # /tmp is often kept in memory
            bases = bases[1:] + bases[:1]
        for base in bases:
            try:
                if shutil.disk_usage(base).free > size * 1.1 + 50e6:
                    self.dirs.append(tempfile.mkdtemp(prefix='ros2bag2csv_', dir=base))
                    return Path(self.dirs[-1], name)
            except OSError:
                continue
        raise BagError('Not enough free disk space for a temporary copy of %s. Set TMPDIR to a folder on a larger disk.'
                       % human_size(size))

    def close(self):
        while self.dirs:
            shutil.rmtree(self.dirs.pop(), ignore_errors=True)


ZSTD_MAGIC = b'\x28\xb5\x2f\xfd'
LAST_TIME = 4 * 10 ** 18  # the year 2096


class Unpacker:
    """Undoes a compression with whatever this computer has: a Python module or the program."""

    def __init__(self, program, modules, install):
        self.program, self.modules, self.install = program, modules, install
        self._open = None

    def opener(self):
        if self._open is None:
            for module in self.modules:
                try:
                    found = __import__(module, fromlist=['x'])
                except ImportError:
                    continue
                self._open = lambda f: found.open(f, 'rb')
                break
            else:
                if not shutil.which(self.program):
                    if os.name == 'nt':
                        python = quoted_for_powershell(python_with_console())
                        raise BagError('This bag is %s compressed. Install what reads it and try again:  %s%s -m pip install %s'
                                       % (self.program, '& ' if python[0] in '"\'' else '', python, self.modules[-1].split('.')[0]))
                    raise BagError('This bag is %s compressed. Install one of these and try again: %s, or the "%s" program (sudo apt install %s).'
                                   % (self.program, self.install, self.program, self.program))
                self._open = False
        return self._open

    def decompress(self, data):
        opener = self.opener()
        if not opener:
            return subprocess.run([self.program, '-dcq'], input=data, stdout=subprocess.PIPE, check=True).stdout
        with opener(io.BytesIO(data)) as f:
            return f.read()

    def partly(self, data):
        """Returns (what can be unpacked, None or a text that says why this is only the first part)."""
        opener = self.opener()
        if not opener:
            done = subprocess.run([self.program, '-dcq'], input=data, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            return done.stdout, self._failure(done)
        try:
            return self.decompress(data), None
        except Exception:  # each module has its own error class
            out = bytearray()
        try:
            with opener(io.BytesIO(data)) as f:
                while True:
                    block = f.read(4096)
                    if not block:
                        return bytes(out), 'the data is damaged'
                    out += block
        except Exception as e:
            return bytes(out), str(e) or type(e).__name__

    def _failure(self, done):
        return (done.stderr.decode('utf-8', 'replace').strip() or self.program + ' failed') if done.returncode else None

    def decompress_file(self, source, target):
        """Returns None, or a text that says why only the first part could be unpacked."""
        opener = self.opener()
        with open(target, 'wb') as out:
            if not opener:
                return self._failure(subprocess.run([self.program, '-dcq', str(source)], stdout=out, stderr=subprocess.PIPE))
            try:
                with open(source, 'rb') as raw, opener(raw) as f:
                    while True:
                        block = f.read(1 << 17)
                        if not block:
                            return None
                        out.write(block)
            except Exception as e:
                return str(e) or type(e).__name__


Zstd = Unpacker('zstd', ('compression.zstd', 'backports.zstd', 'pyzstd', 'zstandard'), 'Python 3.14, "pip install zstandard"')
Lz4 = Unpacker('lz4', ('lz4.frame',), '"pip install lz4"')


# ---------------------------------------------------------------------------------------------
# metadata.yaml: a small reader and writer for the part of YAML that rosbag2 uses
# ---------------------------------------------------------------------------------------------

_KEY_RE = re.compile(r'^("(?:\\.|[^"\\])*"|[^\s\'"#\-][^:#]*|-[^\s:][^:]*):(?:\s+(.*))?$')
_ESCAPES = {'n': '\n', 't': '\t', 'r': '\r', '0': '\0', '"': '"', '\\': '\\', '/': '/', ' ': ' '}


class MiniYaml:
    """Tolerant: a damaged file gives the part that can still be read."""

    def __init__(self, text):
        self.lines = text.splitlines()
        self.i = 0

    def parse(self):
        return self._block() if self._peek() else None

    def _peek(self):
        while self.i < len(self.lines):
            line = self.lines[self.i]
            content = line.strip()
            if content and not content.startswith('#') and content != '---':
                return len(line) - len(line.lstrip(' ')), content
            self.i += 1
        return None

    def _block(self):
        indent, content = self._peek()
        return self._sequence(indent) if content == '-' or content.startswith('- ') else self._mapping(indent)

    def _sequence(self, indent):
        out = []
        while True:
            at = self._peek()
            if not at or at[0] != indent or not (at[1] == '-' or at[1].startswith('- ')):
                return out
            rest = at[1][1:].lstrip()
            if not rest:
                self.i += 1
                below = self._peek()
                out.append(self._block() if below and below[0] > indent else None)
            elif _KEY_RE.match(rest) or rest.startswith('- '):
                self.lines[self.i] = ' ' * (indent + len(at[1]) - len(rest)) + rest
                out.append(self._block())
            else:
                self.i += 1
                out.append(self._scalar(rest))

    def _mapping(self, indent):
        out = {}
        while True:
            at = self._peek()
            m = at and at[0] == indent and _KEY_RE.match(at[1])
            if not m:
                if at and at[0] >= indent and not at[1].startswith('- '):  # unreadable line: skip it
                    self.i += 1
                    continue
                return out
            key, rest = self._scalar(m.group(1)), (m.group(2) or '').strip()
            self.i += 1
            if rest[:1] in ('|', '>'):
                out[key] = self._literal(indent, rest)
            elif rest and not rest.startswith('#'):
                out[key] = self._scalar(rest)
            else:
                below = self._peek()
                nested = below and (below[0] > indent or (below[0] == indent and below[1].startswith('- ')))
                out[key] = self._block() if nested else None

    def _literal(self, indent, style):
        lines = []
        while self.i < len(self.lines):
            line = self.lines[self.i]
            if line.strip() and len(line) - len(line.lstrip(' ')) <= indent:
                break
            lines.append(line)
            self.i += 1
        cut = min((len(s) - len(s.lstrip(' ')) for s in lines if s.strip()), default=0)
        text = ('\n' if style[0] == '|' else ' ').join(s[cut:] for s in lines).rstrip('\n ')
        return text if '-' in style else text + '\n'

    def _scalar(self, text):
        if text[:1] in ('"', "'"):
            quote = text[0]
            body = r'"((?:\\.|[^"\\])*)"' if quote == '"' else r"'((?:''|[^'])*)'"
            m = re.match(body, text, re.S)
            while not m and self.i < len(self.lines):  # a quoted text may continue on the next line
                text += ' ' + self.lines[self.i].strip()
                self.i += 1
                m = re.match(body, text, re.S)
            inner = m.group(1) if m else text[1:]
            if quote == "'":
                return inner.replace("''", "'")
            return re.sub(r'\\(x[0-9a-fA-F]{2}|u[0-9a-fA-F]{4}|.)', lambda e: _ESCAPES.get(e.group(1)) if e.group(1) in _ESCAPES
                          else chr(int(e.group(1)[1:], 16)) if len(e.group(1)) > 1 else e.group(1), inner, flags=re.S)
        text = re.sub(r'\s+#.*$', '', text)
        if text in ('~', 'null', ''):
            return None
        if text in ('{}', '[]'):
            return {} if text == '{}' else []
        if text in ('true', 'false'):
            return text == 'true'
        return int(text) if re.match(r'^-?\d+$', text) else text


def dump_yaml(value, indent=0):
    """Returns YAML lines."""
    pad = '  ' * indent
    if isinstance(value, dict) and value:
        lines = []
        for k, v in value.items():
            if isinstance(v, (dict, list)) and v:
                lines += [pad + k + ':'] + dump_yaml(v, indent + 1)
            else:
                lines.append(pad + k + ': ' + dump_yaml(v)[0])
        return lines
    if isinstance(value, list) and value:
        lines = []
        for v in value:
            inner = dump_yaml(v, indent + 1)
            lines += [pad + '- ' + inner[0].lstrip()] + inner[1:]
        return lines
    if isinstance(value, bool):
        return [pad + ('true' if value else 'false')]
    if value is None or isinstance(value, int):
        return [pad + ('~' if value is None else str(value))]
    if isinstance(value, str) and re.match(r'^[A-Za-z_/][\w/.\-]*$', value) and value not in ('true', 'false', 'null', 'yes', 'no', 'on', 'off'):
        return [pad + value]
    return [pad + (json.dumps(value, ensure_ascii=False) if isinstance(value, str) else '{}' if isinstance(value, dict) else '[]')]


def read_metadata(text):
    """Returns the bag information as a dict, or {} when nothing useful is left in the text."""
    try:
        data = MiniYaml(text).parse()
    except (RecursionError, ValueError):
        return {}
    if isinstance(data, dict):
        data = data.get('rosbag2_bagfile_information', data)
    return data if isinstance(data, dict) and ('topics_with_message_count' in data or 'relative_file_paths' in data) else {}


def metadata_topics(meta):
    """[(name, type, format, qos text, hash, message count)] from a metadata dict, skipping damaged entries."""
    out = []
    entries = meta.get('topics_with_message_count')
    for entry in entries if isinstance(entries, list) else []:
        t = entry.get('topic_metadata') if isinstance(entry, dict) else None
        if not isinstance(t, dict) or not isinstance(t.get('name'), str) or not isinstance(t.get('type'), str):
            continue
        qos = t.get('offered_qos_profiles') or ''
        if isinstance(qos, list):
            qos = '\n'.join(dump_yaml(qos))
        count = entry.get('message_count')
        out.append((t['name'], t['type'], t.get('serialization_format') or 'cdr', str(qos), t.get('type_description_hash') or '',
                    count if isinstance(count, int) else None))
    return out


# ---------------------------------------------------------------------------------------------
# Reading a bag
# ---------------------------------------------------------------------------------------------

SQLITE_MAGIC = b'SQLite format 3\0'


def natural_key(path):
    return [int(p) if p.isdigit() else p.lower() for p in re.split(r'(\d+)', Path(path).name)]


class Topic:
    def __init__(self, name, type_name, fmt='cdr', qos='', type_hash=''):
        self.name, self.type, self.format, self.qos, self.hash = name, type_name, fmt, qos, type_hash
        self.count = 0
        self.start = self.end = None
        self.parts = []  # (DbFile, topic id in that file, first message id, last message id, count)

    @property
    def key(self):
        return self.name, self.type

    def add(self, file, topic_id, first, last, count, start, end):
        self.parts.append((file, topic_id, first, last, count))
        if count:
            self.count += count
            self.start = start if self.start is None else min(self.start, start)
            self.end = end if self.end is None else max(self.end, end)

    @property
    def rate(self):
        return (self.count - 1) * NS / (self.end - self.start) if self.count > 1 and self.end > self.start else None


class Garbage(sqlite3.DatabaseError):
    """SQLite reads the file without complaint, but the content makes no sense."""


class DbFile:
    """One .db3 file, opened read-only. Anything that would write is done on a copy."""
    storage = 'sqlite3'
    left_out = ()  # topics that are not ROS 2 data: (name, encoding)
    left_out_counts = {}  # and how many messages they have: {name: count}
    version = 0    # of the metadata, if the recording itself names it
    remarks = ()   # those of the notes that say nothing about the state of the file

    def __init__(self, path, workspace):
        self.path = Path(path)
        self.workspace = workspace
        self.notes = []
        self.schema = 0
        self.distro = ''
        self.topics = {}       # id -> (name, type, format, qos, hash)
        self.stats = {}        # id -> (first message id, last message id, count, start, end)
        self.definitions = []  # (type, encoding, text, hash)
        self.metadata_text = ''
        self.compressed = self.path.suffix in ('.zstd', '.zst')
        self.packed_messages = False
        self.damage = ''       # why the file cannot be trusted as it is
        self.salvaged = None   # numbers of the recovery, once repaired
        self.renamed = []      # topics whose name or type had to be worked out
        self.cut = 0           # bytes that are missing at the end
        self.conn = None
        self.open_path = self._prepare()
        self._load()

    def _load(self):
        """Opens the file and reads everything but the messages. Damage is noted, not raised."""
        with open(self.open_path, 'rb') as f:
            head = f.read(100)
        if not head:
            self.damage = 'the file is empty'
            return
        if head[:16] != SQLITE_MAGIC:
            self.damage = 'the start of the file is damaged'
            return
        size = {1: 65536}.get(int.from_bytes(head[16:18], 'big'), int.from_bytes(head[16:18], 'big')) * int.from_bytes(head[28:32], 'big')
        actual = self.open_path.stat().st_size
        if head[24:28] == head[92:96] and actual < size and (self.open_path == self.path or self.compressed):
            self.cut = size - actual
            self.damage = 'the file is cut off: %s of %s are there' % (human_size(actual), human_size(size))
        try:
            self._connect()
            self._read_tables()
            self._check_size()
        except Garbage as e:
            self.damage = self.damage or str(e)
            self.topics, self.stats, self.definitions, self.metadata_text, self.distro = {}, {}, [], '', ''
        except sqlite3.DatabaseError as e:
            self.damage = self.damage or 'SQLite says "%s"' % e
        orphans = [i for i in self.stats if i not in self.topics]
        if orphans and not self.damage:
            self.damage = '%s without a name in the topic table' % plural(len(orphans), 'topic')

    def _check_size(self):
        page_size = self.conn.execute('PRAGMA page_size').fetchone()[0]
        expected = self.conn.execute('PRAGMA page_count').fetchone()[0] * page_size
        actual = self.open_path.stat().st_size
        if self.open_path != self.path and not self.compressed and not self.salvaged:
            return  # with a -wal file the sizes differ by design
        if actual >= expected + page_size:
            self.damage = '%s at the end were never saved completely' % human_size(actual - expected)

    def repair(self, workspace):
        """Replaces the open file by a repaired copy. The original stays as it is."""
        self.close()
        if not self.open_path.stat().st_size and not Path(str(self.open_path) + '-wal').exists():
            raise BagError('%s is empty (0 bytes). There is nothing to recover.' % self.path)
        target = workspace.file(re.sub(r'\.zstd?$', '', self.path.name), self.open_path.stat().st_size)
        self.salvaged = dict(salvage(self.open_path, target), cut_bytes=self.cut)
        damage, self.open_path = self.damage, target
        self.topics, self.stats, self.definitions = {}, {}, []
        self._load()
        self.damage = damage or 'some messages could not be read'
        self.metadata_text = self.metadata_text or self.salvaged['metadata_text']

    def name_topics(self, found):
        """Adds topics to a repaired file. found: {id: (name, type, format, qos, hash)}"""
        columns = [c for c in self._columns('topics')]
        for tid, info in found.items():
            self.conn.execute('INSERT INTO topics(%s) VALUES(%s)' % (','.join(columns), ','.join('?' * len(columns))), (tid,) + info[:len(columns) - 1])
            self.topics[tid] = info[:5]

    def _prepare(self):
        side_files = [p for p in (Path(str(self.path) + s) for s in ('-wal', '-journal')) if p.exists() and p.stat().st_size]
        if self.compressed:
            target = self.workspace.file(self.path.stem, self.path.stat().st_size * 6)
            problem = Zstd.decompress_file(self.path, target)
            if problem:
                self.notes.append('Only the first part of %s could be unpacked (%s).' % (self.path.name, problem))
            return target
        if side_files:
            target = self.workspace.file(self.path.name, sum(p.stat().st_size for p in [self.path] + side_files))
            for p in [self.path] + side_files:
                shutil.copyfile(p, target.parent / p.name)
            self.notes.append('The recorder did not close this file. Data still waiting in %s was included.'
                              % ' and '.join(p.name for p in side_files))
            return target
        return self.path

    def _connect(self):
        if self.open_path == self.path:
            uri = self.path.resolve().as_uri() + '?mode=ro&immutable=1'
        else:
            uri = self.open_path.resolve().as_uri()  # a temporary copy, which SQLite may change
        self.conn = sqlite3.connect(uri, uri=True, isolation_level=None, check_same_thread=False)
        self.conn.text_factory = lambda b: b.decode('utf-8', 'replace')

    def _columns(self, name):
        return [r[1] for r in self.conn.execute('PRAGMA table_info(%s)' % name)]

    def _read_tables(self):
        run = self.conn.execute
        tables = {r[0] for r in run("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {'topics', 'messages'} <= tables:
            if not tables or tables & {'topics', 'messages', 'schema'}:
                raise sqlite3.DatabaseError('tables are missing')
            raise BagError('%s is an SQLite file, but not a ROS 2 bag (it has no topics and messages tables).' % self.path)
        have = self._columns('topics')
        columns = [c if c in have else "''" for c in ('serialization_format', 'offered_qos_profiles', 'type_description_hash')]
        for tid, name, type_name, fmt, qos, type_hash in run('SELECT id,name,type,%s FROM topics ORDER BY id' % ','.join(columns)):
            self.topics[tid] = (name, type_name, fmt or 'cdr', qos, type_hash)
        self.schema = 2 if 'offered_qos_profiles' in have else 1
        if 'schema' in tables:
            row = run('SELECT schema_version,ros_distro FROM schema').fetchone()
            self.schema, self.distro = row or (3, '')
        if 'message_definitions' in tables:
            self.definitions = run('SELECT topic_type,encoding,encoded_message_definition,type_description_hash '
                                   'FROM message_definitions ORDER BY id').fetchall()
        if 'metadata' in tables:
            row = run('SELECT metadata FROM metadata ORDER BY id DESC LIMIT 1').fetchone()
            self.metadata_text = row[0] if row else ''
        self._read_stats()
        texts = [v for t in self.topics.values() for v in t] + [v for d in self.definitions for v in d] + [self.distro, self.metadata_text]
        numbers = [self.schema, *self.topics, *self.stats] + [v for s in self.stats.values() for v in s]
        if not all(isinstance(v, str) for v in texts) or not all(isinstance(v, int) for v in numbers):
            raise Garbage('some values are garbage')
        if any(s[3] < 0 or s[4] > LAST_TIME for s in self.stats.values()):
            raise Garbage('some time stamps are garbage')
        first = run('SELECT data FROM messages LIMIT 1').fetchone()
        self.packed_messages = bool(first) and isinstance(first[0], bytes) and first[0][:4] == ZSTD_MAGIC

    def _read_stats(self):
        self.stats = {}
        for tid, *rest in self.conn.execute('SELECT topic_id,min(id),max(id),count(*),min(timestamp),max(timestamp) '
                                            'FROM messages NOT INDEXED GROUP BY topic_id'):
            self.stats[tid] = tuple(rest)

    @property
    def unsaved(self):
        """Did the recorder leave this file in a state that a clean copy would improve, although it can be read?"""
        return bool(self.notes)

    def verify(self):
        """Reads every message once. Returns False if that is not possible."""
        progress = Progress('Checking', sum(s[2] for s in self.stats.values()))
        try:
            for n, _ in enumerate(self.conn.execute('SELECT data FROM messages NOT INDEXED')):
                progress.update(n)
        except sqlite3.DatabaseError as e:
            self.damage = 'SQLite says "%s"' % e
        finally:
            progress.close()
        return not self.damage

    def samples(self, topic_id, limit=24):
        """Messages from the start and from all over the recording: [(time, data)]"""
        if topic_id not in self.stats:
            return []
        first, last, count = self.stats[topic_id][:3]
        rows, room = {}, 64_000_000  # large messages: fewer samples
        sql = 'SELECT id,timestamp,data FROM messages WHERE id>=? AND id<=? AND topic_id=? ORDER BY id LIMIT ?'
        starts = [(first, limit // 2)] + [(first + (last - first) * k // (limit // 2), 1) for k in range(1, limit // 2 + 1)]
        for begin, n in starts if count > limit // 2 else starts[:1]:
            for row in self.conn.execute(sql, (begin, last, topic_id, n)):
                if room > 0 and row[0] not in rows:
                    rows[row[0]] = row[1:]
                    room -= len(row[2])
        return [(ts, unpack(data)) for _, (ts, data) in sorted(rows.items())]

    def messages(self, topic_ids, start, end):
        """Yields (time, id, topic id, data) in time order. Does not rely on the index in the file."""
        ids = ','.join(str(int(i)) for i in topic_ids)
        self.conn.execute('DROP TABLE IF EXISTS temp.play_order')
        self.conn.execute('CREATE TEMP TABLE play_order AS SELECT id AS message FROM main.messages NOT INDEXED '
                          'WHERE topic_id IN (%s) AND timestamp BETWEEN ? AND ? ORDER BY timestamp,id' % ids, (start, end))
        for row in self.conn.execute('SELECT m.timestamp,m.id,m.topic_id,m.data FROM temp.play_order o CROSS JOIN main.messages m '
                                     'ON m.id=o.message ORDER BY o.rowid'):
            yield row

    def write_clean(self, target, bag):
        """Writes the file, with all repairs, in a form that ROS 2 can open."""
        self.close()
        shutil.copyfile(self.open_path, target)
        for ending in ('-wal', '-journal'):
            side = Path(str(self.open_path) + ending)
            if side.exists() and side.stat().st_size and not self.salvaged:
                shutil.copyfile(side, str(target) + ending)
        db = sqlite3.connect(str(target), isolation_level=None)
        db.execute('PRAGMA journal_mode=DELETE').fetchone()
        db.close()
        self._connect()

    def close(self):
        if self.conn:
            self.conn.close()
            self.conn = None


def unpack(data):
    """Undoes rosbag2's per message compression."""
    if isinstance(data, bytes) and data[:4] == ZSTD_MAGIC:
        try:
            return Zstd.decompress(data)
        except BagError:
            raise
        except Exception:  # damaged frame: the decoder will report the message
            return data
    return data if isinstance(data, bytes) else str(data).encode()


# ---------------------------------------------------------------------------------------------
# Reading .mcap files
# ---------------------------------------------------------------------------------------------
# An .mcap file is a row of records: a number for the kind, the length, the content. rosbag2 collects its
# messages in chunks of about 0.8 MB, which may be compressed, and writes a summary with an index at the end.
# File format: https://mcap.dev/spec

MCAP_MAGIC = b'\x89MCAP0\r\n'
(M_HEADER, M_FOOTER, M_SCHEMA, M_CHANNEL, M_MESSAGE, M_CHUNK, M_MESSAGE_INDEX, M_CHUNK_INDEX, M_ATTACHMENT, M_ATTACHMENT_INDEX,
 M_STATISTICS, M_METADATA, M_METADATA_INDEX, M_SUMMARY_OFFSET, M_DATA_END) = range(1, 16)
MCAP_EXACT = {M_FOOTER: 20, M_SUMMARY_OFFSET: 17, M_DATA_END: 4}  # the size of records that never change
MCAP_LEAST = {M_MESSAGE: 22, M_CHUNK_INDEX: 64, M_ATTACHMENT_INDEX: 48, M_STATISTICS: 46, M_METADATA_INDEX: 20}
MCAP_START = re.compile(rb'[\x01-\x0f][\s\S]{5}\0\0\0')  # the start of a record that is smaller than 1 TB
UNPACKERS = {'zstd': Zstd, 'lz4': Lz4}
UNPACKED_BYTES = 64_000_000  # this much of the compressed chunks stays unpacked in memory


def u64(buf, at):
    return int.from_bytes(buf[at:at + 8], 'little')


def mcap_text(buf, at, stop):
    """Reads a text: (text, position behind it)"""
    end = at + 4 + int.from_bytes(buf[at:at + 4], 'little')
    if end > stop:
        raise ValueError('a text is longer than its record')
    return bytes(buf[at + 4:end]).decode('utf-8'), end


class Chunk:
    """A part of the file with messages, and what is known about it."""

    def __init__(self, buf, pos, stop, cut=False):
        if stop - pos < 49:
            raise ValueError('a chunk is too short')
        self.pos, self.stop = pos, stop
        self.start, self.end, self.raw, self.crc = struct.unpack_from('<QQQI', buf, pos + 9)
        self.how, at = mcap_text(buf, pos + 37, stop)
        self.data, self.size = at + 8, u64(buf, at)
        if self.data + self.size > stop:
            if not cut:
                raise ValueError('a chunk is longer than its record')
            self.size = max(0, stop - self.data)
        self.broken = cut  # not everything in it can be read
        self.checked = not self.crc  # its checksum is right, or it has none


Channel = collections.namedtuple('Channel', 'name schema encoding metadata raw')


class McapReader:
    """The records of one .mcap file. A message is found by the number of its chunk (-1: outside of chunks) and its offset there."""

    def __init__(self, path, unpacked=None):
        import mmap
        with open(path, 'rb') as file:  # the map stays when the file is closed
            self.size = os.fstat(file.fileno()).st_size
            self.map = mmap.mmap(file.fileno(), 0, access=mmap.ACCESS_READ) if self.size else b''
        self.begins = self.map[:8] == MCAP_MAGIC
        self.closed = False    # there is a sound summary at the end
        self.finished = False  # the recorder wrote everything it had
        self.schemas = {}      # id -> (name, encoding, text, record)
        self.channels = {}     # id -> Channel
        self.metadata = ''     # what rosbag2 wrote about the bag, the newest one
        self.expected = None   # number of messages according to the statistics
        self.chunks = []
        self.others = []       # (kind, position, end) of attachments and of metadata that is not from rosbag2
        self.unpacked = collections.OrderedDict() if unpacked is None else unpacked  # (reader, chunk number) -> data, shared by the files of a bag

    def close(self):
        self._forget()
        if self.size:
            self.map.close()

    def _forget(self):
        for key in [k for k in self.unpacked if k[0] == id(self)]:
            del self.unpacked[key]

    def _checksum(self, start, end):
        with memoryview(self.map) as whole, whole[start:end] as part:
            return zlib.crc32(part)

    # Records

    def _end(self, buf, pos, end, inside, strict=False):
        """The end of the record at pos, or 0 if there is no sound one. strict: for a place that may not be the start of a record at all."""
        if pos + 9 > end:
            return 0
        kind, size = buf[pos], u64(buf, pos + 1)
        at, stop = pos + 9, pos + 9 + size
        if stop > end or not kind or strict and kind > M_DATA_END or inside and kind not in (M_SCHEMA, M_CHANNEL, M_MESSAGE):
            return 0
        if size != MCAP_EXACT.get(kind, size) or size < MCAP_LEAST.get(kind, 0):
            return 0
        if kind == M_MESSAGE:
            if strict and (not u64(buf, at + 6) < LAST_TIME or self.channels and int.from_bytes(buf[at:at + 2], 'little') not in self.channels):
                return 0
            return stop
        try:
            if kind == M_CHUNK:
                if strict and Chunk(buf, pos, stop).how not in ('', *UNPACKERS):
                    return 0
                Chunk(buf, pos, stop)
            elif kind == M_MESSAGE_INDEX:
                length = int.from_bytes(buf[at + 2:at + 6], 'little')
                if size < 6 or length % 16 or 6 + length > size:
                    return 0
            elif kind in (M_HEADER, M_SCHEMA, M_CHANNEL, M_METADATA, M_ATTACHMENT):
                self._parse(buf, kind, pos, stop)
        except (ValueError, struct.error):
            return 0
        return stop

    @staticmethod
    def _parse(buf, kind, pos, stop):
        """The content of a record as a tuple. Raises ValueError if it makes no sense."""
        at = pos + 9
        if kind == M_HEADER:
            profile, at = mcap_text(buf, at, stop)
            return profile, mcap_text(buf, at, stop)[0]
        if kind == M_SCHEMA:
            name, more = mcap_text(buf, at + 2, stop)
            encoding, more = mcap_text(buf, more, stop)
            end = more + 4 + int.from_bytes(buf[more:more + 4], 'little')
            if end > stop:
                raise ValueError('a definition is longer than its record')
            text = bytes(buf[more + 4:end])  # Protobuf and others have definitions that are not text
            return int.from_bytes(buf[at:at + 2], 'little'), (name, encoding, text.decode('utf-8') if encoding[:4] == 'ros2' else text, bytes(buf[pos:stop]))
        if kind == M_CHANNEL:
            name, more = mcap_text(buf, at + 4, stop)
            encoding, more = mcap_text(buf, more, stop)
            number, schema = struct.unpack_from('<HH', buf, at)
            return number, Channel(name, schema, encoding, McapReader._pairs(buf, more, stop), bytes(buf[pos:stop]))
        if kind == M_METADATA:
            name, more = mcap_text(buf, at, stop)
            return name, McapReader._pairs(buf, more, stop)
        if kind == M_ATTACHMENT:
            name, more = mcap_text(buf, at + 16, stop)
            media, more = mcap_text(buf, more, stop)
            size = u64(buf, more)
            if more + 8 + size + 4 > stop:
                raise ValueError('an attachment is longer than its record')
            return struct.unpack_from('<QQ', buf, at) + (size, name, media)
        raise ValueError('unexpected record')

    @staticmethod
    def _pairs(buf, at, stop):
        end = at + 4 + int.from_bytes(buf[at:at + 4], 'little')
        if end > stop:
            raise ValueError('a table is longer than its record')
        pairs, at = {}, at + 4
        while at < end:
            key, at = mcap_text(buf, at, end)
            pairs[key], at = mcap_text(buf, at, end)
        return pairs

    def _records(self, buf, pos, end, inside, lost):
        """Yields (kind, position, end) of the records. Garbage between them is skipped and counted, and so is a record that is cut off."""
        while pos < end:
            stop = self._end(buf, pos, end, inside)
            if stop:
                yield buf[pos], pos, stop
                pos = stop
                continue
            following, what = None, 'skipped_bytes'
            if not inside and buf[pos] == M_CHUNK:  # the file may end within a chunk, or its length is garbage
                with contextlib.suppress(ValueError):
                    chunk = Chunk(buf, pos, end, cut=True)
                    if not chunk.how and self._end(buf, chunk.data, end, True, strict=True):
                        following, what = chunk.data, 'cut_bytes'  # its records can be read as if there were no chunk
                    elif chunk.how in UNPACKERS and self._resume(buf, pos + 1, end, inside) == end:
                        yield M_CHUNK, pos, end
                        following, what = end, 'cut_bytes'
            following = following or self._resume(buf, pos + 1, end, inside)
            if following == end and not inside and (end - pos < 9 or 0 < buf[pos] <= M_DATA_END and pos + 9 + u64(buf, pos + 1) > end):
                what = 'cut_bytes'
            lost[what] += following - pos
            pos = following

    def _resume(self, buf, pos, end, inside):
        """The next place where two sound records follow each other, or where one ends exactly at the end."""
        while True:
            found = MCAP_START.search(buf, pos, end)
            if not found:
                return end
            stop = self._end(buf, found.start(), end, inside, strict=True)
            if stop and (stop == end or self._end(buf, stop, end, inside, strict=True)):
                return found.start()
            pos = found.start() + 1

    def _note(self, buf, kind, pos, stop):
        """Remembers what a record says, unless it is a message or an index."""
        if kind == M_SCHEMA:
            number, schema = self._parse(buf, kind, pos, stop)
            self.schemas.setdefault(number, schema)
        elif kind == M_CHANNEL:
            number, channel = self._parse(buf, kind, pos, stop)
            self.channels.setdefault(number, channel)
        elif kind == M_STATISTICS:
            self.expected = u64(buf, pos + 9)
        elif kind == M_METADATA and self._parse(buf, kind, pos, stop)[0] == 'rosbag2':
            self.metadata = self._parse(buf, kind, pos, stop)[1].get('serialized_metadata') or self.metadata
        elif kind in (M_METADATA, M_ATTACHMENT):
            self.others.append((kind, pos, stop))

    # The way with the index

    def summary(self):
        """Reads the end of the file. Returns the position and the message indexes of every chunk, or None if there is no sound end."""
        end = self.size - 37
        if end < 8 or self.map[-8:] != MCAP_MAGIC or self._end(self.map, end, self.size - 8, False) != self.size - 8 or self.map[end] != M_FOOTER:
            return None
        begin, _, crc = struct.unpack_from('<QQI', self.map, end + 9)
        if not begin:
            self.closed = True
            return []
        if not 8 <= begin <= end or crc and zlib.crc32(self.map[begin:self.size - 12]) != crc:
            return None
        lost, found, elsewhere = collections.Counter(), [], []
        for kind, pos, stop in self._records(self.map, begin, end, False, lost):
            if kind == M_CHUNK_INDEX:
                where, length, size = struct.unpack_from('<QQI', self.map, pos + 25)
                if pos + 45 + size > stop or size % 10:
                    return None
                found.append((where, length, [o for _, o in struct.iter_unpack('<HQ', self.map[pos + 45:pos + 45 + size])]))
            elif kind in (M_METADATA_INDEX, M_ATTACHMENT_INDEX):
                elsewhere.append((M_METADATA if kind == M_METADATA_INDEX else M_ATTACHMENT, *struct.unpack_from('<QQ', self.map, pos + 9)))
            else:
                self._note(self.map, kind, pos, stop)
        if lost:
            return None
        for kind, pos, length in elsewhere:
            if self._end(self.map, pos, end, False) != pos + length or self.map[pos] != kind:
                return None
            self._note(self.map, kind, pos, pos + length)
        self.closed = self.finished = True
        return sorted(found)

    def indexed(self, places):
        """Yields (channel, time, chunk number, offset) of every message, from the indexes. ValueError: they do not match the file."""
        self.chunks = []
        for where, length, offsets in places:
            if self._end(self.map, where, self.size, False) != where + length or self.map[where] != M_CHUNK:
                raise ValueError('a chunk is not where the index says')
            number = len(self.chunks)
            self.chunks.append(Chunk(self.map, where, where + length))
            rows = []
            for at in offsets:
                if not self._end(self.map, at, self.size, False) or self.map[at] != M_MESSAGE_INDEX:
                    raise ValueError('a message index is not where the index says')
                rows += self._index_rows(at)
            rows.sort()
            if not self._possible(rows, self.chunks[-1]):
                raise ValueError('a message index is garbage')
            for offset, ts, channel in rows:
                yield channel, ts, number, offset

    def described(self, number):
        """Are the name and the type of this channel known?"""
        channel = self.channels.get(number)
        return bool(channel) and (not channel.schema or channel.schema in self.schemas)

    def look_into(self, chunk):
        """Reads only the descriptions of channels in a chunk."""
        buf, base, end, _ = self._open(chunk)
        for kind, pos, stop in self._records(buf, base, end, True, collections.Counter()):
            if kind != M_MESSAGE:
                self._note(buf, kind, pos, stop)

    def _index_rows(self, pos):
        channel, size = struct.unpack_from('<HI', self.map, pos + 9)
        return [(offset, ts, channel) for ts, offset in struct.iter_unpack('<QQ', self.map[pos + 15:pos + 15 + size])]

    @staticmethod
    def _possible(rows, chunk):
        return all(ts < LAST_TIME and offset < min(chunk.raw, 1 << 62) for offset, ts, _ in rows)

    # The way without it

    def scan(self, careful, lost, progress=None):
        """Yields the same as indexed(), reading the file from its start. lost: a counter for everything that makes no sense.

        careful=True looks at every record. Otherwise the message index behind a chunk is trusted.
        """
        self.chunks, self.others = [], []
        self._forget()
        unsure = 0  # messages without a checksum of their own
        end = self.size - 8 if self.map[-8:] == MCAP_MAGIC else self.size
        for kind, pos, stop in self._records(self.map, 8 if self.begins else 0, end, False, lost):
            if progress:
                progress.update(pos >> 20)
            if kind == M_CHUNK:
                number = len(self.chunks)
                chunk = Chunk(self.map, pos, stop, cut=self._end(self.map, pos, stop, False) != stop)
                self.chunks.append(chunk)
                index = self._index_behind(stop, end)
                if careful or not index or not self._possible(index, chunk) or not all(self.described(channel) for _, _, channel in index):
                    broken = lost['broken_chunks']
                    rows = self._compare(chunk, self._rows_inside(chunk, lost), index, lost)  # the names of the topics are only in there
                    lost['uncounted'] += bool(chunk.how) and not index and lost['broken_chunks'] > broken
                else:
                    rows = [(channel, ts, offset) for offset, ts, channel in index]
                unsure += 0 if chunk.crc else len(rows)
                for channel, ts, offset in rows:
                    yield channel, ts, number, offset
            elif kind == M_MESSAGE:
                unsure += 1
                ts = u64(self.map, pos + 15)
                if ts < LAST_TIME:
                    yield int.from_bytes(self.map[pos + 9:pos + 11], 'little'), ts, -1, pos
                else:
                    lost['damaged_rows'] += 1
                    lost['missing'] += 1
            elif kind == M_DATA_END:
                self.finished = True
                crc = int.from_bytes(self.map[pos + 9:pos + 13], 'little')
                if careful and crc and unsure and not any(lost.values()) and self._checksum(0, pos) != crc:
                    lost['doubtful'] += unsure
            elif kind != M_MESSAGE_INDEX:
                self._note(self.map, kind, pos, stop)

    def _index_behind(self, pos, end):
        """The indexes that follow a chunk: [(offset, time, channel)] in the order of the messages"""
        rows = []
        while self._end(self.map, pos, end, False) and self.map[pos] == M_MESSAGE_INDEX:
            rows += self._index_rows(pos)
            pos = self._end(self.map, pos, end, False)
        return sorted(rows)

    def _rows_inside(self, chunk, lost):
        """The messages that can be found in a chunk: [(channel, time, offset)]"""
        rows = []
        buf, base, end, problem = self._open(chunk)
        skipped = lost['skipped_bytes']
        for kind, pos, stop in self._records(buf, base, end, True, lost):
            if kind == M_MESSAGE:
                rows.append((int.from_bytes(buf[pos + 9:pos + 11], 'little'), u64(buf, pos + 15), pos - base))
            else:
                self._note(buf, kind, pos, stop)
        if problem or chunk.broken or skipped != lost['skipped_bytes']:
            if chunk.how and problem and not chunk.broken:  # what was unpacked before the error showed may be wrong already
                lost['doubtful'] += len(rows)
            chunk.broken = True
            lost['broken_chunks'] += 1
        elif chunk.crc and zlib.crc32(buf[base:end]) != chunk.crc:
            chunk.broken = True
            lost['doubtful'] += len(rows)
        return rows

    @staticmethod
    def _compare(chunk, rows, index, lost):
        """Leaves out the messages that contradict what the chunk and its index say. Without checksums this may be the only trace of damage."""
        times, listed = [ts for _, ts, _ in index], {offset: (channel, ts) for offset, ts, channel in index}
        sure = bool(times) and (min(times), max(times)) == (chunk.start, chunk.end)  # two places in the file agree
        limits = sure or sum(chunk.start <= ts <= chunk.end for _, ts, _ in rows) > len(rows) / 2
        kept, doubtful = [], 0
        for channel, ts, offset in rows:
            said = listed.get(offset)
            if ts < LAST_TIME and (chunk.start <= ts <= chunk.end or not limits) and not (sure and said and said != (channel, ts)):
                kept.append((channel, ts, offset))
                doubtful += bool(index) and said != (channel, ts)
        lost['damaged_rows'] += len(rows) - len(kept)
        lost['missing'] += max(len(rows), len(index)) - len(kept)
        lost['doubtful'] += 0 if chunk.broken else doubtful
        chunk.broken = chunk.broken or len(kept) < len(rows)
        return kept

    def _open(self, chunk):
        """(buffer, start of the records in it, their end, None or what is wrong)"""
        if not chunk.how:
            return self.map, chunk.data, chunk.data + chunk.size, None if chunk.size == chunk.raw else 'its size is wrong'
        if chunk.how not in UNPACKERS:
            raise BagError('The messages are compressed with "%s", which this tool does not know.' % chunk.how)
        data, problem = UNPACKERS[chunk.how].partly(self.map[chunk.data:chunk.data + chunk.size])
        return data, 0, len(data), problem or (None if len(data) == chunk.raw else 'its size is wrong')

    # Messages

    def _place(self, number, offset):
        """(buffer, start of the record, end of the record) of a message"""
        if number < 0:
            buf, at, end = self.map, offset, self.size
        elif not self.chunks[number].how:
            chunk = self.chunks[number]
            if not chunk.checked and not chunk.broken:
                if self._checksum(chunk.data, chunk.data + chunk.size) != chunk.crc:
                    raise ValueError('its checksum is wrong')
                chunk.checked = True
            buf, at, end = self.map, chunk.data + offset, chunk.data + chunk.size
        else:
            key, chunk = (id(self), number), self.chunks[number]
            if key not in self.unpacked:
                data, _, _, problem = self._open(chunk)
                if not chunk.broken and (problem or chunk.crc and zlib.crc32(data) != chunk.crc):
                    raise ValueError(problem or 'its checksum is wrong')
                self.unpacked[key] = data
                while len(self.unpacked) > 1 and sum(map(len, self.unpacked.values())) > UNPACKED_BYTES:
                    self.unpacked.popitem(last=False)
            self.unpacked.move_to_end(key)
            buf, at = self.unpacked[key], offset
            end = len(buf)
        stop = at + 9 + u64(buf, at + 1)
        if at + 31 > end or buf[at] != M_MESSAGE or not at + 31 <= stop <= end:
            raise ValueError('there is no message')
        return buf, at, stop

    def message(self, number, offset, ts):
        """The data of a message. An error means that the file is damaged."""
        buf, at, stop = self._place(number, offset)
        if u64(buf, at + 15) != ts:
            raise ValueError('this is another message')
        return bytes(buf[at + 31:stop])

    def record(self, number, offset):
        buf, at, stop = self._place(number, offset)
        return bytes(buf[at:stop])


def not_ros(topics, where=''):
    """Says which topics are missing because they are not ROS 2 data: [(name, encoding)]"""
    return '%s%s %s not ROS 2 data and left out: %s' % (plural(len(topics), 'topic'), where and ' in ' + where, 'is' if len(topics) == 1 else 'are', ', '.join('%s (%s)' % t for t in topics))


class McapFile(DbFile):
    """One .mcap file. It looks like a .db3 file to the rest of the program: an index in a temporary database lists the
    messages, and their data is read from the .mcap file when a query asks for it."""
    storage = 'mcap'
    reader = None
    error = None  # what went wrong while a query read a message

    def _load(self):
        if self.reader:
            self.reader.close()
        reader = self.reader = McapReader(self.open_path, self.workspace.unpacked)
        places = reader.summary() if reader.begins else None
        count, wrong_index = reader.expected, False
        if places is not None and count is not None and (not count or places and all(offsets for _, _, offsets in places)):
            try:
                if self._fill(reader.indexed(places)) == count:
                    return self._look_over()
            except (ValueError, struct.error):
                wrong_index = True
        lost = collections.Counter()
        progress = Progress('Reading', reader.size >> 20, 'MB')
        try:
            found = self._fill(reader.scan(False, lost, progress))
        finally:
            progress.close()
        if not reader.size:
            self.damage = 'the file is empty'
        elif not reader.begins:
            self.damage = 'the start of the file is damaged'
        elif not reader.finished and not reader.closed:
            self.damage = 'the end of the file is missing'
        elif not reader.closed or wrong_index:
            self.damage = 'its index is damaged'
        else:
            self.damage = self._describe(lost) or ('messages are missing' if (reader.expected or 0) > found else '')
        self._look_over()

    @staticmethod
    def _describe(lost):
        return ('parts of it cannot be read' if any(lost[k] for k in ('skipped_bytes', 'cut_bytes', 'damaged_rows', 'broken_chunks', 'missing')) else
                'its checksums or its index do not match the messages' if lost['doubtful'] else '')

    def _connect(self):
        """Makes an empty index with the tables of a .db3 file."""
        super().close()
        self.conn = sqlite3.connect('', isolation_level=None, check_same_thread=False)  # SQLite moves it to the disk if it gets large
        for sql in (
                'PRAGMA journal_mode=OFF', 'PRAGMA synchronous=OFF',
                'CREATE TABLE topics(id INTEGER PRIMARY KEY,name TEXT,type TEXT,serialization_format TEXT,offered_qos_profiles TEXT,type_description_hash TEXT)',
                'CREATE TABLE places(id INTEGER PRIMARY KEY,topic_id INTEGER,timestamp INTEGER,chunk INTEGER,offset INTEGER,channel INTEGER)',
                'CREATE VIEW messages AS SELECT id,topic_id,timestamp,mcap_message(chunk,offset,timestamp) AS data FROM places WHERE topic_id>0'):
            self.conn.execute(sql).fetchall()
        self.conn.create_function('mcap_message', 3, self._message)

    def _message(self, chunk, offset, ts):
        try:
            return self.reader.message(chunk, offset, ts)
        except BaseException as e:
            self.error = e
            raise

    @contextlib.contextmanager
    def _reading(self):
        """SQLite turns every error in _message() into one of its own. Here Ctrl-C and others become again what they were."""
        self.error = None
        try:
            yield
        except sqlite3.OperationalError as e:
            error, self.error = self.error, None
            if 'user-defined function' not in str(e) or isinstance(error, (ValueError, LookupError, ArithmeticError, struct.error)):
                raise  # damage
            raise error or KeyboardInterrupt from None  # no error: a signal came before _message() had begun

    def samples(self, topic_id, limit=24):
        with self._reading():
            return super().samples(topic_id, limit)

    def messages(self, topic_ids, start, end):
        with self._reading():
            yield from super().messages(topic_ids, start, end)

    def close(self):
        super().close()
        if self.reader:
            self.reader.close()

    def _fill(self, rows, complete=False):
        """Puts the messages into a new index. Returns their number. complete: every record in the file has been read for this."""
        self._connect()
        given = {}  # channel -> topic id

        def numbered():
            for n, (channel, ts, chunk, offset) in enumerate(rows, 1):
                topic = given.get(channel)
                if topic is None:
                    topic = given[channel] = self._topic_id(channel)
                yield n, topic, ts, chunk, offset, channel
        self.conn.execute('BEGIN')
        self.conn.executemany('INSERT INTO places VALUES(?,?,?,?,?,?)', numbered())
        opened = set()
        for channel in given if not complete else ():  # not every file repeats the descriptions of its channels at the end
            if not self.reader.described(channel):
                first = self.conn.execute('SELECT chunk FROM places WHERE channel=? ORDER BY id LIMIT 1', (channel,)).fetchone()[0]
                for number in range(first, -1, -1):
                    if number not in opened and not self.reader.described(channel):
                        opened.add(number)
                        self.reader.look_into(self.reader.chunks[number])
        for channel, topic in given.items():  # some channels are only described after their first message
            if self._topic_id(channel) != topic:
                self.conn.execute('UPDATE places SET topic_id=? WHERE channel=?', (self._topic_id(channel), channel))
        self.conn.execute('COMMIT')
        return self._count()

    def _count(self):
        return self.conn.execute('SELECT count(*) FROM places').fetchone()[0]

    def _type(self, channel):
        schema = self.reader.schemas.get(channel.schema)
        return schema[0] if schema and schema[0] else 'unknown_msgs/msg/Topic%d' % channel.schema

    def _topic_id(self, number):
        """Channels with the same name and type are one topic. Data that is not from ROS 2 gets a negative number, which hides it."""
        channel = self.reader.channels.get(number)
        if not channel:
            return number + 1
        if channel.encoding != 'cdr':
            return -1 - number
        same = (channel.name, self._type(channel))
        return 1 + min(n for n, c in self.reader.channels.items() if c.encoding == 'cdr' and (c.name, self._type(c)) == same)

    def _look_over(self):
        """Reads everything but the messages from the index and the records."""
        reader = self.reader
        self.topics, self.definitions = {}, []
        for number, c in sorted(reader.channels.items()):
            if self._topic_id(number) == number + 1:
                qos = c.metadata.get('offered_qos_profiles', '')
                self.topics[number + 1] = (c.name, self._type(c), 'cdr', qos if sound_qos(qos) else '', c.metadata.get('topic_type_hash', ''))
            if c.encoding == 'cdr' and c.schema in reader.schemas:
                name, encoding, text, _ = reader.schemas[c.schema]
                if isinstance(text, str):
                    self.definitions.append((name, encoding, text, c.metadata.get('topic_type_hash', '')))
        self.conn.execute('DELETE FROM topics')
        self.conn.executemany('INSERT INTO topics VALUES(?,?,?,?,?,?)', [(i,) + t for i, t in self.topics.items()])
        self._read_stats()
        self.left_out = list(dict.fromkeys((c.name, c.encoding or 'no known format') for c in reader.channels.values() if c.encoding != 'cdr'))
        self.left_out_counts = collections.Counter()
        for number, count in self.conn.execute('SELECT channel,count(*) FROM places WHERE topic_id<0 GROUP BY channel'):
            self.left_out_counts[reader.channels[number].name] += count
        meta = read_metadata(reader.metadata)
        self.metadata_text = reader.metadata
        self.distro = meta.get('ros_distro') if isinstance(meta.get('ros_distro'), str) else ''
        self.version = meta.get('version') if isinstance(meta.get('version'), int) else 0
        self.schema = 4 if any('topic_type_hash' in c.metadata for c in reader.channels.values()) else 3
        lost_names = [i for i in self.stats if i not in self.topics]
        if lost_names and not self.damage:
            self.damage = 'the name of %s is missing' % plural(len(lost_names), 'topic')
        try:
            with self._reading():
                first = self.conn.execute('SELECT data FROM messages ORDER BY id LIMIT 1').fetchone()
            self.packed_messages = bool(first) and first[0][:4] == ZSTD_MAGIC
        except sqlite3.OperationalError:
            self.damage = self.damage or 'some messages cannot be read'
        for chunk in {c.how: c for c in reader.chunks if c.how}.values():
            if chunk.how not in UNPACKERS:
                reader._open(chunk)  # says that this compression is unknown
            UNPACKERS[chunk.how].opener()  # says what to install
        self.notes = [n for n in self.notes if n not in self.remarks]
        attachments = sum(kind == M_ATTACHMENT for kind, _, _ in reader.others)
        self.remarks = []
        if self.left_out:
            self.remarks.append(not_ros(self.left_out, self.path.name))
        if attachments:
            self.remarks.append('%s has %s. This tool does not export attachments.' % (self.path.name, plural(attachments, 'attachment')))
        self.notes += self.remarks

    @property
    def unsaved(self):
        return any(n not in self.remarks for n in self.notes)

    def verify(self):
        lost = collections.Counter()
        second = McapReader(self.open_path)  # so that messages can still be read as before if everything is fine
        progress = Progress('Checking', second.size >> 20, 'MB')
        try:
            rows = second.scan(True, lost, progress)
            known = self.conn.execute('SELECT channel,timestamp,chunk,offset FROM places ORDER BY id')
            same = all(a == b for a, b in itertools.zip_longest(rows, known))
            self.damage = self._describe(lost) or ('' if same else 'its index does not match the messages')
        finally:
            progress.close()
            second.close()
        return not self.damage

    def repair(self, workspace):
        """Lists the messages that can be saved. This needs no copy of the file."""
        reader, lost = self.reader, collections.Counter()
        progress = Progress('Recovering', reader.size >> 20, 'MB')
        try:
            self._fill(reader.scan(True, lost, progress), complete=True)
        finally:
            progress.close()
        odd = list(odd_times(self.conn.execute('SELECT id,timestamp FROM places ORDER BY id')))
        for i in odd:
            chunk = self.conn.execute('SELECT chunk FROM places WHERE id=?', (i,)).fetchone()[0]
            if chunk >= 0:
                reader.chunks[chunk].broken = True
        self.conn.executemany('DELETE FROM places WHERE id=?', [(i,) for i in odd])
        count = self._count()
        expected = reader.expected if reader.expected is not None else read_metadata(reader.metadata).get('message_count')
        missing = max(0, expected - count) if isinstance(expected, int) and expected else lost['missing'] + len(odd)
        others = self.conn.execute('SELECT count(*) FROM places WHERE topic_id<0').fetchone()[0]
        self.salvaged = {'messages': count - others, 'others': others, 'missing': missing, 'cut_bytes': 0, 'damaged_rows': lost['damaged_rows'] + len(odd),
                         'broken_chunks': lost['broken_chunks'], 'uncounted': 0 if missing or expected else lost['uncounted'],
                         'skipped_bytes': lost['skipped_bytes'], 'doubtful': lost['doubtful'],
                         'unfinished': not reader.finished, 'metadata_text': reader.metadata}
        self.damage = self.damage or 'some messages could not be read'
        self._look_over()

    def write_clean(self, target, bag):
        if self.salvaged:
            info = make_metadata(bag.only(self), [re.sub(r'\.zstd?$', '', self.path.name)])
            write_mcap(target, self, '\n'.join(dump_yaml(info)) + '\n')
        else:
            shutil.copyfile(self.open_path, target)


def mcap_record(kind, content):
    return struct.pack('<BQ', kind, len(content)) + content


def packed_text(text):
    raw = text if isinstance(text, bytes) else text.encode('utf-8')
    return struct.pack('<I', len(raw)) + raw


def packed_pairs(pairs):
    return packed_text(b''.join(packed_text(k) + packed_text(v) for k, v in pairs.items()))


def write_mcap(path, file, metadata):
    """Writes the messages that the index of an McapFile lists, with new indexes. Sound chunks are copied as they are."""
    reader = file.reader
    schemas, channels = {n: s[3] for n, s in reader.schemas.items()}, {n: c.raw for n, c in reader.channels.items()}

    def add_schema(number, type_name):
        schemas[number] = mcap_record(M_SCHEMA, struct.pack('<H', number) + packed_text(type_name) + packed_text('ros2msg') + packed_text(''))

    def free():
        return next(n for n in range(1, 65536) if n not in schemas)
    without = [n for n, c in reader.channels.items() if not c.schema and c.encoding == 'cdr']
    for c in reader.channels.values():
        if c.schema and c.schema not in schemas:
            add_schema(c.schema, file._type(c))
    for n in without:  # ROS 2 needs a type for every topic
        number = free()
        add_schema(number, file._type(reader.channels[n]))
        channels[n] = channels[n][:11] + struct.pack('<H', number) + channels[n][13:]
    for topic, (name, type_name, encoding, qos, type_hash) in file.topics.items():
        if topic - 1 not in channels:  # its name was found somewhere else
            number = free()
            add_schema(number, type_name)
            channels[topic - 1] = mcap_record(M_CHANNEL, struct.pack('<HH', topic - 1, number) + packed_text(name) + packed_text(encoding)
                                              + packed_pairs({'offered_qos_profiles': qos, 'topic_type_hash': type_hash}))
    with open(path, 'wb') as out:
        indexes, counts, times = [], collections.Counter(), []
        waiting, entries = bytearray(), {}

        def add_chunk(record, start, end, size, raw, how, places):
            """places: {channel: [(time, offset)]}"""
            at, offsets = out.tell(), {}
            out.write(record)
            behind = out.tell()
            for channel, found in sorted(places.items()):
                offsets[channel] = out.tell()
                out.write(mcap_record(M_MESSAGE_INDEX, struct.pack('<H', channel) + packed_text(b''.join(struct.pack('<QQ', *p) for p in found))))
                counts[channel] += len(found)
            times.extend((start, end))
            indexes.append(mcap_record(M_CHUNK_INDEX, struct.pack('<QQQQ', start, end, at, len(record)) + packed_text(
                b''.join(struct.pack('<HQ', *o) for o in offsets.items())) + struct.pack('<Q', out.tell() - behind) + packed_text(how) + struct.pack('<QQ', size, raw)))

        def flush():
            if waiting:
                own = [ts for found in entries.values() for ts, _ in found]
                add_chunk(mcap_record(M_CHUNK, struct.pack('<QQQI', min(own), max(own), len(waiting), 0) + packed_text('') + struct.pack('<Q', len(waiting)) + waiting),
                          min(own), max(own), len(waiting), len(waiting), '', entries)
                waiting.clear()
                entries.clear()
        out.write(MCAP_MAGIC + mcap_record(M_HEADER, packed_text('ros2') + packed_text('ros2bag2csv ' + __version__)))
        descriptions = [r for _, r in sorted(schemas.items())], [r for _, r in sorted(channels.items())]
        out.write(b''.join(descriptions[0] + descriptions[1]))
        progress = Progress('Writing', file.salvaged['messages'] + file.salvaged['others'])
        rows = file.conn.execute('SELECT chunk,offset,timestamp,channel FROM places ORDER BY id')
        for number, group in itertools.groupby(rows, key=lambda r: r[0]):
            chunk = reader.chunks[number] if number >= 0 else None
            if chunk and not chunk.broken and not without:  # the chunks hold the descriptions of the channels too
                places = {}
                for _, offset, ts, channel in group:
                    places.setdefault(channel, []).append((ts, offset))
                own = [ts for found in places.values() for ts, _ in found]
                if (min(own), max(own)) == (chunk.start, chunk.end):
                    flush()
                    add_chunk(reader.map[chunk.pos:chunk.stop], chunk.start, chunk.end, chunk.size, chunk.raw, chunk.how, places)
                    progress.update(sum(counts.values()))
                    continue
                group = sorted((number, offset, ts, channel) for channel, found in places.items() for ts, offset in found)
            for _, offset, ts, channel in group:
                entries.setdefault(channel, []).append((ts, len(waiting)))
                waiting += reader.record(number, offset)
                if len(waiting) >= 768 * 1024:  # as rosbag2 does it
                    flush()
                    progress.update(sum(counts.values()))
        flush()
        progress.close()
        notes, attachments = [], []
        for kind, pos, stop in reader.others:
            at = struct.pack('<QQ', out.tell(), stop - pos)
            out.write(reader.map[pos:stop])
            if kind == M_METADATA:
                notes.append(mcap_record(M_METADATA_INDEX, at + packed_text(reader._parse(reader.map, kind, pos, stop)[0])))
            else:
                logged, created, size, name, media = reader._parse(reader.map, kind, pos, stop)
                attachments.append(mcap_record(M_ATTACHMENT_INDEX, at + struct.pack('<QQQ', logged, created, size) + packed_text(name) + packed_text(media)))
        own = mcap_record(M_METADATA, packed_text('rosbag2') + packed_pairs({'serialized_metadata': metadata}))
        notes.append(mcap_record(M_METADATA_INDEX, struct.pack('<QQ', out.tell(), len(own)) + packed_text('rosbag2')))
        out.write(own + mcap_record(M_DATA_END, bytes(4)))
        begin = out.tell()
        statistics = mcap_record(M_STATISTICS, struct.pack('<QHIIIIQQ', sum(counts.values()), len(schemas), len(channels), len(attachments), len(notes), len(indexes),
                                                           min(times, default=0), max(times, default=0)) + packed_text(
            b''.join(struct.pack('<HQ', *c) for c in sorted(counts.items()))))
        summary, groups = bytearray(), []
        for kind, group in ((M_SCHEMA, descriptions[0]), (M_CHANNEL, descriptions[1]), (M_STATISTICS, [statistics]), (M_CHUNK_INDEX, indexes),
                            (M_ATTACHMENT_INDEX, attachments), (M_METADATA_INDEX, notes)):
            if group:
                groups.append(mcap_record(M_SUMMARY_OFFSET, struct.pack('<BQQ', kind, begin + len(summary), sum(map(len, group)))))
                summary += b''.join(group)
        footer = struct.pack('<BQQQ', M_FOOTER, 20, begin, begin + len(summary))
        summary += b''.join(groups) + footer
        out.write(summary + struct.pack('<I', zlib.crc32(summary)) + MCAP_MAGIC)


# ---------------------------------------------------------------------------------------------
# Finding and reading a bag
# ---------------------------------------------------------------------------------------------

BAG_FILE = re.compile(r'\.(db3|mcap)(\.zstd?)?$')


def recording_names(name):
    """What the recording may be called that this file belongs to, with the number of the file in it:
    run for run_0.db3 and, as ROS 2 Lyrical calls it, 0_run_<date>.mcap"""
    stem = BAG_FILE.sub('', name)
    found = [re.fullmatch(pattern, stem) for pattern in (r'(?P<name>.+)_(?P<number>\d+)', r'(?P<number>\d+)_(?P<name>.+)_\d{4}_\d\d_\d\d-\d\d_\d\d_\d\d')]
    return dict([(stem, None)] + [(m.group('name'), int(m.group('number'))) for m in found if m])


def one_recording(names, folder=''):
    """Are these the files of one split recording? ROS 2 counts them from 0. If some were deleted, the folder still has the name of the recording."""
    if len({BAG_FILE.search(n).group(1) for n in names}) != 1:
        return False
    found = [recording_names(n) for n in names]
    for name in set(found[0]).intersection(*found[1:]):
        numbers = [f[name] for f in found]
        if None not in numbers and (sorted(numbers) == list(range(len(numbers))) or name == folder and len(set(numbers)) == len(numbers)):
            return True
    return False


def unpacked(names):
    """These names of files without the compressed ones that are there unpacked too."""
    return [n for n in names if not (n.endswith(('.zstd', '.zst')) and n.rsplit('.', 1)[0] in names)]


def bag_files(path):
    """Finds the files of a bag. Returns (bag folder or file, [files], metadata path or None)."""
    path = Path(path).expanduser()
    if not path.exists():
        raise BagError('%s does not exist.' % path)
    if path.name == 'metadata.yaml':
        path = path.absolute().parent
    if path.is_file():
        meta = path.parent / 'metadata.yaml'
        if meta.exists():
            listed = read_metadata(meta.read_text('utf-8', 'replace')).get('relative_file_paths') or []
            if [Path(str(p)).name for p in listed] != [path.name]:
                meta = None  # it describes other files too
        return path, [path], meta if meta and meta.exists() else None
    found = {p.name: p for p in path.iterdir() if p.is_file() and BAG_FILE.search(p.name)}
    found = {n: found[n] for n in unpacked(found)}
    if not found:
        inside = sorted({p.parent for p in path.glob('*/*') if BAG_FILE.search(p.name)})
        if inside:
            raise BagError('%s holds %s. Choose one of them, or export them all with "export --all":\n%s' % (path, plural(len(inside), 'bag'), '\n'.join('  %s' % p for p in inside)))
        raise BagError('No .db3 files and no .mcap files in %s.' % path)
    meta = path / 'metadata.yaml'
    kinds = {BAG_FILE.search(n).group(1) for n in found}
    if len(kinds) > 1:  # such as a converted bag next to the original
        listed = read_metadata(meta.read_text('utf-8', 'replace')).get('relative_file_paths') if meta.exists() else None
        kinds = {m.group(1) for m in (BAG_FILE.search(str(p)) for p in listed or []) if m}
        if len(kinds) != 1:
            raise BagError('%s holds .db3 and .mcap files, and there is no metadata.yaml that says which ones are the bag. Move those of one kind to another folder, or choose one file:\n%s' % (
                path, '\n'.join('  %s' % p for p in sorted(found.values(), key=natural_key))))
        found = {n: p for n, p in found.items() if BAG_FILE.search(n).group(1) in kinds}
    return path, sorted(found.values(), key=natural_key), meta if meta.exists() else None


def open_file(path, workspace):
    with open(path, 'rb') as f:
        head = f.read(len(MCAP_MAGIC))
    kind = BAG_FILE.search(path.name)
    return (McapFile if head == MCAP_MAGIC or kind and kind.group(1) == 'mcap' else DbFile)(path, workspace)


class Bag:
    def __init__(self, path, workspace=None):
        self.workspace = workspace or Workspace()
        self.root, paths, self.metadata_path = bag_files(path)
        name = self.root.resolve().name
        self.name = BAG_FILE.sub('', name) if self.root.is_file() else name
        self.metadata = read_metadata(self.metadata_path.read_text('utf-8', 'replace')) if self.metadata_path else {}
        listed = [Path(str(p)).name for p in self.metadata.get('relative_file_paths') or []]
        paths.sort(key=lambda p: listed.index(p.name) if p.name in listed else len(listed))
        self.absent = [n for n in listed if n not in {p.name for p in paths}]
        stats = [p.stat() for p in paths]  # before reading: what is added later is not part of an export
        self.origin = {'bag': os.path.abspath(str(self.root)), 'bag_bytes': sum(s.st_size for s in stats), 'bag_changed': max((s.st_mtime for s in stats), default=0)}
        self.files = []
        try:
            for p in paths:
                self.files.append(open_file(p, self.workspace))
            self._merge()
            if self.left_out and not any(f.topics or f.stats for f in self.files):
                raise BagError('%s holds no ROS 2 messages. Its topics are stored as %s.' % (self.name if len(self.files) > 1 else self.files[0].path.name,
                                                                                             ', '.join(sorted({e for _, e in self.left_out}))))
        except BaseException:  # nobody else can close it
            self.close()
            raise

    @property
    def damaged(self):
        return [f for f in self.files if f.damage and not f.salvaged]

    def missing_files(self):
        """Files of the recording that are gone. One that was only renamed or unpacked is not."""
        there = {re.sub(r'\.zstd?$', '', f.path.name) for f in self.files}
        others = sum(sum(f.left_out_counts.values()) for f in self.files)
        if self.metadata.get('message_count') in (self.count, self.count + others):
            return []
        return [n for n in self.absent if re.sub(r'\.zstd?$', '', n) not in there]

    def repair(self, files=None):
        """Continues with repaired copies of the damaged files."""
        for f in self.damaged if files is None else files:
            f.repair(self.workspace)
        self._merge()
        self._name_lost_topics()
        self._merge()

    def only(self, file):
        """The same bag as if this were its only file."""
        part = copy.copy(self)
        part.files = [file]
        part._merge()
        return part

    def _name_lost_topics(self):
        library = Library(bag_types=self.definitions())
        texts = [read_metadata(f.metadata_text) for f in self.files if f.metadata_text]
        known = {}
        for source in [metadata_topics(m) for m in [self.metadata] + texts] + [[t + (None,) for f in self.files for t in f.topics.values()]]:
            for t in source:
                if known.setdefault(t[0], t)[5] is None:
                    known[t[0]] = t
        for f in self.files:
            lost = {i: (f.stats[i][2], [d for _, d in f.samples(i)]) for i in f.stats if i not in f.topics}
            if not lost:
                continue
            taken = {t[0] for t in f.topics.values()}
            found = match_topics(lost, [c for n, c in known.items() if n not in taken], library, len(self.files) == 1)
            for tid in lost:
                if tid not in found:
                    type_name, similar = identify_type(f.samples(tid), library)
                    found[tid] = ('/unknown_topic_%d' % tid, type_name or 'unknown_msgs/msg/Topic%d' % tid, 'cdr', '', '')
                    f.renamed.append({'topic': found[tid][0], 'type': found[tid][1], 'other_possible_types': similar})
                else:
                    f.renamed.append({'topic': found[tid][0], 'type': found[tid][1], 'from': 'metadata'})
            f.name_topics(found)

    def _merge(self):
        self.topics = {}
        for f in self.files:
            for tid, info in f.topics.items():
                topic = self.topics.setdefault(info[:2], Topic(*info))
                first, last, count, start, end = f.stats.get(tid, (0, 0, 0, None, None))
                topic.add(f, tid, first, last, count, start, end)
        used = [t for t in self.topics.values() if t.count]
        self.count = sum(t.count for t in used)
        self.start = min((t.start for t in used), default=0)
        self.end = max((t.end for t in used), default=0)

    @property
    def size(self):
        return sum(f.path.stat().st_size for f in self.files)

    @property
    def left_out(self):
        """Topics that are not ROS 2 data: [(name, encoding)]"""
        return list(dict.fromkeys(t for f in self.files for t in f.left_out))

    @property
    def distro(self):
        return next((f.distro for f in self.files if f.distro), '') or self.metadata.get('ros_distro') or ''

    def definitions(self):
        types = {}
        for f in self.files:
            for name, encoding, text, _ in f.definitions:
                if encoding or text:  # rosbag2 leaves both empty if it did not know the type itself
                    types.update(parse_definition(text, name, encoding))
        return types

    def conflicts(self, topics=None):
        """Types with several different definitions in this bag, such as after joining recordings of two versions of a program."""
        used = {t.type for t in (self.topics.values() if topics is None else topics) if t.count}
        texts = {}
        for f in self.files:
            for name, encoding, text, _ in f.definitions:
                if text and name in used:
                    texts.setdefault((name, encoding), set()).add(text)
        found = []
        for (name, encoding), different in texts.items():
            layouts = [parse_definition(text, name, encoding) for text in different] if len(different) > 1 else []
            if any(layout != layouts[0] for layout in layouts):
                found.append(name)
        return ['There are different definitions of %s in this bag. All its messages are read with the same one, so some values may be wrong.' % n for n in sorted(set(found))]

    def samples(self, topic, limit=24):
        out = []
        for f, tid, *_ in topic.parts:
            out += f.samples(tid, max(4, limit // len(topic.parts)))
        return out

    def messages(self, topics, start=None, end=None):
        """Yields (time, topic, data) of the chosen topics in time order."""
        start, end = self.start if start is None else start, self.end if end is None else end
        streams = []
        for f in self.files:
            ids = {tid: t for t in topics for file, tid, *_ in t.parts if file is f and tid in f.stats}
            if ids:
                spans = [f.stats[i] for i in ids]
                streams.append((min(s[3] for s in spans), max(s[4] for s in spans), f, ids))

        def play(f, ids):
            for ts, _, tid, data in f.messages(ids, start, end):
                yield ts, ids[tid], data
        if all(a[1] <= b[0] for a, b in zip(streams, streams[1:])):
            for _, _, f, ids in streams:
                yield from play(f, ids)
        else:
            yield from heapq.merge(*(play(f, ids) for _, _, f, ids in streams), key=lambda m: m[0])

    def close(self):
        for f in self.files:
            f.close()
        self.workspace.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


# ---------------------------------------------------------------------------------------------
# Recovery: reading messages straight from the pages of a damaged SQLite file
# ---------------------------------------------------------------------------------------------
# rosbag2 records with synchronous=OFF and the journal in memory, so a crash or a power cut can leave a
# file that SQLite refuses to open, although nearly all pages in it are fine. Every table row sits in a
# "leaf" page that can be recognized without any of the structures above it.
# File format: https://www.sqlite.org/fileformat2.html

PAGE_SIZES = (4096, 1024, 2048, 8192, 16384, 32768, 65536, 512)
_TYPE_NAME = re.compile(r'^\w+(/\w+){1,2}$')


def read_varint(buf, pos):
    value = 0
    for i in range(8):
        byte = buf[pos + i]
        value = value << 7 | byte & 0x7f
        if byte < 0x80:
            return value, pos + i + 1
    return value << 8 | buf[pos + 8], pos + 9


class RawPages:
    """The pages of a database file, with the newest version of each page from a -wal file."""

    def __init__(self, path):
        import mmap
        self.file = open(path, 'rb')
        self.size = os.fstat(self.file.fileno()).st_size
        self.map = mmap.mmap(self.file.fileno(), 0, access=mmap.ACCESS_READ) if self.size else b''
        self.reserved = 0
        self.overlay = {}
        self.wal = None
        wal = Path(str(path) + '-wal')
        header_ok = self.map[:16] == SQLITE_MAGIC
        size = int.from_bytes(self.map[16:18], 'big') if header_ok else 0
        self.page_size = 65536 if size == 1 else size
        if wal.exists() and wal.stat().st_size > 32:
            self._read_wal(wal.read_bytes())
        if self.page_size not in PAGE_SIZES:
            self.page_size = self._guess_page_size()
        if header_ok and self.map[20] < 64:
            self.reserved = self.map[20]
        self.usable = self.page_size - self.reserved
        self.count = max([-(-self.size // self.page_size)] + list(self.overlay))

    def _guess_page_size(self):
        end = min(self.size, 64 << 20)

        def score(size):
            return sum(self._looks_like_tree_page(self.map[p:p + 12], size) for p in range(size, end, size))
        # smaller sizes see the same pages but reject them, larger ones see only some of them
        scores = {size: score(size) for size in sorted(PAGE_SIZES, reverse=True)}
        best = max(scores, key=scores.get)
        return best if scores[best] else 4096

    @staticmethod
    def _looks_like_tree_page(head, size):
        if len(head) < 8 or head[0] not in (2, 5, 10, 13):
            return False
        cells, content = struct.unpack_from('>HH', head, 3)
        content = content or 65536
        return 0 < cells <= size // 4 and 8 + 2 * cells <= content <= size and head[7] <= 60

    def _read_wal(self, wal):
        magic, _, page_size = struct.unpack_from('>III', wal)
        if magic not in (0x377f0682, 0x377f0683) or page_size not in PAGE_SIZES:
            return
        order = '>' if magic & 1 else '<'

        def checksum(data, s0, s1):
            words = struct.unpack('%s%dI' % (order, len(data) // 4), data)
            for a, b in zip(words[::2], words[1::2]):
                s0 = (s0 + a + s1) & 0xffffffff
                s1 = (s1 + b + s0) & 0xffffffff
            return s0, s1
        salt = wal[16:24]
        sums = checksum(wal[:24], 0, 0)
        pos = 32
        frames = {}
        while pos + 24 + page_size <= len(wal):
            number, commit = struct.unpack_from('>II', wal, pos)
            sums = checksum(wal[pos:pos + 8] + wal[pos + 24:pos + 24 + page_size], *sums)
            if wal[pos + 8:pos + 16] != salt or struct.unpack_from('>II', wal, pos + 16) != sums:
                break
            frames[number] = wal[pos + 24:pos + 24 + page_size]
            if commit:
                self.overlay.update(frames)
                frames = {}
            pos += 24 + page_size
        self.overlay.update(frames)  # also what was written, but not yet marked as complete
        self.page_size = page_size

    def page(self, number):
        """The bytes of a page (numbered from 1). The last one may be shorter than a full page."""
        if number in self.overlay:
            return self.overlay[number]
        start = (number - 1) * self.page_size
        return self.map[start:start + self.page_size]

    def rows(self, counters):
        """Yields (row id, [values]) of every table row that is complete."""
        for number in range(1, self.count + 1):
            page = self.page(number)
            at = 100 if number == 1 else 0
            if len(page) < at + 8:
                continue
            if page[at] != 13:
                if at and not any(page[:8]) and any(page):
                    page = b'\0' * 100 + page[100:]
                counters['blank pages'] += not any(page)
                continue
            cells = int.from_bytes(page[at + 3:at + 5], 'big')
            if at + 8 + 2 * cells > self.usable:
                counters['broken pages'] += 1
                continue
            for i in range(cells):
                try:
                    pointer = int.from_bytes(page[at + 8 + 2 * i:at + 10 + 2 * i], 'big')
                    if pointer < at + 8 + 2 * cells:
                        raise ValueError
                    yield self._cell(page, pointer, counters)
                except (IndexError, ValueError, struct.error, UnicodeDecodeError):
                    counters['damaged rows'] += 1

    def _cell(self, page, pos, counters):
        total, pos = read_varint(page, pos)
        rowid, pos = read_varint(page, pos)
        limit = self.usable - 35
        local = total
        if total > limit:
            least = (self.usable - 12) * 32 // 255 - 23
            local = least + (total - least) % (self.usable - 4)
            local = local if local <= limit else least
        if pos + local + (4 if local < total else 0) > len(page) or total < 2:
            raise ValueError
        payload = page[pos:pos + local]
        # check the row header before following the chain of extra pages
        header_size, at = read_varint(payload, 0)
        kinds = []
        while at < header_size:
            kind, at = read_varint(payload, at)
            kinds.append(kind)
        sizes = [(k - 12) // 2 if k >= 12 else (0, 1, 2, 3, 4, 6, 8, 8, 0, 0)[k] for k in kinds]
        if at != header_size or header_size + sum(sizes) != total or len(kinds) > 8:
            raise ValueError
        if local < total:
            payload = self._follow(payload, int.from_bytes(page[pos + local:pos + local + 4], 'big'), total, counters)
        values = []
        for kind, size in zip(kinds, sizes):
            raw = payload[at:at + size]
            at += size
            if kind in (8, 9):
                values.append(kind - 8)
            elif 1 <= kind <= 6:
                values.append(int.from_bytes(raw, 'big', signed=True))
            elif kind == 7:
                values.append(struct.unpack('>d', raw)[0])
            elif kind >= 12:
                values.append(raw if kind % 2 == 0 else raw.decode('utf-8'))
            else:
                values.append(None)
        return rowid, values

    def _follow(self, payload, number, total, counters):
        """Collects the rest of a long row from its chain of overflow pages."""
        parts, have, room, page = [payload], len(payload), self.usable - 4, b''
        while have < total:
            if not 2 <= number <= self.count:
                raise ValueError
            page = self.page(number)
            size = min(room, total - have)
            if len(page) < 4 + size:
                raise ValueError
            parts.append(page[4:4 + size])
            have += size
            number = int.from_bytes(page[:4], 'big')
        if number:  # the last page of a chain points nowhere
            raise ValueError
        if not any(page) and any(parts[-2][-64:]):  # a blanked page, unless the data was zero before it as well
            raise ValueError
        return b''.join(parts)

    def close(self):
        if self.size:
            self.map.close()
        self.file.close()


SCHEMA_SQL = {
    'schema': 'CREATE TABLE schema(schema_version INTEGER PRIMARY KEY,ros_distro TEXT NOT NULL);',
    'metadata': 'CREATE TABLE metadata(id INTEGER PRIMARY KEY,metadata_version INTEGER NOT NULL,metadata TEXT NOT NULL);',
    'message_definitions': 'CREATE TABLE message_definitions(id INTEGER PRIMARY KEY,topic_type TEXT NOT NULL,encoding TEXT NOT NULL,'
                           'encoded_message_definition TEXT NOT NULL,type_description_hash TEXT NOT NULL);',
    'messages': 'CREATE TABLE messages(id INTEGER PRIMARY KEY,topic_id INTEGER NOT NULL,timestamp INTEGER NOT NULL, data BLOB NOT NULL);',
}


def write_bag_tables(db, schema, distro, topics, definitions):
    """Creates the rosbag2 tables of the given schema version. topics: {id: (name, type, format, qos, hash)}"""
    if schema >= 3:
        db.execute(SCHEMA_SQL['schema'])
        db.execute(SCHEMA_SQL['metadata'])
        db.execute('INSERT INTO schema VALUES(?,?)', (schema, distro))
    if schema >= 4:
        db.execute(SCHEMA_SQL['message_definitions'])
        db.executemany('INSERT INTO message_definitions(topic_type,encoding,encoded_message_definition,type_description_hash) VALUES(?,?,?,?)',
                       definitions)
    names = ['name', 'type', 'serialization_format', 'offered_qos_profiles', 'type_description_hash'][:2 + min(3, schema if schema < 3 else schema - 1)]
    db.execute('CREATE TABLE topics(id INTEGER PRIMARY KEY,%s)' % ','.join(n + ' TEXT NOT NULL' for n in names))
    for tid, info in sorted(topics.items()):
        db.execute('INSERT INTO topics(id,%s) VALUES(%s)' % (','.join(names), ','.join('?' * (len(names) + 1))), (tid,) + tuple(info[:len(names)]))


_QOS_LINE = re.compile(
    r'[\s-]*((history|reliability|durability|liveliness):\s*(\d+|system_default|keep_last|keep_all|reliable|best_effort|best_available|'
    r'transient_local|volatile|automatic|manual_by_node|manual_by_topic|unknown)|(depth|sec|nsec):\s*\d+|'
    r'(deadline|lifespan|liveliness_lease_duration):|avoid_ros_namespace_conventions:\s*(true|false))?\s*')


def sound_qos(text):
    """False if the quality of service text is damaged. ROS refuses a bag with such a text, but accepts an empty one."""
    return text.strip() == '[]' or all(_QOS_LINE.fullmatch(line) for line in text.splitlines())


def odd_times(rows):
    """Finds messages whose time is garbage. rows: (id, time) in the order of recording. Yields ids.

    The clock may jump while recording, but then the messages that follow agree with the new time.
    """
    rows = iter(rows)
    ahead = collections.deque(itertools.islice(rows, 4))
    before = sorted(t for _, t in ahead)[len(ahead) // 2] if ahead else 0
    while ahead:
        i, t = ahead.popleft()
        ahead.extend(itertools.islice(rows, 1))
        step = abs(t - before)
        usual = min((abs(a - before) for _, a in ahead), default=864 * NS)  # nothing follows: up to a day is fine
        if not 0 <= t < LAST_TIME or step > 60 * NS and step > 100 * usual:
            yield i
        else:
            before = t


def salvage(source, target):
    """Copies everything readable from a damaged database into a new one.

    Returns a dict with the numbers for the report. Topics may still be missing in the new file.
    """
    counters = collections.Counter()
    pages = RawPages(source)
    topics, definitions, texts, schema_row = {}, {}, {}, None
    columns = 0
    db = sqlite3.connect(str(target), isolation_level=None)
    progress = Progress('Recovering', pages.count, 'pages')
    try:
        db.execute('PRAGMA journal_mode=OFF')
        db.execute('PRAGMA synchronous=OFF')
        db.execute('BEGIN')
        db.execute(SCHEMA_SQL['messages'])
        for n, (rowid, v) in enumerate(pages.rows(counters)):
            progress.update(min(n, pages.count))
            shape = ''.join('N' if x is None else 'i' if isinstance(x, int) else 't' if isinstance(x, str) else 'b' for x in v)
            if shape == 'Niib':
                counters['messages'] += db.execute('INSERT OR IGNORE INTO messages VALUES(?,?,?,?)', (rowid, v[1], v[2], v[3])).rowcount
            elif shape in ('Nttt', 'Ntttt', 'Nttttt'):
                if _TYPE_NAME.match(v[2]) and not (len(v) == 5 and v[3] == '' and not v[1].startswith('/')):
                    row = (v[1:] + ['', ''])[:5]
                    row[3] = row[3] if sound_qos(row[3]) else ''
                    topics[rowid] = tuple(row)
                    columns = max(columns, len(v))
                elif len(v) == 5:
                    definitions[rowid] = tuple(v[1:])
            elif shape == 'Nt' and rowid < 100:
                schema_row = rowid, v[1]
            elif shape == 'Nit':
                texts[rowid] = v[2]
        schema, distro = schema_row or (4 if definitions or columns == 6 else 1 if columns == 4 else 2, '')
        write_bag_tables(db, schema, distro, topics, [definitions[k] for k in sorted(definitions)])
        odd = list(odd_times(db.execute('SELECT id,timestamp FROM messages ORDER BY id')))
        db.executemany('DELETE FROM messages WHERE id=?', [(i,) for i in odd])
        counters['messages'] -= len(odd)
        counters['damaged rows'] += len(odd)
        db.execute('CREATE INDEX timestamp_idx ON messages (timestamp ASC)')
        db.execute('COMMIT')
        last = max([db.execute('SELECT max(id) FROM messages').fetchone()[0] or 0] + odd)
    finally:
        progress.close()
        db.close()
        pages.close()
    return {'pages': pages.count, 'blank_pages': counters['blank pages'], 'broken_pages': counters['broken pages'],
            'damaged_rows': counters['damaged rows'], 'messages': counters['messages'],
            # rosbag2 numbers its messages 1, 2, 3, ... so gaps show what is lost
            'missing': max(0, last - counters['messages']), 'metadata_text': texts[max(texts)] if texts else ''}


def match_topics(lost, candidates, library, same_files):
    """Gives lost topic ids their name back.

    lost: {topic id: (message count, samples)}. candidates: [(name, type, format, qos, hash, message count)].
    A name is only used when it is the only one that fits.
    """
    fits = {}
    for tid, (count, samples) in lost.items():
        for c in candidates:
            shares = [fit(layout, samples)[0] for layout, _ in library.layouts(c[1])]
            fits[tid, c[0]] = max(shares) >= 0.9 if shares else None  # None: the type is unknown
    found = {}

    def assign(allowed):
        while True:
            open_ids = [t for t in lost if t not in found]
            free = [c for c in candidates if c[0] not in {f[0] for f in found.values()}]
            pairs = [(t, c) for t in open_ids for c in free if allowed(t, c)]
            unique = [(t, c) for t, c in pairs if sum(p[0] == t for p in pairs) == 1 and sum(p[1] is c for p in pairs) == 1]
            if not unique:
                return
            found[unique[0][0]] = unique[0][1]
    if same_files:
        assign(lambda t, c: fits[t, c[0]] and c[5] == lost[t][0])
    assign(lambda t, c: fits[t, c[0]] and (not same_files or c[5] is None or c[5] >= lost[t][0]))
    if same_files:
        assign(lambda t, c: fits[t, c[0]] is None and c[5] == lost[t][0])
    return found


# These win over types with the same layout that are hardly ever recorded, such as Accel
COMMON_TYPES = {'geometry_msgs/msg/' + n for n in ('Twist', 'TwistStamped', 'TwistWithCovarianceStamped', 'Vector3', 'Vector3Stamped', 'Pose')} | {
    'std_msgs/msg/' + n for n in ('Float64', 'Float32', 'Int32', 'String', 'Bool', 'Header')} | {'nav_msgs/msg/Path'}


def identify_type(samples, library):
    """Finds the standard type that a topic without a name has. Returns (type or '', similar types)."""
    data = [d for _, d in samples]
    found = []
    for name in builtin_sources()[0].types:
        if '/msg/' not in name or name.startswith('test_msgs'):
            continue
        layout = next(library.layouts(name), (None,))[0]
        if layout and fit(layout, data)[1] == 1.0:
            found.append((layout_cost(layout, samples), name))
    found.sort(key=lambda f: (f[0], f[1] not in COMMON_TYPES, f[1].startswith('example_interfaces'), len(f[1])))
    if not found or found[0][0] > 0:
        return '', []
    return found[0][1], [n for c, n in found[1:] if c == found[0][0]]


# ---------------------------------------------------------------------------------------------
# metadata.yaml
# ---------------------------------------------------------------------------------------------

def make_metadata(bag, file_names=None):
    """The content of metadata.yaml as a dict, computed from the files of the bag."""
    schema = max(f.schema for f in bag.files)
    named_qos = any(re.search(r'history:\s*[a-z]', t.qos) for t in bag.topics.values())
    # Version 4 is the oldest one written: before it, file paths started with the name of the bag folder
    version = 9 if named_qos else 8 if schema >= 4 else 5 if schema == 3 else 4
    if any(f.version for f in bag.files):
        version = min(9, max([5] + [f.version for f in bag.files]))
    names = file_names or [f.path.name for f in bag.files]
    compressed = [f.compressed for f in bag.files]

    def qos(t):
        return (MiniYaml(t.qos).parse() or []) if version >= 9 else t.qos
    info = {
        'version': version, 'storage_identifier': bag.files[0].storage,
        'duration': {'nanoseconds': bag.end - bag.start}, 'starting_time': {'nanoseconds_since_epoch': bag.start},
        'message_count': bag.count, 'topics_with_message_count': []}
    for t in bag.topics.values():
        entry = {'name': t.name, 'type': t.type, 'serialization_format': t.format}
        entry['offered_qos_profiles'] = qos(t)
        if version >= 7:
            entry['type_description_hash'] = t.hash
        info['topics_with_message_count'].append({'topic_metadata': entry, 'message_count': t.count})
    whole = all(compressed) and not file_names
    single = any(f.packed_messages for f in bag.files)
    info['compression_format'] = 'zstd' if whole or single else ''
    info['compression_mode'] = 'FILE' if whole else 'MESSAGE' if single else ''
    info['relative_file_paths'] = names
    if version >= 5:
        info['files'] = []
        for name, f in zip(names, bag.files):
            stats = f.stats.values()
            start, end = min((s[3] for s in stats), default=0), max((s[4] for s in stats), default=0)
            info['files'].append({'path': name, 'starting_time': {'nanoseconds_since_epoch': start}, 'duration': {'nanoseconds': end - start},
                                  'message_count': sum(s[2] for s in stats)})
    if version >= 6:
        info['custom_data'] = bag.metadata.get('custom_data') or {}
    if version >= 8:
        info['ros_distro'] = bag.distro
    return info


def metadata_text(info):
    return '\n'.join(dump_yaml({'rosbag2_bagfile_information': info})) + '\n'


def metadata_problems(bag):
    """What is wrong with metadata.yaml, as a list of texts."""
    if bag.root.is_file() and not bag.metadata_path:
        return []
    if not bag.metadata_path:
        return ['metadata.yaml is missing, so ROS 2 tools cannot open this bag.']
    if not bag.metadata:
        return ['metadata.yaml is damaged, so ROS 2 tools cannot open this bag.']
    problems = ['%s is listed in metadata.yaml but is not in the folder.' % n for n in bag.absent]
    listed = {t[0]: t[5] for t in metadata_topics(bag.metadata)}
    real = {t.name: t.count for t in bag.topics.values()}
    others = sum((collections.Counter(f.left_out_counts) for f in bag.files), collections.Counter())
    counts = [(bag.count, real)] + ([(bag.count + sum(others.values()), dict(others, **real))] if others else [])  # with or without what is not ROS 2 data
    if not bag.absent and not any(bag.metadata.get('message_count') == count and {n: c for n, c in listed.items() if c} == {n: c for n, c in topics.items() if c}
                                  for count, topics in counts):
        problems.append('metadata.yaml does not agree with the data: it lists %s messages, the bag has %s.' % (
            bag.metadata.get('message_count'), format(bag.count, ',')))
    return problems


def write_metadata(bag, target):
    """Writes metadata.yaml. An existing file is kept as metadata.yaml.bak. Returns the backup path or None."""
    text = metadata_text(make_metadata(bag))
    backup = None
    if target.exists():
        backup = target.with_name(target.name + '.bak')
        n = 1
        while backup.exists():
            n += 1
            backup = target.with_name('%s.bak%d' % (target.name, n))
        os.replace(target, backup)
    target.write_text(text, 'utf-8')
    return backup


def recover_bag(bag, out_dir):
    """Writes a clean copy of the bag: repaired files, metadata.yaml and a report. Returns the report."""
    bag.repair()
    if not bag.count:
        raise BagError(nothing_left(bag))
    out_dir.mkdir(parents=True, exist_ok=True)
    names = []
    for f in bag.files:
        name = re.sub(r'\.zstd?$', '', f.path.name)
        part = out_dir / (name + '.part')
        f.write_clean(part, bag)
        os.replace(part, out_dir / name)
        names.append(name)
    (out_dir / 'metadata.yaml').write_text(metadata_text(make_metadata(bag, names)), 'utf-8')
    report = {'tool': 'ros2bag2csv ' + __version__, 'bag': str(bag.root), 'messages': bag.count,
              'files': [dict({k: v for k, v in (f.salvaged or {}).items() if k != 'metadata_text'}, file=f.path.name, damage=f.damage or '',
                             renamed_topics=f.renamed) for f in bag.files]}
    (out_dir / 'recovery_report.json').write_text(json.dumps(report, indent=2, ensure_ascii=False) + '\n', 'utf-8')
    return report


# ---------------------------------------------------------------------------------------------
# Guessing the layout of a type without a definition
# ---------------------------------------------------------------------------------------------
# Every way to cut the bytes of several sample messages into fields is an "explanation". Each value has a
# cost in bits: ordinary values (0, small integers, floats near 1, readable text, times close to the time in
# the bag) are cheap, odd ones (a float of 1e-211) cost more than their raw bytes. The search looks for the
# explanation with the lowest total. Arrays and texts prove themselves, because their length must fit in all samples.

NEW_FIELD, SAME_FIELD = 5.0, 1.5   # cost of a field, and of one more field of the same type
MAX_GUESS_BYTES = 200_000
# A token is (kind, detail): ('float64', None), ('string', None), ('stamp', None), ('list', 'float32'),
# ('list', 'string') or ('list', (token, token, ...))
_NUMBERS = [('float64', 'd', 8), ('int64', 'q', 8), ('float32', 'f', 4), ('int32', 'i', 4), ('int16', 'h', 2), ('uint8', 'B', 1)]
_NUMBER_FORMAT = {k: (c, z) for k, c, z in _NUMBERS}
_STRUCTS = {(e, c): struct.Struct(e + c) for e in '<>' for c in 'dqQfiIhHbB'}


def int_cost(v):
    if v == 0:
        return 2.0
    bits = abs(v).bit_length()
    return bits + 2 * (bits + 1).bit_length() + (1 if v > 0 else 2)


def float_cost(v, mantissa_bits):
    if v == 0:
        return 2.0
    if v != v:  # only the usual NaN is ordinary: small negative integers read as floats are NaNs, too
        return 8.0 if struct.pack('>d', v)[1:] == b'\xf8' + bytes(6) else 100.0
    if v in (math.inf, -math.inf):
        return 10.0
    m, exponent = math.frexp(abs(v))
    m = int(m * (1 << 53))
    used = 53 - ((m & -m).bit_length() - 1)  # round numbers such as 0.5 need few digits
    size = abs(exponent)
    cost = 5 + (size * 0.35 if size <= 30 else 10.5 + (size - 30) * 0.5 if size <= 64 else 27.5 + (size - 64) * 1.5)
    return min(cost, 60.0) + min(mantissa_bits, used + 2 * used.bit_length())


def is_absurd(v, kind):
    low, high = (1e-15, 1e18) if kind == 'float64' else (1e-9, 1e10)
    if v != v:
        return float_cost(v, 0) > 50
    return v != 0 and v not in (math.inf, -math.inf) and not low < abs(v) < high


def series_cost(values, kind):
    """Bits for one field over all samples.

    A constant is paid once. Otherwise each value costs the least of: its own size, the change of its bits
    since the last sample, and the size of the largest value (or change) in the field.
    """
    is_float = kind.startswith('float')
    if is_float:
        digits, packer, reader = (52, 'd', 'q') if kind == 'float64' else (23, 'f', 'i')
        own = [float_cost(v, digits) for v in values]
        raw = [struct.unpack(reader, struct.pack(packer, v))[0] for v in values]
    else:
        own = [int_cost(v) for v in values]
        raw = values
    if all(r == raw[0] for r in raw):
        disguised = not is_float and kind in ('int32', 'int64') and abs(raw[0]) >= 1 << (29 if kind == 'int32' else 61)
        absurd = is_float and is_absurd(values[0], kind)
        return own[0] + 0.3 * len(values) + 10 * (disguised or absurd)
    changes = [abs(b - a).bit_length() for a, b in zip(raw, raw[1:])]
    single = own[0] + sum(1.5 if not c else min(o, 8.0 + c) for o, c in zip(own[1:], changes))
    by_change = 8 + own[0] + (max(changes) + 1.0) * len(changes)
    if is_float:
        return min(single, by_change) + 10.0 * sum(is_absurd(v, kind) for v in values)
    size = max(v.bit_length() for v in values)
    signed = any(v < 0 for v in values)
    total = min(single, by_change, 8 + (size + signed) * float(len(values)))
    width = {'int64': 64, 'int32': 32, 'int16': 16, 'uint8': 8}[kind]
    if width >= 32:  # such large integers are mostly floats in disguise
        total += (6.0 if width == 32 else 8.0) * sum(1 for v in values if abs(v) >= 1 << (29 if width == 32 else 61))
    elif size + signed >= width:  # small integers that use their full range at random are mostly parts of something larger
        total += (1.5 if width == 8 else 3.0) * len(values)
    return total


def text_cost(raw):
    """Bits for the characters of a text, or None if this is no text."""
    if 0 in raw:
        return None
    try:
        text = raw.decode('utf-8')
    except UnicodeDecodeError:
        return None
    if any(ord(c) < 32 and c not in '\n\r\t\x1b' for c in text):
        return None
    return sum(5.0 if c.isalnum() or c in ' _/.-:,' else 7.0 for c in text) + 2


class Sample:
    __slots__ = ('buf', 'stamp', 'endian')

    def __init__(self, data, stamp):
        self.endian, _ = encapsulation(data)
        self.buf, self.stamp = data[4:], stamp


def pad_cost(sample, start, end):
    return 9.0 * sum(1 for b in sample.buf[start:end] if b)


class Guesser:
    def __init__(self, samples, deadline):
        self.samples = samples
        self.deadline = deadline

    # --- single tokens. All return (cost minus 8 bits per byte used, new positions) or None

    def number(self, who, at, kind, code, size):
        values, ends, cost, used = [], [], 0.0, 0
        for s, p in zip(who, at):
            start = p + (-p % size)
            end = start + size
            if end > len(s.buf):
                return None
            if start != p:
                cost += pad_cost(s, p, start)
            v, = _STRUCTS[s.endian, code].unpack_from(s.buf, start)
            values.append(v)
            ends.append(end)
            used += end - p
        cost += series_cost(values, kind) + (2 if kind == 'int64' else 0)
        return cost - 8 * used, tuple(ends)

    def text(self, who, at):
        ends, cost, used, seen, last = [], 0.0, 0, set(), b''
        for s, p in zip(who, at):
            start = p + (-p % 4)
            if start + 5 > len(s.buf):
                return None
            n, = _STRUCTS[s.endian, 'I'].unpack_from(s.buf, start)
            end = start + 4 + n
            if not n or end > len(s.buf) or s.buf[end - 1]:
                return None
            raw = s.buf[start + 4:end - 1]
            if raw not in seen:
                chars = text_cost(raw)
                if chars is None:
                    return None
                same = len(os.path.commonprefix((raw, last)))
                same += len(os.path.commonprefix((raw[same:][::-1], last[same:][::-1])))
                cost += min(int_cost(n) + chars, 2 + 5.0 * (len(raw) - same) + 2 * abs(len(raw) - len(last)))
                seen.add(raw)
                last = raw
            else:
                cost += 1.5
            cost += pad_cost(s, p, start)
            used += end - p
            ends.append(end)
        if seen == {b''}:
            cost += 10  # could as well be the number 1 and a zero
        return cost - 8 * used, tuple(ends)

    def stamp(self, who, at):
        """Seconds and nanoseconds that run along with the time in the bag, with any offset, or a simulation clock."""
        ends, skipped, used, times = [], 0.0, 0, []
        for s, p in zip(who, at):
            start = p + (-p % 4)
            if start + 8 > len(s.buf):
                return None
            sec, = _STRUCTS[s.endian, 'i'].unpack_from(s.buf, start)
            nsec, = _STRUCTS[s.endian, 'I'].unpack_from(s.buf, start + 4)
            if nsec >= NS or sec < 0:
                return None
            times.append(sec * NS + nsec)
            skipped += pad_cost(s, p, start)
            used += start + 8 - p
            ends.append(start + 8)
        near = all(abs(t - s.stamp) < 3 * 86400 * NS for t, s in zip(times, who))
        calendar = all(1.16e9 < t // NS < 2.2e9 for t in times)  # since ROS exists; halves of doubles look like 2004
        if not near and not calendar:
            rising = all(a <= b for a, b in zip(times, times[1:])) and times[-1] > times[0]
            if not rising or times[-1] > 10 ** 7 * NS or max(t % NS for t in times) < 10 ** 6:
                return None
        cost = min(42, int_cost(times[0] - who[0].stamp)) - 40 if near else 30 if calendar else 32 + int_cost(times[0] // NS)
        before = pace = 0
        for k in range(1, len(times)):
            drift = (times[k] - times[k - 1]) - (who[k].stamp - who[k - 1].stamp)
            most = 26.0 if near or calendar else 30.0
            choices = [most, int_cost(drift), 2 + int_cost(drift - before), 1.5 if times[k] == times[k - 1] else most]
            step = times[k] - times[k - 1]
            if k > 1:
                choices.append(2 + int_cost(step - pace))
            before, pace = drift, step
            if near:
                choices.append(int_cost(times[k] - who[k].stamp))
            cost += min(choices)
        return cost + skipped - 8 * used, tuple(ends)

    def counts(self, who, at, empty=False):
        """The values as array lengths: [(length, position behind it)] or None if they cannot be lengths."""
        out = []
        for s, p in zip(who, at):
            start = p + (-p % 4)
            if start + 4 > len(s.buf):
                return None
            n, = _STRUCTS[s.endian, 'I'].unpack_from(s.buf, start)
            if n > len(s.buf) - start - 4:
                return None
            out.append((n, start + 4))
        return out if empty or any(n for n, _ in out) else None

    @staticmethod
    def count_cost(who, at, counts):
        ns = [n for n, _ in counts]
        skipped = sum(pad_cost(s, p, start - 4) for s, p, (_, start) in zip(who, at, counts))
        used = sum(start - p for p, (_, start) in zip(at, counts))
        return 4.0 + skipped - 8 * used + (int_cost(ns[0]) + 5 if len(set(ns)) == 1 else series_cost(ns, 'int32'))

    def number_list(self, who, at, counts, kind, code, size):
        cost, firsts, ends = self.count_cost(who, at, counts), [], []
        for s, (n, start) in zip(who, counts):
            first = start + (-start % size) if n else start
            end = first + n * size
            if end > len(s.buf):
                return None
            cost += pad_cost(s, start, first) - 8 * (end - start)
            firsts.append(first)
            ends.append(end)
        # the k-th elements of all samples form a series like a single field does
        longest = max(n for n, _ in counts)
        step = max(1, longest // 150)
        values = raw = 0.0
        for j in range(0, longest, step):
            k = min(j + j * 31 % step, longest - 1)  # not always the same place in a pattern that repeats
            column = [_STRUCTS[s.endian, code].unpack_from(s.buf, f + k * size)[0] for s, f, (n, _) in zip(who, firsts, counts) if n > k]
            here = min(step, longest - j)
            values += min(series_cost(column, kind), len(column) * (8.0 * size + 2)) * here
            raw += len(column) * 8.0 * size * here
        return cost + min(values, raw + 12), tuple(ends)

    def each_element(self, who, at, counts, apply, most=None):
        """Applies a function to the first elements of all samples, then to the second ones, ..."""
        cost, ends = self.count_cost(who, at, counts), [start for _, start in counts]
        start = cost
        for k in range(min(max(n for n, _ in counts), most or MAX_GUESS_BYTES)):
            if k in (8, 64) and cost - start > 6.0 * k * len(who):
                return None  # these are no such elements: do not waste time on the others
            some = [i for i, (n, _) in enumerate(counts) if n > k]
            got = apply(tuple(who[i] for i in some), tuple(ends[i] for i in some))
            if not got:
                return None
            cost += got[0]
            for i, end in zip(some, got[1]):
                if end == ends[i]:
                    return None
                ends[i] = end
        return cost, tuple(ends)

    def text_list(self, who, at, counts):
        return self.each_element(who, at, counts, self.text) if max(counts)[0] <= 5000 else None

    # --- lists of objects

    def replay(self, tokens, who, at):
        """Applies the tokens of one object. Returns (cost, ends) or None."""
        cost = 0.0
        for token in tokens:
            got = self.apply(token, who, at)
            if not got:
                return None
            cost += got[0]
            at = got[1]
        return cost, at

    def apply(self, token, who, at):
        kind, detail = token
        if kind == 'string':
            return self.text(who, at)
        if kind == 'stamp':
            return self.stamp(who, at)
        if kind != 'list':
            code, size = _NUMBER_FORMAT[kind]
            return self.number(who, at, kind, code, size)
        counts = self.counts(who, at, True)
        if not counts:
            return None
        if detail == 'string':
            return self.text_list(who, at, counts)
        if isinstance(detail, tuple):
            return self.object_list(who, at, counts, detail)
        return self.number_list(who, at, counts, detail, *_NUMBER_FORMAT[detail])

    def object_list(self, who, at, counts, tokens, most=None):
        return self.each_element(who, at, counts, lambda some, places: self.replay(tokens, some, places), most)

    def object_lists(self, who, at, counts, depth):
        """Searches for the fields of the objects in a list. Yields (cost, positions, token)."""
        filled = [(s, c) for s, c in zip(who, counts) if c[0]]
        total = sum(c[0] for _, c in filled)
        if total < 2 or max(c[0] for _, c in filled) > 3000:
            return
        # Look at the first object of every message, then try each result on the next few objects.
        # Objects where the best result goes wrong (an inner list that is empty elsewhere) join the samples.
        probed = min(4, max(c[0] for _, c in filled))
        seen = sum(min(probed, c[0]) for _, c in filled)
        examples = [(s, start) for s, (_, start) in filled]
        # All objects together fit into the rest of the message, so one of them is not much longer than the average
        room = sum(len(s.buf) - start for s, (_, start) in filled)
        size = {id(s): 64 + 3 * (len(s.buf) - start) // n for s, (n, start) in filled}
        whole, now = self.deadline, time.monotonic()  # lists in lists get a slice of the time, or they would use all of it
        found = []
        rounds = 4 if depth == 0 else 1
        for turn in range(rounds):
            self.deadline = min(whole, time.monotonic() + ((whole - now) * 0.3 if depth == 0 else 0.15))
            inner_who, inner_at = zip(*examples)
            reach = tuple(start + size[id(s)] for s, start in examples)
            likely = []
            for _, _, _, tokens in self.states(inner_who, inner_at, depth + 1, 500 if depth == 0 else 80, reach=reach):
                got = self.object_list(who, at, counts, tokens, probed) if tokens else None
                if got:
                    used = sum(got[1]) - sum(start for _, start in counts)
                    if used * total / seen > 1.5 * room:
                        continue  # so many of these objects do not fit
                    schema = NEW_FIELD + sum(NEW_FIELD if i == 0 or t != tokens[i - 1] else SAME_FIELD for i, t in enumerate(tokens))
                    likely.append((schema + got[0] / used * min(room, used * total / seen), schema, tokens))
            likely.sort(key=lambda c: c[0])
            self.deadline = min(whole, time.monotonic() + (whole - now) * (0.2 if depth == 0 else 0.03))
            for _, schema, tokens in likely[:12]:
                got = self.object_list(who, at, counts, tokens)
                if got:
                    full = all(len(s.buf) - e <= 3 for s, e in zip(who, got[1]))
                    found.append((got[0] + schema - (20 if full else 0), got[1], ('list', tokens)))
                if time.monotonic() > self.deadline:
                    break
            self.deadline = whole
            found.sort(key=lambda c: c[0])
            if not likely or turn == rounds - 1 or time.monotonic() > whole:
                break
            odd = [e for s, (n, start) in filled for e in self.odd_object(s, start, n, found[0][2][1] if found else likely[0][2]) if e not in examples]
            if not odd:
                break
            examples = examples[:10] + examples[len(filled):][-4:] + odd[:4]
        yield from found[:6]

    def odd_object(self, s, start, n, tokens):
        """The last object before these tokens stop to make sense in a message, and the one after it."""
        usual, before = None, None
        for _ in range(n):
            got = self.replay(tokens, (s,), (start,))
            if not got or usual is not None and got[0] > usual * 0.7:
                return [(s, p) for p in (before, start) if p is not None]
            usual = got[0] if usual is None else usual
            before, start = start, got[1][0]
        return []

    # --- the search

    def tokens_at(self, who, at, depth, objects):
        for kind, code, size in _NUMBERS:
            got = self.number(who, at, kind, code, size)
            if got:
                yield got + ((kind, None),)
        text, stamp = self.text(who, at), self.stamp(who, at)
        if text:
            yield text + (('string', None),)
        if stamp:
            yield stamp + (('stamp', None),)
        counts = self.counts(who, at)
        if counts:
            for kind, code, size in _NUMBERS:
                got = self.number_list(who, at, counts, kind, code, size)
                if got:
                    yield got + (('list', kind),)
            got = self.text_list(who, at, counts)
            if got:
                yield got + (('list', 'string'),)
            if objects and depth < 3 and not text:
                yield from self.object_lists(who, at, counts, depth)

    def states(self, who, at, depth, limit, objects=True, reach=None):
        """Yields (cost, progress, positions, tokens so far).

        Takes turns: the cheapest state, the one that gains most per byte, the least advanced one. The first is
        usually on the right way, the others make sure that a wrong step that looks cheap does not hide it.
        """
        best, done, steps, origin = {at: 0.0}, {}, {}, sum(at)
        queues = [[(0.0, 0.0, at, ())] for _ in range(3)]
        visited = turn = 0
        while visited < limit and any(queues):
            turn += 1
            if not queues[turn % 3]:
                continue
            _, cost, at, tokens = heapq.heappop(queues[turn % 3])
            if cost > best[at] or done.get(at, math.inf) <= cost:
                continue
            done[at] = cost
            visited += 1
            yield cost, sum(at), at, tokens
            if time.monotonic() > self.deadline:
                return
            if at not in steps:
                steps[at] = list(self.tokens_at(who, at, depth, objects))
            for gain, ends, token in steps[at]:
                if reach and any(e > r for e, r in zip(ends, reach)):
                    continue
                same = tokens and tokens[-1] == token
                new = cost + gain + (SAME_FIELD if same else NEW_FIELD)
                if new < best.get(ends, math.inf):
                    best[ends] = new
                    if all(len(s.buf) - e <= 3 for s, e in zip(who, ends)):
                        yield new, sum(ends), ends, tokens + (token,)
                        continue
                    entry = new, ends, tokens + (token,)
                    for queue, key in zip(queues, (new, new / (sum(ends) - origin), sum(ends))):
                        heapq.heappush(queue, (key,) + entry)

    def search(self, objects, limit):
        """Returns (best complete list of tokens or None, best incomplete one)."""
        who = tuple(self.samples)
        done, partial = None, (0.0, ())
        for visited, (cost, _, at, tokens) in enumerate(self.states(who, (0,) * len(who), 0, limit, objects)):
            left = [len(s.buf) - p for s, p in zip(who, at)]
            if max(left) <= 3 and all(n == 0 or len(s.buf) % 4 == 0 for n, s in zip(left, who)):
                cost += sum(pad_cost(s, p, len(s.buf)) for s, p in zip(who, at)) + (12 if any(left) else 0)
                if done is None or cost < done[0]:
                    done = cost, tokens
            elif cost < partial[0]:
                partial = cost, tokens
        return done, partial


def simplify(tokens):
    """Joins tokens into the fields a person would write: Header, Time, Quaternion, fixed arrays."""
    fields = []  # (kind, base, count, sub tokens)
    i = 0
    while i < len(tokens):
        kind, detail = tokens[i]
        if kind == 'stamp' and i + 1 < len(tokens) and tokens[i + 1] == ('string', None):
            fields.append(('header', 'std_msgs/msg/Header', None, None))
            i += 2
            continue
        if kind == 'stamp':
            fields.append(('stamp', 'builtin_interfaces/msg/Time', None, None))
        elif kind == 'list':
            fields.append(('field', None if isinstance(detail, tuple) else detail, SEQUENCE, detail if isinstance(detail, tuple) else None))
        else:
            fields.append(('field', kind, None, None))
        i += 1
    return fields


def is_quaternion(rows):
    """Four numbers of length 1 that are not just a 1 next to zeros (except 0, 0, 0, 1: no rotation)."""
    if any(abs(sum(v * v for v in q) - 1) > 1e-4 for q in rows):
        return False
    return any(max(map(abs, q)) < 0.99999 for q in rows) or all(abs(q[3]) > 0.99999 for q in rows)


def is_covariance(rows, n):
    """A symmetric n x n matrix with positive values on the diagonal."""
    for m in rows:
        if any(m[r * n + c] != m[c * n + r] for r in range(n) for c in range(r)) or any(m[k * n + k] < 0 for k in range(n)):
            return False
    return any(sum(m[k * n + k] > 0 for k in range(n)) >= 2 for m in rows)


def join_runs(fields, columns):
    """Finds quaternions, covariances and long runs in neighboring number fields. columns: sample values per field."""
    out, i, plain = [], 0, []

    def flush():
        if len(plain) > 16:
            out.append(('field', plain[0][1], len(plain), None))
        else:
            out.extend(plain)
        plain.clear()
    while i < len(fields):
        _, base, count, _ = fields[i]
        if count is not None or base not in PRIMITIVES:
            flush()
            out.append(fields[i])
            i += 1
            continue
        if plain and plain[0][1] != base:
            flush()
        special = 0
        if base in ('float64', 'float32'):
            for size, name in ((4, 'orientation'), (36, 'covariance'), (9, 'covariance')):
                if len(fields) - i < size or any(f[1:3] != (base, None) for f in fields[i:i + size]):
                    continue
                rows = list(zip(*columns[i:i + size]))
                if size == 4 and base == 'float64' and is_quaternion(rows):
                    special = size
                    after = (name, 'geometry_msgs/msg/Quaternion', None, None)
                elif size != 4 and is_covariance(rows, 6 if size == 36 else 3):
                    special = size
                    after = (name, base, size, None)
                if special:
                    break
        if special:
            flush()
            out.append(after)
            i += special
        else:
            plain.append(fields[i])
            i += 1
    flush()
    return out


class Guess:
    """A guessed type: its definitions, and whether it explains the whole message."""

    def __init__(self, type_name, tokens, complete, samples):
        self.type = type_name
        self.complete = complete
        self.types = {}
        self.notes = {}
        self._define(type_name, tokens, None if complete else 'rest')
        fields = self.types[type_name]
        # second look: with the values at hand, name the special groups
        scope = Scope([DictSource('guessed', self.types)] + builtin_sources()[:1])
        flat = Layout(type_name, scope)
        rows = [r for r in (self._decode(flat, d) for d in samples) if r]
        if rows and len(flat.leaves) >= 4:
            start, columns = 0, []
            for f in fields:
                width = 3 if f.base.endswith('/Header') else 2 if f.base.endswith('/Time') else 1
                columns.append([r[start] for r in rows])
                start += width
            joined = join_runs([(f.name.rsplit('_', 1)[0], f.base, f.count, None) for f in fields], columns)
            self.types[type_name] = self._named(joined)
        self.scope = scope
        self.layout = Layout(type_name, scope)
        for leaf, values in zip(self.layout.leaves, zip(*[r for r in (self._decode(self.layout, d) for d in samples) if r])):
            self.notes[leaf.path] = self._describe(leaf, values)

    @staticmethod
    def _decode(layout, data):
        try:
            return layout.decode(data)
        except DecodeError:
            return None

    @staticmethod
    def _named(items):
        fields = []
        for n, (name, base, count, _) in enumerate(items, 1):
            if name == 'header' and n == 1:
                fields.append(Field('header', base, None))
            else:
                fields.append(Field(name if name == 'unknown_rest' else '%s_%d' % (name, n), base, count))
        return fields

    def _define(self, name, tokens, rest):
        items = []
        for n, (label, base, count, sub) in enumerate(simplify(tokens), 1):
            if sub is not None:
                base = '%sItem%d' % (name, n)
                self._define(base, sub, None)
            items.append((label, base, count, None))
        if rest:
            items.append(('unknown_rest', 'rest', None, None))
        self.types[name] = self._named(items)

    @staticmethod
    def _describe(leaf, values):
        if leaf.kind in ('value', 'float32'):
            low, high = min(values), max(values)
            text = 'always %.6g' % low if low == high else '%.6g to %.6g' % (low, high)
            return text + (', maybe a bool' if leaf.base == 'uint8' and high == 1 and low >= 0 else '')
        if leaf.kind == 'string':
            seen = list(dict.fromkeys(values))
            return ', '.join(json.dumps(shorten(v, 30), ensure_ascii=False) for v in seen[:3]) + (' ...' if len(seen) > 3 else '')
        if leaf.kind in ('list', 'messages'):
            return '%d to %d elements' % (min(map(len, values)), max(map(len, values)))
        return ''

    def draft(self):
        """{path below the output folder: text of a .msg file}"""
        files = {}
        for name, fields in self.types.items():
            package, kind, stem = name.split('/', 2)
            lines = [GUESSED + ' from the recorded bytes. The original definition was not available.',
                     '# Values and order are right if the exported numbers make sense; the names are placeholders.',
                     '# Rename the fields, then export again with:  --msgs message_definitions', '']
            for f in fields:
                if f.base == 'rest':
                    lines.append(UNEXPLAINED)
                    continue
                base = f.base.replace('/msg/', '/') if f.base.split('/')[0] != package else f.base.rsplit('/', 1)[-1]
                array = '' if f.count is None else '[]' if f.count == SEQUENCE else '[%d]' % f.count
                note = self.notes.get(f.name, '') if name == self.type else ''
                lines.append(('%s%s %s ' % (base, array, f.name)).ljust(44) + ('# ' + note if note else ''))
            files['%s/%s/%s.msg' % (package, kind, stem)] = '\n'.join(s.rstrip() + ' ' if s and s[0] != '#' and '#' not in s else s for s in lines) + '\n'
        return files


def pick_samples(pool, count):
    """A mix of neighbors in time and of different lengths, preferring short messages."""
    pool = [p for p in pool if len(p[1]) <= MAX_GUESS_BYTES] or pool[:3]
    count = max(4, min(count, 8 * MAX_GUESS_BYTES // (1 + sorted(len(p[1]) for p in pool)[len(pool) // 2])))
    by_size = {}
    for p in pool:
        by_size.setdefault(len(p[1]), p)
    sizes = sorted(by_size)
    chosen = {by_size[sizes[k * (len(sizes) - 1) // max(1, count // 2 - 1)]] for k in range(count // 2)}
    typical = sizes[len(sizes) // 2]
    for p in pool:
        if len(chosen) >= count:
            break
        if len(p[1]) <= typical:
            chosen.add(p)
    return sorted(chosen, key=lambda p: p[0])


def guess_type(type_name, pool, seconds=12.0):
    """Works out the layout of an unknown type from [(time, data)]. Returns a Guess or None."""
    pool = [(ts, d) for ts, d in pool if len(d) > 4 and d[0] == 0 and d[1] in (0, 1)]
    if not pool:
        return None
    parts = [re.sub(r'\W', '_', p)[:80] for p in type_name.split('/')]  # the draft is stored under this name, and in a damaged bag it can be anything
    if len(parts) == 3 and all(parts):
        type_name = '/'.join(parts)
    else:
        type_name = '%s/msg/%s' % (parts[0] if len(parts) > 1 and parts[0] else 'unknown_msgs', parts[-1] or 'Unknown')
    deadline = time.monotonic() + seconds
    chosen = pick_samples(pool, 12)
    data = [d for _, d in pool]
    best = None
    for _ in range(3):
        guesser = Guesser([Sample(d, ts) for ts, d in chosen], deadline)
        limit = 4000
        guesser.deadline = time.monotonic() + (deadline - time.monotonic()) * 0.25
        done, partial = guesser.search(False, limit)
        guesser.deadline = deadline
        if done is None or len({len(d) for _, d in chosen}) > 1:
            deeper, partial2 = guesser.search(True, 600)
            if deeper and (done is None or deeper[0] < done[0]):
                done = deeper
            partial = min(partial, partial2, key=lambda p: p[0])
        if done is None or done[0] > -8.0 * len(chosen):
            break
        guess = Guess(type_name, done[1], True, data)
        failed = [p for p in pool if fit(guess.layout, [p[1]])[0] < 1]
        if best is None or len(failed) < best[0]:
            best = len(failed), guess
        if not failed or time.monotonic() > deadline:
            break
        chosen = sorted(set(chosen[:9] + failed[:4]), key=lambda p: p[0])
    if best and best[0] <= len(pool) * 0.05:
        return best[1]
    # Not explained completely: use the part that is certain and keep the rest as raw bytes
    tokens = partial[1] if done is None else ()
    if tokens and partial[0] < -20.0 * len(chosen):
        guess = Guess(type_name, tokens, False, data)
        if fit(guess.layout, data)[0] > 0.95:
            return guess
    return None


def layout_tokens(layout):
    """A known layout in the form that the Guesser works with, or None if it has something the Guesser does not know."""
    small = {8: 'int64', 4: 'int32', 2: 'int16', 1: 'uint8'}

    def fields(name):
        out = []
        for f in layout.scope.get(name):
            if f.base in PRIMITIVES:
                one = [(f.base if f.base.startswith('float') else small[PRIMITIVES[f.base][1]], None)]
            elif f.base == 'string':
                one = [('string', None)]
            elif f.base.endswith('/Time'):
                one = [('stamp', None)]
            else:
                one = fields(f.base)
            if f.count is None:
                out += one
            elif f.count != SEQUENCE:
                out += one * f.count
            else:
                out.append(('list', one[0][0] if len(one) == 1 and one[0][0] not in ('stamp', 'list') else tuple(one)))
        return out
    try:
        return fields(layout.name)
    except (UnknownType, KeyError, IndexError):
        return None


def layout_cost(layout, samples):
    """How ordinary the values are if the samples have this layout, in bits. Below 0 is plausible."""
    guesser = Guesser([Sample(d, ts) for ts, d in samples[:12]], math.inf)
    who, tokens = tuple(guesser.samples), layout_tokens(layout)
    at, cost = (0,) * len(who), 0.0
    for token in [math.inf] if tokens is None else tokens:
        got = tokens and guesser.apply(token, who, at)
        if not got and token == ('stamp', None):  # a time that is not set
            got = guesser.replay([('int32', None)] * 2, who, at)
            got = got and (got[0] + 20, got[1])
        if not got:
            return math.inf
        cost += got[0] + 1
        at = got[1]
    return cost


# ---------------------------------------------------------------------------------------------
# Finding the layout of a topic
# ---------------------------------------------------------------------------------------------

class Resolved:
    """How the messages of one topic will be read."""

    def __init__(self, layout, source, wchar=4, share=1.0, guess=None, note=''):
        self.layout, self.source, self.wchar, self.share, self.guess, self.note = layout, source, wchar, share, guess, note

    def decode(self, data):
        return self.layout.decode(data, wchar=self.wchar)


NO_DEFINITION = 'no definition of '


def resolve(bag, topic, library, guess=True):
    """Picks the first known layout that matches the recorded bytes, or guesses one."""
    timed = bag.samples(topic)
    samples = [data for _, data in timed]
    best, best_fit = None, None
    for layout, label in library.layouts(topic.type):
        share, exact, wchar = fit(layout, samples) if samples else (1.0, 1.0, 4)
        if best is None or (share, exact) > best_fit:
            best, best_fit = Resolved(layout, label, wchar, share), (share, exact)
        if exact == 1.0:
            break
    if best and best.share >= 0.5:
        return best
    if best:
        note = 'the known definition of %s (%s) does not match the recorded data' % (topic.type, best.source)
    else:
        note = NO_DEFINITION + (library.missing(topic.type) or topic.type)
    if guess and topic.format == 'cdr' or guess and samples and samples[0][:1] == b'\0':
        if topic.key not in library.guesses:
            library.guesses[topic.key] = guess_type(topic.type, bag.samples(topic, 200))
        found = library.guesses[topic.key]
        if found:
            return Resolved(found.layout, 'guessed' if found.complete else 'partly guessed', guess=found, note=note)
    return Resolved(None, 'unknown', note=note)


# ---------------------------------------------------------------------------------------------
# Writing CSV, JSONL and binary files
# ---------------------------------------------------------------------------------------------

INLINE_BYTES = 256       # longer binary data goes to files
MAX_EXPANDED = 512       # columns one array may take
TIME_COLUMNS = ['bag_time_ns', 'bag_time_iso', 'elapsed_s']


def measure(values, leaves, prefix, longest):
    """Records the longest length of every variable array."""
    for v, leaf in zip(values, leaves):
        if leaf.kind in ('list', 'bytes', 'messages'):
            path = prefix + leaf.path
            if len(v) > longest.get(path, -1):
                longest[path] = len(v)
            if leaf.kind == 'messages':
                for item in v:
                    measure(item, leaf.sub.leaves, path + '[].', longest)


def has_binary(bag, topic, layout):
    """Does the topic have images or other data that goes to files?"""
    return bool(layout) and any(leaf.kind == 'bytes' for leaf in layout.leaves) and any(len(d) > INLINE_BYTES for _, d in bag.samples(topic, 8))


class Columns:
    """Turns the flat values of a message into the cells of one CSV row."""

    def __init__(self, leaves, longest, limit, prefix='', pattern=''):
        self.names = []
        self.slots = []  # (leaf, mode, repeat, sub columns, pattern)
        for leaf in leaves:
            path, mode, repeat, sub = prefix + leaf.path, leaf.kind, 0, None
            full = pattern + leaf.path
            if leaf.kind in ('list', 'bytes', 'messages'):
                size = longest.get(full, 0)
                mode = 'binary' if leaf.kind == 'bytes' and size > INLINE_BYTES else 'json'
                if 0 < size <= limit:
                    if leaf.kind == 'messages':
                        sub = [Columns(leaf.sub.leaves, longest, limit, '%s[%d].' % (path, i), full + '[].') for i in range(size)]
                        width = sum(len(s.names) for s in sub)
                    else:
                        width = size
                    if width <= MAX_EXPANDED:
                        mode, repeat = 'expand', size
                    else:
                        sub = None
            if mode == 'expand':
                self.names += [n for s in sub for n in s.names] if sub else ['%s[%d]' % (path, i) for i in range(repeat)]
            else:
                self.names.append(path)
            self.slots.append((leaf, mode, repeat, sub, full))
        self.plain = all(mode in ('value', 'string') for _, mode, *_ in self.slots)

    def row(self, values, store, small):
        if self.plain:
            return values
        out = []
        for v, (leaf, mode, repeat, sub, full) in zip(values, self.slots):
            if mode in ('value', 'string'):
                out.append(v)
            elif mode == 'float32':
                out.append(short_float32(v))
            elif mode == 'hex':
                out.append(v.hex())
            elif mode == 'binary':
                out.append(store(full, v))
            elif mode == 'json':
                if leaf.kind == 'messages':
                    v = [to_json(leaf.sub.tree, item, small) for item in v]
                else:
                    v = [json_value(x, leaf.base) for x in v]
                out.append(dump_json(v))
            elif sub:
                for i, s in enumerate(sub):
                    out += s.row(v[i], store, small) if i < len(v) else [''] * len(s.names)
            else:
                cells = [short_float32(x) for x in v] if leaf.base == 'float32' else list(v)
                out += cells + [''] * (repeat - len(cells))
        return out


def png_bytes(width, height, step, encoding, big_endian, data):
    """Returns a PNG file, or None if the encoding has no direct PNG form."""
    encoding = encoding.lower()
    kinds = {'mono8': (0, 8, 1), '8uc1': (0, 8, 1), 'rgb8': (2, 8, 3), 'bgr8': (2, 8, 3), '8uc3': (2, 8, 3), 'rgba8': (6, 8, 4),
             'bgra8': (6, 8, 4), '8uc4': (6, 8, 4), 'mono16': (0, 16, 2), '16uc1': (0, 16, 2)}
    color, depth, size = kinds.get(encoding, (0, 8, 1) if re.match(r'bayer_\w+8$', encoding) else (None, 0, 0))
    line = width * size
    step = step or line
    if color is None or not line or not height or step < line or len(data) < step * (height - 1) + line:
        return None
    pixels = bytearray(b''.join(data[y * step:y * step + line] for y in range(height)))
    if encoding in ('bgr8', '8uc3', 'bgra8', '8uc4'):
        pixels[0::size], pixels[2::size] = pixels[2::size], pixels[0::size]
    if depth == 16 and not big_endian:
        pixels[0::2], pixels[1::2] = pixels[1::2], pixels[0::2]
    raw = b''.join(b'\0' + pixels[y * line:(y + 1) * line] for y in range(height))

    def chunk(tag, body):
        return struct.pack('>I', len(body)) + tag + body + struct.pack('>I', zlib.crc32(tag + body))
    return (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', width, height, depth, color, 0, 0, 0))
            + chunk(b'IDAT', zlib.compress(raw, 1)) + chunk(b'IEND', b''))


def pcd_bytes(msg, data):
    """Returns a binary PCD file, or None if the cloud has no direct PCD form."""
    kinds = {1: ('I', 1), 2: ('U', 1), 3: ('I', 2), 4: ('U', 2), 5: ('I', 4), 6: ('U', 4), 7: ('F', 4), 8: ('F', 8)}
    width, height, step, row_step = msg['width'], msg['height'], msg['point_step'], msg['row_step']
    columns, pos = [], 0
    for f in sorted(msg['fields'], key=lambda f: f['offset']):
        kind, size = kinds.get(f['datatype'], (None, 0))
        if kind is None or f['offset'] < pos:
            return None
        if f['offset'] > pos:
            columns.append(('_', 1, 'U', f['offset'] - pos))
        count = max(1, f['count'])
        columns.append((re.sub(r'\s', '_', f['name']) or '_', size, kind, count))
        pos = f['offset'] + size * count
    if step > pos:
        columns.append(('_', 1, 'U', step - pos))
    if msg['is_bigendian'] or not step or pos > step or len(data) < width * height * step:
        return None
    if row_step > width * step:
        data = b''.join(data[y * row_step:y * row_step + width * step] for y in range(height))
    names, sizes, types, counts = zip(*columns)
    head = ('# .PCD v0.7 - Point Cloud Data file format\nVERSION 0.7\nFIELDS %s\nSIZE %s\nTYPE %s\nCOUNT %s\nWIDTH %d\nHEIGHT %d\n'
            'VIEWPOINT 0 0 0 1 0 0 0\nPOINTS %d\nDATA binary\n') % (
                ' '.join(names), ' '.join(map(str, sizes)), ' '.join(types), ' '.join(map(str, counts)), width, height, width * height)
    return head.encode() + data[:width * height * step]


class BinaryWriter:
    """Decides what happens to image, point cloud and other large binary data."""

    def __init__(self, mode, out_dir, folder, topic):
        self.mode, self.out_dir, self.folder, self.topic = mode, out_dir, folder, topic
        self.message = None   # (index, time, function that gives the whole message as a dict)
        self.names = set()    # of the files
        self.part = 0

    def begin(self, index, ts, as_dict):
        self.message = (index, ts, as_dict)
        self.part = 0

    def store(self, path, data):
        if self.mode == 'skip' or not data:
            return '<%d bytes>' % len(data)
        if self.mode == 'hex':
            return data.hex()
        ending, content = self.convert(path, data)
        index, ts, _ = self.message
        name = '%06d_%d%s%s' % (index, ts, '' if path == 'data' else '_%d_%s' % (self.part, re.sub(r'\W+', '_', path).strip('_')), ending)
        self.part += 1
        folder = self.out_dir / self.folder
        folder.mkdir(exist_ok=True)
        (folder / name).write_bytes(content)
        self.names.add(name)
        return '%s/%s' % (self.folder, name)

    def convert(self, path, data):
        made = None
        if path == 'data' and self.topic.type in ('sensor_msgs/msg/Image', 'sensor_msgs/msg/PointCloud2'):
            msg = self.message[2]()
            if self.topic.type.endswith('Image'):
                made = png_bytes(msg['width'], msg['height'], msg['step'], msg['encoding'], msg['is_bigendian'], data)
                return ('.png', made) if made else ('.bin', data)
            made = pcd_bytes(msg, data)
            return ('.pcd', made) if made else ('.bin', data)
        for magic, ending in ((b'\xff\xd8\xff', '.jpg'), (b'\x89PNG', '.png'), (b'RIFF', '.webp'), (b'II*\0', '.tiff')):
            if data.startswith(magic):
                return ending, data
        return '.bin', data


class TopicWriter:
    """Writes one topic. Files get their final name only when they are complete."""

    def __init__(self, topic, resolved, stem, out_dir, formats, binary, zero, longest, limit):
        self.topic, self.resolved, self.zero = topic, resolved, zero
        self.rows = 0
        self.open_files = []
        self.binary = BinaryWriter(binary, out_dir, stem, topic)
        self.csv = self.json = self.columns = None
        layout = resolved.layout
        if 'csv' in formats:
            f = self._open(out_dir / (stem + '.csv'))
            self.csv = csv.writer(f, lineterminator='\n')
            if layout:
                self.columns = Columns(layout.leaves, longest, limit)
            self.csv.writerow(TIME_COLUMNS + (self.columns.names if layout else ['size_bytes', 'raw_cdr_hex']))
        if 'jsonl' in formats:
            self.json = self._open(out_dir / (stem + '.jsonl'))

    def _open(self, path):
        f = open(str(path) + '.part', 'w', newline='', encoding='utf-8')
        self.open_files.append((f, path))
        return f

    def write(self, ts, data, values):
        layout = self.resolved.layout
        self.binary.begin(self.rows, ts, lambda: to_json(layout.tree, values, lambda p, b: None))
        times = [ts, iso_time(ts), seconds_text(ts - self.zero)]
        saved = {}

        def store(path, blob):  # CSV and JSONL share one binary file
            if id(blob) not in saved:
                saved[id(blob)] = self.binary.store(path, blob)
            return saved[id(blob)]

        def small(path, blob):
            return list(blob) if len(blob) <= INLINE_BYTES else store(path, blob)
        if self.csv:
            self.csv.writerow(times + (self.columns.row(values, store, small) if layout else [len(data), data.hex()]))
        if self.json:
            msg = to_json(layout.tree, values, small) if layout else {'raw_cdr_hex': data.hex()}
            self.json.write(dump_json({'bag_time_ns': ts, 'bag_time_iso': times[1], 'msg': msg}) + '\n')
        self.rows += 1

    def finish(self):
        for f, path in self.open_files:
            f.close()
            os.replace(str(path) + '.part', path)
        self.open_files = []

    def abandon(self):
        for f, _ in self.open_files:
            f.close()
        self.open_files = []


# ---------------------------------------------------------------------------------------------
# Export
# ---------------------------------------------------------------------------------------------

BATCH = 150  # topics written at the same time, to stay below the limit of open files


class Options:
    """What to export and how. The defaults are the defaults of the command line."""

    def __init__(self, out_dir, topics=None, formats=('csv',), start=None, end=None, binary='files', array_columns=32, force=False,
                 library=None, guess=True, settings=None, left_out=None, replaces=None):
        self.out_dir, self.topics, self.formats, self.start, self.end = Path(out_dir), topics, formats, start, end
        self.binary, self.array_columns, self.force, self.library, self.guess = binary, array_columns, force, library, guess
        self.settings = settings  # what the user asked for, see Choices.record(). It is written into the report
        self.left_out = left_out  # topics that are missing because they are not ROS 2 data. None: all of them, if all topics are exported
        self.replaces = replaces  # what read_report() says about the earlier export in this folder that this one takes the place of


class Choices:
    """What to export and how, before the bag is known: the options of the command line."""

    def __init__(self, formats=('csv',), topics=None, exclude=None, start=None, end=None, binary='files', array_columns=32, guess=True, msgs=()):
        self.formats, self.topics, self.exclude, self.start, self.end = tuple(formats), topics, exclude, start, end
        self.binary, self.array_columns, self.guess, self.msgs = binary, array_columns, guess, [os.path.abspath(os.path.expanduser(str(m))) for m in msgs]
        self.digests = {}  # of the folders with definitions, because a workspace can be large

    def record(self):
        """The choices as they are written into the report. Two exports of a bag with the same_settings() have the same content."""
        for path in self.msgs:
            self.digests.setdefault(path, definitions_digest(path))
        return {'topics': list(self.topics) if self.topics else 'all', 'exclude': list(self.exclude or ()), 'formats': sorted(set(self.formats)),
                'start': self.start, 'end': self.end, 'binary': self.binary, 'array_columns': self.array_columns, 'guess': self.guess,
                'definitions': {path: self.digests[path] for path in self.msgs}}

    def options(self, bag, out, force=False, missing=None, replaces=None):
        return Options(out, select_topics(bag, self.topics, self.exclude, missing), self.formats, parse_time(self.start, bag), parse_time(self.end, bag),
                       self.binary, self.array_columns, force, Library(self.msgs, bag.definitions()), self.guess, self.record(),
                       missed_topics(bag, self.topics, self.exclude), replaces)


def same_settings(one, other, but=()):
    """Compares two records. Where definitions are does not matter, only what they say."""
    def plain(record):
        found = record.get('definitions')
        return {k: v for k, v in dict(record, definitions=list(found.values()) if isinstance(found, dict) else found).items() if k not in but}
    return plain(one) == plain(other)


REPORT = 'export_report.json'  # of a finished export. While one runs, REPORT + '.part' says from which bag it is


def write_whole(path, text):
    """Writes a text file that is complete or not there at all."""
    new = path.with_name(path.name + '.new')
    try:
        new.write_bytes(text.encode('utf-8', 'backslashreplace'))  # a file name need not be text. In JSON this is a valid escape
        os.replace(str(new), str(path))
    except BaseException:
        with contextlib.suppress(OSError):
            new.unlink()
        raise


def file_stems(topics):
    """A distinct, portable file name for every topic, also on disks that ignore upper and lower case."""
    used = {'undecoded_messages', 'export_report', 'message_definitions'}
    stems = {}
    for t in topics:
        base = re.sub(r'[^\w.-]', '_', t.name.strip('/').replace('/', '__'))[:180] or 'topic'
        stem, n = base, 1
        while stem.lower() in used:
            n += 1
            stem = '%s_%d' % (base, n)
        used.add(stem.lower())
        stems[t.key] = stem
    return stems


def matches(name, pattern):
    """Is this the topic with this name, or one of those that a pattern such as /camera/* means?"""
    return name in (pattern, '/' + pattern) or fnmatch.fnmatchcase(name, pattern)


def select_topics(bag, include, exclude=(), missing=None):
    """Topics whose name matches a name or a pattern such as /camera/*. Patterns without a topic are an error, or go into the list missing."""
    topics = list(bag.topics.values())
    if include:
        chosen = []
        for pattern in include:
            hits = [t for t in topics if matches(t.name, pattern)]
            other = [t for t in bag.left_out if matches(t[0], pattern)]
            if not hits and other:
                if missing is None:
                    raise BagError('%s is not ROS 2 data (it is stored as %s), so it cannot be exported.' % other[0])
            elif not hits and missing is not None:
                missing.append(pattern)
            elif not hits:
                raise BagError('No topic matches "%s". The bag has:\n%s' % (pattern, '\n'.join('  ' + t.name for t in topics)))
            chosen += hits
        topics = [t for t in topics if t in chosen]
    return [t for t in topics if not any(fnmatch.fnmatchcase(t.name, p) for p in exclude or ())]


def missed_topics(bag, include, exclude=()):
    """The topics that select_topics() would have chosen if they were ROS 2 data."""
    return [t for t in bag.left_out if (not include or any(matches(t[0], p) for p in include))
            and not any(fnmatch.fnmatchcase(t[0], p) for p in exclude or ())]


def check_out_dir(options):
    out = options.out_dir
    there = next((p for p in (out, *out.parents) if p.exists()), None)
    if there and not there.is_dir():
        raise BagError('%s is a file, not a folder.' % there)
    if out.is_dir() and any(out.iterdir()) and not options.force:
        raise BagError('%s already has files in it. Choose another folder, or add --force to replace files of the same name.' % out)


def held_by_windows(folder):
    """A mutex that belongs to this folder, as a function that gives it back. Windows does the same when the program ends."""
    import ctypes
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.CreateMutexW.restype = ctypes.c_void_p
    kernel.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p]
    kernel.CloseHandle.argtypes = [ctypes.c_void_p]
    name = os.path.normcase(os.path.realpath(str(folder)))
    handle = kernel.CreateMutexW(None, 0, 'Global\\ros2bag2csv-' + hashlib.sha256(name.encode('utf-8', 'surrogatepass')).hexdigest())
    error = ctypes.get_last_error()
    if handle and error != 183:  # ERROR_ALREADY_EXISTS
        return lambda: kernel.CloseHandle(handle)
    if handle:
        kernel.CloseHandle(handle)
    if handle or error == 5:  # ERROR_ACCESS_DENIED: it belongs to another user
        raise BlockingIOError
    raise ctypes.WinError(error)


def held_by_unix(folder):
    """A lock on the folder itself, as a function that gives it back."""
    held = os.open(str(folder), os.O_RDONLY)
    try:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BaseException:
        os.close(held)
        raise
    return lambda: os.close(held)


@contextlib.contextmanager
def claimed(out):
    """Makes a folder and keeps other exports out of it for as long as this one runs. If the program ends in between, the system ends the claim."""
    new, release = not out.exists(), None
    out.mkdir(parents=True, exist_ok=True)
    try:
        try:
            release = held_by_unix(out) if fcntl else held_by_windows(out)
        except BlockingIOError:
            raise BagError('Another export is writing to %s. Wait until it is finished, or choose another folder.' % out) from None
        except OSError:  # not every disk can do this
            pass
        yield
    finally:
        if release:
            release()
        if new:
            with contextlib.suppress(OSError):  # only works if nothing was written
                out.rmdir()


def export(bag, options):
    """Exports a bag, repairing copies of damaged files on the way. Returns the report as a dict."""
    check_out_dir(options)
    if bag.damaged:
        repair_for_reading(bag)
    with claimed(options.out_dir):
        check_out_dir(options)  # another export may have been faster
        if options.replaces is not None and read_report(options.out_dir) != options.replaces:
            raise BagError('Another export was written to %s in the meantime.' % options.out_dir)
        try:
            return export_once(bag, options)
        except sqlite3.DatabaseError:  # damage that only shows when a message is read
            repair_for_reading(bag, [f for f in bag.files if not f.salvaged and not f.verify()])
            return export_once(bag, options)


def repair_for_reading(bag, files=None):
    for f in bag.damaged if files is None else files:
        warn('%s is damaged (%s). Working with %s.' % (f.path.name, f.damage, 'a repaired temporary copy' if f.storage == 'sqlite3' else 'what can be saved'))
    bag.repair(files)
    if not bag.count:
        raise BagError(nothing_left(bag))
    for line in repair_summary(bag):
        warn(line)


def nothing_left(bag):
    if all((f.salvaged or {}).get('unfinished') and not f.salvaged['skipped_bytes'] for f in bag.files):
        return 'The recorder stopped before it had saved a message, so there is nothing to recover in %s.' % bag.root
    return 'There is nothing left to recover in %s.' % bag.root


def repair_summary(bag):
    """What the repair could and could not bring back, as a list of texts."""
    lines = []
    for f in bag.files:
        if not f.salvaged:
            continue
        s = f.salvaged
        lines.append('%s: recovered %s%s.' % (f.path.name, plural(s['messages'], 'message'),
                                              ', and %s that are not ROS 2 data' % format(s['others'], ',') if s.get('others') else ''))
        if s['missing']:
            lines.append('%s: %s could not be recovered.' % (f.path.name, plural(s['missing'], 'message')))
        if s['cut_bytes']:
            lines.append('%s: the end of the file is missing (%s), with the messages that were stored there.' % (f.path.name, human_size(s['cut_bytes'])))
        elif s.get('unfinished'):
            lines.append('%s: the recorder did not finish the file. How many messages are lost at its end is not known.' % f.path.name)
        if s.get('skipped_bytes') and not s['missing']:
            lines.append('%s: %s in the file made no sense and were left out.' % (f.path.name, human_size(s['skipped_bytes'])))
        if s.get('uncounted') and not s.get('unfinished'):
            lines.append('%s: %s could not be read to the end. How many messages were lost there is not known.' % (f.path.name, plural(s['uncounted'], 'block')))
        if s.get('doubtful'):
            lines.append('%s: values in %s may be wrong, because that part of the file is damaged.' % (f.path.name, plural(s['doubtful'], 'message')))
        for t in f.renamed:
            similar = t.get('other_possible_types')
            lines.append('The name of a topic was lost. It is now %s (%s%s).' % (t['topic'], t['type'], ', from the metadata' if 'from' in t else
                         ', recognized from the data' + (', or ' + ', '.join(similar[:3]) if similar else '')))
    expected = bag.metadata.get('message_count')
    if lines and isinstance(expected, int) and expected > bag.count + sum(sum(f.left_out_counts.values()) for f in bag.files):
        lines.append('metadata.yaml lists %s, so %s of them are back.' % (plural(expected, 'message'), format(bag.count, ',')))
    return lines


def export_once(bag, options):
    if options.topics is None:
        topics = list(bag.topics.values())
    else:  # after a repair the topics are new objects
        topics = [bag.topics[t.key] for t in options.topics if t.key in bag.topics]
    filled = [t for t in topics if t.count]
    library = options.library or Library(bag_types=bag.definitions())
    begun = time.monotonic()
    resolved = {}
    progress = Progress('Reading layouts', len(filled), 'topics')
    for n, t in enumerate(filled):
        progress.update(n)
        resolved[t.key] = resolve(bag, t, library, options.guess)
    progress.close()
    out = options.out_dir
    unfinished = out / (REPORT + '.part')
    stems = file_stems(topics)
    earlier = tables_of(options.replaces[0]) if options.replaces else set()
    planned = {'%s.%s' % (stems[t.key], f) for t in filled for f in options.formats} | {REJECTED}
    write_whole(unfinished, json.dumps(dict(bag.origin, state='This export is not finished.', files=sorted(earlier | planned)), indent=2, ensure_ascii=False) + '\n')
    with contextlib.suppress(FileNotFoundError):  # a report means that the export is complete, so an old one must not stay while files are replaced
        (out / REPORT).unlink()
    rejected = Rejected(out)
    writers = []
    results, pictures = {}, {}
    try:
        for k in range(0, len(filled), BATCH):
            batch = filled[k:k + BATCH]
            longest = scan_arrays(bag, [t for t in batch if resolved[t.key].layout and resolved[t.key].layout.has_lists], resolved, options)
            writers = {t.key: TopicWriter(t, resolved[t.key], stems[t.key], out, options.formats, options.binary, bag.start,
                                          longest.get(t.key, {}), options.array_columns) for t in batch}
            progress = Progress('Exporting', sum(t.count for t in batch))
            for n, (ts, topic, data) in enumerate(bag.messages(batch, options.start, options.end)):
                progress.update(n)
                writer = writers[topic.key]
                data = unpack(data)
                values = None
                if writer.resolved.layout:
                    try:
                        values = writer.resolved.decode(data)
                    except DecodeError as e:
                        rejected.add(topic, ts, str(e), data)
                        continue
                writer.write(ts, data, values)
            progress.close()
            for key, w in writers.items():
                w.finish()
                results[key], pictures[stems[key]] = (w.rows, len(w.binary.names)), w.binary.names
            writers = {}
    finally:
        for w in writers.values() if writers else ():
            w.abandon()
        rejected.close()
    for r in resolved.values():
        for name, text in r.guess.draft().items() if r.guess else ():
            path = out / 'message_definitions' / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, 'utf-8')
    report = dict({'tool': 'ros2bag2csv ' + __version__}, **bag.origin)
    report.update({
        'repaired': [f.path.name for f in bag.files if f.salvaged], 'start_ns': bag.start, 'end_ns': bag.end,
        'seconds': round(time.monotonic() - begun, 1), 'settings': options.settings, 'topics': []})
    for t in topics:
        r = resolved.get(t.key)
        rows, files = results.get(t.key, (0, 0))
        report['topics'].append({
            'topic': t.name, 'type': t.type, 'messages': t.count, 'exported': rows, 'undecoded': rejected.counts.get(t.key, 0),
            'files': ['%s.%s' % (stems[t.key], f) for f in options.formats] if t.key in results else [], 'binary_files': files,
            'layout_source': 'no messages' if r is None else r.source if r.layout else 'raw bytes', 'note': r.note if r else ''})
    left_out = options.left_out if options.left_out is not None else [] if options.topics else bag.left_out
    if left_out:
        report['left_out'] = [{'topic': name, 'encoding': encoding} for name, encoding in left_out]
    for name, found in (('conflicts', bag.conflicts(filled)), ('missing_files', bag.missing_files())):
        if found:
            report[name] = found
    remove_earlier(out, earlier, report, pictures)
    write_whole(out / REPORT, json.dumps(report, indent=2, ensure_ascii=False) + '\n')
    unfinished.unlink()
    return report


REJECTED = 'undecoded_messages.csv'
PICTURE = re.compile(r'\d{6,}_\d+(_\d+_\w*)?\.\w+')  # as BinaryWriter names them


def tables_of(report):
    """The tables that an export has written, from its report or from the note of one that was stopped. Reports can be edited, so only plain names count."""
    if not report:
        return set()
    topics = [t for t in report.get('topics') or () if isinstance(t, dict)]
    names = [f for source in [report] + topics for f in source.get('files') or ()] + [REJECTED for t in topics if t.get('undecoded')]
    return {n for n in names if isinstance(n, str) and n.endswith(('.csv', '.jsonl')) and not re.search(r'[/\\\0]', n)}


def remove_earlier(out, tables, report, pictures):
    """Removes what is left of an export that was replaced: tables and pictures that the new one does not have. Everything else in the folder stays."""
    for name in tables - tables_of(report):
        for path in (out / name, out / (name + '.part')):
            with contextlib.suppress(OSError):
                path.unlink()
    for stem in {name.rsplit('.', 1)[0] for name in tables}:
        folder = out / stem
        with contextlib.suppress(OSError):  # most topics have no such folder
            for name in os.listdir(str(folder)):
                if PICTURE.fullmatch(name) and name not in pictures.get(stem, ()):
                    (folder / name).unlink()
            folder.rmdir()


class Rejected:
    """undecoded_messages.csv: messages that do not match their type, kept as raw bytes."""

    def __init__(self, out_dir):
        self.path = out_dir / REJECTED
        self.file = None
        self.counts = collections.Counter()

    def add(self, topic, ts, reason, data):
        if not self.file:
            self.file = open(self.path, 'w', newline='', encoding='utf-8')
            self.csv = csv.writer(self.file, lineterminator='\n')
            self.csv.writerow(['topic', 'type', 'bag_time_ns', 'reason', 'raw_cdr_hex'])
        self.counts[topic.key] += 1
        self.csv.writerow([topic.name, topic.type, ts, reason, data.hex()])

    def close(self):
        if self.file:
            self.file.close()


def scan_arrays(bag, topics, resolved, options):
    """First pass: how many columns does the longest array of each topic need?"""
    longest = {t.key: {} for t in topics}
    if topics and 'csv' in options.formats:
        progress = Progress('Measuring arrays', sum(t.count for t in topics))
        for n, (_, topic, data) in enumerate(bag.messages(topics, options.start, options.end)):
            progress.update(n)
            r = resolved[topic.key]
            try:
                measure(r.decode(unpack(data)), r.layout.leaves, '', longest[topic.key])
            except DecodeError:
                pass
        progress.close()
    return longest


def shortcomings(report):
    """What is missing in an export, as a list of texts. Empty if it is complete."""
    done = [t for t in report['topics'] if t['files']]
    lost = sum(t['undecoded'] for t in done)
    partly, raw = [[t['topic'] for t in done if t['layout_source'] == source] for source in ('partly guessed', 'raw bytes')]
    lines = ['%s was damaged, so a repaired copy was exported.' % ', '.join(report['repaired'])] if report['repaired'] else []
    lines += ['%s could not be decoded. The raw bytes are in undecoded_messages.csv.' % plural(lost, 'message')] if lost else []
    lines += ['Only the first part of each message could be explained: %s' % ', '.join(partly)] if partly else []
    lines += ['Raw bytes only, because no layout was found: %s' % ', '.join(raw)] if raw else []
    lines += [not_ros([(t['topic'], t['encoding']) for t in report['left_out']])] if report.get('left_out') else []
    return lines + flaws(report)


def flaws(report):
    """What was wrong with the recording before the export, as a list of texts. Damage is not part of it."""
    gone = report.get('missing_files')
    return (['%s of the recording %s missing: %s' % (plural(len(gone), 'file'), 'is' if len(gone) == 1 else 'are', ', '.join(gone))] if gone else []) + list(report.get('conflicts', ()))


def guesses(report):
    """What to check in an export that is complete, as a list of texts."""
    guessed = [t['topic'] for t in report['topics'] if t['layout_source'] == 'guessed' and t['files']]
    return ['The layout was worked out from the data, so check the values: %s' % ', '.join(guessed)] if guessed else []


def show_report(report, out_dir):
    """Prints the result of an export. Returns the exit code."""
    done = [t for t in report['topics'] if t['files']]
    say(paint('Exported %s from %s to %s' % (plural(sum(t['exported'] for t in done), 'message'), plural(len(done), 'topic'), out_dir), 'green'))
    lost = sum(t['undecoded'] for t in done)
    if lost:
        warn('%s could not be decoded. The raw bytes are in undecoded_messages.csv.' % plural(lost, 'message'))
    for line in flaws(report):
        warn(line)
    guessed = [t for t in done if t['layout_source'] in ('guessed', 'partly guessed')]
    if guessed:
        warn('%s without a usable definition. The layout was guessed from the data, so check these files:' % plural(len(guessed), 'topic'))
        for t in guessed:
            say('    %s  %s%s' % (t['topic'], t['type'], '  (the end of each message stays raw hex)' if t['layout_source'] == 'partly guessed' else ''))
            if 'does not match' in t['note']:
                say('      ' + t['note'])
        say('    Rename the fields in %s and export again with --msgs %s' % (Path(out_dir, 'message_definitions'), Path(out_dir, 'message_definitions')))
    raw = [t for t in done if t['layout_source'] == 'raw bytes']
    if raw:
        warn('No layout found for %s, so only raw bytes were written: %s' % (plural(len(raw), 'topic'), ', '.join(t['topic'] for t in raw)))
    return EXIT_INCOMPLETE if shortcomings(report) else EXIT_OK


# ---------------------------------------------------------------------------------------------
# Many bags
# ---------------------------------------------------------------------------------------------

Found = collections.namedtuple('Found', 'path title size files changed')  # title: the path below the folder that was searched
Search = collections.namedtuple('Search', 'root bags unreadable empty')  # the last two: titles of folders. empty: with metadata, but without a recording


def bag_name(path):
    """The name of a bag from its folder or its file."""
    path = Path(path)
    return path.name if path.is_dir() else BAG_FILE.sub('', path.name)


def is_bag_folder(folder, names):
    """Are these files in a folder the parts of one bag? Otherwise each of them is a bag."""
    if (Path(folder) / 'metadata.yaml').is_file():
        return bool(names)
    names = unpacked(names)
    if len(names) == 1:
        return Path(folder).name in recording_names(names[0])
    return bool(names) and one_recording(names, Path(folder).name)


def is_junction(path):
    """Is this a link to a folder that Windows makes without special rights? Before Python 3.12, os.walk() goes through these, also in circles."""
    with contextlib.suppress(OSError):
        return getattr(os.lstat(str(path)), 'st_reparse_tag', 0) == 0xA0000003  # IO_REPARSE_TAG_MOUNT_POINT
    return False


def find_bags(folder):
    """All bags in a folder and the folders below it."""
    root = Path(os.path.abspath(os.path.expanduser(str(folder))))
    if not root.exists():
        raise BagError('%s does not exist.' % root)
    if not root.is_dir():
        raise BagError('%s is a file, not a folder.' % root)
    bags, unreadable, empty = [], [], []

    def title(path):
        return root.name if path == root else path.relative_to(root).as_posix()

    def add(path, parts):
        with contextlib.suppress(OSError):  # removed in the meantime
            stats = [p.stat() for p in parts]
            bags.append(Found(path, title(path), sum(s.st_size for s in stats), len(stats), max(s.st_mtime for s in stats)))
    progress = Progress('Looking for bags', None, 'folders')
    for n, (here, folders, names) in enumerate(os.walk(str(root), onerror=lambda e: unreadable.append(title(Path(e.filename))))):
        progress.update(n)
        here = Path(here)
        if not os.access(str(here), os.X_OK):  # the names can be read, but not the files
            unreadable.append(title(here))
            folders[:] = []
            continue
        folders[:] = [f for f in folders if not f.startswith('.') and not is_junction(here / f)]
        names = [f for f in names if not f.startswith('.')]
        files = [f for f in names if BAG_FILE.search(f) and os.path.isfile(str(here / f))]
        files = unpacked(files)
        if files and is_bag_folder(here, files):
            with contextlib.suppress(BagError):  # .db3 and .mcap files, and nothing says which ones are the bag
                parts = bag_files(here)[1]
                add(here, parts)
                files = [f for f in files if f not in {p.name for p in parts}]  # such as a converted copy. Nothing is left out in silence
        elif not files and 'metadata.yaml' in names:
            with contextlib.suppress(OSError):
                empty += [title(here)] if read_metadata((here / 'metadata.yaml').read_text('utf-8', 'replace')).get('relative_file_paths') else []
        for f in files:
            add(here / f, [here / f])
    progress.close()

    def order(text):
        return [natural_key(part) for part in Path(text).parts], text
    return Search(root, sorted(bags, key=lambda b: order(b.title)), sorted(unreadable, key=order), sorted(empty, key=order))


def measured(found):
    """The same bag with its size and time as they are now. It may have grown since the search."""
    with contextlib.suppress(OSError, BagError):  # opening it says what is wrong
        stats = [p.stat() for p in bag_files(found.path)[1]]
        return found._replace(size=sum(s.st_size for s in stats), files=len(stats), changed=max(s.st_mtime for s in stats))
    return found


def read_report(out):
    """(report, is it finished?) of the export in a folder. One that was stopped only says from which bag it is. (None, False) if there is no export."""
    for name, finished in ((REPORT, True), (REPORT + '.part', False)):
        with contextlib.suppress(FileNotFoundError, NotADirectoryError, ValueError):
            report = json.loads((out / name).read_text('utf-8'))
            if isinstance(report, dict) and isinstance(report.get('bag'), str):
                return report, finished
    return None, False


def is_from(report, found):
    """Is this the report of this bag, and not of another one with the same name?"""
    path = Path(report['bag'])
    if path.name != found.path.name:
        return False
    if not path.is_absolute():  # by an older version. It also lacks the settings, so it is not taken for finished
        return True
    try:
        return os.path.samefile(str(path), str(found.path))
    except OSError:  # there is no bag any more, so this one may have been moved
        found = measured(found)
        return (report.get('bag_bytes'), report.get('bag_changed')) == (found.size, found.changed)


def beside(path):
    """The folder for what is made from a bag: the one that the bag is in. For a single file of a bag folder that is the place next to the folder."""
    path = Path(os.path.abspath(str(path)))
    folder = path.parent
    return folder.parent if path.is_file() and (folder / 'metadata.yaml').exists() else folder


def export_name(found, root):
    """The place for the export of a bag below a folder for all exports: the same subfolders, and a folder with the name of the bag."""
    folder = beside(found.path)
    return (folder.relative_to(root) if root == folder or root in folder.parents else Path()) / (bag_name(found.path) + '_export')


def export_places(search, target=None):
    """The folder for the export of each bag: next to the bag, or in the target with the same subfolders. The export of another bag is never used."""
    def of_another(path, found):
        with contextlib.suppress(OSError):  # not readable: the export says so
            report = read_report(path)[0]
            return bool(report) and not is_from(report, found)
    places, used = [], set()
    for found in search.bags:
        name = export_name(found, search.root)
        name = path = Path(target) / name if target else beside(found.path) / name.name
        n = 1
        while str(path).lower() in used or of_another(path, found):
            n += 1
            path = name.with_name('%s_%d' % (name.name, n))
        used.add(str(path).lower())
        places.append(path)
    return places


def choices_for(found, choices):
    """The choices for one bag, with the names that were given to its guessed fields in the app."""
    names = beside(found.path) / (bag_name(found.path) + '_definitions')
    choices = copy.copy(choices)
    if str(names) not in choices.msgs and next(names.rglob('*.msg'), None):
        choices.msgs = [str(names)] + choices.msgs
    return choices


def earlier_export(out, found, choices):
    """What an earlier export left in this folder: (kind, why, report). The kind is '' (nothing), 'same', 'unfinished' or 'taken' (something else)."""
    if not out.is_dir() or not any(out.iterdir()):
        return '', '', None
    report, finished = read_report(out)
    if not report:
        return 'taken', '%s has other files in it.' % out, None
    if not is_from(report, found):
        return 'taken', '%s has the export of another bag.' % out, None
    if not finished:
        return 'unfinished', '', None
    settings, wanted = report.get('settings'), choices_for(found, choices).record()
    if not isinstance(settings, dict):
        return 'taken', '%s has an earlier export that does not say with which settings it was made.' % out, None
    if not same_settings(settings, wanted):
        what = 'field names or message definitions' if same_settings(settings, wanted, but=['definitions']) else 'settings'
        return 'taken', '%s has an export with other %s.' % (out, what), None
    found = measured(found)
    if (report.get('bag_bytes'), report.get('bag_changed')) != (found.size, found.changed):
        return 'taken', 'The bag has changed since it was exported to %s.' % out, None
    unknown = {t['note'][len(NO_DEFINITION):] for t in report['topics'] if t['files'] and t['note'].startswith(NO_DEFINITION)}
    installed = Library() if unknown else None
    known = sorted(name for name in unknown if installed.missing(name) is None)
    if known:
        return 'taken', '%s has an export from before %s was known on this computer.' % (out, ', '.join(known)), None
    return 'same', '', report


def export_found(found, out, choices, force=False):
    """Exports one of many bags. What goes wrong is part of the result, so that the others can go on."""
    result = {'path': found.path, 'title': found.title, 'out': out, 'state': 'failed', 'complete': False, 'notes': [], 'messages': 0, 'report': None, 'full': False}
    try:
        there = read_report(out)
        kind, why, report = earlier_export(out, found, choices)
        if not force and kind == 'same':
            missing = shortcomings(report)
            return dict(result, state='before', complete=not missing, notes=missing + guesses(report), messages=sum(t['exported'] for t in report['topics']), report=report)
        if not force and kind == 'taken':
            return dict(result, state='taken', notes=[why])
        with Bag(found.path) as bag:
            notes = [n for f in bag.files for n in f.notes if not f.left_out or n != not_ros(f.left_out, f.path.name)]  # the report has these topics
            if bag.damaged:  # before the choices: a damaged file does not show all topics, times and definitions
                repair_for_reading(bag)
            unmatched = []
            options = choices_for(found, choices).options(bag, out, force or kind == 'unfinished', unmatched, there)
            notes += ['No topic matches %s.' % ', '.join(unmatched)] if unmatched else []
            if bag.topics and not options.topics:
                others = [not_ros(options.left_out)] if options.left_out else []
                return dict(result, state='nothing', complete=not others, notes=others or ['None of the chosen topics is in this bag.'])
            report = export(bag, options)
            missing, messages = shortcomings(report), sum(t['exported'] for t in report['topics'])
            notes += missing + repair_summary(bag) + guesses(report)
            notes += [] if messages else ['There are no messages in the chosen time.' if bag.count and any(t.count for t in options.topics) else 'It has no messages.']
            return dict(result, state='incomplete' if missing else 'done', complete=not missing, notes=notes, messages=messages, report=report)
    except Stopped:
        raise
    except (BagError, OSError, sqlite3.Error, MemoryError) as e:
        return dict(result, notes=[explain(e)], full=getattr(e, 'errno', None) in (errno.ENOSPC, getattr(errno, 'EDQUOT', None)) and isinstance(e, OSError))
    except Exception as e:  # a bug, but the other bags may be fine
        traceback.print_exc()
        return dict(result, notes=['Unexpected problem: %s: %s' % (type(e).__name__, e)])


# ---------------------------------------------------------------------------------------------
# Information
# ---------------------------------------------------------------------------------------------

def show_info(bag, library=None):
    library = library or Library(bag_types=bag.definitions())
    rows = []
    for t in bag.topics.values():
        try:
            source = resolve(bag, t, library, guess=False).source if t.count else '-'
        except sqlite3.DatabaseError:
            source = 'damaged'
            for f, tid, *_ in t.parts:
                try:
                    f.samples(tid)
                except sqlite3.DatabaseError:
                    f.damage = f.damage or 'some messages cannot be read'
        source = 'unknown, can be guessed' if source == 'unknown' else source
        rows.append((t.name, t.type, format(t.count, ','), '%.1f Hz' % t.rate if t.rate and t.rate < 1e6 else '', source))
    say(paint(bag.name, 'bold'))
    when = '%s, %s' % (iso_time(bag.start)[:19].replace('T', ' ') + ' UTC', human_duration(bag.end - bag.start)) if bag.count else 'no messages'
    say('  %s   %s   %s   %s%s' % (plural(len(bag.files), 'file'), human_size(bag.size), plural(bag.count, 'message'), when,
                                   '   ROS 2 ' + bag.distro if bag.distro else ''))
    for f in bag.files:
        for note in f.notes:
            warn(note)
        if f.damage:
            warn('%s is damaged: %s.%s' % (f.path.name, f.damage, '' if f.salvaged else ' Write a repaired copy with:  recover'))
    for problem in metadata_problems(bag) if not bag.damaged else ():
        warn(problem + ('' if 'not in the folder' in problem else ' Rebuild it with:  metadata'))
    for line in bag.conflicts():
        warn(line)
    say()
    if not rows:
        return
    table(('Topic', 'Type', 'Messages', 'Rate', 'Layout from'), rows, right=(2, 3))


# ---------------------------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------------------------

def parse_time(text, bag):
    """Seconds from the start of the bag, a Unix time in seconds or nanoseconds, or a date and time (UTC if no zone is given)."""
    if text is None:
        return None
    try:
        value = Decimal(text)
        if abs(value) < 10 ** 8:
            return bag.start + int(value * NS)
        return int(value if value > 10 ** 14 else value * NS)
    except InvalidOperation:
        pass
    try:
        when = datetime.datetime.fromisoformat(text.replace('Z', '+00:00'))
    except ValueError:
        raise BagError('Cannot read the time "%s". Use seconds from the start (12.5), a Unix time or 2024-05-31T14:00:00.' % text) from None
    when = when if when.tzinfo else when.replace(tzinfo=datetime.timezone.utc)
    return int(when.replace(microsecond=0).timestamp()) * NS + when.microsecond * 1000


def command_info(args):
    with Bag(args.bag) as bag:
        if args.check:
            for f in bag.files:
                if not f.damage:
                    f.verify()
        show_info(bag, Library(args.msgs, bag.definitions()))
        if args.check and not bag.damaged:
            say()
            say(paint('Every message was read. The bag is healthy.', 'green'))
        return EXIT_INCOMPLETE if bag.damaged else EXIT_OK


def command_recover(args):
    with Bag(args.bag) as bag:
        out = Path(args.output or bag.name + '_recovered')
        for f in bag.files:
            for note in f.notes:
                warn(note)
        if not bag.damaged:
            for f in bag.files:
                f.verify()
        for f in bag.damaged:
            say('%s: %s' % (f.path.name, f.damage))
        unsaved = any(f.unsaved for f in bag.files)
        if not bag.damaged and not unsaved and not args.force:
            say(paint('The bag is healthy, so there is nothing to repair.', 'green') + ' Use --force to write a clean copy anyway.')
            for problem in metadata_problems(bag):
                warn(problem + ' Rebuild it with:  metadata')
            return EXIT_OK
        if out.exists() and any(out.iterdir()) and not args.force:
            raise BagError('%s already has files in it. Choose another folder with -o, or add --force.' % out)
        return show_recovery(bag, recover_bag(bag, out), out)


def show_recovery(bag, report, out):
    """Prints the result of a recovery. Returns the exit code."""
    lines = repair_summary(bag)
    for line in lines:
        say('  ' + line)
    say(paint('Wrote a clean bag with %s in %s to %s' % (plural(report['messages'], 'message'), plural(len(bag.files), 'file'), out), 'green'))
    return EXIT_INCOMPLETE if has_losses(bag) else EXIT_OK


LOSSES = ('missing', 'damaged_rows', 'cut_bytes', 'unfinished', 'skipped_bytes', 'uncounted', 'doubtful')


def has_losses(bag):
    """Did the repair leave something behind?"""
    return any(f.salvaged and any(f.salvaged.get(k) for k in LOSSES) for f in bag.files)


def rebuild_metadata(bag, output=None):
    """Returns (path of the new file, path of the backup or None), or None if there was nothing to do."""
    if bag.damaged:
        raise BagError('%s is damaged (%s). Use "recover": it writes a repaired copy with a new metadata.yaml.'
                       % (bag.damaged[0].path.name, bag.damaged[0].damage))
    folder = bag.root if bag.root.is_dir() else bag.root.parent
    target = Path(output) if output else folder / 'metadata.yaml'
    if target.is_dir():
        target = target / 'metadata.yaml'
    if not output and bag.root.is_file() and sum(bool(BAG_FILE.search(p.name)) for p in folder.iterdir()) > 1:
        raise BagError('%s holds several bag files. Give the folder instead, or a target with -o.' % folder)
    problems = metadata_problems(bag)
    if not output and bag.metadata_path and not problems:
        say(paint('metadata.yaml is already correct.', 'green'))
        return None
    for problem in problems:
        say(problem)
    backup = write_metadata(bag, target)
    say(paint('Wrote %s (%s, %s).' % (target, plural(bag.count, 'message'), plural(len(bag.topics), 'topic')), 'green'))
    if backup:
        say('The old file was kept as %s.' % backup.name)
    return target, backup


def command_metadata(args):
    with Bag(args.bag) as bag:
        rebuild_metadata(bag, args.output)
        return EXIT_OK


def command_export(args):
    if args.all:
        return command_export_all(args)
    if args.without:
        raise BagError('--without needs --all.')
    with Bag(args.bag) as bag:
        out = args.output or bag.name + '_export'
        check_out_dir(Options(out, force=args.force))
        for f in bag.files:
            for note in f.notes:
                warn(note)
        if bag.damaged:  # before the options: a damaged file does not show all topics, times and definitions
            repair_for_reading(bag)
        options = chosen(args).options(bag, out, args.force)
        return show_report(export(bag, options), options.out_dir)


def chosen(args):
    """The options of the command line for an export."""
    return Choices(('csv', 'jsonl') if args.format == 'both' else (args.format,), args.topics, args.exclude, args.start, args.end,
                   args.binary, args.array_columns, not args.no_guess, args.msgs)


STATES = {'done': 'done', 'incomplete': 'incomplete', 'failed': 'failed', 'before': 'done before', 'taken': 'not replaced', 'nothing': 'left out'}


def command_export_all(args):
    choices, target = chosen(args), Path(args.output).expanduser() if args.output else None
    Library(choices.msgs)  # so that a wrong path is reported once, and not for every bag
    if target and target.exists() and not target.is_dir():
        raise BagError('%s is a file. Give a folder with -o.' % target)
    search = find_bags(args.bag)
    if not search.bags:
        raise BagError(nothing_found(search))
    plan = list(zip(search.bags, export_places(search, target)))
    for pattern in args.without or ():
        names = [b.title for b in search.bags]
        pattern = pattern.replace(os.sep, '/')  # the titles have / on Windows too
        hits = [pattern] if pattern in names else [t for t in names if fnmatch.fnmatchcase(t, pattern)]  # a name may contain [ or *
        if not hits:
            raise BagError('No bag matches "%s". There are:\n%s' % (pattern, '\n'.join('  ' + b.title for b in search.bags)))
        plan = [(b, out) for b, out in plan if b.title not in hits]
    if not plan:
        raise BagError('--without leaves no bag to export.')
    results = []
    try:
        for n, (found, out) in enumerate(plan, 1):
            say(paint('[%d/%d] %s' % (n, len(plan), found.title), 'bold'))
            result = export_found(found, out, choices, args.force)
            results.append(result)
            if result['state'] in ('done', 'incomplete'):
                show_report(result['report'], out)
            elif result['state'] == 'before':
                say('Already exported to %s' % out)
            else:
                warn(result['notes'][0])
            if result['full']:
                break
    except KeyboardInterrupt:
        say('\n%d of %s are finished.%s' % (len(results), plural(len(plan), 'bag'), '' if args.force else ' The same command goes on with the rest.'))
        raise
    say()
    table(['Bag', 'Result', 'Messages', 'What to know'], [
        (r['title'], STATES[r['state']], format(r['messages'], ',') if r['report'] else '', ' '.join(r['notes'])) for r in results], right=(2,))
    if len(results) < len(plan):
        warn('The disk is full, so %s were not exported.' % plural(len(plan) - len(results), 'bag'))
    for line in left_out(search):
        warn(line)
    if any(r['state'] == 'taken' for r in results):
        say('To replace earlier exports add --force, or choose another folder with -o.')
    if not any(r['state'] in ('done', 'incomplete', 'before') for r in results):
        return EXIT_ERROR
    return EXIT_OK if all(r['complete'] for r in results) and not left_out(search) else EXIT_INCOMPLETE


def left_out(search):
    """What a search could not take along, as texts."""
    return ['%s %s: %s' % (plural(len(what), 'folder'), why if len(what) > 1 else why.replace('have', 'has'), ', '.join(what[:5]) + (' and %d more' % (len(what) - 5) if len(what) > 5 else ''))
            for what, why in ((search.unreadable, 'could not be read'), (search.empty, 'have a metadata.yaml, but no recording')) if what]


def nothing_found(search):
    return ' '.join(['No .db3 or .mcap bags in %s or the folders below it.' % search.root] + left_out(search))


COMMANDS = ('info', 'export', 'recover', 'metadata')


def build_parser():
    parser = argparse.ArgumentParser(prog='ros2bag2csv.py', description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--version', action='version', version='ros2bag2csv ' + __version__)
    commands = parser.add_subparsers(dest='command', metavar='COMMAND')

    def command(name, function, text):
        p = commands.add_parser(name, help=text, description=text)
        p.add_argument('bag', metavar='BAG', help='bag folder, .db3 file or .mcap file')
        p.set_defaults(function=function)
        return p

    def msgs(p):
        p.add_argument('-m', '--msgs', action='append', default=[], metavar='PATH',
                       help='folder (or file) with .msg/.srv/.action/.idl definitions; can be given more than once')
    p = command('info', command_info, 'Show topics, times and the health of a bag')
    p.add_argument('--check', action='store_true', help='read every message to be sure that nothing is damaged')
    msgs(p)
    p = command('recover', command_recover, 'Write a clean copy of a damaged bag')
    p.add_argument('-o', '--output', metavar='DIR', help='folder for the repaired bag (default: <bag name>_recovered)')
    p.add_argument('--force', action='store_true', help='also when the bag is healthy or the folder has files in it')
    p = command('metadata', command_metadata, 'Rebuild metadata.yaml from the recorded data')
    p.add_argument('-o', '--output', metavar='FILE', help='write it here instead of into the bag folder')
    p = command('export', command_export, 'Export topics to CSV or JSONL')
    p.add_argument('-a', '--all', action='store_true', help='BAG is a folder: export every bag in it and in the folders below it, each to a folder of its own')
    p.add_argument('--without', nargs='+', action='extend', metavar='BAG', help='with --all: leave these bags out; paths below the folder, patterns such as "*/test_*" work')
    p.add_argument('-o', '--output', metavar='DIR', help='output folder (default: <bag name>_export). With --all it gets a folder for each bag, '
                                                         'in the same subfolders (default: next to each bag)')
    p.add_argument('-t', '--topics', nargs='+', metavar='TOPIC', help='only these topics; patterns such as "/camera/*" work')
    p.add_argument('-x', '--exclude', nargs='+', metavar='TOPIC', help='leave these topics out')
    p.add_argument('-f', '--format', choices=('csv', 'jsonl', 'both'), default='csv', help='default: csv')
    p.add_argument('--start', metavar='TIME', help='seconds from the start of the bag, Unix time, or 2024-05-31T14:00:00')
    p.add_argument('--end', metavar='TIME', help='same forms as --start')
    p.add_argument('--binary', choices=('files', 'skip', 'hex'), default='files',
                   help='images, point clouds and other large binary data: save as files (default), leave out, or write as hex text')
    p.add_argument('--array-columns', type=int, default=32, metavar='N',
                   help='arrays up to this length get one column per element, longer ones one JSON cell (default: 32)')
    p.add_argument('--no-guess', action='store_true', help='write raw bytes for unknown types instead of guessing their layout')
    p.add_argument('--force', action='store_true', help='replace files of the same name in an output folder that is not empty. With --all: replace earlier exports')
    msgs(p)
    return parser


def main(argv=None):
    csv.field_size_limit(2 ** 31 - 1)
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, 'reconfigure'):
            stream.reconfigure(errors='replace')  # a terminal without some character must not stop the export
    argv = sys.argv[1:] if argv is None else argv
    parser = build_parser()
    dialog = sys.stdin is not None and sys.stdin.isatty() and sys.stdout.isatty()
    only_bag = len(argv) == 1 and not argv[0].startswith('-') and argv[0] not in COMMANDS and typed_path(argv[0]).exists()
    if only_bag and not dialog:
        argv = ['info', argv[0]]
    args = None if dialog and (only_bag or not argv) else parser.parse_args(argv)
    if args and not args.command:
        parser.print_help()
        return EXIT_ERROR
    try:
        return args.function(args) if args else guided(typed_path(argv[0]) if argv else None)
    except BagError as e:
        print(paint('Error: ', 'red', stream=sys.stderr) + str(e), file=sys.stderr)
        return EXIT_ERROR
    except BrokenPipeError:  # such as: ros2bag2csv.py info my_run | head -3
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        return EXIT_ERROR
    except OSError as e:
        print(paint('Error: ', 'red', stream=sys.stderr) + (e.strerror or str(e)) + (': %s' % e.filename if e.filename else ''), file=sys.stderr)
        return EXIT_ERROR
    except EOFError:  # Ctrl-D
        print()
        return EXIT_OK
    except KeyboardInterrupt:
        print('\nStopped. Unfinished files end in .part.', file=sys.stderr)
        return EXIT_INTERRUPTED


# ---------------------------------------------------------------------------------------------
# Guided mode
# ---------------------------------------------------------------------------------------------

class Back(Exception):
    """The user wants to go one step back."""


class Keyboard:
    """Reads single key presses: with Keyboard() as k: k.key() gives 'up', 'enter', 'q' ..."""

    KEYS = {'\x1b[A': 'up', '\x1bOA': 'up', '\x1b[B': 'down', '\x1bOB': 'down', '\x1b[C': 'right', '\x1bOC': 'right',
            '\x1b[D': 'left', '\x1bOD': 'left', '\x1b[H': 'home', '\x1b[F': 'end', '\x1b[5~': 'page up', '\x1b[6~': 'page down',
            '\r': 'enter', '\n': 'enter', ' ': 'space', '\x1b': 'back', 'q': 'back', 'Q': 'back', 'k': 'up', 'j': 'down'}
    WINDOWS = {'H': 'up', 'P': 'down', 'M': 'right', 'K': 'left', 'G': 'home', 'O': 'end', 'I': 'page up', 'Q': 'page down'}

    @staticmethod
    def usable():
        if os.name == 'nt':
            return True
        try:
            import termios  # noqa: F401
        except ImportError:
            return False
        return os.environ.get('TERM', 'dumb') != 'dumb'

    def __enter__(self):
        if os.name != 'nt':
            import termios
            import tty
            self.fd = sys.stdin.fileno()
            self.before = termios.tcgetattr(self.fd)
            tty.setcbreak(self.fd, termios.TCSADRAIN)
        return self

    def __exit__(self, *_):
        if os.name != 'nt':
            import termios
            termios.tcsetattr(self.fd, termios.TCSADRAIN, self.before)

    def key(self):
        if os.name == 'nt':
            import msvcrt
            c = msvcrt.getwch()
            if c in '\x00\xe0':
                return self.WINDOWS.get(msvcrt.getwch(), '')
            if c == '\x03':
                raise KeyboardInterrupt
            return self.KEYS.get(c, c)
        import select
        data = os.read(self.fd, 1)
        if not data or data == b'\x04':
            raise EOFError
        while data[:1] == b'\x1b' and select.select([self.fd], [], [], 0.05)[0]:
            data += os.read(self.fd, 1)
            if len(data) > 2 and (data[-1:].isalpha() or data[-1:] == b'~'):
                break
        text = data.decode('latin-1')
        return self.KEYS.get(text, text)


class Block:
    """Lines that are drawn again and again in the same place."""

    def __init__(self):
        self.height = 0

    def draw(self, lines):
        """lines: [(text, style, ...)]"""
        width = shutil.get_terminal_size().columns - 1
        up = '\x1b[%dA' % self.height if self.height else ''
        sys.stdout.write(up + '\r\x1b[J' + ''.join(paint(shorten(line[0], width), *line[1:]) + '\n' for line in lines))
        sys.stdout.flush()
        self.height = len(lines)


def menu_rows(cells, room):
    """Aligned texts for rows of cells. The widest column shrinks when the terminal is narrow."""
    widths = [max(len(r[i]) for r in cells) for i in range(len(cells[0]))]
    while sum(widths) + 2 * len(widths) > room and max(widths) > 10:
        widths[widths.index(max(widths))] -= 1
    return ['  '.join(shorten(c, w).ljust(w) for c, w in zip(r, widths)).rstrip() for r in cells]


def run_menu(title, cells, start=0, ticked=None):
    """The arrow key menu. With 'ticked' (a set of rows) several rows can be chosen. Returns the current row."""
    at, block, note = start, Block(), ''
    with Keyboard() as keyboard:
        while True:
            size = shutil.get_terminal_size()
            texts = menu_rows(cells, size.columns - (8 if ticked is None else 12))
            page = max(3, size.lines - 5)
            top = max(0, min(at - page // 2, len(cells) - page))
            lines = [(title, 'bold')]
            for i in range(top, min(len(cells), top + page)):
                box = '' if ticked is None else '[x] ' if i in ticked else '[ ] '
                lines.append((('  > ' if i == at else '    ') + box + texts[i],) + (('cyan',) if i == at else ()))
            more = '%d-%d of %d.  ' % (top + 1, min(len(cells), top + page), len(cells)) if len(cells) > page else ''
            lines.append(('  ' + (note or more + ('Arrows move, Enter chooses, q goes back' if ticked is None else
                                                  'Space ticks, a ticks all or none, Enter accepts, q goes back')), 'dim'))
            block.draw(lines)
            key, note = keyboard.key(), ''
            step = {'up': -1, 'down': 1, 'page up': -page, 'page down': page}.get(key)
            if step in (1, -1):
                at = (at + step) % len(cells)
            elif step:
                at = max(0, min(len(cells) - 1, at + step))
            elif key in ('home', 'end'):
                at = 0 if key == 'home' else len(cells) - 1
            elif key == 'space' and ticked is not None:
                ticked ^= {at}
            elif key in 'aA' and key and ticked is not None:
                every = set(range(len(cells)))
                ticked ^= every if ticked == every else every - ticked
            elif key in ('back', 'left'):
                block.draw([])
                raise Back
            elif key == 'enter' and ticked == set():
                note = 'Nothing is ticked. Tick at least one line with the space bar.'
            elif key == 'enter':
                chosen = cells[at][0] if ticked is None else 'all' if len(ticked) == len(cells) else '%d of %d' % (len(ticked), len(cells))
                block.draw([(title + ' ' + chosen, 'dim')])
                return at


def typed_line(prompt):
    say_prompt = prompt + ' '
    if Keyboard.usable():
        with contextlib.suppress(ImportError):
            import readline  # arrow keys, history, and the Tab key completes paths
            readline.set_completer_delims('')
            readline.set_completer(complete_path)
            readline.parse_and_bind('bind ^I rl_complete' if 'libedit' in (readline.__doc__ or '') else 'tab: complete')
    return input(say_prompt).strip()


def complete_path(text, state):
    quote = text[:1] if text[:1] in ('"', "'") else ''
    start = os.path.expanduser(text[len(quote):])
    hits = [quote + p + (os.sep if os.path.isdir(p) else '') for p in sorted(glob.glob(glob.escape(start) + '*'))]
    return hits[state] if state < len(hits) else None


def choose(title, options, start=0):
    """options: [(label, hint)]. Returns the index of the chosen one, or raises Back."""
    if Keyboard.usable():
        return run_menu(title, options, start)
    say(title)
    for i, text in enumerate(menu_rows(options, 200), 1):
        say('  %d  %s' % (i, text))
    while True:
        text = typed_line('Number, or q to go back [%d]:' % (start + 1)) or str(start + 1)
        if text.lower() in ('q', 'b'):
            raise Back
        if text.isdigit() and 1 <= int(text) <= len(options):
            return int(text) - 1
        say('Please type a number from 1 to %d.' % len(options))


def choose_many(title, rows):
    """Everything is ticked at first. Returns the chosen indexes in order."""
    ticked = set(range(len(rows)))
    if Keyboard.usable():
        run_menu(title, rows, 0, ticked)
        return sorted(ticked)
    say(title)
    for i, text in enumerate(menu_rows(rows, 200), 1):
        say('  %d  %s' % (i, text))
    while True:
        text = typed_line('Numbers such as 1,3-5, or q to go back [all]:').lower()
        if text in ('q', 'b'):
            raise Back
        if text in ('', 'all'):
            return sorted(ticked)
        spans = [re.fullmatch(r'(\d+)(?:-(\d+))?', part) for part in re.split(r'[,\s]+', text)]
        if all(spans):
            chosen = {i - 1 for m in spans for i in range(int(m[1]), int(m[2] or m[1]) + 1)}
            if chosen and chosen <= ticked:
                return sorted(chosen)
        say('Please type numbers from 1 to %d.' % len(rows))


def ask(prompt, default='', check=None):
    """A typed answer. 'check' returns the value to use or raises BagError. Empty without a default means back."""
    while True:
        text = typed_line('%s%s:' % (prompt, ' [%s]' % default if default else '')) or default
        if not text:
            raise Back
        try:
            return check(text) if check else text
        except BagError as e:
            complain(e)


def complain(error):
    say(paint('Sorry: ', 'red') + str(error))


def typed_path(text):
    """The path in a typed or dropped text. Terminals add quotes, backslashes or file:// to a dropped path."""
    text = text.strip()
    if text.startswith('& '):  # PowerShell
        text = text[2:].strip()
    if text.startswith('file://'):
        text = urllib.parse.unquote(text[7:])
        text = text[1:] if re.match('/[A-Za-z]:', text) else text  # file:///C:/data
    elif len(text) > 1 and text[0] == text[-1] and text[0] in '"\'':
        text = text[1:-1]
    elif os.name != 'nt' and not os.path.exists(os.path.expanduser(text)):
        text = re.sub(r'\\(.)', r'\1', text)
    path = Path(text).expanduser()
    return path.parent if path.name == 'metadata.yaml' else path


def nearby_bags():
    """Bags in the current folder: [(path, name to show, details)], the newest first."""
    here = Path('.')

    def databases(folder):
        try:
            return [p for p in folder.iterdir() if BAG_FILE.search(p.name) and p.is_file()]
        except OSError:
            return []
    files = databases(here)
    bags = [(here, 'this folder', files)] if files and (here / 'metadata.yaml').exists() else [(p, p.name, [p]) for p in files]
    try:
        folders = [p for p in here.iterdir() if p.is_dir() and not p.name.startswith('.')][:500]
    except OSError:
        folders = []
    bags += [(p, p.name + os.sep, databases(p)) for p in folders]
    found = []
    for path, name, parts in bags:
        with contextlib.suppress(OSError):
            stats = [p.stat() for p in parts]
            if stats:
                changed = max(s.st_mtime for s in stats)
                when = datetime.datetime.fromtimestamp(changed).strftime('%Y-%m-%d %H:%M')
                found.append((changed, path, name, '%s   %s' % (human_size(sum(s.st_size for s in stats)).rjust(8), when)))
    return [f[1:] for f in sorted(found, key=lambda f: -f[0])]


def choose_bag():
    def existing(text):
        path = typed_path(text)
        bag_files(path)  # raises an error that says what is wrong
        return path
    bags = nearby_bags()
    if bags:
        pick = choose('Which bag?', [(name, details) for _, name, details in bags] + [('Another place ...', 'type or drop a path')])
        if pick < len(bags):
            return bags[pick][0]
    return ask('Path of the bag (a folder, a .db3 or an .mcap file, you can drop it here)', check=existing)


def fresh_folder(name, bases=(Path('.'),)):
    """A folder that does not exist yet, in the first of the bases that is not read-only or else in the home folder."""
    return unused(next((b for b in bases if os.access(str(b), os.W_OK)), Path.home()) / name)


def unused(folder):
    """This folder if it is empty or does not exist, else the same with _2, _3 ..."""
    n, path = 1, folder
    while path.exists() and not (path.is_dir() and not any(path.iterdir())):
        n += 1
        path = folder.with_name('%s_%d' % (folder.name, n))
    return path


def python_with_console():
    """This Python. The desktop app for Windows runs in the one that shows no texts."""
    path = Path(sys.executable)
    other = path.with_name('python.exe')
    return str(other if path.name.lower() == 'pythonw.exe' and other.is_file() else path)


def quoted_for_powershell(word):
    """A word for PowerShell. Where that is possible, the old command prompt understands it too."""
    if re.match(r'(-[\w-]*|[\w/\\.*?][\w/\\.*?:=+-]*)$', word):
        return word
    if not re.search(r'["$`%\u201c-\u201e]|\\$', word):
        return '"%s"' % word
    return "'%s'" % re.sub("(['\u2018-\u201b])", r'\1\1', word)  # PowerShell takes the curly ones for quotes too


def shell_command(words):
    """The words as a command line that can be pasted."""
    if os.name == 'nt':
        return ('py ' if shutil.which('py') else 'python ') + ' '.join(quoted_for_powershell(w) for w in words)
    return 'python3 ' + ' '.join(shlex.quote(w) for w in words)


def readable(value, name='', depth=0):
    """A message as indented lines: [text]"""
    pad = '  ' * depth
    label = pad + name + ':' if name else pad + '-'
    if isinstance(value, dict):
        if value and depth and all(isinstance(v, (int, float)) for v in value.values()) and len(value) <= 4:
            return [label + ' ' + '  '.join('%s %s' % (k, dump_json(v)) for k, v in value.items())]
        return [label] * bool(name or depth) + [s for k, v in value.items() for s in readable(v, k, depth + bool(name or depth))]
    if isinstance(value, list):
        if any(isinstance(v, (dict, list)) for v in value):
            lines = [label + ' %s' % plural(len(value), 'element')]
            for i, v in enumerate(value[:20]):
                lines += readable(v, '[%d]' % i, depth + 1)
            return lines + ([pad + '  ...'] if len(value) > 20 else [])
        text = dump_json(value[:60])
        return [label + ' ' + (text[:-1] + ', ...] %s' % plural(len(value), 'element') if len(value) > 60 else text)]
    return [label + ' ' + (value if isinstance(value, str) else dump_json(value))]


class Guide:
    """The conversation about one bag."""

    def __init__(self, bag, path, msgs):
        self.bag, self.path, self.msgs = bag, path, msgs
        self.library = Library(msgs, bag.definitions())
        self._unknown = None

    def run(self):
        """Returns 'quit', 'other' (choose another bag) or 'again' (read this bag again)."""
        for f in self.bag.files:
            for note in f.notes:
                warn(note)
        show_info(self.bag, self.library)
        while True:
            say()
            actions = self.actions()
            try:
                action = actions[choose('What do you want to do?', [a[:2] for a in actions])][2]
            except Back:
                return 'quit'
            if isinstance(action, str):
                return action
            try:
                result = action()
                if result:
                    return result
            except Back:
                pass
            except (BagError, OSError) as e:
                complain(e)
            except sqlite3.DatabaseError:  # damage that only shows when a message is read
                repair_for_reading(self.bag, [f for f in self.bag.files if not f.salvaged and not f.verify()])
                say('Please try that again.')

    def actions(self):
        """The menu: [(label, hint, function or result)]"""
        damaged = any(f.damage for f in self.bag.files)
        todo = []
        if damaged:
            todo.append(('Write a repaired copy of the bag', 'recommended, the original stays as it is', self.recover))
        if self.bag.count or damaged:
            todo += [('Export', 'to CSV or JSON Lines', self.export), ('Look at messages', '', self.look)]
        if not damaged and metadata_problems(self.bag):
            todo.append(('Rebuild metadata.yaml', 'it is missing or wrong', self.metadata))
        if not damaged and self.unknown():
            todo.append(('Add message definitions', '%s without one' % plural(len(self.unknown()), 'topic'), self.add_definitions))
        if not damaged:
            todo.append(('Check every message for damage', '', self.check))
        return todo + [('Open another bag', '', 'other'), ('Quit', '', 'quit')]

    def unknown(self):
        """Topics without a usable definition: [(topic, why)]"""
        if self._unknown is None:
            found = [(t, resolve(self.bag, t, self.library, guess=False)) for t in self.bag.topics.values() if t.count]
            self._unknown = [(t, r.note) for t, r in found if not r.layout]
        return self._unknown

    def repaired(self):
        if self.bag.damaged:
            repair_for_reading(self.bag)
            self.library, self._unknown = Library(self.msgs, self.bag.definitions()), None

    def recover(self):
        out = ask('Output folder', str(fresh_folder(self.bag.name + '_recovered')), self.empty_folder)
        show_recovery(self.bag, recover_bag(self.bag, out), out)

    def metadata(self):
        rebuild_metadata(self.bag)
        return 'again'

    def check(self):
        for f in self.bag.files:
            f.verify()
        if self.bag.damaged:
            for f in self.bag.damaged:
                warn('%s is damaged: %s.' % (f.path.name, f.damage))
        else:
            say(paint('Every message was read. The bag is healthy.', 'green'))

    @staticmethod
    def empty_folder(text):
        path = typed_path(text)
        if path.exists() and not path.is_dir():
            raise BagError('%s is a file, not a folder.' % path)
        if path.is_dir() and any(path.iterdir()):
            raise BagError('%s already has files in it. Please choose another name.' % path)
        return path

    def add_definitions(self):
        def existing(text):
            path = typed_path(text)
            if not path.exists():
                raise BagError('%s does not exist.' % path)
            return path
        path = ask('Folder with .msg files (a package or a whole workspace, you can drop it here)', check=existing)
        before = {t.type for t, _ in self.unknown()}
        library = Library(self.msgs + [str(path)], self.bag.definitions())
        self._unknown, old = None, self.library
        self.library = library
        left = {t.type: why for t, why in self.unknown()}
        found = sorted(before - set(left))
        if found:
            self.msgs.append(str(path))
            say(paint('Found ' + ', '.join(found), 'green'))
        else:
            self.library = old
        for name in sorted(left):
            warn('Still no usable definition: ' + left[name])

    def handle_unknown(self):
        """Asks what to do with types nobody has a definition of. Returns True if their layout may be guessed."""
        while self.unknown():
            names = sorted({t.type for t, _ in self.unknown()})
            say('No definition in the bag for: ' + ', '.join(names))
            pick = choose('What should happen with %s?' % ('it' if len(names) == 1 else 'them'), [
                ('Guess the layout from the recorded data', 'recommended; the values are right, the field names are placeholders'),
                ('Use .msg files that I have', 'a folder with the package or the workspace'),
                ('Write the raw bytes as hex text', '')])
            if pick != 1:
                return pick == 0
            with contextlib.suppress(Back):
                self.add_definitions()
        return True

    def export(self):
        self.repaired()
        bag, words = self.bag, []
        guess = self.handle_unknown()
        filled = [t for t in bag.topics.values() if t.count]
        out = fresh_folder(bag.name + '_export')
        options = Options(out, library=self.library, guess=guess)
        if choose('What should be exported?', [
                ('Everything', '%s to CSV files in %s' % (plural(len(filled), 'topic'), out)),
                ('Let me choose', 'topics, format, time and folder')]):
            chosen = choose_many('Which topics?', [(t.name, t.type, format(t.count, ',')) for t in filled])
            if len(chosen) < len(filled):
                options.topics = [filled[i] for i in chosen]
                others = [t.name for t in filled if t not in options.topics]
                words += ['-x'] + others if len(others) < len(chosen) else ['-t'] + [t.name for t in options.topics]
            options.formats = (('csv',), ('jsonl',), ('csv', 'jsonl'))[choose('Which format?', [
                ('CSV', 'one table per topic, opens in Excel, pandas, MATLAB ...'),
                ('JSON Lines', 'one JSON object per message, keeps the nested structure'), ('Both', '')])]
            if options.formats != ('csv',):
                words += ['-f', 'both' if len(options.formats) == 2 else 'jsonl']
            words += self.ask_time(options)
            if any(has_binary(bag, t, resolve(bag, t, self.library, guess=False).layout) for t in options.topics or filled):
                options.binary = ('files', 'skip', 'hex')[choose('What about images, point clouds and other binary data?', [
                    ('Save as files', '.png, .jpg, .pcd or .bin next to the tables'), ('Leave out', ''), ('Write as hex text', 'large!')])]
                words += ['--binary', options.binary] if options.binary != 'files' else []
            options.out_dir = ask('Output folder', str(out), self.empty_folder)
        for path in self.msgs:
            words += ['--msgs', path]
        if not guess:
            words.append('--no-guess')
        say()
        show_report(export(bag, options), options.out_dir)
        say('The same export without questions:')
        say('  ' + shell_command([sys.argv[0], 'export', str(self.path), '-o', str(options.out_dir)] + words))

    def ask_time(self, options):
        """Sets the time range. Returns the words for the command line."""
        length = self.bag.end - self.bag.start
        if not choose('Which part of the recording?', [('All of it', human_duration(length)), ('A part of it', '')]):
            return []

        def begin(text):
            at = parse_time(text, self.bag)
            if at > self.bag.end:
                raise BagError('The recording is only %s long.' % human_duration(length))
            return text, at

        def finish(text):
            at = parse_time(text, self.bag)
            if at < options.start:
                raise BagError('That is before the first time.')
            return text, at
        first, options.start = ask('From (seconds from the start, or a time such as %s)' % iso_time(self.bag.start)[:19], '0', begin)
        last, options.end = ask('To', str(math.ceil(length / 1e6) / 1000), finish)
        return ['--start', first, '--end', last]

    def look(self):
        self.repaired()
        filled = [t for t in self.bag.topics.values() if t.count]
        at = 0
        while True:
            at = choose('Which topic?', [(t.name, t.type, format(t.count, ',')) for t in filled], at)
            topic = filled[at]
            resolved = resolve(self.bag, topic, self.library)
            self.show_messages(topic, resolved, self.bag.samples(topic, 200))

    def show_messages(self, topic, resolved, samples):
        block, k = Block(), 0
        with Keyboard() if Keyboard.usable() else contextlib.nullcontext() as keyboard:
            while True:
                ts, data = samples[k]
                try:
                    msg = to_json(resolved.layout.tree, resolved.decode(data), lambda p, b: '<%d bytes>' % len(b)) if resolved.layout else {
                        'raw bytes': data.hex()}
                except DecodeError as e:
                    msg = {'cannot be decoded': str(e), 'raw bytes': data.hex()}
                which = 'message %d of %d' % (k + 1, len(samples)) if len(samples) == topic.count else (
                    'sample %d of %d (from %s)' % (k + 1, len(samples), plural(topic.count, 'message')))
                lines = [('%s   %s%s' % (topic.name, topic.type, '' if 'guessed' not in resolved.source else '   (layout %s)' % resolved.source), 'bold'),
                         ('%s   %s UTC   %s s' % (which, iso_time(ts)[:23].replace('T', ' '), seconds_text(ts - self.bag.start)[:-6]), 'dim')]
                body = [(s,) for s in readable(msg, depth=0)]
                if not keyboard:
                    for line in lines + body:
                        say(line[0])
                    text = typed_line('Enter shows the next one, p the previous one, q goes back:').lower()
                    key = {'': 'right', 'p': 'left', 'q': 'back', 'b': 'back'}.get(text, '')
                else:
                    room = max(3, shutil.get_terminal_size().lines - 5)
                    block.draw(lines + body[:room] + ([('  ...',)] if len(body) > room else [])
                               + [('  Right and left arrow: next and previous message, q goes back', 'dim')])
                    key = keyboard.key()
                if key in ('right', 'down', 'space', 'enter', 'n'):
                    k = min(k + 1, len(samples) - 1)
                elif key in ('left', 'up', 'p'):
                    k = max(k - 1, 0)
                elif key in ('home', 'end'):
                    k = 0 if key == 'home' else len(samples) - 1
                elif key == 'back':
                    return


def guided(path=None):
    """Asks what to do instead of expecting command line options."""
    if os.name == 'nt':
        os.system('')  # switches the old Windows console to escape codes
    say(paint('ros2bag2csv ' + __version__, 'bold') + '   Export, inspect and repair ROS 2 bags. Recordings are never changed. Ctrl-C quits.')
    say()
    msgs = []
    while True:
        try:
            if path is None:
                path = choose_bag()
                say()
            with Bag(path) as bag:
                outcome = Guide(bag, path, msgs).run()
        except Back:
            return EXIT_OK
        except BagError as e:
            complain(e)
            path = None
            continue
        if outcome == 'quit':
            return EXIT_OK
        if outcome == 'other':
            path = None
        say()


# Layouts of the standard ROS 2 interface packages (field names and types only), taken from the
# Apache-2.0 / BSD licensed repositories github.com/ros2/{common_interfaces,rcl_interfaces,geometry2,...}.
# "=release" starts the layouts that differ in an older release. "@" starts a package.
BUILTIN_DEFINITIONS = """
=current
@builtin_interfaces/msg
Duration:int32 sec,uint32 nanosec
Time:int32 sec,uint32 nanosec
@std_msgs/msg
Bool:bool data
Byte:byte data
ByteMultiArray:MultiArrayLayout layout,byte[] data
Char:char data
ColorRGBA:float32 r,float32 g,float32 b,float32 a
Empty:
Float32:float32 data
Float32MultiArray:MultiArrayLayout layout,float32[] data
Float64:float64 data
Float64MultiArray:MultiArrayLayout layout,float64[] data
Header:builtin_interfaces/Time stamp,string frame_id
Int16:int16 data
Int16MultiArray:MultiArrayLayout layout,int16[] data
Int32:int32 data
Int32MultiArray:MultiArrayLayout layout,int32[] data
Int64:int64 data
Int64MultiArray:MultiArrayLayout layout,int64[] data
Int8:int8 data
Int8MultiArray:MultiArrayLayout layout,int8[] data
MultiArrayDimension:string label,uint32 size,uint32 stride
MultiArrayLayout:MultiArrayDimension[] dim,uint32 data_offset
String:string data
UInt16:uint16 data
UInt16MultiArray:MultiArrayLayout layout,uint16[] data
UInt32:uint32 data
UInt32MultiArray:MultiArrayLayout layout,uint32[] data
UInt64:uint64 data
UInt64MultiArray:MultiArrayLayout layout,uint64[] data
UInt8:uint8 data
UInt8MultiArray:MultiArrayLayout layout,uint8[] data
@geometry_msgs/msg
Accel:Vector3 linear,Vector3 angular
AccelStamped:std_msgs/Header header,Accel accel
AccelWithCovariance:Accel accel,float64[36] covariance
AccelWithCovarianceStamped:std_msgs/Header header,AccelWithCovariance accel
Inertia:float64 m,geometry_msgs/Vector3 com,float64 ixx,float64 ixy,float64 ixz,float64 iyy,float64 iyz,float64 izz
InertiaStamped:std_msgs/Header header,Inertia inertia
Point:float64 x,float64 y,float64 z
Point32:float32 x,float32 y,float32 z
PointStamped:std_msgs/Header header,Point point
Polygon:Point32[] points
PolygonInstance:geometry_msgs/Polygon polygon,int64 id
PolygonInstanceStamped:std_msgs/Header header,geometry_msgs/PolygonInstance polygon
PolygonStamped:std_msgs/Header header,Polygon polygon
Pose:Point position,Quaternion orientation
PoseArray:std_msgs/Header header,Pose[] poses
PoseStamped:std_msgs/Header header,Pose pose
PoseWithCovariance:Pose pose,float64[36] covariance
PoseWithCovarianceStamped:std_msgs/Header header,PoseWithCovariance pose
Quaternion:float64 x,float64 y,float64 z,float64 w
QuaternionStamped:std_msgs/Header header,Quaternion quaternion
Transform:Vector3 translation,Quaternion rotation
TransformStamped:std_msgs/Header header,string child_frame_id,Transform transform
Twist:Vector3 linear,Vector3 angular
TwistStamped:std_msgs/Header header,Twist twist
TwistWithCovariance:Twist twist,float64[36] covariance
TwistWithCovarianceStamped:std_msgs/Header header,TwistWithCovariance twist
Vector3:float64 x,float64 y,float64 z
Vector3Stamped:std_msgs/Header header,Vector3 vector
VelocityStamped:std_msgs/Header header,string body_frame_id,string reference_frame_id,Twist velocity
VelocityWithCovarianceStamped:std_msgs/Header header,string body_frame_id,string reference_frame_id,TwistWithCovariance velocity
Wrench:Vector3 force,Vector3 torque
WrenchStamped:std_msgs/Header header,Wrench wrench
@sensor_msgs/msg
BatteryState:std_msgs/Header header,float32 voltage,float32 temperature,float32 current,float32 charge,float32 capacity,float32 design_capacity,float32 percentage,uint8 power_supply_status,uint8 power_supply_health,uint8 power_supply_technology,bool present,float32[] cell_voltage,float32[] cell_temperature,string location,string serial_number
CameraInfo:std_msgs/Header header,uint32 height,uint32 width,string distortion_model,float64[] d,float64[9] k,float64[9] r,float64[12] p,uint32 binning_x,uint32 binning_y,RegionOfInterest roi
ChannelFloat32:string name,float32[] values
CompressedImage:std_msgs/Header header,string format,uint8[] data
FluidPressure:std_msgs/Header header,float64 fluid_pressure,float64 variance
Illuminance:std_msgs/Header header,float64 illuminance,float64 variance
Image:std_msgs/Header header,uint32 height,uint32 width,string encoding,uint8 is_bigendian,uint32 step,uint8[] data
Imu:std_msgs/Header header,geometry_msgs/Quaternion orientation,float64[9] orientation_covariance,geometry_msgs/Vector3 angular_velocity,float64[9] angular_velocity_covariance,geometry_msgs/Vector3 linear_acceleration,float64[9] linear_acceleration_covariance
JointState:std_msgs/Header header,string[] name,float64[] position,float64[] velocity,float64[] effort
Joy:std_msgs/Header header,float32[] axes,int32[] buttons
JoyFeedback:uint8 type,uint8 id,float32 intensity
JoyFeedbackArray:JoyFeedback[] array
LaserEcho:float32[] echoes
LaserScan:std_msgs/Header header,float32 angle_min,float32 angle_max,float32 angle_increment,float32 time_increment,float32 scan_time,float32 range_min,float32 range_max,float32[] ranges,float32[] intensities
MagneticField:std_msgs/Header header,geometry_msgs/Vector3 magnetic_field,float64[9] magnetic_field_covariance
MultiDOFJointState:std_msgs/Header header,string[] joint_names,geometry_msgs/Transform[] transforms,geometry_msgs/Twist[] twist,geometry_msgs/Wrench[] wrench
MultiEchoLaserScan:std_msgs/Header header,float32 angle_min,float32 angle_max,float32 angle_increment,float32 time_increment,float32 scan_time,float32 range_min,float32 range_max,LaserEcho[] ranges,LaserEcho[] intensities
NavSatFix:std_msgs/Header header,NavSatStatus status,float64 latitude,float64 longitude,float64 altitude,float64[9] position_covariance,uint8 position_covariance_type
NavSatStatus:int8 status,uint16 service
PointCloud:std_msgs/Header header,geometry_msgs/Point32[] points,ChannelFloat32[] channels
PointCloud2:std_msgs/Header header,uint32 height,uint32 width,PointField[] fields,bool is_bigendian,uint32 point_step,uint32 row_step,uint8[] data,bool is_dense
PointField:string name,uint32 offset,uint8 datatype,uint32 count
Range:std_msgs/Header header,uint8 radiation_type,float32 field_of_view,float32 min_range,float32 max_range,float32 range,float32 variance
RegionOfInterest:uint32 x_offset,uint32 y_offset,uint32 height,uint32 width,bool do_rectify
RelativeHumidity:std_msgs/Header header,float64 relative_humidity,float64 variance
Temperature:std_msgs/Header header,float64 temperature,float64 variance
TimeReference:std_msgs/Header header,builtin_interfaces/Time time_ref,string source
@sensor_msgs/srv
SetCameraInfo:sensor_msgs/CameraInfo camera_info---bool success,string status_message
@nav_msgs/msg
Goals:std_msgs/Header header,geometry_msgs/PoseStamped[] goals
GridCells:std_msgs/Header header,float32 cell_width,float32 cell_height,geometry_msgs/Point[] cells
MapMetaData:builtin_interfaces/Time map_load_time,float32 resolution,uint32 width,uint32 height,geometry_msgs/Pose origin
OccupancyGrid:std_msgs/Header header,MapMetaData info,int8[] data
Odometry:std_msgs/Header header,string child_frame_id,geometry_msgs/PoseWithCovariance pose,geometry_msgs/TwistWithCovariance twist
Path:std_msgs/Header header,geometry_msgs/PoseStamped[] poses
Trajectory:std_msgs/Header header,TrajectoryPoint[] points
TrajectoryPoint:std_msgs/Header header,geometry_msgs/Pose pose,geometry_msgs/Twist velocity,geometry_msgs/Accel acceleration,geometry_msgs/Wrench effort
@nav_msgs/srv
GetMap:---OccupancyGrid map
GetPlan:geometry_msgs/PoseStamped start,geometry_msgs/PoseStamped goal,float32 tolerance---Path plan
LoadMap:string map_url---nav_msgs/OccupancyGrid map,uint8 result
SetMap:nav_msgs/OccupancyGrid map,geometry_msgs/PoseWithCovarianceStamped initial_pose---bool success
@tf2_msgs/msg
TF2Error:uint8 error,string error_string
TFMessage:geometry_msgs/TransformStamped[] transforms
@tf2_msgs/action
LookupTransform:string target_frame,string source_frame,builtin_interfaces/Time source_time,builtin_interfaces/Duration timeout,builtin_interfaces/Time target_time,string fixed_frame,bool advanced---geometry_msgs/TransformStamped transform,tf2_msgs/TF2Error error---
@tf2_msgs/srv
FrameGraph:---string frame_yaml
@diagnostic_msgs/msg
DiagnosticArray:std_msgs/Header header,DiagnosticStatus[] status
DiagnosticStatus:byte level,string name,string message,string hardware_id,KeyValue[] values
KeyValue:string key,string value
@diagnostic_msgs/srv
AddDiagnostics:string load_namespace---bool success,string message
SelfTest:---string id,byte passed,DiagnosticStatus[] status
@trajectory_msgs/msg
JointTrajectory:std_msgs/Header header,string[] joint_names,JointTrajectoryPoint[] points
JointTrajectoryPoint:float64[] positions,float64[] velocities,float64[] accelerations,float64[] effort,builtin_interfaces/Duration time_from_start
MultiDOFJointTrajectory:std_msgs/Header header,string[] joint_names,MultiDOFJointTrajectoryPoint[] points
MultiDOFJointTrajectoryPoint:geometry_msgs/Transform[] transforms,geometry_msgs/Twist[] velocities,geometry_msgs/Twist[] accelerations,builtin_interfaces/Duration time_from_start
@visualization_msgs/msg
ImageMarker:std_msgs/Header header,string ns,int32 id,int32 type,int32 action,geometry_msgs/Point position,float32 scale,std_msgs/ColorRGBA outline_color,uint8 filled,std_msgs/ColorRGBA fill_color,builtin_interfaces/Duration lifetime,geometry_msgs/Point[] points,std_msgs/ColorRGBA[] outline_colors
InteractiveMarker:std_msgs/Header header,geometry_msgs/Pose pose,string name,string description,float32 scale,MenuEntry[] menu_entries,InteractiveMarkerControl[] controls
InteractiveMarkerControl:string name,geometry_msgs/Quaternion orientation,uint8 orientation_mode,uint8 interaction_mode,bool always_visible,Marker[] markers,bool independent_marker_orientation,string description
InteractiveMarkerFeedback:std_msgs/Header header,string client_id,string marker_name,string control_name,uint8 event_type,geometry_msgs/Pose pose,uint32 menu_entry_id,geometry_msgs/Point mouse_point,bool mouse_point_valid
InteractiveMarkerInit:string server_id,uint64 seq_num,InteractiveMarker[] markers
InteractiveMarkerPose:std_msgs/Header header,geometry_msgs/Pose pose,string name
InteractiveMarkerUpdate:string server_id,uint64 seq_num,uint8 type,InteractiveMarker[] markers,InteractiveMarkerPose[] poses,string[] erases
Marker:std_msgs/Header header,string ns,int32 id,int32 type,int32 action,geometry_msgs/Pose pose,geometry_msgs/Vector3 scale,std_msgs/ColorRGBA color,builtin_interfaces/Duration lifetime,bool frame_locked,geometry_msgs/Point[] points,std_msgs/ColorRGBA[] colors,string texture_resource,sensor_msgs/CompressedImage texture,UVCoordinate[] uv_coordinates,string text,string mesh_resource,MeshFile mesh_file,bool mesh_use_embedded_materials
MarkerArray:Marker[] markers
MenuEntry:uint32 id,uint32 parent_id,string title,string command,uint8 command_type
MeshFile:string filename,uint8[] data
UVCoordinate:float32 u,float32 v
@visualization_msgs/srv
GetInteractiveMarkers:---uint64 sequence_number,InteractiveMarker[] markers
@shape_msgs/msg
Mesh:MeshTriangle[] triangles,geometry_msgs/Point[] vertices
MeshTriangle:uint32[3] vertex_indices
Plane:float64[4] coef
SolidPrimitive:uint8 type,float64[<=3] dimensions,geometry_msgs/Polygon polygon
@stereo_msgs/msg
DisparityImage:std_msgs/Header header,sensor_msgs/Image image,float32 f,float32 t,sensor_msgs/RegionOfInterest valid_window,float32 min_disparity,float32 max_disparity,float32 delta_d
@action_msgs/msg
GoalInfo:unique_identifier_msgs/UUID goal_id,builtin_interfaces/Time stamp
GoalStatus:GoalInfo goal_info,int8 status
GoalStatusArray:GoalStatus[] status_list
@action_msgs/srv
CancelGoal:GoalInfo goal_info---int8 return_code,GoalInfo[] goals_canceling
@unique_identifier_msgs/msg
UUID:uint8[16] uuid
@rcl_interfaces/msg
FloatingPointRange:float64 from_value,float64 to_value,float64 step
IntegerRange:int64 from_value,int64 to_value,uint64 step
ListParametersResult:string[] names,string[] prefixes
Log:builtin_interfaces/Time stamp,uint8 level,string name,string msg,string file,string function,uint32 line
LoggerLevel:string name,uint32 level
Parameter:string name,ParameterValue value
ParameterDescriptor:string name,uint8 type,string description,string additional_constraints,bool read_only,bool dynamic_typing,FloatingPointRange[<=1] floating_point_range,IntegerRange[<=1] integer_range
ParameterEvent:builtin_interfaces/Time stamp,string node,Parameter[] new_parameters,Parameter[] changed_parameters,Parameter[] deleted_parameters
ParameterEventDescriptors:ParameterDescriptor[] new_parameters,ParameterDescriptor[] changed_parameters,ParameterDescriptor[] deleted_parameters
ParameterType:
ParameterValue:uint8 type,bool bool_value,int64 integer_value,float64 double_value,string string_value,byte[] byte_array_value,bool[] bool_array_value,int64[] integer_array_value,float64[] double_array_value,string[] string_array_value
SetLoggerLevelsResult:bool successful,string reason
SetParametersResult:bool successful,string reason
@rcl_interfaces/srv
DescribeParameters:string[] names---ParameterDescriptor[] descriptors
GetLoggerLevels:string[] names---LoggerLevel[] levels
GetParameterTypes:string[] names---uint8[] types
GetParameters:string[] names---ParameterValue[] values
ListParameters:string[] prefixes,uint64 depth---ListParametersResult result
SetLoggerLevels:LoggerLevel[] levels---SetLoggerLevelsResult[] results
SetParameters:Parameter[] parameters---SetParametersResult[] results
SetParametersAtomically:Parameter[] parameters---SetParametersResult result
@rosgraph_msgs/msg
Action:string name,Service send_goal,Service get_result,Service cancel_goal,Topic feedback,Topic status
Clock:builtin_interfaces/Time clock
Graph:Node[] nodes
InterfaceType:string name,TypeHash hash
Node:string name,rcl_interfaces/ParameterDescriptor[] parameters,rcl_interfaces/ParameterValue[] parameter_values,Topic[] publishers,Topic[] subscriptions,Service[] service_clients,Service[] service_servers,Action[] action_clients,Action[] action_servers
QoSProfile:uint32 depth,builtin_interfaces/Duration deadline,builtin_interfaces/Duration lifespan,uint8 history,uint8 reliability,uint8 durability,uint8 liveliness,builtin_interfaces/Duration liveliness_lease_duration
Service:string name,InterfaceType request_type,QoSProfile request_qos,InterfaceType response_type,QoSProfile response_qos
Topic:string name,InterfaceType type,QoSProfile qos
TypeHash:uint8 version,uint8[32] value
@statistics_msgs/msg
MetricsMessage:string measurement_source_name,string metrics_source,string unit,builtin_interfaces/Time window_start,builtin_interfaces/Time window_stop,StatisticDataPoint[] statistics
StatisticDataPoint:uint8 data_type,float64 data
StatisticDataType:
@lifecycle_msgs/msg
State:uint8 id,string label
Transition:uint8 id,string label
TransitionDescription:Transition transition,State start_state,State goal_state
TransitionEvent:builtin_interfaces/Time stamp,Transition transition,State start_state,State goal_state
@lifecycle_msgs/srv
ChangeState:Transition transition---bool success
GetAvailableStates:---State[] available_states
GetAvailableTransitions:---TransitionDescription[] available_transitions
GetState:---State current_state
@service_msgs/msg
ServiceEventInfo:uint8 event_type,builtin_interfaces/Time stamp,char[16] client_gid,int64 sequence_number
@std_srvs/srv
Empty:---
SetBool:bool data---bool success,string message
Trigger:---bool success,string message
@map_msgs/msg
OccupancyGridUpdate:std_msgs/Header header,int32 x,int32 y,uint32 width,uint32 height,int8[] data
PointCloud2Update:std_msgs/Header header,uint32 type,sensor_msgs/PointCloud2 points
ProjectedMap:nav_msgs/OccupancyGrid map,float64 min_z,float64 max_z
ProjectedMapInfo:string frame_id,float64 x,float64 y,float64 width,float64 height,float64 min_z,float64 max_z
@map_msgs/srv
GetMapROI:float64 x,float64 y,float64 l_x,float64 l_y---nav_msgs/OccupancyGrid sub_map
GetPointMap:---sensor_msgs/PointCloud2 map
GetPointMapROI:float64 x,float64 y,float64 z,float64 r,float64 l_x,float64 l_y,float64 l_z---sensor_msgs/PointCloud2 sub_map
ProjectedMapsInfo:map_msgs/ProjectedMapInfo[] projected_maps_info---
SaveMap:std_msgs/String filename---
SetMapProjections:---map_msgs/ProjectedMapInfo[] projected_maps_info
@composition_interfaces/srv
ListNodes:---string[] full_node_names,uint64[] unique_ids
LoadNode:string package_name,string plugin_name,string node_name,string node_namespace,uint8 log_level,string[] remap_rules,rcl_interfaces/Parameter[] parameters,rcl_interfaces/Parameter[] extra_arguments---bool success,string error_message,string full_node_name,uint64 unique_id
UnloadNode:uint64 unique_id---bool success,string error_message
@type_description_interfaces/msg
Field:string name,FieldType type,string default_value
FieldType:uint8 type_id,uint64 capacity,uint64 string_capacity,string<=255 nested_type_name
IndividualTypeDescription:string<=255 type_name,Field[] fields
KeyValue:string key,string value
TypeDescription:IndividualTypeDescription type_description,IndividualTypeDescription[] referenced_type_descriptions
TypeSource:string type_name,string encoding,string raw_file_contents
@type_description_interfaces/srv
GetTypeDescription:string type_name,string type_hash,bool include_type_sources---bool successful,string failure_reason,TypeDescription type_description,TypeSource[] type_sources,KeyValue[] extra_information
@example_interfaces/msg
Bool:bool data
Byte:byte data
ByteMultiArray:MultiArrayLayout layout,byte[] data
Char:char data
Empty:
Float32:float32 data
Float32MultiArray:MultiArrayLayout layout,float32[] data
Float64:float64 data
Float64MultiArray:MultiArrayLayout layout,float64[] data
Int16:int16 data
Int16MultiArray:MultiArrayLayout layout,int16[] data
Int32:int32 data
Int32MultiArray:MultiArrayLayout layout,int32[] data
Int64:int64 data
Int64MultiArray:MultiArrayLayout layout,int64[] data
Int8:int8 data
Int8MultiArray:MultiArrayLayout layout,int8[] data
MultiArrayDimension:string label,uint32 size,uint32 stride
MultiArrayLayout:MultiArrayDimension[] dim,uint32 data_offset
String:string data
UInt16:uint16 data
UInt16MultiArray:MultiArrayLayout layout,uint16[] data
UInt32:uint32 data
UInt32MultiArray:MultiArrayLayout layout,uint32[] data
UInt64:uint64 data
UInt64MultiArray:MultiArrayLayout layout,uint64[] data
UInt8:uint8 data
UInt8MultiArray:MultiArrayLayout layout,uint8[] data
WString:wstring data
@example_interfaces/action
Fibonacci:int32 order---int32[] sequence---int32[] sequence
@example_interfaces/srv
AddTwoInts:int64 a,int64 b---int64 sum
SetBool:bool data---bool success,string message
Trigger:---bool success,string message
@pcl_msgs/msg
ModelCoefficients:std_msgs/Header header,float32[] values
PointIndices:std_msgs/Header header,int32[] indices
PolygonMesh:std_msgs/Header header,sensor_msgs/PointCloud2 cloud,Vertices[] polygons
Vertices:uint32[] vertices
@pcl_msgs/srv
UpdateFilename:string filename---bool success
@rosbag2_interfaces/msg
MessagesLostEvent:string node_name,MessagesLostEventTopicStat[] messages_lost_statistics
MessagesLostEventTopicStat:string topic_name,uint64 messages_lost_in_transport,uint64 messages_lost_in_recorder
ReadSplitEvent:string closed_file,string opened_file,string node_name
WriteSplitEvent:string closed_file,string opened_file,string node_name
@rosbag2_interfaces/srv
Burst:uint64 num_messages---uint64 actually_burst
GetRate:---float64 rate
IsDiscoveryRunning:---bool running
IsPaused:---bool paused
Pause:---
Play:builtin_interfaces/Time start_offset,builtin_interfaces/Duration playback_duration,builtin_interfaces/Time playback_until_timestamp---bool success
PlayNext:---bool success
Record:string uri,builtin_interfaces/Time start_time---int32 return_code,string error_string
Resume:builtin_interfaces/Time resume_time,int32 resume_mode,string tracking_topic_name---int32 return_code,string error_string
Seek:builtin_interfaces/Time time---bool success
SetRate:float64 rate---bool success
Snapshot:---bool success
SplitBagfile:builtin_interfaces/Time split_time,int32 split_mode,string tracking_topic_name---int32 return_code,string error_string
StartDiscovery:---int32 return_code,string error_string
Stop:---int32 return_code,string error_string
StopDiscovery:---int32 return_code,string error_string
TogglePaused:---
=jazzy
@geometry_msgs/msg
Pose2D:float64 x,float64 y,float64 theta
@lifecycle_msgs/msg
TransitionEvent:uint64 timestamp,Transition transition,State start_state,State goal_state
=humble
@sensor_msgs/msg
Range:std_msgs/Header header,uint8 radiation_type,float32 field_of_view,float32 min_range,float32 max_range,float32 range
=foxy
@visualization_msgs/msg
Marker:std_msgs/Header header,string ns,int32 id,int32 type,int32 action,geometry_msgs/Pose pose,geometry_msgs/Vector3 scale,std_msgs/ColorRGBA color,builtin_interfaces/Duration lifetime,bool frame_locked,geometry_msgs/Point[] points,std_msgs/ColorRGBA[] colors,string text,string mesh_resource,bool mesh_use_embedded_materials
@shape_msgs/msg
SolidPrimitive:uint8 type,float64[<=3] dimensions
@rcl_interfaces/msg
ParameterDescriptor:string name,uint8 type,string description,string additional_constraints,bool read_only,FloatingPointRange[<=1] floating_point_range,IntegerRange[<=1] integer_range
"""


if __name__ == '__main__':
    sys.exit(main())
