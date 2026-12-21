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
        try:
            while not self._sessions.acquire(timeout=1.0):
                if self._closed.is_set() or _peer_closed(conn):
                    conn.close()           # never sent: the app gave up waiting, or the tunnel is being replaced
                    return
        finally:
            with self._lock:
                self.waiting -= 1
        try:
            if self._closed.is_set() or _peer_closed(conn):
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


class Connection:
    """Keeps a tunnel + authenticated API client alive in a background thread."""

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
        self._wake = threading.Event()
        self._lock = threading.Lock()
        self._checking = False     # a health check is running
        self._generation = 0       # counts connections, so a late check can't tear down a newer one

    # Public #

    def start(self):
        if self._thread and self._thread.is_alive():
            self.reconnect()
            return
        self._stop.clear()
        atexit.register(self.stop)        # never leave an SSH master behind when the app exits
        self._thread = threading.Thread(target=self._run, name="SoulSyncConnection", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        self._wake.set()
        self._kill_tunnel()
        if self._control_dir and os.path.isdir(self._control_dir):
            shutil.rmtree(self._control_dir, ignore_errors=True)
            self._control_dir = None

    def reconnect(self):
        self._kill_tunnel()
        self._wake.set()

    def check_health(self, on_result=None):
        """A request failed (timeout or broken connection): is the connection itself still healthy?

        Pings the bridge with a fresh, short request.  Only if that fails too is
        the tunnel rebuilt; a slow or interrupted request alone never tears down
        the connection (which would also break every other request in flight).
        A ping that fails while every SSH session is in use (requests are
        queued) means "busy", not "broken": nothing is torn down.  A dead
        network still ends the SSH master through its keepalives (about 45 s),
        and the connection loop then reconnects.

        Runs in the background, one check at a time.  *on_result(healthy)* is
        called from that thread: True or False, or None if nothing was decided
        (a check was already running, the app isn't connected, or the
        connection is busy).
        """
        with self._lock:
            if self._checking or self.state != CONNECTED or self.api is None:
                busy = True
            else:
                busy, self._checking = False, True
                api, generation, relay = self.api, self._generation, self._relay
        if busy:
            if on_result:
                on_result(None)
            return

        def check():
            healthy = False
            try:
                for attempt in range(HEALTH_ATTEMPTS):
                    try:
                        BridgeApi(api.base_url, None).ping(timeout=HEALTH_TIMEOUT)
                        healthy = True
                        break
                    except ApiError:
                        if attempt + 1 < HEALTH_ATTEMPTS and not self._stop.wait(1.0):
                            continue
                if not healthy and relay is not None and relay.waiting > 0:
                    healthy = None             # every session busy: slow, not broken
                elif not healthy and generation == self._generation and not self._stop.is_set():
                    self._set_state(ERROR, "Connection to the server lost — reconnecting…")
                    self.reconnect()
            finally:
                with self._lock:
                    self._checking = False
            if on_result:
                on_result(healthy)

        threading.Thread(target=check, name="SoulSyncHealth", daemon=True).start()

    @property
    def connected(self):
        return self.state == CONNECTED and self.api is not None

    # Internals #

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
        with self._lock:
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
        with self._lock:
            self._proc = master
        deadline = time.time() + 20
        while not os.path.exists(control):
            if master.poll() is not None:
                error = master.stderr.read().decode("utf-8", "replace").strip().splitlines()
                raise RuntimeError(error[-1] if error else "SSH connection closed")
            if time.time() > deadline or self._stop.is_set():
                raise RuntimeError("SSH connection timed out")
            time.sleep(0.1)
        relay = StdioRelay(self._ssh_base("-o", "ControlMaster=no") + ["connect"])
        with self._lock:
            self._relay = relay
        base = f"http://127.0.0.1:{relay.port}"
        last_error = None
        while time.time() < deadline and not self._stop.is_set():
            try:
                BridgeApi(base, None).ping()
                return base
            except ApiError as error:
                last_error = error
                time.sleep(0.5)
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

    def _run(self):
        backoff = 2
        while not self._stop.is_set():
            self._wake.clear()
            if self.config.needs_setup:
                self._set_state(ERROR, "Server not set up yet — open Settings → Connection")
                self._wake.wait()
                continue
            try:
                self._set_state(CONNECTING, "Connecting to server…")
                if self.config.connection == "direct":
                    base = self.config.direct_url
                    BridgeApi(base, None).ping()
                else:
                    base = self._open_tunnel()
                self.api = self._authenticate(base)
                self._generation += 1
                where = self.config.host if self.config.connection == "ssh" else base
                self._set_state(CONNECTED, f"Connected to {where}")
                backoff = 2
                # Supervise
                while not self._stop.is_set() and not self._wake.is_set():
                    proc = self._proc
                    if self.config.connection == "ssh" and (proc is None or proc.poll() is not None):
                        raise RuntimeError("SSH connection closed")
                    self._wake.wait(2)
            except (RuntimeError, ApiError, OSError, subprocess.SubprocessError) as error:
                self._kill_tunnel()
                if self._stop.is_set():
                    break
                self._set_state(ERROR, f"{error} — retrying in {backoff}s")
                self._wake.wait(backoff)
                backoff = min(backoff * 2, 30)
        self._kill_tunnel()
        self._set_state(DISCONNECTED, "Disconnected")
