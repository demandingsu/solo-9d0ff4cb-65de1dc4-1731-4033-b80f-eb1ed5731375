"""pytest 夹具：按需在临时目录生成录波样例。"""

from __future__ import annotations

import os
import subprocess
import sys

import pytest


@pytest.fixture(scope="session")
def sample_dir(tmp_path_factory):
    out = tmp_path_factory.mktemp("samples")
    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    script = os.path.join(repo_root, "scripts", "make_samples.py")
    subprocess.run(
        [sys.executable, "-I", script, str(out)],
        check=True,
        env={"PATH": os.environ.get("PATH", "")},
    )
    return str(out)
