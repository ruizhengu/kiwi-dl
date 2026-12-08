"""Every test runs against its own megapull home, never the operator's.

`tests/conftest.py` points `MEGAPULL_HOME` at a per-test directory. Without it
a test that saves config or a proxy pool would write into the operator's real
`~/Library/Application Support/megapull` (or XDG directories) - silently
changing their proxy policy or download settings.
"""

from __future__ import annotations

import os
from pathlib import Path

from megapull.config import config_file, data_dir, log_dir, user_dir


def _real_dirs() -> list[Path]:
    """The operator's actual megapull locations, from the real $HOME."""
    home = Path(os.path.expanduser("~"))
    return [
        home / "Library" / "Application Support" / "megapull",
        home / "Library" / "Logs" / "megapull",
        home / ".config" / "megapull",
        home / ".local" / "share" / "megapull",
        home / ".local" / "state" / "megapull",
    ]


def test_the_home_override_is_always_set_during_a_test():
    assert os.environ.get("MEGAPULL_HOME"), "conftest must isolate every test"


def test_every_resolved_path_stays_out_of_the_real_dirs():
    for resolver in (user_dir, data_dir, config_file, log_dir):
        resolved = resolver().resolve()
        for real in _real_dirs():
            assert resolved != real and real not in resolved.parents, resolver.__name__
