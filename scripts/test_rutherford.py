"""Run the pinned Rutherford suite against the in-tree source in its original layout."""

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path


def main() -> int:
    # InferSplice is the installed distribution; the wheel smoke checks its wire version.
    standalone_version_test = "tests/test_gate.py::test_the_version_helper_reads_this_distribution_not_the_framework"
    root = Path(__file__).resolve().parents[1]
    fixture = root / "third-party" / "rutherford"
    with tempfile.TemporaryDirectory(prefix="infersplice-rutherford-tests-") as directory:
        tree = Path(directory)
        shutil.copytree(fixture / "test-support", tree, dirs_exist_ok=True)
        shutil.copytree(fixture / "tests", tree / "tests", ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copyfile(fixture / "upstream-pyproject.toml", tree / "pyproject.toml")
        (tree / "src").mkdir()
        (tree / "src" / "rutherford").symlink_to(root / "src" / "rutherford", target_is_directory=True)
        home = tree / "home"
        home.mkdir()
        env = {
            "PATH": "/usr/local/bin:/usr/bin:/bin",
            "HOME": str(home),
            "LANG": "C.UTF-8",
            "PYTHONPATH": str(tree / "src"),
            "GIT_CONFIG_NOSYSTEM": "1",
        }
        if "TMPDIR" in os.environ:
            env["TMPDIR"] = os.environ["TMPDIR"]
        return subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                "-q",
                "-m",
                "not integration",
                "--deselect",
                standalone_version_test,
                *sys.argv[1:],
            ],
            cwd=tree,
            env=env,
        ).returncode


if __name__ == "__main__":
    raise SystemExit(main())
