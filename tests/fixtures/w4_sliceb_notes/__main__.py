"""Entry point for running the notes service as a module.

Usage:
    python -m freetalon.notes

Configuration is read from environment variables:
- FREETALON_NOTES_STORE_PATH (default: /home/seeker/freetalon-workspace/notes-store.json)
- FREETALON_NOTES_HOST (default: 127.0.0.1)
- FREETALON_NOTES_PORT (default: 8082)
"""

import os
import sys

from freetalon.notes import server


def main():
    """Main entry point for the notes service.

    Reads configuration from environment variables and starts the server.
    """
    store_path = os.environ.get(
        "FREETALON_NOTES_STORE_PATH",
        "/home/seeker/freetalon-workspace/notes-store.json"
    )
    host = os.environ.get("FREETALON_NOTES_HOST", "127.0.0.1")
    port = int(os.environ.get("FREETALON_NOTES_PORT", "8082"))

    # Import store here to avoid circular imports at module load time
    from freetalon.notes.store import NoteStore

    store = NoteStore(store_path)
    srv = server.make_server(store, host=host, port=port)

    print(f"Serving notes on {host}:{srv.server_address[1]}", file=sys.stderr)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.shutdown()
        srv.server_close()


if __name__ == "__main__":
    main()
