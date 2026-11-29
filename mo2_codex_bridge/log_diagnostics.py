"""Read bounded, private diagnostics from the active MO2 instance."""
import os
import re
import stat
from html import unescape
from pathlib import Path
from unicodedata import category, normalize
from urllib.parse import unquote

from .nexus_archive import _file_info, _read_handle, _root


_LOG_NAME = "mo_interface.log"
_MAX_BYTES = 32 * 1024
_MAX_LINE_BYTES = 2048
_MAX_LINES = 200
_OMITTED = "[private line omitted]"
# MO2 2.5.2 uses this prefix for its single native interface log. Other
# lines may be unframed continuations of a record containing private data.
_RECORD = re.compile(r"\A\[[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}:"
                     r"[0-9]{2}\.[0-9]{3} [TDIWECO]\] (.*)\Z")
_ESCAPED_CHARACTER = re.compile(r"\\(?:u([0-9a-fA-F]{4})|x([0-9a-fA-F]{2}))")
_PRIVATE_MARKERS = (
    "apikey", "authorization", "bearer", "cookie", "credential", "password", "passwd",
    "passphrase", "clientsecret", "privatekey", "accesstoken", "refreshtoken", "securitytoken",
    "sessiontoken", "sessionkey", "sessionid", "oauth", "commandline", "xfwdtoken",
)
_ASSIGNMENT = re.compile(r"(?<![a-z0-9])(?:key|token|secret|signature|sig|expires|policy|"
                         r"key[-_ ]?pair[-_ ]?id|user[-_ ]?id|sid|session|auth)"
                         r"""[\s"']*[:=]""")
_PRIVATE_SWITCH = re.compile(r"(?:^|\s)--?(?:key|token|secret|signature|session|auth)\b")
_URI = re.compile(r"://|(?:https?|ftp|nxm):|www\.|nexusmods\.com|nexus-cdn\.com")
_LOCAL_PATH = re.compile(r"(?:^|[^a-z0-9])[a-z]:[\\/]|\\\\|(?<!:)//"
                         r"|(?:^|[\s:=('\"<>])(?:\.{1,2})?[\\/](?=\w)"
                         r"|(?<!\w)[\w.-]+\\(?=\w)")
_EMAIL = re.compile(r"[\w.+-]+@[\w.-]+\.[a-z]{2,}")
_OPAQUE = re.compile(r"[a-zA-Z0-9_.+/=~-]{28,}")


def _instance_directory():
    # MO2's setup and its native “Open logs folder” action use the same
    # QApplication property. Read it at request time without a fallback.
    from PyQt6.QtCore import QCoreApplication

    application = QCoreApplication.instance()
    return application.property("dataPath") if application is not None else None


def _identity(info):
    return info.st_dev, info.st_ino


def _tail(path, root_id):
    before = _file_info(path)
    fd = _read_handle(path, share_write=True)
    try:
        stream = os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise
    with stream:
        current = os.fstat(fd)
        if (not stat.S_ISREG(current.st_mode) or current.st_nlink != 1
                or _identity(current) != _identity(before) or _root(path.parent)[1] != root_id):
            raise ValueError("The opened log identity could not be verified")
        start = max(0, current.st_size - _MAX_BYTES)
        stream.seek(start)
        data = stream.read(current.st_size - start)
        latest = _file_info(path)
        if (len(data) != current.st_size - start or latest.st_size < current.st_size
                or (latest.st_size == current.st_size and latest.st_mtime_ns != current.st_mtime_ns)
                or _identity(latest) != _identity(current) or _root(path.parent)[1] != root_id):
            raise ValueError("The log changed during the read")
    return data, start > 0


def _canonical(text):
    for _ in range(4):
        decoded = _ESCAPED_CHARACTER.sub(lambda m: chr(int(m[1] or m[2], 16)), text)
        decoded = normalize("NFKC", unquote(unescape(decoded), errors="strict"))
        if decoded == text:
            return decoded.casefold()
        text = decoded
    raise ValueError("Log record has excessive escaping")


def _private(message):
    try:
        canonical = _canonical(message)
    except (UnicodeError, ValueError):
        return True
    if any(category(ch).startswith("C") for ch in message + canonical):
        return True
    compact = "".join(ch for ch in canonical.replace("\\", "/") if not ch.isspace())
    words = re.sub(r"[^a-z0-9]", "", canonical)
    return bool(_URI.search(compact) or _LOCAL_PATH.search(message.casefold()) or _LOCAL_PATH.search(canonical)
                or _EMAIL.search(compact) or _ASSIGNMENT.search(canonical)
                or _PRIVATE_SWITCH.search(canonical) or _OPAQUE.search(canonical)
                or any(marker in words for marker in _PRIVATE_MARKERS))


def _log_rows(data, cut_start):
    # The final split element is either empty or an incomplete append. The
    # first record may have lost its credential or URL prefix at the tail cut.
    rows = data.split(b"\n")[int(cut_start):-1]
    for raw in rows:
        if len(raw) > _MAX_LINE_BYTES:
            yield _OMITTED
            continue
        try:
            line = raw.removesuffix(b"\r").decode("utf-8")
        except UnicodeDecodeError:
            yield _OMITTED
            continue
        match = _RECORD.fullmatch(line)
        if match is not None:
            yield _OMITTED if _private(match[1]) else line


def read_diagnostic_log(lines=50):
    """Return only a bounded, sanitized tail of MO2's own active interface log."""
    try:
        count = min(_MAX_LINES, max(1, int(lines)))
    except (TypeError, ValueError, OverflowError):
        raise ValueError("Log line count must be an integer") from None

    try:
        instance = _instance_directory()
        if not isinstance(instance, str) or not instance:
            return {"log": None, "lines": [], "status": "instance_unavailable"}
        root, root_id = _root(Path(instance) / "logs")
        data, cut_start = _tail(root / _LOG_NAME, root_id)
        return {"log": _LOG_NAME, "lines": list(_log_rows(data, cut_start))[-count:], "status": "ok"}
    except FileNotFoundError:
        return {"log": None, "lines": [], "status": "no_log"}
    except (ImportError, RuntimeError, OSError, ValueError):
        return {"log": None, "lines": [], "status": "unavailable"}
