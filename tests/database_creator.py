"""One of the two processes of `test_two_processes_can_create_the_same_database`.

    python database_creator.py <fd> <path>...

`fd` is a socket to the other one. Each path is created by both at once: they meet over
the socket before it. A line for each path says the schema version read from it.

It imports the product's `trove.db` and no pytest: under load, with no bytecode kept,
importing pytest took a process a minute.
"""

from __future__ import annotations

import socket
import sys
from pathlib import Path

from trove import db


def main() -> None:
    other = socket.socket(fileno=int(sys.argv[1]))
    for path in sys.argv[2:]:
        other.sendall(b".")
        if not other.recv(1):
            sys.exit("the other process is gone")
        conn = db.open_writer(Path(path))
        version = conn.execute("SELECT value FROM sync_meta WHERE key='db_schema'").fetchone()[0]
        conn.close()
        print(version, flush=True)


if __name__ == "__main__":
    main()
