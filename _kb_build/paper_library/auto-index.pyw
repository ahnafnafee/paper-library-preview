"""Task Scheduler entry point that never allocates a console for the indexer."""
import os
from datetime import datetime
from pathlib import Path
import subprocess
import sys
import traceback


def main():
    folder = Path(__file__).resolve().parent
    root = folder.parents[1]
    state = Path(os.getenv("LOCALAPPDATA") or Path.home() / ".local/state") / "Paper Library Preview"
    state.mkdir(parents=True, exist_ok=True)
    uv = Path.home() / ".local" / "bin" / "uv.exe"
    script = folder.parent / "embed_index" / "paper_index.py"
    with (state / "auto-index.log").open("w", encoding="utf-8") as log:
        print(f"{datetime.now().astimezone().isoformat()} Background paper index check", file=log, flush=True)
        try:
            run = subprocess.run(
                [uv, "run", script, "library", "sync"],
                cwd=root, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                env=os.environ | {"PYTHONUTF8": "1"}, creationflags=subprocess.CREATE_NO_WINDOW,
            )
            result = run.returncode
        except OSError:
            traceback.print_exc(file=log)
            result = 1
        print(f"{datetime.now().astimezone().isoformat()} Exit code {result}", file=log)
    return result


if __name__ == "__main__":
    sys.exit(main())
