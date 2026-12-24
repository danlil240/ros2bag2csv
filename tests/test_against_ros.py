"""Compares the decoder with ROS 2 itself: random messages of every installed interface type.

Runs only in a sourced ROS 2 environment:
    source /opt/ros/<distro>/setup.bash && python3 -m pytest tests/test_against_ros.py
"""
import array
import importlib
import random
from pathlib import Path

import pytest

pytest.importorskip('rclpy', reason='needs a sourced ROS 2')
import ros2bag2csv as tool  # noqa: E402
from ament_index_python.packages import get_package_share_directory, get_packages_with_prefixes  # noqa: E402
from rclpy.serialization import serialize_message  # noqa: E402
from rosidl_runtime_py.utilities import get_message  # noqa: E402

PACKAGES = sorted({line[1:].split('/')[0] for line in tool.BUILTIN_DEFINITIONS.splitlines() if line.startswith('@')}
                  & set(get_packages_with_prefixes()))
RANGES = {'int8': (-2**7, 2**7 - 1), 'uint8': (0, 2**8 - 1), 'int16': (-2**15, 2**15 - 1), 'uint16': (0, 2**16 - 1), 'int32': (-2**31, 2**31 - 1),
          'uint32': (0, 2**32 - 1), 'int64': (-2**63, 2**63 - 1), 'uint64': (0, 2**64 - 1)}


def names():
    for package in PACKAGES:
        share = Path(get_package_share_directory(package))
        yield from ('%s/msg/%s' % (package, p.stem) for p in sorted(share.glob('msg/*.msg')))
        yield from ('%s/srv/%s_%s' % (package, p.stem, e) for p in sorted(share.glob('srv/*.srv')) for e in ('Request', 'Response', 'Event'))
        yield from ('%s/action/%s_%s' % (package, p.stem, e) for p in sorted(share.glob('action/*.action'))
                    for e in ('Goal', 'Result', 'Feedback', 'FeedbackMessage', 'SendGoal_Request', 'SendGoal_Response', 'GetResult_Response'))


def nested_class(kind, parent):
    """'pkg/Name' may be a message, or a part of the service or action that uses it."""
    package, name = kind.split('/')
    for sub in ('msg', parent.__class__.__module__.split('.')[1]):
        try:
            return get_message('%s/%s/%s' % (package, sub, name))
        except (AttributeError, ModuleNotFoundError):
            pass
        base, _, part = name.rpartition('_')
        try:
            return getattr(getattr(importlib.import_module('%s.%s' % (package, sub)), base), part)
        except (AttributeError, ModuleNotFoundError):
            pass
    raise AssertionError('%s not found' % kind)


def random_value(kind, rng, parent=None):
    if '/' in kind:
        return fill(nested_class(kind, parent)(), rng)
    if kind in RANGES:
        return rng.randint(*RANGES[kind])
    if kind in ('float', 'double'):
        return rng.choice([0.0, 1.5, -2.25, float(rng.randint(-10**6, 10**6))])
    if kind == 'boolean':
        return rng.random() < 0.5
    if kind == 'octet':
        return bytes([rng.randint(0, 255)])
    if kind.startswith(('string', 'wstring')):
        return ''.join(rng.choice('abcXYZ é/_') for _ in range(rng.randint(0, 9)))
    raise AssertionError(kind)


def fill(msg, rng):
    for field, kind in msg.get_fields_and_field_types().items():
        if kind.startswith('sequence<'):
            inner, _, bound = kind[9:-1].partition(', ')
            value = [random_value(inner, rng, msg) for _ in range(rng.randint(0, min(4, int(bound or 4))))]
        elif kind.endswith(']'):
            inner, size = kind[:-1].split('[')
            value = [random_value(inner, rng, msg) for _ in range(int(size))]
        else:
            value = random_value(kind, rng, msg)
        setattr(msg, field, value)
    return msg


def plain(v):
    """The ROS message as dicts and lists, in the form to_json() gives."""
    if hasattr(v, 'get_fields_and_field_types'):
        out = {f: plain(getattr(v, f)) for f in v.get_fields_and_field_types()}
        return {k: bytes(x).hex() if k in ('uuid', 'client_gid') else x for k, x in out.items()}
    if isinstance(v, bytes):
        return v[0]
    if isinstance(v, str) or v is None or isinstance(v, (bool, int, float)):
        return v
    if isinstance(v, (list, tuple, array.array)) or hasattr(v, 'tolist'):
        return [plain(x) for x in (v.tolist() if hasattr(v, 'tolist') else v)]
    raise AssertionError(type(v))


@pytest.mark.parametrize('name', list(names()))
def test_random_messages_decode_to_the_values_ros_wrote(name):
    rng = random.Random(name)
    package, kind, rest = name.split('/')
    try:
        cls = get_message(name)
    except AttributeError:
        base, _, part = rest.rpartition('_')
        cls = getattr(getattr(importlib.import_module('%s.%s' % (package, kind)), base), part)
    layouts = [layout for layout, _ in tool.Library().layouts(name)]
    for _ in range(12):
        msg = fill(cls(), rng)
        data = serialize_message(msg)
        layout = max(layouts, key=lambda candidate: tool.fit(candidate, [data])[:2])
        wchar = tool.fit(layout, [data])[2]
        got = tool.to_json(layout.tree, layout.decode(data, wchar=wchar), lambda path, raw: list(raw))
        assert got == plain(msg)
