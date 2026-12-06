"""Private per-run diagnostics; never log provider inputs or credentials."""

import json
import os
import sys
import tempfile
import time
from datetime import datetime, timezone


class RunLog:
    def __init__(self, command):
        descriptor, self.path = tempfile.mkstemp(
            prefix="morning-magazine-", suffix=".jsonl", dir="/tmp"
        )
        os.chmod(self.path, 0o600)
        self.stream = os.fdopen(descriptor, "w", encoding="utf-8")
        self.started = time.monotonic()
        print(f"Morning Magazine log: {self.path}", file=sys.stderr)
        self.write("started", command=command)

    def write(self, event, **fields):
        record = {
            "at": datetime.now(timezone.utc).isoformat(),
            "event": event,
            **fields,
        }
        self.stream.write(json.dumps(record, ensure_ascii=False) + "\n")
        self.stream.flush()

    def finish(self, code):
        self.write(
            "finished",
            exit_code=code,
            elapsed_seconds=round(time.monotonic() - self.started, 3),
        )
        self.stream.close()
        print(
            f"Morning Magazine finished (exit {code}); log: {self.path}",
            file=sys.stderr,
        )
