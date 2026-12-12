"""The source tree must be free of pyflakes warnings (unused imports and locals, empty f-strings)."""
from pyflakes.api import checkRecursive
from pyflakes.reporter import Reporter
import io
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


class _Collect(Reporter):
    def __init__(self):
        self.messages: list[str] = []
        super().__init__(io.StringIO(), io.StringIO())

    def flake(self, message):
        self.messages.append(str(message))


def test_pyflakes_clean():
    reporter = _Collect()
    checkRecursive([str(ROOT / "tmap"), str(ROOT / "tests")], reporter)
    assert reporter.messages == []
