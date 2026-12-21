"""Small shared helpers: logging, exception guards and main-thread marshalling.

IMPORTANT: Nicotine+ 3.3 *quits* when a callback that was scheduled through
``events.schedule`` / ``events.invoke_main_thread`` raises, unless the callback
lives in the plugin's own top-level module.  Every callable we hand to
Nicotine+ must therefore be wrapped with :func:`guard`.
"""

import functools
import logging
import os
import threading
import time
import traceback
from logging.handlers import RotatingFileHandler

LOGGER = logging.getLogger("soulsync")
LOGGER.propagate = False

_nicotine_log = None  # callable(str) provided by the plugin


def setup_logging(data_dir, nicotine_log=None):
    """Log to <data_dir>/bridge.log (rotated) and optionally to Nicotine+'s log."""
    global _nicotine_log  # pylint: disable=global-statement
    _nicotine_log = nicotine_log

    for handler in list(LOGGER.handlers):
        LOGGER.removeHandler(handler)
        handler.close()

    os.makedirs(data_dir, exist_ok=True)
    handler = RotatingFileHandler(os.path.join(data_dir, "bridge.log"), maxBytes=1_000_000, backupCount=3,
                                  encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    LOGGER.addHandler(handler)
    LOGGER.setLevel(logging.INFO)


def log(msg, *args, level=logging.INFO, to_nicotine=False):
    text = (msg % args) if args else msg
    LOGGER.log(level, text)

    if to_nicotine and _nicotine_log is not None:
        try:
            _nicotine_log(text)
        except Exception:  # pylint: disable=broad-except
            pass


def log_exception(context):
    LOGGER.error("%s\n%s", context, traceback.format_exc())

    if _nicotine_log is not None:
        try:
            _nicotine_log(f"SoulSync Bridge error in {context} (see bridge.log)")
        except Exception:  # pylint: disable=broad-except
            pass


def guard(func, context=None):
    """Wrap *func* so it never raises (exceptions are logged instead)."""
    name = context or getattr(func, "__qualname__", repr(func))

    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        try:
            return func(*args, **kwargs)
        except Exception:  # pylint: disable=broad-except
            log_exception(name)
            return None

    return wrapper


class MainThreadCaller:
    """Runs callables on Nicotine+'s main thread and waits for the result."""

    def __init__(self, invoke_main_thread=None):
        # invoke_main_thread(callback, *args) from pynicotine.events, or None
        # (tests / direct mode: call synchronously).
        self._invoke = invoke_main_thread

    @staticmethod
    def in_main_thread():
        return threading.current_thread() is threading.main_thread()

    def call(self, func, *args, timeout=15.0, **kwargs):
        if self._invoke is None or self.in_main_thread():
            return func(*args, **kwargs)

        done = threading.Event()
        box = {}
        lock = threading.Lock()

        def runner():
            with lock:
                if "abandoned" in box:
                    return          # the caller was told it did not happen, so it must not happen later
                box["started"] = True
            try:
                box["result"] = func(*args, **kwargs)
            except Exception as error:  # pylint: disable=broad-except
                box["error"] = error
            finally:
                done.set()

        self._invoke(runner)

        if not done.wait(timeout):
            with lock:
                if "started" not in box:
                    box["abandoned"] = True
                    raise TimeoutError("Nicotine+ main thread did not respond in time; nothing was done")
            raise TimeoutError("Nicotine+ main thread did not respond in time; it is still working on this")

        if "error" in box:
            raise box["error"]

        return box.get("result")


def now():
    return time.time()


def human_bytes(num):
    num = float(num or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(num) < 1024 or unit == "TB":
            return f"{num:.1f} {unit}" if unit != "B" else f"{int(num)} B"
        num /= 1024
    return f"{num:.1f} TB"
