"""A stand-in for the SSH tunnel: the app's StdioRelay running a local netcat-like script.

The script behaves like OpenBSD "nc -N HOST PORT" as measured on the server: it
half-closes on stdin EOF and keeps stdout open after the network side closes
until stdin is closed too.  Each request through the relay starts one such
process, like one ``ssh … connect`` session.
"""

import sys
import textwrap

FAKE_NC = textwrap.dedent('''
    import os, socket, sys, threading
    s = socket.create_connection((sys.argv[1], int(sys.argv[2])))
    done = threading.Event()
    def up():
        while (b := os.read(0, 65536)):
            s.sendall(b)
        s.shutdown(socket.SHUT_WR)
        done.set()
    threading.Thread(target=up, daemon=True).start()
    while (b := s.recv(65536)):
        os.write(1, b)
    done.wait()
''')


def session_command(tmp_path, port):
    """The command the relay runs per request (instead of ``ssh … connect``)."""
    script = tmp_path / "fake_nc.py"
    if not script.exists():
        script.write_text(FAKE_NC)
    return [sys.executable, str(script), "127.0.0.1", str(port)]
