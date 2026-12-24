import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(Path(__file__).resolve().parent), str(ROOT)]
spec = importlib.util.spec_from_file_location('ros2bag2csv', ROOT / 'ros2bag2csv.py')
module = importlib.util.module_from_spec(spec)
sys.modules['ros2bag2csv'] = module
spec.loader.exec_module(module)


@pytest.fixture
def run(capsys):
    """Runs the command line in-process: run('export', bag) -> (exit code, text shown to the user)."""
    def call(*argv):
        code = module.main([str(a) for a in argv])
        got = capsys.readouterr()
        return code, got.out + got.err
    return call


@pytest.fixture
def ros2bag2csv():
    return module


@pytest.fixture(autouse=True)
def no_ros_installed(monkeypatch):
    """The tests must pass, and mean the same, on a computer without ROS."""
    monkeypatch.delenv('AMENT_PREFIX_PATH', raising=False)
    monkeypatch.setattr(module.InstalledRosSource, 'places', '/nonexistent/*')
