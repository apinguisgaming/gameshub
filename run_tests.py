"""Run pytest in a disposable copy. The legacy suite deletes whole lobby tables."""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile


ROOT = Path(__file__).resolve().parent


def main():
    with tempfile.TemporaryDirectory(prefix="gamehub-tests-") as directory:
        work = Path(directory)
        # Include working edits and new tests, but no ignored files or local databases.
        files = subprocess.check_output(
            ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard",
             "*.py", "templates", "static", "games", "data/song_data.json"],
            cwd=ROOT,
        )
        for name in files.split(b"\0"):
            if not name:
                continue
            path = Path(name.decode("utf-8"))
            source = ROOT / path
            if path.name.startswith(".env") or not source.is_file() or source.is_symlink():
                continue
            target = work / path
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)

        env = {k: v for k, v in os.environ.items()
               if not k.startswith(("PUSHER_", "ULTRASONG_", "GOOGLE_MAPS_", "PYTEST_"))
               and k not in ("PYTHONPATH", "SECRET_KEY")}
        env.update(DATA_DIR=str(work / "data"), STORAGE_BACKEND="sqlite",
                   SECRET_KEY="disposable-test-key", PYTEST_DISABLE_PLUGIN_AUTOLOAD="1")
        return subprocess.call([sys.executable, "-m", "pytest", *sys.argv[1:]],
                               cwd=work, env=env)


if __name__ == "__main__":
    sys.exit(main())
