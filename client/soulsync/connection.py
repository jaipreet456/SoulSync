"""Connection to the SoulSync Bridge through SSH, with a dedicated restricted key.

The key has *no* port forwarding at all (see docs/SERVER_SETUP.md). Its forced command does
exactly one of two things, chosen by the requested command:

  * ``token``   prints the bridge's API token (pairing);
  * anything else connects stdin/stdout to 127.0.0.1:47800 on the server (the bridge API).

The client keeps one authenticated SSH master connection open (ControlMaster) and serves a
local HTTP port: every incoming local connection becomes one ``ssh … connect`` session over
that master, piped to the bridge. No SSH handshake per request, no forwarding on the server.
"""

import atexit
import os
import select
import shutil
import socket
import subprocess
import tempfile
import threading
import time

from . import secretstore
from .api import ApiError, BridgeApi

TOKEN_SECRET = "bridge-token"

DISCONNECTED = "disconnected"
CONNECTING = "connecting"
CONNECTED = "connected"
ERROR = "error"

HEALTH_TIMEOUT = 8         # seconds for one health-check ping
HEALTH_ATTEMPTS = 2
POLL_S = 0.25              # how often the supervisor looks at the SSH process and at requested checks
STOP_TIMEOUT = 5           # seconds the app waits for the tunnel to be cleaned up when it exits
MAX_SESSIONS = 8           # concurrent SSH sessions per tunnel (sshd allows 10 by default, incl. the master's)
ORPHAN_GRACE_S = 3         # after the app closed a request: time for the reply to finish before the session ends


def _pump_socket_to_pipe(sock, pipe):
    try:
        while True:
            data = sock.recv(65536)
            if not data:
                break
            pipe.write(data)
            pipe.flush()
    except (OSError, ValueError):
        pass
    finally:
        try:
            pipe.close()           # EOF → remote relay half-closes towards the bridge
        except OSError:
            pass


def _pump_pipe_to_socket(pipe, sock):
    try:
        while True:
            data = pipe.read1(65536)
            if not data:
                break
            sock.sendall(data)
    except (OSError, ValueError):
        pass
    finally:
        try:
            sock.shutdown(socket.SHUT_WR)
        except OSError:
            pass


def _peer_closed(conn):
    """Has the app closed this (not yet relayed) connection?

    Reading can't tell: the unread request is still in the socket's buffer, in front of the end of the stream.
    """
    poller = select.poll()
    poller.register(conn, select.POLLRDHUP)
    return bool(poller.poll(0))


class StdioRelay:
    """Local TCP listener; each connection is relayed through one SSH session (``connect``)."""

    def __init__(self, ssh_command, max_sessions=MAX_SESSIONS):
        self._ssh_command = ssh_command        # list: ssh … user@host connect
        self._server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._server.bind(("127.0.0.1", 0))
        self._server.listen(64)
        self.port = self._server.getsockname()[1]
        self._closed = threading.Event()
        self._procs = set()
        self._lock = threading.Lock()
        # More concurrent requests than this wait for a free session instead of being refused by sshd
        self._sessions = threading.BoundedSemaphore(max_sessions)
        self.waiting = 0                       # requests waiting for a free session
        self.never_sent = 0                    # requests that ended without getting one (only ever goes up)
        threading.Thread(target=self._accept_loop, name="SoulSyncRelay", daemon=True).start()

    @property
    def active_sessions(self):
        with self._lock:
            return sum(1 for proc in self._procs if proc.poll() is None)

    def _accept_loop(self):
        while not self._closed.is_set():
            try:
                conn, _addr = self._server.accept()
            except OSError:
                break
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _handle(self, conn):
        with self._lock:
            self.waiting += 1
        send = False
        try:
            while not self._sessions.acquire(timeout=1.0):
                if self._closed.is_set() or _peer_closed(conn):
                    conn.close()           # never sent: the app gave up waiting, or the tunnel is being replaced
                    return
            send = not (self._closed.is_set() or _peer_closed(conn))
        finally:
            with self._lock:               # together: a request that was not sent is always in one of the two counts
                self.waiting -= 1
                self.never_sent += not send
        try:
            if not send:
                conn.close()
                return
            self._relay(conn)
        finally:
            self._sessions.release()

    def _relay(self, conn):
        try:
            proc = subprocess.Popen(self._ssh_command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                    stderr=subprocess.DEVNULL)
        except OSError:
            conn.close()
            return
        with self._lock:
            self._procs.add(proc)
        upstream = threading.Thread(target=_pump_socket_to_pipe, args=(conn, proc.stdin), daemon=True)
        downstream = threading.Thread(target=_pump_pipe_to_socket, args=(proc.stdout, conn), daemon=True)
        upstream.start()
        downstream.start()
        # The app closes its side when it has the whole reply, or when it stops waiting (its time limit).  In the
        # second case the server may still be working; nobody will read the reply, so end the session instead of
        # keeping an SSH session open until the server finishes.
        upstream.join()
        downstream.join(ORPHAN_GRACE_S)
        if downstream.is_alive() and proc.poll() is None:
            proc.kill()
            downstream.join(5)
        conn.close()
        try:
            proc.wait(5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(5)
        with self._lock:
            self._procs.discard(proc)

    def close(self):
        self._closed.set()
        try:
            self._server.close()
        except OSError:
            pass
        with self._lock:
            procs = list(self._procs)
        for proc in procs:
            if proc.poll() is None:
                proc.kill()


class _Interrupted(Exception):
    """A reconnect or stop was requested while the supervisor was busy with the current connection."""


class Connection:
    """Keeps a tunnel + authenticated API client alive in a background thread, the supervisor.

    The supervisor alone opens, checks and closes the tunnel.  Everything else
    (failed requests, changed settings, the app closing) only leaves a request:
    ``reconnect()``, ``request_failed()`` or ``stop()``.  Requests that arrive
    together are answered by one check or one new connection.
    """

    def __init__(self, config, on_change=None):
        self.config = config
        self._on_change = on_change
        self.state = DISCONNECTED
        self.message = "Not connected"
        self.api = None
        self._proc = None          # SSH master connection
        self._relay = None
        self._control_dir = None
        self._thread = None
        self._stop = threading.Event()
        self._interrupt = threading.Event()     # end the current connection (attempt) now: reconnect or stop
        self._check = threading.Event()         # a request failed: is the connection still healthy?

    # Public: requests to the supervisor (any thread) #

    def start(self):
        if self._thread and self._thread.is_alive():
            self.reconnect()
            return
        self._stop.clear()
        atexit.register(self.stop)        # never leave an SSH master behind when the app exits
        self._thread = threading.Thread(target=self._run, name="SoulSyncConnection", daemon=True)
        self._thread.start()

    def stop(self, timeout=STOP_TIMEOUT):
        """Close the connection.  Waits for the supervisor to clean up, but never longer than *timeout* seconds."""
        self._stop.set()
        self._interrupt.set()
        if self._thread and self._thread is not threading.current_thread():
            self._thread.join(timeout)
        if self._control_dir and os.path.isdir(self._control_dir):
            shutil.rmtree(self._control_dir, ignore_errors=True)
            self._control_dir = None

    def reconnect(self):
        """Connect again with the current settings, also when a connection is just being made."""
        self._interrupt.set()

    def request_failed(self, api, error):
        """A request made through *api* failed with *error*: does the connection need attention?

        * 401: the token changed on the server, so connect (and pair) again.
        * A timeout or broken connection: check the connection.  Only a failed
          check rebuilds the tunnel; one slow or broken request never does
          (that would also break every other request in flight).

        A late failure from an earlier connection says nothing about the current one and is ignored.
        """
        if api is None or api is not self.api or not isinstance(error, ApiError):
            return
        if error.status == 401:
            self.reconnect()
        elif error.kind in ("timeout", "connection"):
            self._check.set()

    @property
    def connected(self):
        return self.state == CONNECTED and self.api is not None

    # Internals (supervisor thread only, except fetch_token) #

    def _set_state(self, state, message):
        self.state = state
        self.message = message
        if state != CONNECTED:
            self.api = None
        if self._on_change:
            try:
                self._on_change(state, message)
            except Exception:  # pylint: disable=broad-except
                pass

    def _kill_tunnel(self):
        proc, self._proc = self._proc, None
        relay, self._relay = self._relay, None
        if relay is not None:
            relay.close()
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(3)
            except subprocess.TimeoutExpired:
                proc.kill()

    def _control_path(self):
        if self._control_dir is None or not os.path.isdir(self._control_dir):
            base = os.environ.get("XDG_RUNTIME_DIR")
            if not base or not os.path.isdir(base):
                base = None
            self._control_dir = tempfile.mkdtemp(prefix="soulsync-", dir=base)   # mode 0700
        return os.path.join(self._control_dir, "ssh.sock")

    def _ssh_base(self, *extra):
        """ssh argv up to (and including) the destination; append the remote command."""
        ssh = shutil.which("ssh")
        if not ssh:
            raise RuntimeError("OpenSSH client (ssh) is not installed")
        key = self.config.ssh_key_path
        if not os.path.isfile(key):
            raise RuntimeError(f"SSH key not found: {key} (see Settings → Connection)")
        cmd = [ssh, "-i", key, "-p", str(int(self.config.ssh_port)),
               "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes", "-o", "ConnectTimeout=10",
               "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=3", "-o", "StrictHostKeyChecking=yes",
               "-o", "ClearAllForwardings=yes", "-o", "ForwardAgent=no", "-o", "ForwardX11=no",
               "-o", f"ControlPath={self._control_path()}"]
        for option in self.config.ssh_options or []:
            cmd += ["-o", str(option)]
        cmd += list(extra)
        cmd.append(f"{self.config.ssh_user}@{self.config.host}")
        return cmd

    def fetch_token(self):
        """Pair: the tunnel key's forced command prints the bridge token."""
        proc = subprocess.run(self._ssh_base("-o", "ControlMaster=no") + ["token"], stdin=subprocess.DEVNULL,
                               capture_output=True, timeout=30, check=False)
        output = proc.stdout.decode("utf-8", "replace").strip().splitlines()
        token = output[-1].strip() if output else ""
        if proc.returncode != 0 or len(token) < 32 or " " in token:
            error = proc.stderr.decode("utf-8", "replace").strip().splitlines()
            raise RuntimeError("Pairing failed: " + (error[-1] if error else "no token received"))
        secretstore.store(TOKEN_SECRET, token, "SoulSync Bridge API token")
        return token

    def _open_tunnel(self):
        control = self._control_path()
        if os.path.exists(control):
            os.unlink(control)
        master = subprocess.Popen(self._ssh_base("-M", "-N", "-o", "ControlMaster=yes", "-o", "ControlPersist=no"),
                                  stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        self._proc = master
        deadline = time.time() + 20
        while not os.path.exists(control):
            if master.poll() is not None:
                error = master.stderr.read().decode("utf-8", "replace").strip().splitlines()
                raise RuntimeError(error[-1] if error else "SSH connection closed")
            if time.time() > deadline:
                raise RuntimeError("SSH connection timed out")
            self._pause(0.1)
        relay = StdioRelay(self._ssh_base("-o", "ControlMaster=no") + ["connect"])
        self._relay = relay
        base = f"http://127.0.0.1:{relay.port}"
        last_error = None
        while time.time() < deadline:
            try:
                self._ask(BridgeApi(base, None).ping)
                return base
            except ApiError as error:
                last_error = error
                self._pause(0.5)
        raise RuntimeError(f"Bridge not reachable ({last_error or 'timeout'}). "
                           "Is Nicotine+ running with the SoulSync Bridge plugin enabled?")

    def _authenticate(self, base):
        token = os.environ.get("SOULSYNC_TOKEN") or secretstore.lookup(TOKEN_SECRET)
        if not token and self.config.connection == "ssh":
            token = self.fetch_token()
        if not token:
            raise RuntimeError("No API token configured (Settings → Connection)")
        api = BridgeApi(base, token)
        try:
            api.status()
        except ApiError as error:
            if error.status == 401 and self.config.connection == "ssh":
                api.token = self.fetch_token()   # token rotated on the server: pair again
                api.status()
            else:
                raise
        return api

    def _pause(self, seconds):
        if self._interrupt.wait(seconds):
            raise _Interrupted

    def _ask(self, func, *args):
        """Run a blocking request, but stay responsive: a reconnect or stop ends the wait at once.

        The request then runs into the closed tunnel in its own thread, and nobody looks at its result.
        """
        box = {}
        finished = threading.Event()

        def work():
            try:
                box["result"] = func(*args)
            except Exception as error:  # pylint: disable=broad-except
                box["error"] = error
            finished.set()

        threading.Thread(target=work, name="SoulSyncProbe", daemon=True).start()
        while not finished.wait(0.05):
            if self._interrupt.is_set():
                raise _Interrupted
        if "error" in box:
            raise box["error"]
        return box["result"]

    def _run(self):
        backoff = 2
        while True:
            # Requests made up to here are answered by the connection made now
            self._interrupt.clear()
            self._check.clear()
            if self._stop.is_set():
                break
            if self.config.needs_setup:
                self._set_state(ERROR, "Server not set up yet — open Settings → Connection")
                self._interrupt.wait()
                continue
            failure = None
            try:
                self._set_state(CONNECTING, "Connecting to server…")
                if self.config.connection == "direct":
                    base = self.config.direct_url
                    self._ask(BridgeApi(base, None).ping)
                else:
                    base = self._open_tunnel()
                self.api = self._ask(self._authenticate, base)
                where = self.config.host if self.config.connection == "ssh" else base
                self._set_state(CONNECTED, f"Connected to {where}")
                backoff = 2
                self._supervise()
            except _Interrupted:
                pass
            except (RuntimeError, ApiError, OSError, subprocess.SubprocessError) as error:
                failure = error
            self._kill_tunnel()
            if failure is not None and not self._stop.is_set():
                self._set_state(ERROR, f"{failure} — retrying in {backoff}s")
                backoff = 2 if self._interrupt.wait(backoff) else min(backoff * 2, 30)
        self._set_state(DISCONNECTED, "Disconnected")

    def _supervise(self):
        """Watch the current connection.  Returns when it was found dead by a health check."""
        while True:
            if self.config.connection == "ssh" and (self._proc is None or self._proc.poll() is not None):
                raise RuntimeError("SSH connection closed")
            if self._check.is_set():
                if not self._healthy():
                    self._set_state(ERROR, "Connection to the server lost — reconnecting…")
                    return
                self._check.clear()       # also answers the failures reported while checking
            self._pause(POLL_S)

    def _healthy(self):
        """Does the bridge answer a fresh, short request?

        A ping that fails while every SSH session is in use (requests are
        queued) means "busy", not "broken".  A dead network still ends the SSH
        master through its keepalives (about 45 s).

        The failed ping itself may still be queued or may just have left the
        queue, depending on which thread runs first, so both are counted.
        """
        relay = self._relay
        ping = BridgeApi(self.api.base_url, None).ping
        for attempt in range(HEALTH_ATTEMPTS):
            if attempt:
                self._pause(1.0)
            never_sent = relay.never_sent if relay is not None else 0
            try:
                self._ask(ping, HEALTH_TIMEOUT)
                return True
            except ApiError:
                pass
        return relay is not None and (relay.waiting > 0 or relay.never_sent > never_sent)
