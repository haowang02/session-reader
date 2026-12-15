#!/usr/bin/env python3
"""Read local session history of coding agents: Claude Code, Codex, OpenCode, Antigravity (agy), Pi.

  markdown (default)  visible User / Assistant dialogue only, in chronological order
  json                full session: metadata, a normalized event timeline (messages,
                      thinking, tool calls, tool results, other events) and the
                      original records

Everything is read-only and uses only the Python standard library (3.9+).
Run with --help for usage.
"""
from __future__ import annotations

import argparse
import atexit
import base64
import collections
from contextlib import closing
import datetime as dt
import io
import json
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import unquote, urlparse

AGENTS = ("claude", "codex", "opencode", "agy", "pi")
AGENT_NAMES = {"claude": "Claude Code", "codex": "Codex", "opencode": "OpenCode", "agy": "Antigravity (agy)",
               "pi": "Pi"}
AGENT_ALIASES = {
    "claude": "claude", "claude-code": "claude", "claudecode": "claude", "cc": "claude",
    "codex": "codex", "openai-codex": "codex",
    "opencode": "opencode", "open-code": "opencode", "oc": "opencode",
    "agy": "agy", "antigravity": "agy", "antigravity-cli": "agy", "ag": "agy",
    "pi": "pi", "pi-agent": "pi", "piagent": "pi", "pi-coding-agent": "pi",
}
# Environment variables that hold the id of the session this script is running inside.
CURRENT_SESSION_ENV = {
    "claude": ("CLAUDE_CODE_SESSION_ID",),
    "codex": ("CODEX_THREAD_ID", "CODEX_SESSION_ID"),
    "opencode": ("OPENCODE_SESSION_ID",),
    "agy": ("ANTIGRAVITY_CONVERSATION_ID",),
    "pi": ("PI_SESSION_ID",),
}


class ReaderError(Exception):
    def __init__(self, msg: str, code: int = 1):
        super().__init__(msg)
        self.code = code


class ZstdUnavailable(ReaderError):
    pass


@dataclass
class SessionInfo:
    agent: str
    id: str
    path: str
    title: str = ""
    projects: list = field(default_factory=list)
    created: float | None = None
    updated: float | None = None
    parent_id: str | None = None
    is_child: bool = False
    empty: bool = False
    locator: dict = field(default_factory=dict)

    @property
    def project(self) -> str:
        return self.projects[0] if self.projects else ""

    def to_dict(self) -> dict:
        return {
            "agent": self.agent, "id": self.id, "title": self.title, "project": self.project,
            "projects": self.projects, "created_at": iso(self.created), "updated_at": iso(self.updated),
            "parent_id": self.parent_id, "is_subagent": self.is_child, "empty": self.empty, "path": self.path,
        }


@dataclass
class Session:
    info: SessionInfo
    storage: str
    meta: dict
    events: list
    raw: list
    notes: list = field(default_factory=list)
    extra: dict = field(default_factory=dict)
    raw_count: int | None = None  # number of original records when raw may have been left out


# --------------------------------------------------------------------------- helpers

def home() -> Path:
    return Path(os.path.expanduser("~"))


def warn(msg: str) -> None:
    print(f"session-reader: {msg}", file=sys.stderr)


def to_epoch(v) -> float | None:
    """Epoch seconds from epoch s/ms/us numbers or ISO-8601 strings (naive = UTC).

    Values outside 1973..2286 (e.g. Go's zero time 0001-01-01) are treated as missing.
    """
    if v is None or v == "" or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        v = float(v)
        if v > 1e14:
            v /= 1e6
        elif v > 1e11:
            v /= 1e3
        return v if 1e8 < v < 1e10 else None
    if isinstance(v, str):
        s = v.strip()
        if re.fullmatch(r"\d+(\.\d+)?", s):
            return to_epoch(float(s))
        if s.endswith(("Z", "z")):
            s = s[:-1] + "+00:00"
        s = re.sub(r"\.(\d+)", lambda m: "." + (m.group(1) + "000000")[:6], s, count=1)
        try:
            d = dt.datetime.fromisoformat(s)
        except ValueError:
            return None
        if d.tzinfo is None:
            d = d.replace(tzinfo=dt.timezone.utc)
        try:
            return to_epoch(d.timestamp())
        except (OverflowError, ValueError, OSError):
            return None
    return None


def iso(ts: float | None) -> str | None:
    try:
        return dt.datetime.fromtimestamp(ts, dt.timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    except (TypeError, OverflowError, ValueError, OSError):
        return None


def local_time(ts: float | None, tz: bool = False) -> str:
    try:
        d = dt.datetime.fromtimestamp(ts).astimezone()
    except (TypeError, OverflowError, ValueError, OSError):
        return ""
    return d.strftime("%Y-%m-%d %H:%M:%S %z" if tz else "%Y-%m-%d %H:%M:%S")


def short(text, n: int = 80) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= n else text[: n - 1] + "…"


def maybe_json(v):
    if isinstance(v, (bytes, bytearray)):
        try:
            v = v.decode("utf-8")
        except UnicodeDecodeError:
            return {"bytes_base64": base64.b64encode(v).decode("ascii")}
    if isinstance(v, str) and v[:1] in ("{", "["):
        try:
            return json.loads(v)
        except ValueError:
            pass
    return v


def file_uri_to_path(u):
    if isinstance(u, str) and u.startswith("file://"):
        return unquote(urlparse(u).path)
    return u


def path_forms(p: str) -> set:
    s = os.path.expanduser(str(p))
    forms = {os.path.normpath(os.path.abspath(s))}
    try:
        forms.add(os.path.realpath(s))
    except OSError:
        pass
    return forms


def project_match(projects, target: str) -> bool:
    targets = path_forms(target)
    for p in projects:
        if not p:
            continue
        for pf in path_forms(p):
            for t in targets:
                if pf == t or pf.startswith(t.rstrip(os.sep) + os.sep):
                    return True
    return False


def pretty_path(p: str) -> str:
    h = str(home())
    return "~" + p[len(h):] if p and (p == h or p.startswith(h + os.sep)) else (p or "")


def ev(kind: str, ts=None, idx=None, **fields) -> dict:
    """Build a normalized event; None-valued fields are dropped."""
    e = {"type": kind}
    t = to_epoch(ts)
    if t is not None:
        e["timestamp"] = iso(t)
    e.update({k: v for k, v in fields.items() if v is not None})
    if idx is not None:
        e["raw_index"] = idx
    return e


def parse_jsonish(s):
    if isinstance(s, str) and s.strip()[:1] in ("{", "["):
        try:
            return json.loads(s)
        except ValueError:
            pass
    return s


def iter_json_lines(text: str):
    # split on "\n" only: str.splitlines() would also split on U+2028 inside JSON strings
    for line in text.split("\n"):
        line = line.strip()
        if not line:
            continue
        try:
            yield json.loads(line)
        except ValueError:
            yield {"_unparsed": line}


def iter_json_bytes(data: bytes):
    # Decode line by line: a single emoji would make the str of a whole transcript take 4 bytes per
    # character. BytesIO shares the buffer and, like iter_json_lines, splits on "\n" only.
    for line in io.BytesIO(data):
        yield from iter_json_lines(line.decode("utf-8", "replace"))


def read_jsonl(path) -> list:
    return list(iter_json_bytes(read_bytes(path)))


ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"


def read_bytes(path) -> bytes:
    data = Path(path).read_bytes()
    if data[:4] == ZSTD_MAGIC:
        return zstd_decompress(data, path)
    return data


def read_head(path, n: int = 256 * 1024) -> bytes:
    """First n decompressed bytes, without decompressing a whole .zst file when avoidable.

    256 KiB holds a Codex session_meta line, which embeds the full base instructions (~20-60 KiB).
    """
    with open(path, "rb") as f:
        if f.read(4) != ZSTD_MAGIC:
            f.seek(0)
            return f.read(min(n, os.fstat(f.fileno()).st_size))
    try:
        from compression import zstd
    except ImportError:
        pass
    else:
        try:
            with zstd.open(path, "rb") as f:
                return f.read(n)
        except (zstd.ZstdError, EOFError) as exc:
            raise ReaderError(f"Cannot decode {path}: {exc}") from exc
    exe = shutil.which("zstd") or shutil.which("unzstd")
    if exe:
        proc = subprocess.Popen([exe, "-dcq", "--", str(path)], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        try:
            return proc.stdout.read(n)
        finally:
            proc.stdout.close()
            proc.kill()
            proc.wait()
    return read_bytes(path)[:n]


def zstd_decompress(data: bytes, path) -> bytes:
    try:
        from compression import zstd  # Python 3.14+
    except ImportError:
        pass
    else:
        try:
            return zstd.decompress(data)
        except (zstd.ZstdError, EOFError) as exc:
            raise ReaderError(f"Cannot decode {path}: {exc}") from exc
    try:
        import zstandard  # optional third-party module, used only if already installed
    except ImportError:
        pass
    else:
        try:
            with zstandard.ZstdDecompressor().stream_reader(data) as reader:
                return reader.read()
        except zstandard.ZstdError as exc:
            raise ReaderError(f"Cannot decode {path}: {exc}") from exc
    exe = shutil.which("zstd") or shutil.which("unzstd")
    if exe:
        r = subprocess.run([exe, "-dcq", "--", str(path)], capture_output=True)
        if r.returncode == 0:
            return r.stdout
        raise ReaderError(f"zstd failed on {path}: {r.stderr.decode(errors='replace').strip()}")
    raise ZstdUnavailable(f"{path} is zstd-compressed; use Python 3.14+ or install the zstd CLI")


_TEMP_DIRS: list = []
atexit.register(lambda: [shutil.rmtree(d, ignore_errors=True) for d in _TEMP_DIRS])


def open_sqlite(path) -> sqlite3.Connection:
    """Open a SQLite database without ever writing to it.

    mode=ro first; if that fails (e.g. WAL db whose -shm cannot be created) fall back to
    immutable=1 when there is no pending WAL, otherwise query a private temp copy.
    """
    p = Path(path).resolve()
    uri = p.as_uri()
    for suffix in ("?mode=ro", None):
        if suffix is None:
            wal = Path(str(p) + "-wal")
            if wal.exists() and wal.stat().st_size > 0:
                break
            suffix = "?mode=ro&immutable=1"
        con = None
        try:
            con = sqlite3.connect(uri + suffix, uri=True)
            con.execute("select count(*) from sqlite_master").fetchone()
            con.row_factory = sqlite3.Row
            return con
        except sqlite3.DatabaseError:
            if con is not None:
                con.close()
            continue
    tmp = tempfile.mkdtemp(prefix="session-reader-")
    _TEMP_DIRS.append(tmp)
    dst = Path(tmp) / p.name
    shutil.copyfile(p, dst)
    shutil.copyfile(str(p) + "-wal", str(dst) + "-wal")
    con = sqlite3.connect(str(dst))
    con.row_factory = sqlite3.Row
    return con


def sqlite_tables(con) -> set:
    return {r[0] for r in con.execute("select name from sqlite_master where type in ('table','view')")}


def sqlite_columns(con, table: str) -> list:
    """Column names as `select *` returns them; schemas differ between agent versions."""
    return [d[0] for d in con.execute(f"select * from {table} limit 0").description]


def mtime(*paths) -> float | None:
    times = []
    for p in paths:
        try:
            times.append(os.stat(p).st_mtime)
        except OSError:
            pass
    return max(times) if times else None


# --------------------------------------------------------------------------- protobuf (schema-less)

def _varint(b: bytes, i: int):
    r = s = 0
    while True:
        if i >= len(b):
            raise ValueError("truncated varint")
        c = b[i]
        i += 1
        r |= (c & 0x7F) << s
        if c < 0x80:
            return r, i
        s += 7
        if s >= 70:
            raise ValueError("varint too long")


def pb_parse(b: bytes) -> list:
    """Decode one protobuf message into [(field_number, wire_type, value)]; raises ValueError."""
    out, i, n = [], 0, len(b)
    while i < n:
        key, i = _varint(b, i)
        fn, wt = key >> 3, key & 7
        if fn == 0 or fn > 536870911:
            raise ValueError("bad field number")
        if wt == 0:
            v, i = _varint(b, i)
        elif wt in (1, 5):
            size = 8 if wt == 1 else 4
            if i + size > n:
                raise ValueError("truncated fixed")
            v = int.from_bytes(b[i:i + size], "little")
            i += size
        elif wt == 2:
            ln, i = _varint(b, i)
            if i + ln > n:
                raise ValueError("truncated bytes")
            v = bytes(b[i:i + ln])
            i += ln
        else:
            raise ValueError("unsupported wire type")
        out.append((fn, wt, v))
    return out


def pb_all(buf, fn: int) -> list:
    if not isinstance(buf, (bytes, bytearray)):
        return []
    try:
        return [v for f, _, v in pb_parse(buf) if f == fn]
    except ValueError:
        return []


def pb_first(buf, *path):
    for fn in path:
        vals = pb_all(buf, fn)
        if not vals:
            return None
        buf = vals[0]
    return buf


def pb_str(buf, *path) -> str | None:
    v = pb_first(buf, *path)
    return v.decode("utf-8", "replace") if isinstance(v, (bytes, bytearray)) else None


def pb_ts(buf) -> float | None:
    secs = pb_first(buf, 1)
    if not isinstance(secs, int) or secs <= 0:
        return None
    nanos = pb_first(buf, 2)
    return secs + (nanos / 1e9 if isinstance(nanos, int) else 0)


def _looks_text(s: str) -> bool:
    return s.replace("\n", "").replace("\r", "").replace("\t", "").isprintable()


def _pb_value(v: bytes, depth: int):
    if not v:
        return ""
    try:
        s = v.decode("utf-8")
    except UnicodeDecodeError:
        s = None
    text_like = s is not None and _looks_text(s)
    # Bytes are ambiguous without a schema: the same payload may be a string or a nested message.
    # Real Antigravity messages nest < 15 levels and use field numbers < 200, so the limits below
    # (depth 40, field 1000) only reject text that happens to parse as protobuf. A printable
    # string is reinterpreted as a message only when it starts like a low-numbered (<= 32)
    # varint/bytes field and parses cleanly, e.g. {12: "file:///..."}.
    try_msg = depth < 40 and (not text_like or (len(v) >= 3 and v[0] < 0x80 and (v[0] & 7) in (0, 2) and v[0] >> 3 <= 32))
    if try_msg:
        try:
            fields = pb_parse(v)
            if fields and all(fn < 1000 for fn, _, _ in fields):
                return _pb_obj(fields, depth + 1)
        except ValueError:
            pass
    if s is not None:
        return s
    return {"bytes_base64": base64.b64encode(v).decode("ascii")}


def _pb_obj(fields: list, depth: int) -> dict:
    obj: dict = {}
    for fn, wt, v in fields:
        val = _pb_value(v, depth) if wt == 2 else v
        k = str(fn)
        if k not in obj:
            obj[k] = val
        elif isinstance(obj[k], list):
            obj[k].append(val)
        else:
            obj[k] = [obj[k], val]
    return obj


def pb_to_json(b: bytes):
    """Best-effort JSON view of a protobuf blob keyed by field number."""
    if not b:
        return None
    if b[:1] in (b"{", b"["):
        try:
            return json.loads(b.decode("utf-8"))
        except ValueError:
            pass
    try:
        return _pb_obj(pb_parse(b), 0)
    except ValueError:
        return {"bytes_base64": base64.b64encode(b).decode("ascii")}


# --------------------------------------------------------------------------- Claude Code

def claude_projects_dir() -> Path:
    base = os.environ.get("CLAUDE_CONFIG_DIR")
    return (Path(base) if base else home() / ".claude") / "projects"


_CLAUDE_STRIP = re.compile(r"<(system-reminder|ide_opened_file)>.*?</\1>\s*", re.S)
_CLAUDE_HIDDEN = ("<local-command-stdout>", "<local-command-stderr>", "<local-command-caveat>",
                  "<bash-stdout>", "<bash-stderr>")


def claude_visible_text(text: str) -> str:
    """User text as shown in the transcript: slash commands rendered, injected context removed."""
    m = re.search(r"<command-name>(.*?)</command-name>", text, re.S)
    if m:
        name = m.group(1).strip()
        a = re.search(r"<command-args>(.*?)</command-args>", text, re.S)
        if not name.startswith("/"):
            name = "/" + name
        return f"{name} {a.group(1).strip() if a else ''}".strip()
    m = re.fullmatch(r"\s*<bash-input>(.*?)</bash-input>\s*", text, re.S)
    if m:
        return "! " + m.group(1).strip()
    if text.lstrip().startswith(_CLAUDE_HIDDEN):
        return ""
    return _CLAUDE_STRIP.sub("", text).strip()


def _block_text(content) -> str:
    """Flatten Anthropic-style content (str or list of blocks) to text."""
    if isinstance(content, str):
        return content
    parts = []
    for b in content or []:
        if not isinstance(b, dict):
            continue
        if b.get("type") == "text":
            parts.append(b.get("text") or "")
        elif b.get("type") in ("image", "document"):
            parts.append(f"[{b['type']}]")
        elif "content" in b:
            parts.append(_block_text(b["content"]))
    return "\n".join(p for p in parts if p)


def _head_tail_records(path: Path, size: int, chunk: int = 192 * 1024):
    """Records from the start (cwd, first prompt) and end (latest title) of a transcript.

    Listing must not read whole transcripts (they reach tens of MB); 192 KiB at each end covers the
    early metadata records and the periodically re-written title records.
    """
    with open(path, "rb") as f:
        head = f.read(chunk)
        tail = b""
        if size > chunk:
            f.seek(max(chunk, size - chunk))
            tail = f.read()
    complete = size <= chunk
    head_lines = head.split(b"\n")
    if not complete:
        head_lines = head_lines[:-1]
    tail_lines = tail.split(b"\n")[1:] if tail else []
    recs = []
    for line in head_lines + tail_lines:
        try:
            r = json.loads(line)
        except ValueError:
            continue
        if isinstance(r, dict):
            recs.append(r)
    return recs, complete


def _claude_info(f: Path, child: bool, parent: str | None = None) -> SessionInfo:
    st = f.stat()
    recs, complete = _head_tail_records(f, st.st_size)
    cwd = next((r["cwd"] for r in recs if r.get("cwd")), "")
    created = next((to_epoch(r["timestamp"]) for r in recs if r.get("timestamp")), None)
    titles = {}
    for r in recs:
        for t, k in (("custom-title", "customTitle"), ("ai-title", "aiTitle"), ("summary", "summary")):
            if r.get("type") == t and r.get(k):
                titles[t] = r[k]
    first_prompt, has_msgs = "", False
    for r in recs:
        if r.get("type") in ("user", "assistant"):
            has_msgs = True
        if r.get("type") == "user" and not _claude_hidden_user(r) and (child or not r.get("isSidechain")):
            txt = claude_visible_text(_block_text((r.get("message") or {}).get("content")))
            if txt and r.get("toolUseResult") is None:  # tool results are user records too
                first_prompt = txt
                break
    if child and not parent:
        parent = next((r["sessionId"] for r in recs if r.get("sessionId") and r["sessionId"] != f.stem), None)
    title = titles.get("custom-title") or titles.get("ai-title") or titles.get("summary") or first_prompt
    return SessionInfo("claude", f.stem, str(f), title=short(title), projects=[cwd] if cwd else [],
                       created=created, updated=st.st_mtime, parent_id=parent, is_child=child,
                       empty=complete and not has_msgs)


def discover_claude(want, include_children: bool) -> list:
    root = claude_projects_dir()
    if not root.is_dir():
        return []
    out = []
    for proj in root.iterdir():
        if not proj.is_dir():
            continue
        for f in proj.glob("*.jsonl"):
            child = f.stem.startswith("agent-")  # pre-2.x layout kept sidechains next to sessions
            if (child and not include_children) or not want(f.stem):
                continue
            out.append(_claude_info(f, child))
        if include_children:
            for f in proj.glob("*/subagents/*.jsonl"):
                if want(f.stem):
                    out.append(_claude_info(f, True, parent=f.parent.parent.name))
    return out


def _claude_hidden_user(r: dict) -> bool:
    # Background task notifications are stored as user messages, even without isMeta.
    origin = r.get("origin")
    return bool(r.get("isMeta") or r.get("isCompactSummary") or
                (isinstance(origin, dict) and origin.get("kind") == "task-notification"))


def claude_events(raw: list, main: bool = True) -> list:
    events, tool_names, seen = [], {}, set()
    for i, r in enumerate(raw):
        if not isinstance(r, dict):
            continue
        uid = r.get("uuid")
        if uid:
            if uid in seen:
                continue
            seen.add(uid)
        t, ts = r.get("type"), r.get("timestamp")
        side = bool(r.get("isSidechain")) and main  # sidechains are hidden only inside a main session
        msg = r.get("message") if isinstance(r.get("message"), dict) else {}
        if t == "user":
            content = msg.get("content")
            blocks = [{"type": "text", "text": content}] if isinstance(content, str) else (content or [])
            texts, shown = [], []
            for b in blocks:
                if not isinstance(b, dict):
                    continue
                bt = b.get("type")
                if bt == "tool_result":
                    cid = b.get("tool_use_id")
                    events.append(ev("tool_result", ts, i, role="tool", call_id=cid, name=tool_names.get(cid),
                                     output=_block_text(b.get("content")), is_error=b.get("is_error"),
                                     sidechain=side or None))
                elif bt == "text":
                    txt = b.get("text") or ""
                    texts.append(txt)
                    shown.append(claude_visible_text(txt))
                elif bt in ("image", "document"):
                    texts.append(f"[{bt}]")
                    shown.append(f"[{bt}]")
            if not texts:
                continue
            raw_text = "\n\n".join(texts)
            if r.get("isCompactSummary"):
                events.append(ev("event", ts, i, subtype="compact_summary", text=raw_text))
                continue
            visible = "\n\n".join(s for s in shown if s) if not (_claude_hidden_user(r) or side) else ""
            events.append(ev("message", ts, i, role="user", text=visible or raw_text, visible=bool(visible),
                             meta=True if r.get("isMeta") else None, origin=r.get("origin"), sidechain=side or None))
        elif t == "assistant":
            content = msg.get("content")
            blocks = [{"type": "text", "text": content}] if isinstance(content, str) else (content or [])
            for b in blocks:
                if not isinstance(b, dict):
                    continue
                bt = b.get("type")
                if bt == "text":
                    if r.get("isApiErrorMessage"):
                        events.append(ev("event", ts, i, subtype="api_error", text=b.get("text")))
                    else:
                        events.append(ev("message", ts, i, role="assistant", text=b.get("text") or "",
                                         visible=not side, model=msg.get("model"), sidechain=side or None))
                elif bt == "thinking":
                    events.append(ev("thinking", ts, i, role="assistant", text=b.get("thinking") or "",
                                     sidechain=side or None))
                elif bt == "redacted_thinking":
                    events.append(ev("thinking", ts, i, role="assistant", text="", redacted=True))
                elif bt in ("tool_use", "server_tool_use", "mcp_tool_use"):
                    tool_names[b.get("id")] = b.get("name")
                    events.append(ev("tool_call", ts, i, role="assistant", name=b.get("name"), call_id=b.get("id"),
                                     input=b.get("input"), sidechain=side or None))
                elif bt and bt.endswith("tool_result"):
                    cid = b.get("tool_use_id")
                    events.append(ev("tool_result", ts, i, role="tool", call_id=cid, name=tool_names.get(cid),
                                     output=b.get("content"), is_error=b.get("is_error")))
                else:
                    events.append(ev("event", ts, i, subtype=f"assistant_{bt}", data=b))
        elif t == "attachment":
            a = r.get("attachment") if isinstance(r.get("attachment"), dict) else {}
            if a.get("type") == "queued_command" and (a.get("origin") or {}).get("kind", "human") == "human" \
                    and a.get("commandMode", "prompt") == "prompt":
                txt = claude_visible_text(_block_text(a.get("prompt")))
                if txt:
                    events.append(ev("message", ts or a.get("timestamp"), i, role="user", text=txt,
                                     visible=not side, queued=True))
        elif t == "system":
            skip = {"parentUuid", "isSidechain", "type", "uuid", "timestamp", "userType", "entrypoint", "cwd",
                    "sessionId", "session_id", "version", "gitBranch", "slug", "subtype", "content", "level"}
            data = {k: v for k, v in r.items() if k not in skip}
            events.append(ev("event", ts, i, subtype=r.get("subtype") or "system", text=r.get("content"),
                             level=r.get("level"), data=data or None))
    return events


def claude_meta(raw: list) -> dict:
    m: dict = {}
    models = set()
    for r in raw:
        if not isinstance(r, dict):
            continue
        t = r.get("type")
        if t == "derived-from" and r.get("sessions"):
            m["derived_from"] = r["sessions"]
        elif t == "custom-title" and r.get("customTitle"):
            m["custom_title"] = r["customTitle"]
        elif t == "ai-title" and r.get("aiTitle"):
            m["ai_title"] = r["aiTitle"]
        elif t == "summary" and r.get("summary"):
            m["summary"] = r["summary"]
        if r.get("cwd") and "cwd" not in m:
            m["cwd"] = r["cwd"]
        for k, mk in (("gitBranch", "git_branch"), ("version", "version"), ("entrypoint", "entrypoint")):
            if r.get(k):
                m[mk] = r[k]
        if t == "assistant":
            model = (r.get("message") or {}).get("model")
            if model and model != "<synthetic>":
                models.add(model)
    m["models"] = sorted(models)
    return m


def load_claude(info: SessionInfo, include_subagents: bool = True) -> Session:
    raw = read_jsonl(info.path)
    meta = claude_meta(raw)
    events = claude_events(raw, main=not info.is_child)
    subagents = []
    sub_dir = Path(info.path).with_suffix("") / "subagents"
    if include_subagents and not info.is_child and sub_dir.is_dir():
        for f in sorted(sub_dir.glob("*.jsonl")):
            sraw = read_jsonl(f)
            mf = f.with_suffix(".meta.json")
            smeta = None
            if mf.exists():
                try:
                    smeta = json.loads(mf.read_text(encoding="utf-8"))
                except ValueError:
                    smeta = None
            subagents.append({"id": f.stem, "path": str(f), "meta": smeta,
                              "events": claude_events(sraw, main=False), "raw": sraw})
    info.title = meta.get("custom_title") or meta.get("ai_title") or meta.get("summary") or info.title
    return Session(info, "claude-jsonl", meta, events, raw, extra={"subagents": subagents} if subagents else {})


# --------------------------------------------------------------------------- Codex

def codex_home() -> Path:
    return Path(os.environ.get("CODEX_HOME") or home() / ".codex")


_UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
_CODEX_ID = re.compile(rf"-({_UUID})(?:_({_UUID}))?\.jsonl(?:\.zst)?$", re.I)
_CODEX_CONTEXT = re.compile(
    r"(?:# AGENTS\.md instructions(?: for [^\r\n]+)?\r?\n\s*)?"
    r"<(environment_context|user_instructions|INSTRUCTIONS|permissions|user_shell_command|turn_aborted|skill|"
    r"subagent_notification|collaboration_mode|personality_spec|apps_instructions|turn_context|recommended_plugins|"
    r"guardian_tool_descriptions|in-app-browser-context|user_action)(?:\s[^>]*)?>.*?</\1>\s*", re.S)
_CODEX_EVENTS = {"task_started", "task_complete", "turn_aborted", "error", "stream_error", "warning",
                 "context_compacted", "entered_review_mode", "exited_review_mode", "plan_update",
                 "thread_rolled_back", "undo_completed", "background_event"}


def _latest_numbered(paths) -> Path | None:
    def num(p):
        d = re.findall(r"\d+", p.stem)
        return int(d[-1]) if d else -1
    paths = sorted(paths, key=num)
    return paths[-1] if paths else None


# Everything discover_codex reads from a thread row. The long text columns often hold the whole first
# prompt, of which a listing needs only the start (a title) and whether it is empty.
_CODEX_LIST_COLUMNS = ("id", "rollout_path", "name", "title", "first_user_message", "preview", "has_user_event", "cwd",
                       "source", "thread_source", "parent_thread_id", "created_at", "created_at_ms", "updated_at",
                       "updated_at_ms", "recency_at", "recency_at_ms")
_CODEX_LONG_COLUMNS = ("title", "first_user_message", "preview")


def _codex_threads(h: Path, ids=None, brief: bool = False) -> dict:
    """State-db rows by lower-case thread id: all or only `ids`, complete or (brief) just what a listing needs."""
    db = _latest_numbered(h.glob("state*.sqlite"))
    if not db:
        return {}
    try:
        with closing(open_sqlite(db)) as con:
            if "threads" not in sqlite_tables(con):
                return {}
            cols = "*"
            if brief:
                have = sqlite_columns(con, "threads")
                cols = ", ".join(f"substr({c}, 1, 2000) as {c}" if c in _CODEX_LONG_COLUMNS else c
                                 for c in _CODEX_LIST_COLUMNS if c in have)
            # A short prefix can match thousands of threads, exceeding SQLite's parameter limit.
            query = f"select {cols} from threads"
            if ids is not None and len(ids) <= 900:
                query += " where lower(id) in (" + ",".join("?" for _ in ids) + ")"
                rows = con.execute(query, ids)
            else:
                rows = con.execute(query)
            return {r["id"].lower(): dict(r) for r in rows}
    except sqlite3.DatabaseError as e:
        warn(f"codex: cannot read {db}: {e}")
        return {}


def _codex_index_names(h: Path) -> dict:
    f = h / "session_index.jsonl"
    names = {}
    if f.exists():
        for r in iter_json_lines(f.read_text(encoding="utf-8", errors="replace")):
            if r.get("id") and r.get("thread_name"):
                names[r["id"].lower()] = r["thread_name"]
    return names


def _codex_source_parent(source):
    src = parse_jsonish(source)
    if isinstance(src, dict):
        sub = src.get("subagent")
        if isinstance(sub, dict):
            spawn = sub.get("thread_spawn")
            if isinstance(spawn, dict):
                return True, spawn.get("parent_thread_id")
        return "subagent" in src, None
    return src == "subagent", None


def _codex_sqlite_home(h: Path) -> Path:
    setting = os.environ.get("CODEX_SQLITE_HOME")
    try:
        import tomllib
        with (h / "config.toml").open("rb") as f:
            setting = tomllib.load(f).get("sqlite_home") or setting
    except (ImportError, OSError, ValueError):
        pass
    return h / Path(setting).expanduser() if isinstance(setting, str) and setting else h


def _codex_head_meta(p: Path) -> dict:
    """session_meta (or legacy header) of a rollout without a state-db row."""
    try:
        text = read_head(p).decode("utf-8", "replace")
    except (OSError, ReaderError):
        return {}
    first = next(iter_json_lines(text.split("\n", 1)[0]), {})
    meta = first.get("payload") if first.get("type") == "session_meta" else first
    meta = meta if isinstance(meta, dict) else {}
    if not meta.get("cwd"):
        m = re.search(r"<cwd>(.*?)</cwd>", text)
        if m:
            meta = dict(meta, cwd=m.group(1))
    return meta


def _codex_pages(h: Path) -> dict:
    """Map logical thread IDs to physical pages. Only local rollout files can be referenced."""
    pages: dict = {}
    for sub in ("sessions", "archived_sessions"):
        d = h / sub
        if not d.is_dir():
            continue
        for p in d.rglob("rollout-*.jsonl*"):
            m = _CODEX_ID.search(p.name)
            if not m:
                continue
            sid = m.group(1).lower()
            page = (m.group(2) or sid).lower()
            group = pages.setdefault(sid, {})
            if page not in group or group[page].suffix == ".zst":
                group[page] = p  # prefer the plain file while compression is in progress
    return pages


def discover_codex(want, include_children: bool) -> list:
    h = codex_home()
    pages = _codex_pages(h)
    matches = [sid for sid in pages if want(sid)]
    if not matches:
        return []
    sqlite_home = _codex_sqlite_home(h)
    threads = _codex_threads(sqlite_home, ids=matches if len(matches) < len(pages) else None, brief=True)
    names = _codex_index_names(h)
    out = []
    for sid in matches:
        row = threads.get(sid) or {}
        group = pages[sid]
        # The state DB points to the active page. If absent, use the newest rollout timestamp.
        active = Path(row.get("rollout_path") or "").name.removesuffix(".zst")
        p = next((f for f in group.values() if f.name.removesuffix(".zst") == active), None)
        p = p or max(group.values(), key=lambda f: f.name)
        if row:
            meta = row
            title = row.get("name") or names.get(sid) or row.get("title") or row.get("first_user_message") or ""
            cwd = row.get("cwd") or ""
            created = to_epoch(row.get("created_at_ms") or row.get("created_at"))
            signals = [row[k] for k in ("has_user_event", "first_user_message", "preview") if k in row]
            empty = bool(signals) and not any(signals)
        else:
            meta = _codex_head_meta(group.get(sid, p))
            title, cwd = names.get(sid, ""), meta.get("cwd") or ""
            created, empty = to_epoch(meta.get("timestamp")), False
        child, parent = _codex_source_parent(meta.get("source"))
        parent = meta.get("parent_thread_id") or parent
        child = child or bool(parent) or meta.get("thread_source") in ("subagent", "guardian_review")
        if child and not include_children:
            continue
        updated = to_epoch(row.get("recency_at_ms") or row.get("recency_at") or
                           row.get("updated_at_ms") or row.get("updated_at")) or mtime(p)
        out.append(SessionInfo("codex", sid, str(p), title=short(title), projects=[cwd] if cwd else [],
                               created=created, updated=updated, parent_id=parent, is_child=child, empty=empty,
                               locator={"pages": pages, "row": row, "sqlite_home": sqlite_home}))
    return out


def _codex_output_text(out):
    if isinstance(out, str):
        return out
    if isinstance(out, dict):
        return _codex_output_text(out.get("content", out.get("output", json.dumps(out, ensure_ascii=False))))
    if isinstance(out, list):
        parts = []
        for c in out:
            if isinstance(c, dict):
                if "text" in c:
                    parts.append(c["text"])
                elif "image" in str(c.get("type", "")):
                    parts.append("[image]")
            elif isinstance(c, str):
                parts.append(c)
        return "\n".join(parts)
    return out


def _codex_texts(items) -> list:
    out = []
    for x in items or []:
        if isinstance(x, str):
            out.append(x)
        elif isinstance(x, dict) and x.get("text"):
            out.append(x["text"])
    return out


def _codex_user_text(text: str, metadata=None, index=0) -> str:
    """Strip complete context envelopes without losing a request appended to them."""
    meta = metadata if isinstance(metadata, dict) else {}
    kinds = meta.get("content_item_kinds") or []
    entries = meta.get("content_item_metadata") or []
    entry = entries[index] if isinstance(entries, list) and index < len(entries) else None
    origin = entry.get("provenance") if isinstance(entry, dict) else None
    source = origin.get("type") if isinstance(origin, dict) else None
    kind = kinds[index] if isinstance(kinds, list) and index < len(kinds) else None
    if source == "user" or kind == "user.text":
        return text
    if source == "agents_md" or kind == "agents_md.instructions":
        return ""
    text = text.lstrip()
    if source == "harness" and text.startswith("Side conversation boundary."):
        return ""
    while True:
        m = _CODEX_CONTEXT.match(text)
        if not m:
            return text
        text = text[m.end():]


def codex_item_events(item: dict, ts, i, include_reasoning: bool) -> list:
    """Events for an app-server ThreadItem (rollout item_completed or SQLite projection)."""
    t = str(item.get("type") or "")
    k = t[:1].lower() + t[1:]
    if k == "userMessage":
        parts = []
        for c in item.get("content") or []:
            if not isinstance(c, dict):
                continue
            ct = c.get("type")
            if ct == "text":
                parts.append(c.get("text") or "")
            elif ct in ("image", "localImage", "local_image"):
                src = c.get("path") or c.get("url") or ""
                parts.append("[image]" if src.startswith("data:") or not src else f"[image: {src}]")
            elif ct in ("skill", "mention"):
                parts.append(f"[{ct}: {c.get('name') or c.get('path') or ''}]")
        return [ev("message", ts, i, role="user", text="\n\n".join(p for p in parts if p), visible=True, _src="ui")]
    if k == "agentMessage":
        text = item.get("text") or "\n".join(_codex_texts(item.get("content")))
        return [ev("message", ts, i, role="assistant", text=text, visible=True, phase=item.get("phase"),
                   delivery=item.get("delivery"), questions=item.get("questions"), _src="ui")]
    if k == "reasoning":
        texts = _codex_texts(item.get("summary_text") or item.get("summary")) + \
            _codex_texts(item.get("raw_content") or item.get("content"))
        return [ev("thinking", ts, i, role="assistant", text="\n\n".join(texts))] if include_reasoning and texts else []
    if k == "extension":
        k = item.get("kind") or k
    cmd = item.get("command")
    if isinstance(cmd, list):
        cmd = cmd[2] if len(cmd) == 3 and cmd[1] in ("-lc", "-c") else shlex.join(str(c) for c in cmd)
    big = {"type", "id", "command", "cwd", "status", "aggregated_output", "aggregatedOutput", "exit_code", "exitCode"}
    return [ev("execution", ts, i, name=k, call_id=item.get("id"), command=cmd, cwd=file_uri_to_path(item.get("cwd")),
               status=item.get("status"), exit_code=item.get("exit_code", item.get("exitCode")),
               output=item.get("aggregated_output", item.get("aggregatedOutput")),
               data={kk: v for kk, v in item.items() if kk not in big} or None)]


def codex_events(raw: list):
    events, meta, call_names = [], {}, {}
    has_reasoning = any(isinstance(r, dict) and r.get("type") == "response_item"
                        and isinstance(r.get("payload"), dict) and r["payload"].get("type") == "reasoning"
                        for r in raw)
    for i, r in enumerate(raw):
        if not isinstance(r, dict) or "_unparsed" in r or r.get("record_type"):
            continue
        if "payload" in r and "type" in r:
            t, p, ts = r["type"], r["payload"], r.get("timestamp")
        elif i == 0 and "id" in r and "type" not in r:  # 2025 rollout header
            t, p, ts = "session_meta", r, r.get("timestamp")
        else:  # 2025 rollout body: bare ResponseItems
            t, p, ts = "response_item", r, None
        if not isinstance(p, dict):
            continue
        pt = p.get("type")
        if t == "session_meta":
            for k in ("id", "cwd", "timestamp", "cli_version", "originator", "source", "thread_source",
                      "model_provider", "git", "forked_from_id", "parent_thread_id", "history_mode",
                      "attached_thread", "attached_to_thread_id", "subagent_history_start_ordinal"):
                if p.get(k) is not None:
                    meta.setdefault(k, p[k])
        elif t == "turn_context":
            for k in ("model", "effort", "cwd", "approval_policy", "sandbox_policy"):
                if p.get(k) is not None:
                    meta[k if k != "cwd" else "last_cwd"] = p[k]
        elif t == "compacted":
            events.append(ev("event", ts, i, subtype="compacted", text=p.get("message")))
        elif t == "response_item":
            if pt == "message":
                role = p.get("role")
                metadata = p.get("internal_chat_message_metadata_passthrough") or r.get("metadata")
                parts, prompts = [], []
                for index, c in enumerate(p.get("content") or []):
                    if not isinstance(c, dict):
                        continue
                    text = c.get("text") or ("[image]" if "image" in str(c.get("type")) else "")
                    if text:
                        parts.append(text)
                        prompts.append(_codex_user_text(text, metadata, index) if role == "user" else text)
                shown = "\n\n".join(filter(None, prompts))
                events.append(ev("message", ts, i, role=role, text=shown or "\n\n".join(parts),
                                 visible=role in ("user", "assistant") and bool(shown.strip()),
                                 phase=p.get("phase"), _src="ri"))
            elif pt == "reasoning":
                texts = _codex_texts(p.get("summary")) + _codex_texts(p.get("content"))
                events.append(ev("thinking", ts, i, role="assistant", text="\n\n".join(texts),
                                 encrypted=True if (p.get("encrypted_content") and not p.get("content")) else None))
            elif pt and (pt.endswith("_call") or pt == "mcp_tool_call"):
                name = p.get("name") or pt[:-5]
                inp = p.get("arguments", p.get("input", p.get("action")))
                cid = p.get("call_id") or p.get("id")
                call_names[cid] = name
                events.append(ev("tool_call", ts, i, role="assistant", name=name, call_id=cid,
                                 input=parse_jsonish(inp), namespace=p.get("namespace"), status=p.get("status")))
            elif pt and pt.endswith("_output"):
                cid = p.get("call_id")
                events.append(ev("tool_result", ts, i, role="tool", call_id=cid, name=call_names.get(cid),
                                 output=_codex_output_text(p.get("output", p.get("tools")))))
            elif pt in ("compaction", "compaction_summary", "context_compaction"):
                events.append(ev("event", ts, i, subtype="compaction", text=p.get("summary")))
        elif t == "event_msg":
            if pt == "item_completed" and isinstance(p.get("item"), dict):
                events.extend(codex_item_events(p["item"], ts or p.get("completed_at_ms"), i, not has_reasoning))
            elif pt == "user_message":
                text = p.get("message") or ""
                imgs = [f"[image: {x}]" for x in p.get("local_images") or []] + ["[image]" for _ in p.get("images") or []]
                kind = p.get("kind")
                prompt = _codex_user_text(text, r.get("metadata"))
                shown = kind in (None, "plain") and bool(prompt or imgs)
                events.append(ev("message", ts, i, role="user", text="\n\n".join([prompt or text] + imgs).strip(),
                                 visible=shown, _src="legacy"))
            elif pt == "agent_message":
                events.append(ev("message", ts, i, role="assistant", text=p.get("message") or "", visible=True,
                                 phase=p.get("phase"), _src="legacy"))
            elif pt in ("agent_reasoning", "agent_reasoning_raw_content") and not has_reasoning:
                events.append(ev("thinking", ts, i, role="assistant", text=p.get("text") or ""))
            elif pt == "exec_command_end":
                cmd = p.get("command")
                if isinstance(cmd, list):
                    cmd = cmd[2] if len(cmd) == 3 and cmd[1] in ("-lc", "-c") else shlex.join(str(c) for c in cmd)
                out = p.get("aggregated_output") or "\n".join(x for x in (p.get("stdout"), p.get("stderr")) if x)
                events.append(ev("execution", ts, i, name="exec_command", call_id=p.get("call_id"), command=cmd,
                                 cwd=p.get("cwd"), exit_code=p.get("exit_code"), output=out))
            elif pt in ("patch_apply_end", "mcp_tool_call_end", "web_search_end"):
                data = {k: v for k, v in p.items() if k != "type"}
                events.append(ev("execution", ts, i, name=pt[:-4], call_id=p.get("call_id"), data=data))
            elif pt in _CODEX_EVENTS:
                data = {k: v for k, v in p.items() if k != "type"}
                events.append(ev("event", ts, i, subtype=pt, data=data or None))
    return codex_finalize(events), meta


def codex_finalize(events: list) -> list:
    """Pick the visible dialogue: UI-level items/events when present, else filtered ResponseItems."""
    ui = [e for e in events if e.get("_src") == "ui"]
    legacy = [e for e in events if e.get("_src") == "legacy"]
    drop = set()
    if ui or legacy:
        counts = collections.Counter((e["role"], e["text"].strip()) for e in ui)
        for e in legacy:  # sessions resumed across versions may record a message in both forms
            k = (e["role"], e["text"].strip())
            if counts[k] > 0:
                counts[k] -= 1
                drop.add(id(e))
        roles = {e["role"] for e in ui + legacy}
        for e in events:
            if e.get("_src") == "ri" and e.get("role") in roles and e["visible"]:
                drop.add(id(e))
    out = []
    for e in events:
        if id(e) in drop:
            continue
        e.pop("_src", None)
        out.append(e)
    return out


def _codex_projection(h: Path, sid: str):
    db = _latest_numbered(h.glob("thread_history*.sqlite"))
    if not db:
        return None
    with closing(open_sqlite(db)) as con:
        if "thread_items" not in sqlite_tables(con):
            return None
        rows = con.execute("select * from thread_items where thread_id=? order by rollout_ordinal", (sid,)).fetchall()
        if not rows:
            return None
        raw, events = [], []
        for i, r in enumerate(rows):
            rec = dict(r)
            rec["item_json"] = item = maybe_json(rec["item_json"])
            raw.append(rec)
            if isinstance(item, dict):
                events.extend(codex_item_events(item, rec.get("created_at_ms"), i, True))
        turns = []
        if "thread_turns" in sqlite_tables(con):
            turns = [dict(r) for r in con.execute(
                "select * from thread_turns where thread_id=? order by rollout_ordinal", (sid,))]
        return raw, codex_finalize(events), {"turns": turns}


def _codex_page(path: Path, sid: str, size, end) -> tuple:
    """Byte offsets refer to one uncompressed file. Ordinals span the whole history."""
    data = read_bytes(path) if size is None else read_head(path, size)
    if size is not None and len(data) != size:
        raise ReaderError("history page is shorter than its recorded boundary")
    records = []
    for r in iter_json_bytes(data):
        if records and end is not None:
            n = r.get("ordinal") if isinstance(r, dict) else None
            if type(n) is int and n >= end:
                break
            if type(n) is not int and size is None:
                raise ReaderError("missing ordinal in a bounded history page")
        records.append(r)
        # Some compressed rollouts have a byte cutoff a few bytes into the next line.
        # Once the last included ordinal is complete, even that fragment is out of scope.
        if end is not None and isinstance(r, dict) and r.get("ordinal") == end - 1:
            break
    if size is not None and records and isinstance(records[-1], dict) and "_unparsed" in records[-1]:
        raise ReaderError("history boundary splits a record")
    first = records[0] if records and isinstance(records[0], dict) else {}
    meta = first.get("payload") if first.get("type") == "session_meta" else first
    meta = meta if isinstance(meta, dict) else {}
    bounded = end is not None or size is not None
    if (bounded or first.get("type") == "session_meta") and str(meta.get("id", "")).lower() != sid:
        raise ReaderError("history page does not match the requested thread")
    return records, meta


def _codex_history(info: SessionInfo, notes: list) -> list:
    """Follow explicit, bounded history references only, never the entire parent thread."""
    pages = info.locator["pages"]
    sid, path = info.id, Path(info.path)
    chain, seen = [], set()
    size = end = None
    try:
        while True:
            if path in seen:
                raise ReaderError("cyclic history reference")
            seen.add(path)
            records, meta = _codex_page(path, sid, size, end)
            chain.append((sid, records))
            base = meta.get("history_base")
            if base is None:
                break
            if not isinstance(base, dict):
                raise ReaderError("invalid history reference")
            page = base.get("thread_id")
            size, limit = base.get("end_byte_offset"), base.get("end_ordinal_exclusive")
            if not isinstance(page, str) or (size is None and limit is None) or any(
                    v is not None and (type(v) is not int or v < 0 or v > sys.maxsize) for v in (size, limit)):
                raise ReaderError("invalid history boundary")
            if limit == 0 or size == 0:
                break
            if limit is not None:
                end = min(limit, end) if end is not None else limit
            # A fork can point into a grandparent's page. Only follow declared ancestors.
            ancestors = {sid}
            while page not in pages[sid]:
                parent = meta.get("forked_from_id")
                if not isinstance(parent, str) or parent not in pages or parent in ancestors or path != pages[sid].get(sid):
                    raise ReaderError(f"missing or unrelated history page {page}")
                ancestors.add(parent)
                sid = parent
                if page not in pages[sid]:
                    path = pages[sid].get(sid)
                    meta = _codex_head_meta(path) if path else {}
            path = pages[sid][page]
    except (ReaderError, OSError, OverflowError) as exc:
        if not chain:
            if isinstance(exc, ReaderError):
                raise
            raise ReaderError(f"Cannot read {path}: {exc}") from exc
        notes.append(f"Partial Codex history: {exc}. Earlier records are unavailable.")
    chain.reverse()
    return chain


def _codex_timeline(chain: list) -> tuple:
    """Normalize each thread separately so UI records in a fork cannot hide older dialogue."""
    raw, events, meta = [], [], {}
    start = 0
    for i, (sid, records) in enumerate(chain):
        raw.extend(records)
        if i + 1 < len(chain) and chain[i + 1][0] == sid:
            continue
        group, meta = codex_events(raw[start:])
        for event in group:
            event["raw_index"] += start
            if sid != chain[-1][0]:
                event["inherited"] = True
        events.extend(group)
        start = len(raw)
    return raw, events, meta


def load_codex(info: SessionInfo) -> Session:
    notes = []
    try:
        raw, events, meta = _codex_timeline(_codex_history(info, notes))
        storage = "codex-rollout-jsonl" + ("+zstd" if info.path.endswith(".zst") else "")
    except ZstdUnavailable as e:
        proj = _codex_projection(info.locator["sqlite_home"], info.id)
        if proj is None:
            raise
        raw, events, meta = proj
        storage = "codex-thread-history-sqlite"
        notes.append(f"{e}. Fell back to the SQLite thread-history projection: UI-level items only "
                     "(no raw model requests / tool-call records).")
    row = info.locator["row"]
    if row:
        # discovery keeps only the listing columns; metadata has the complete row
        row = _codex_threads(info.locator["sqlite_home"], ids=[info.id]).get(info.id, row)
        meta["thread"] = row
        if row.get("name"):
            info.title = row["name"]
    return Session(info, storage, meta, events, raw, notes=notes)


# --------------------------------------------------------------------------- OpenCode

def opencode_dir() -> Path:
    if os.environ.get("OPENCODE_DATA_DIR"):
        return Path(os.environ["OPENCODE_DATA_DIR"]).expanduser()
    return Path(os.environ.get("XDG_DATA_HOME") or home() / ".local" / "share").expanduser() / "opencode"


_OC_LIST_COLUMNS = ("id", "parent_id", "directory", "title", "time_created", "time_updated")


def discover_opencode(want, include_children: bool) -> list:
    root = opencode_dir()
    out, seen = [], set()

    def add(d: dict, kind: str, path: str, has_msgs, locator: dict):  # has_msgs is called only for listed sessions
        sid = d.get("id")
        if not sid or sid in seen or not want(sid):
            return
        seen.add(sid)
        parent = d.get("parent_id") or d.get("parentID")
        if parent and not include_children:
            return
        t = d.get("time") if isinstance(d.get("time"), dict) else {}
        directory = d.get("directory") or ""
        out.append(SessionInfo(
            "opencode", sid, path, title=short(d.get("title") or ""), projects=[directory] if directory else [],
            created=to_epoch(d.get("time_created") or t.get("created")),
            updated=to_epoch(d.get("time_updated") or t.get("updated")),
            parent_id=parent, is_child=bool(parent), empty=not has_msgs(), locator=dict(locator, kind=kind)))

    def add_table(con, db: Path, kind: str, table: str, message_sql: str | None):
        # Unlisted session columns can hold whole diffs. Look up one message per listed session, which
        # relies on an index on session_id, instead of counting the messages of every session.
        have = sqlite_columns(con, table)
        for r in con.execute(f"select {', '.join(c for c in _OC_LIST_COLUMNS if c in have)} from {table}"):
            add(dict(r), kind, str(db),
                lambda: bool(message_sql) and con.execute(message_sql, (r["id"],)).fetchone() is not None,
                {"db": str(db)})

    for db in sorted(root.glob("opencode*.db")):
        try:
            with closing(open_sqlite(db)) as con:
                tbl = sqlite_tables(con)
                if "session_v2" in tbl:
                    add_table(con, db, "v2", "session_v2", "select 1 from session_message where session_id=? and "
                              "type in ('user','assistant','shell') limit 1" if "session_message" in tbl else None)
                if "session" in tbl and "message" in tbl:
                    add_table(con, db, "v1", "session", "select 1 from message where session_id=? limit 1")
        except sqlite3.DatabaseError as e:
            warn(f"opencode: cannot read {db}: {e}")
    storage = root / "storage"
    for f in sorted((storage / "session").glob("*/*.json")) if (storage / "session").is_dir() else []:
        if f.stem in seen or not want(f.stem):  # files are named <session id>.json
            continue
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(d, dict):
            msg_dir = storage / "message" / str(d.get("id"))
            add(d, "json", str(f), lambda: msg_dir.is_dir() and any(msg_dir.iterdir()), {"storage": str(storage)})
    return out


def _oc_tool_events(ts, i, name, call_id, state: dict, extra_out=None) -> list:
    state = state if isinstance(state, dict) else {}
    out = state.get("content")
    if isinstance(out, list):
        out = "\n".join(c.get("text", "") for c in out if isinstance(c, dict) and c.get("type") == "text")
    if out is None:
        out = state.get("output", extra_out)
    status = state.get("status")
    return [ev("tool_call", ts, i, role="assistant", name=name, call_id=call_id, input=state.get("input"),
               title=state.get("title")),
            ev("tool_result", ts, i, role="tool", name=name, call_id=call_id, output=out, status=status,
               is_error=True if status == "error" else None, error=state.get("error"),
               metadata=state.get("metadata"))]


def opencode_v2_events(raw: list) -> list:
    events = []
    for i, m in enumerate(raw):
        d = m.get("data") if isinstance(m.get("data"), dict) else {}
        t = m.get("type")
        ts = (d.get("time") or {}).get("created") or m.get("time_created")
        if t == "user":
            text = d.get("text") or ""
            atts = []
            for f in d.get("files") or []:
                if not isinstance(f, dict):
                    continue
                name, mime = f.get("name") or f.get("filename") or "file", f.get("mime")
                mention = (f.get("mention") or {}).get("text")
                atts.append({k: v for k, v in f.items() if k != "data"})
                if not (mention and mention in text):
                    text += f"\n\n[attachment: {name}{f' ({mime})' if mime else ''}]"
            events.append(ev("message", ts, i, role="user", text=text.strip(), visible=bool(text.strip()),
                             attachments=atts or None))
        elif t == "assistant":
            content = d.get("content")
            # Since 2.4 the ordered session_part rows supersede inline content for this message.
            if m.get("parts"):
                content = []
                for p in m["parts"]:
                    part = dict(p["data"]) if isinstance(p.get("data"), dict) else {"data": p.get("data")}
                    part.setdefault("type", p.get("type"))
                    if p.get("call_id"):
                        part.setdefault("callID", p["call_id"])
                    content.append(part)
            for c in content or []:
                if not isinstance(c, dict):
                    continue
                ct, cts = c.get("type"), (c.get("time") or {}).get("created") or ts
                if ct == "text":
                    events.append(ev("message", cts, i, role="assistant", text=c.get("text") or "", visible=True))
                elif ct == "reasoning":
                    events.append(ev("thinking", cts, i, role="assistant", text=c.get("text") or ""))
                elif ct == "tool":
                    events.extend(_oc_tool_events(cts, i, c.get("name") or c.get("tool"),
                                                  c.get("id") or c.get("callID"), c.get("state")))
                else:
                    events.append(ev("event", cts, i, subtype=str(ct), data=c))
            if d.get("error"):
                events.append(ev("event", ts, i, subtype="error", data=d["error"]))
        elif t == "shell":
            cmd, status, output = d.get("command"), d.get("status"), d.get("output")
            if cmd:
                events.append(ev("message", ts, i, role="user", text=f"! {cmd}", visible=True))
            events.append(ev("execution", ts, i, name="user_shell", call_id=d.get("shellID"), command=cmd,
                             status=status, exit_code=d.get("exit"),
                             output=output.get("output") if isinstance(output, dict) else output,
                             is_error=True if status in ("timeout", "killed") or d.get("exit") else None))
        elif t == "synthetic":
            events.append(ev("message", ts, i, role="user", text=d.get("text") or "", visible=False, synthetic=True))
        else:
            data = {k: v for k, v in d.items() if k not in ("time", "text")}
            events.append(ev("event", ts, i, subtype=str(t), text=d.get("text"), data=data or None))
    return events


def opencode_v1_events(raw: list) -> list:
    """Events for OpenCode 1.x data: [{"info": message, "parts": [part, ...]}]."""
    events = []
    for i, m in enumerate(raw):
        info, parts = m.get("info") or {}, m.get("parts") or []
        role = info.get("role")
        ts = (info.get("time") or {}).get("created")
        texts = []
        for p in parts:
            if not isinstance(p, dict):
                continue
            pt = p.get("type")
            pts = (p.get("time") or {}).get("start") or ts
            if pt == "text":
                hidden = p.get("synthetic") or p.get("ignored")
                if role == "user" and not hidden:
                    texts.append(p.get("text") or "")
                else:
                    events.append(ev("message", pts, i, role=role, text=p.get("text") or "", visible=not hidden,
                                     synthetic=True if p.get("synthetic") else None))
            elif pt == "file" and role == "user":
                texts.append(f"[attachment: {p.get('filename') or 'file'}{' (' + p['mime'] + ')' if p.get('mime') else ''}]")
            elif pt == "reasoning":
                events.append(ev("thinking", pts, i, role="assistant", text=p.get("text") or ""))
            elif pt == "tool":
                st = p.get("state") or {}
                events.extend(_oc_tool_events((st.get("time") or {}).get("start") or ts, i, p.get("tool"),
                                              p.get("callID"), st))
            else:
                events.append(ev("event", pts, i, subtype=str(pt), data=p))
        if texts:
            events.append(ev("message", ts, i, role="user", text="\n\n".join(texts).strip(), visible=True))
        if info.get("error"):
            events.append(ev("event", ts, i, subtype="error", data=info["error"]))
    return events


def load_opencode(info: SessionInfo) -> Session:
    kind, sid = info.locator.get("kind"), info.id
    meta: dict = {}
    if kind in ("v1", "v2"):
        with closing(open_sqlite(info.locator["db"])) as con:
            tbl = sqlite_tables(con)
            srow = con.execute(f"select * from {'session_v2' if kind == 'v2' else 'session'} where id=?", (sid,)).fetchone()
            meta = {k: maybe_json(v) for k, v in dict(srow or {}).items()}
            if "project" in tbl and meta.get("project_id"):
                prow = con.execute("select * from project where id=?", (meta["project_id"],)).fetchone()
                if prow:
                    meta["project"] = {k: maybe_json(v) for k, v in dict(prow).items() if "icon" not in k}
            if kind == "v2":
                parts: dict = {}
                if "session_part" in tbl:
                    for r in con.execute("select * from session_part where session_id=? order by message_id, ordinal", (sid,)):
                        parts.setdefault(r["message_id"], []).append(dict(r, data=maybe_json(r["data"])))
                raw = []
                for r in con.execute("select * from session_message where session_id=? order by seq", (sid,)):
                    rec = dict(r, data=maybe_json(r["data"]))
                    if r["id"] in parts:
                        rec["parts"] = parts[r["id"]]
                    raw.append(rec)
                return Session(info, "opencode-sqlite-v2", meta, opencode_v2_events(raw), raw)
            parts = {}
            for r in con.execute("select * from part where message_id in (select id from message where session_id=?) "
                                 "order by id", (sid,)):
                d = maybe_json(r["data"])
                d = dict(d, id=r["id"], messageID=r["message_id"]) if isinstance(d, dict) else {"data": d}
                parts.setdefault(r["message_id"], []).append(d)
            raw = []
            for r in con.execute("select * from message where session_id=? order by time_created, id", (sid,)):
                d = maybe_json(r["data"])
                d = dict(d, id=r["id"]) if isinstance(d, dict) else {"id": r["id"], "data": d}
                d.setdefault("time", {"created": r["time_created"]})
                raw.append({"info": d, "parts": parts.get(r["id"], [])})
            return Session(info, "opencode-sqlite-v1", meta, opencode_v1_events(raw), raw)
    storage = Path(info.locator["storage"])
    meta = json.loads(Path(info.path).read_text(encoding="utf-8"))

    def load_dir(d: Path) -> list:
        items = []
        for f in sorted(d.glob("*.json")) if d.is_dir() else []:
            try:
                items.append(json.loads(f.read_text(encoding="utf-8")))
            except (OSError, ValueError):
                pass
        return items

    msgs = sorted(load_dir(storage / "message" / sid), key=lambda x: ((x.get("time") or {}).get("created") or 0, x.get("id", "")))
    raw = [{"info": m, "parts": sorted(load_dir(storage / "part" / str(m.get("id"))), key=lambda p: p.get("id", ""))}
           for m in msgs]
    return Session(info, "opencode-json-storage", meta, opencode_v1_events(raw), raw)


# --------------------------------------------------------------------------- Antigravity (agy)

AGY_STEP_TYPES = {14: "user_input", 15: "planner_response", 17: "error_message", 23: "checkpoint",
                  101: "system_message", 132: "tool"}


def agy_roots() -> list:
    custom = os.environ.get("ANTIGRAVITY_DATA_DIR")
    if custom:
        return [Path(custom).expanduser()]
    base = home() / ".gemini"
    return [base / name for name in ("antigravity-cli", "antigravity", "antigravity-acp", "antigravity-ide")]


def _agy_summaries(root: Path) -> dict:
    db = root / "conversation_summaries.db"
    if not db.exists():
        return {}
    try:
        with closing(open_sqlite(db)) as con:
            tables = sqlite_tables(con)
            summaries = {r["conversation_id"]: dict(r) for r in con.execute("select * from conversation_summaries")} \
                if "conversation_summaries" in tables else {}
            if "conversation_parents" in tables:
                for sid, parent in con.execute("select conversation_id, parent_id from conversation_parents"):
                    if parent and parent != sid:
                        summaries.setdefault(sid, {})["forked_from_id"] = parent
            return summaries
    except sqlite3.DatabaseError as e:
        warn(f"agy: cannot read {db}: {e}")
        return {}


def _agy_prompt(u) -> str:
    text = pb_str(u, 2) or ""
    parts = list(filter(None, (pb_str(x, 1) for x in pb_all(u, 3))))
    return text if all(s in text for s in parts) else "\n".join(parts)


def _agy_db_meta(db: Path) -> dict:
    """Workspace, creation time and first prompt straight from a conversation db."""
    out: dict = {}
    try:
        with closing(open_sqlite(db)) as con:
            tbl = sqlite_tables(con)
            if "trajectory_metadata_blob" in tbl:
                row = con.execute("select data from trajectory_metadata_blob limit 1").fetchone()
                if row and row[0]:
                    b = row[0]
                    ws = [file_uri_to_path(pb_str(w, 1)) for w in pb_all(b, 1)] or [file_uri_to_path(pb_str(b, 7))]
                    out["projects"] = [w for w in ws if w]
                    out["created"] = pb_ts(pb_first(b, 2))
                    out["parent_id"] = pb_str(b, 5)
            if "steps" in tbl:
                out["empty"] = con.execute("select 1 from steps limit 1").fetchone() is None  # count(*) reads every page
                row = con.execute("select step_payload from steps where step_type=14 order by idx limit 1").fetchone()
                if row and row[0]:
                    out["first_prompt"] = _agy_prompt(pb_first(row[0], 19))
                row = con.execute("select * from steps order by idx desc limit 1").fetchone()
                if row:
                    md = dict(row).get("metadata") or pb_first(row["step_payload"], 5)
                    out["last_step"] = max(filter(None, (pb_ts(pb_first(md, f)) for f in (1, 6, 7, 8, 32))), default=None)
    except sqlite3.DatabaseError:
        pass
    return out


def discover_agy(want, include_children: bool) -> list:
    out, seen = [], set()
    for root in agy_roots():
        conv = root / "conversations"
        if not conv.is_dir():
            continue
        dbs = [db for db in conv.glob("*.db") if db.stem not in seen and want(db.stem)]
        sums = _agy_summaries(root) if dbs else {}
        for db in dbs:
            sid = db.stem
            seen.add(sid)
            s = sums.get(sid) or {}
            m = _agy_db_meta(db)
            parent = s.get("parent_conversation_id") or m.get("parent_id") or None
            child = bool(parent) or (s.get("nesting_depth") or 0) > 0
            if child and not include_children:
                continue
            projects = [file_uri_to_path(u) for u in (maybe_json(s.get("workspace_uris")) or [])
                        if isinstance(u, str)] or m.get("projects") or []
            # the CLI touches every db file on startup, so file mtimes are not activity times
            updated = to_epoch(s.get("last_modified_time")) or m.get("last_step") or mtime(db, str(db) + "-wal")
            out.append(SessionInfo("agy", sid, str(db), title=short(s.get("title") or m.get("first_prompt") or ""),
                                   projects=projects, created=m.get("created"), updated=updated,
                                   parent_id=parent, is_child=child, empty=m.get("empty", s.get("step_count") == 0),
                                   locator={"summary": s}))
    return out


def agy_events(steps) -> list:
    """Events for an iterable of step rows, which is consumed once and in order."""
    events, tool_names = [], {}
    for i, r in enumerate(steps):
        p, t = r.get("step_payload") or b"", r.get("step_type")
        md = r.get("metadata") or pb_first(p, 5)
        ts = pb_ts(pb_first(md, 1))
        if t == 14:
            u = pb_first(p, 19)
            text = _agy_prompt(u)
            imgs = [{"mime": pb_str(x, 1), "name": pb_str(x, 4), "path": pb_str(x, 5)} for x in pb_all(u, 9)]
            for im in imgs:
                kind = "image" if (im["mime"] or "image/").startswith("image/") else "attachment"
                text += f"\n\n[{kind}: {im['path'] or im['name'] or im['mime'] or 'file'}]"
            events.append(ev("message", ts, i, role="user", text=text.strip(), visible=bool(text.strip()),
                             attachments=imgs or None))
        elif t == 15:
            resp = pb_first(p, 20)
            thinking = pb_str(resp, 3)
            if thinking:
                events.append(ev("thinking", ts, i, role="assistant", text=thinking))
            text = pb_str(resp, 8) or pb_str(resp, 1)
            if text:
                events.append(ev("message", ts, i, role="assistant", text=text, visible=True))
            for call in pb_all(resp, 7):
                cid, name = pb_str(call, 1), pb_str(call, 2)
                tool_names[cid] = name
                events.append(ev("tool_call", ts, i, role="assistant", name=name, call_id=cid,
                                 input=parse_jsonish(pb_str(call, 3))))
        elif t == 132:
            call, res = pb_first(md, 4), pb_first(p, 140, 2)
            cid = pb_str(call, 1)
            details = r.get("error_details") or pb_first(p, 31)
            err = pb_str(details, 2) or pb_str(details, 3)
            bg = pb_first(p, 148)
            background = {"task_id": pb_str(bg, 1), "command": pb_str(bg, 4), "description": pb_str(bg, 7),
                          "log": file_uri_to_path(pb_str(bg, 2)), "output": pb_str(bg, 3)} if bg else None
            events.append(ev("tool_result", pb_ts(pb_first(md, 8)) or ts, i, role="tool", call_id=cid,
                             name=pb_str(call, 2) or tool_names.get(cid), output=pb_str(res, 1) or pb_str(res, 3),
                             is_error=True if err or r.get("status") == 7 else None, error=err, status=r.get("status"),
                             background_task={k: v for k, v in background.items() if v} if background else None))
        elif t == 17:
            e = pb_first(p, 24, 3)
            events.append(ev("event", ts, i, subtype="error", text=pb_str(e, 1), detail=pb_str(e, 2),
                             data={"raw_error": pb_str(e, 3), "body": pb_str(e, 5), "status_code": pb_first(e, 7)}))
        elif t == 23:
            events.append(ev("event", ts, i, subtype="checkpoint", text=pb_str(p, 30, 5)))
        elif t == 101:
            events.append(ev("event", ts, i, subtype="system_message", notice_kind=pb_str(p, 114, 3),
                             text=pb_str(p, 114, 4, 4) or pb_str(p, 114, 1),
                             sender=pb_str(p, 114, 4, 3)))
        else:
            body = {k: v for k, v in (pb_to_json(p) or {}).items() if k not in ("1", "4", "5")} if p else None
            events.append(ev("event", ts, i, subtype=f"step_{t}", data=body or None))
    return events


def _agy_raw_step(r: dict) -> dict:
    """A steps row with its protobuf blobs decoded for JSON output."""
    rec = {k: v for k, v in r.items() if not isinstance(v, (bytes, bytearray))}
    rec["step_type_name"] = AGY_STEP_TYPES.get(r.get("step_type"), f"step_{r.get('step_type')}")
    for k, v in r.items():
        if isinstance(v, (bytes, bytearray)) and v:
            rec[k] = pb_to_json(v)
    return rec


def load_agy(info: SessionInfo, include_raw: bool = True) -> Session:
    """include_raw=False leaves out raw and raw_tables, which need an expensive schema-less decode of every blob."""
    with closing(open_sqlite(info.path)) as con:
        tbl = sqlite_tables(con)
        raw, step_idx = [], []

        def steps():  # one row at a time, so the blobs (which can embed images) are never all in memory
            for row in con.execute("select * from steps order by idx") if "steps" in tbl else []:
                r = dict(row)
                step_idx.append(r["idx"])
                if include_raw:
                    raw.append(_agy_raw_step(r))
                yield r

        events = agy_events(steps())
        meta: dict = {}
        raw_tables: dict = {}
        if "trajectory_meta" in tbl:
            meta["trajectory_meta"] = [dict(r) for r in con.execute("select * from trajectory_meta")]
        raw_names = ("gen_metadata", "executor_metadata", "parent_references", "battle_mode_infos") if include_raw else ()
        for name in ("trajectory_metadata_blob", *raw_names):
            if name in tbl:
                rows = [{k: (pb_to_json(v) if isinstance(v, (bytes, bytearray)) else v) for k, v in dict(r).items()}
                        for r in con.execute(f"select * from {name}")]
                if rows:  # small trajectory metadata stays in metadata; per-generation tables are raw data
                    (meta if name == "trajectory_metadata_blob" else raw_tables)[name] = rows
        models = []
        for r in con.execute("select data from gen_metadata") if "gen_metadata" in tbl else []:
            gen = pb_first(r[0], 1)
            for v in (pb_str(gen, 21), pb_str(gen, 19)):
                if v and v not in models:
                    models.append(v)
        meta["models"] = models
        summary = dict(info.locator.get("summary") or {})
        parent = summary.pop("forked_from_id", None)
        if summary:
            summary["raw_summary"] = pb_to_json(summary.get("raw_summary") or b"")
            meta["summary"] = summary
        if not info.is_child:
            # Branches copy their prefix. A retry in the same conversation also writes a reference.
            if "parent_references" in tbl:
                for ref, in con.execute("select data from parent_references order by idx desc"):
                    source, end = pb_str(ref, 6), pb_first(ref, 2)
                    if source and source != info.id and isinstance(end, int):
                        parent = source
                        for event in events:
                            if step_idx[event["raw_index"]] <= end:
                                event["inherited"] = True
                        break
            if parent:
                meta["forked_from_id"] = parent
            if any(row.get("trajectory_type") == 22 for row in meta.get("trajectory_meta", [])):
                meta["side_question"] = True
        return Session(info, "agy-conversation-sqlite-protobuf", meta, events, raw,
                       extra={"raw_tables": raw_tables} if raw_tables else {}, raw_count=len(step_idx))


# --------------------------------------------------------------------------- Pi

_PI_FILE_ID = re.compile(r"^\d{4}-\d{2}-\d{2}T[0-9-]+Z_(.+)\.jsonl$")
_PI_SKILL = re.compile(r'<skill name="([^"]+)" location="[^"]*">\n.*?\n</skill>(?:\n\n(.+))?', re.S)


def pi_agent_dir() -> Path:
    d = os.environ.get("PI_CODING_AGENT_DIR")
    return Path(os.path.expanduser(d)) if d else home() / ".pi" / "agent"


def pi_session_roots() -> list:
    """Session directories: PI_CODING_AGENT_SESSION_DIR, the sessionDir setting, and <agent dir>/sessions."""
    agent = pi_agent_dir()
    dirs = [os.environ.get("PI_CODING_AGENT_SESSION_DIR") or ""]
    try:
        setting = json.loads((agent / "settings.json").read_text(encoding="utf-8")).get("sessionDir")
    except (OSError, ValueError, AttributeError):
        setting = None
    # a relative sessionDir is relative to wherever pi was started, which is unknown here
    if isinstance(setting, str) and os.path.isabs(os.path.expanduser(setting)):
        dirs.append(setting)
    dirs.append(str(agent / "sessions"))
    out, seen = [], set()
    for d in dirs:
        p = Path(os.path.expanduser(d)) if d else None
        if p and p.is_dir() and os.path.realpath(p) not in seen:
            seen.add(os.path.realpath(p))
            out.append(p)
    return out


def _pi_files(include_children: bool):
    """(file, parent file) pairs.

    Pi lists <root>/*.jsonl (custom session dir) and <root>/--<cwd>--/*.jsonl (default layout). Extensions
    such as pi-subagents keep child sessions in a directory named after the parent file
    (<stem>/<run>/run-0/session.jsonl); other nested .jsonl files (e.g. subagent-artifacts transcripts in
    JSON-mode format) are not sessions of their own.
    """
    for root in pi_session_roots():
        tops = list(root.glob("*.jsonl"))
        for d in root.iterdir():
            if d.is_dir() and d.name.startswith("--") and d.name.endswith("--"):
                tops.extend(d.glob("*.jsonl"))
        for f in sorted(tops):
            yield f, None
            sub = f.with_suffix("")
            if include_children and sub.is_dir():
                for c in sorted(sub.rglob("*.jsonl")):
                    yield c, f


def _pi_header(path) -> dict:
    try:
        with open(path, "rb") as f:
            for line in f:
                if line.strip():
                    r = json.loads(line)
                    return r if isinstance(r, dict) and r.get("type") == "session" else {}
    except (OSError, ValueError):
        pass
    return {}


def _pi_file_id(path) -> str | None:
    m = _PI_FILE_ID.match(Path(path).name)
    return m.group(1) if m else _pi_header(path).get("id")


def _pi_text(content, sep: str = "\n\n") -> str:
    if isinstance(content, str):
        return content
    parts = []
    for b in content or []:
        if isinstance(b, dict):
            if b.get("type") == "text":
                parts.append(b.get("text") or "")
            elif b.get("type") == "image":
                parts.append("[image]")
    return sep.join(p for p in parts if p)


def pi_user_text(content) -> str:
    """User text as typed: a /skill:name command is stored expanded to the skill's full instructions."""
    text = _pi_text(content)
    m = _PI_SKILL.fullmatch(text)
    if m:
        return f"/skill:{m.group(1)} {(m.group(2) or '').strip()}".strip()
    return text


def _pi_info(f: Path, parent_file: Path | None) -> SessionInfo | None:
    st = f.stat()
    recs, complete = _head_tail_records(f, st.st_size)
    if not recs or recs[0].get("type") != "session" or not isinstance(recs[0].get("id"), str):
        return None
    hdr = recs[0]
    name, first_prompt, has_msgs, last = None, "", False, None
    for r in recs[1:]:
        if r.get("type") == "session_info":
            name = str(r.get("name") or "").strip() or None  # the latest one wins, including a clear
            continue
        m = r.get("message") if r.get("type") == "message" and isinstance(r.get("message"), dict) else {}
        if m.get("role") in ("user", "assistant", "bashExecution"):
            has_msgs = True
            t = to_epoch(r.get("timestamp")) or to_epoch(m.get("timestamp"))
            if t:
                last = max(last or t, t)
            if not first_prompt and m.get("role") == "user":
                first_prompt = pi_user_text(m.get("content"))
            if not first_prompt and m.get("role") == "bashExecution" and m.get("command"):
                first_prompt = _pi_shell_text(m)
    parent = None
    if parent_file is not None:
        ps = hdr.get("parentSession")
        parent = (_pi_file_id(ps) if isinstance(ps, str) and os.path.exists(ps) else None) or _pi_file_id(parent_file)
    cwd = hdr.get("cwd") if isinstance(hdr.get("cwd"), str) else ""
    return SessionInfo("pi", hdr["id"], str(f), title=short(name or first_prompt), projects=[cwd] if cwd else [],
                       created=to_epoch(hdr.get("timestamp")), updated=last or st.st_mtime, parent_id=parent,
                       is_child=parent_file is not None, empty=complete and not has_msgs)


def discover_pi(want, include_children: bool) -> list:
    out, seen = [], set()
    for f, parent in _pi_files(include_children):
        sid = _pi_file_id(f)
        if not sid or not want(sid):
            continue
        info = _pi_info(f, parent)
        if info and (info.id, info.path) not in seen:
            seen.add((info.id, info.path))
            out.append(info)
    return out


def pi_active_ids(entries: list) -> set | None:
    """Ids on the active branch: the path from the last entry (pi's leaf) back to the root.

    None means every entry is active (version-1 sessions are linear and have no ids).
    """
    if not entries or "id" not in entries[-1]:
        return None
    by_id = {e.get("id"): e for e in entries}
    ids, cur = set(), entries[-1]
    while cur is not None and cur.get("id") not in ids:
        ids.add(cur.get("id"))
        cur = by_id.get(cur.get("parentId"))
    return ids


def _pi_shell_text(m: dict) -> str:
    return ("!! " if m.get("excludeFromContext") else "! ") + (m.get("command") or "")


def _pi_message_events(m: dict, ts, i, tool_names: dict) -> list:
    role, content = m.get("role"), m.get("content")
    if role == "user":
        text = pi_user_text(content)
        return [ev("message", ts, i, role="user", text=text, visible=bool(text.strip()))]
    if role == "assistant":
        out = []
        blocks = [{"type": "text", "text": content}] if isinstance(content, str) else content or []
        for b in blocks:
            if not isinstance(b, dict):
                continue
            bt = b.get("type")
            if bt == "text":
                out.append(ev("message", ts, i, role="assistant", text=b.get("text") or "", visible=True,
                              model=m.get("model")))
            elif bt == "thinking":
                text = b.get("thinking") or ""
                hidden = not text and (b.get("redacted") or b.get("thinkingSignature"))
                out.append(ev("thinking", ts, i, role="assistant", text=text, encrypted=True if hidden else None))
            elif bt == "toolCall":
                tool_names[b.get("id")] = b.get("name")
                out.append(ev("tool_call", ts, i, role="assistant", name=b.get("name"), call_id=b.get("id"),
                              input=b.get("arguments")))
            else:
                out.append(ev("event", ts, i, subtype=f"assistant_{bt}", data=b))
        if m.get("stopReason") in ("error", "aborted"):
            out.append(ev("event", ts, i, subtype=m["stopReason"], text=m.get("errorMessage")))
        return out
    if role == "toolResult":
        cid = m.get("toolCallId")
        return [ev("tool_result", ts, i, role="tool", call_id=cid, name=m.get("toolName") or tool_names.get(cid),
                   output=_pi_text(content, "\n"), is_error=m.get("isError"), details=m.get("details"))]
    if role == "bashExecution":  # a "!cmd" the user ran; "!!cmd" keeps it out of the model context
        cmd = m.get("command") or ""
        return [ev("message", ts, i, role="user", text=_pi_shell_text(m), visible=bool(cmd.strip())),
                ev("execution", ts, i, name="user_shell", command=cmd, exit_code=m.get("exitCode"),
                   output=m.get("output"), status="cancelled" if m.get("cancelled") else None,
                   truncated=m.get("truncated") or None, full_output_path=m.get("fullOutputPath"),
                   full_output_error=m.get("fullOutputError"))]
    if role == "system":  # prompt sections and tool declarations; later ones patch earlier ones
        sections = m.get("sections") if isinstance(m.get("sections"), dict) else {}
        text = "\n\n".join(t for t in [_pi_text(content)] + list(sections.values()) if isinstance(t, str) and t)
        names = lambda k: [t.get("name") for t in m.get(k) or [] if isinstance(t, dict)] or None  # noqa: E731
        return [ev("message", ts, i, role="system", text=text, visible=False, sections=list(sections) or None,
                   tools_added=names("toolsAdded"), tools_removed=names("toolsRemoved"))]
    if role in ("custom", "hookMessage"):  # extension-injected context
        return [ev("message", ts, i, role="user", text=_pi_text(content), visible=False,
                   custom_type=m.get("customType"))]
    if role in ("branchSummary", "compactionSummary"):
        return [ev("event", ts, i, subtype="branch_summary" if role == "branchSummary" else "compaction",
                   text=m.get("summary"))]
    return [ev("event", ts, i, subtype=f"message_{role}", data=m)]


def pi_events(raw: list):
    entries = [r for r in raw if isinstance(r, dict) and "_unparsed" not in r and r.get("type") != "session"]
    active = pi_active_ids(entries)
    events, meta, tool_names, models, off = [], {}, {}, [], 0
    for i, r in enumerate(raw):
        if not isinstance(r, dict) or "_unparsed" in r:
            continue
        t, ts = r.get("type"), r.get("timestamp")
        if t == "session":
            for k, mk in (("version", "version"), ("cwd", "cwd"), ("parentSession", "parent_session")):
                if r.get(k) is not None:
                    meta.setdefault(mk, r[k])
            continue
        if t == "message":
            m = r.get("message") if isinstance(r.get("message"), dict) else {}
            new = _pi_message_events(m, ts, i, tool_names)
            if m.get("role") == "assistant" and m.get("model"):
                model = f"{m['provider']}/{m['model']}" if m.get("provider") else m["model"]
                if model not in models:
                    models.append(model)
        elif t == "custom_message":
            new = [ev("message", ts, i, role="user", text=_pi_text(r.get("content")), visible=False,
                      custom_type=r.get("customType"))]
        elif t in ("compaction", "branch_summary"):
            data = {k: v for k, v in r.items() if k not in ("type", "id", "parentId", "timestamp", "summary")}
            new = [ev("event", ts, i, subtype=t, text=r.get("summary"), data=data or None)]
        elif t == "session_info":
            meta["name"] = str(r.get("name") or "").strip() or None
            new = [ev("event", ts, i, subtype="session_name", text=r.get("name"))]
        else:  # model_change, thinking_level_change, label, context_edit, usage, custom, ...
            data = {k: v for k, v in r.items() if k not in ("type", "id", "parentId", "timestamp")}
            new = [ev("event", ts, i, subtype=str(t), data=data or None)]
            if t == "thinking_level_change":
                meta["thinking_level"] = r.get("thinkingLevel")
        inactive = active is not None and r.get("id") not in active
        off += inactive
        for e in new:
            if r.get("id"):
                e["entry_id"] = r["id"]
            if inactive:
                e["off_branch"] = True
                if "visible" in e:
                    e["visible"] = False
        events.extend(new)
    meta["models"] = models
    if active is not None:
        meta["leaf_id"] = entries[-1].get("id")
    notes = [f"The session branches (/tree): {off} entries are on inactive branches. Markdown shows the active "
             "branch only; JSON marks the other entries with off_branch: true."] if off else []
    return events, meta, notes


def load_pi(info: SessionInfo, include_subagents: bool = True) -> Session:
    raw = read_jsonl(info.path)
    events, meta, notes = pi_events(raw)
    subagents = []
    sub_dir = Path(info.path).with_suffix("")
    if include_subagents and not info.is_child and sub_dir.is_dir():
        for f in sorted(sub_dir.rglob("*.jsonl")):
            sraw = read_jsonl(f)
            if not sraw or not isinstance(sraw[0], dict) or sraw[0].get("type") != "session":
                continue
            sevents, smeta, _ = pi_events(sraw)
            subagents.append({"id": sraw[0].get("id"), "path": str(f), "meta": smeta, "events": sevents, "raw": sraw})
    if meta.get("name"):
        info.title = meta["name"]
    return Session(info, "pi-jsonl", meta, events, raw, notes=notes, extra={"subagents": subagents} if subagents else {})


# --------------------------------------------------------------------------- locating sessions

DISCOVER = {"claude": discover_claude, "codex": discover_codex, "opencode": discover_opencode, "agy": discover_agy,
            "pi": discover_pi}
LOAD = {"claude": load_claude, "codex": load_codex, "opencode": load_opencode, "agy": load_agy, "pi": load_pi}


def normalize_agent(name: str) -> str:
    a = AGENT_ALIASES.get(name.strip().lower())
    if not a:
        raise ReaderError(f"unknown agent {name!r}; choose from: {', '.join(AGENTS)}", 2)
    return a


def discover(agents, include_children: bool, want=None) -> list:
    want = want or (lambda _sid: True)
    found = []
    for a in agents:
        try:
            found.extend(DISCOVER[a](want, include_children))
        except Exception as e:  # one broken store must not hide the others
            warn(f"{a}: discovery failed: {e}")
    return found


def current_session_ids() -> dict:
    return {a: {os.environ[v] for v in envs if os.environ.get(v)} for a, envs in CURRENT_SESSION_ENV.items()}


def parse_when(s: str, end: bool = False) -> float:
    """today / yesterday / now / 3d / 12h / 30m / 2w / YYYY-MM-DD[THH:MM[:SS]] (local time)."""
    v = s.strip().lower()
    now = dt.datetime.now().astimezone()
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    day = None
    if v == "now":
        return now.timestamp()
    if v == "today":
        day = midnight
    elif v == "yesterday":
        day = midnight - dt.timedelta(days=1)
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([smhdw])", v)
    if m:
        secs = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}[m.group(2)]
        return now.timestamp() - float(m.group(1)) * secs
    if day is None and re.fullmatch(r"\d{4}-\d{2}-\d{2}", v):
        day = dt.datetime.strptime(v, "%Y-%m-%d").astimezone()
    if day is not None:
        return (day + dt.timedelta(days=1)).timestamp() if end else day.timestamp()
    try:
        d = dt.datetime.fromisoformat(s.strip().replace("Z", "+00:00"))
    except ValueError:
        raise ReaderError(f"cannot parse time {s!r} (try: today, yesterday, 3d, 12h, 2026-11-17, 2026-11-17T09:00)", 2)
    return (d if d.tzinfo else d.astimezone()).timestamp()


def candidates(args, agents) -> list:
    since = parse_when(args.since) if args.since else None
    until = parse_when(args.until, end=True) if args.until else None
    out = []
    in_project: dict = {}  # many sessions share a few directories, and resolving paths hits the disk
    for s in discover(agents, include_children=args.all):
        if not args.all and (s.is_child or s.empty):
            continue
        if args.project:
            key = tuple(s.projects)
            if key not in in_project:
                in_project[key] = project_match(s.projects, args.project)
            if not in_project[key]:
                continue
        if since is not None and (s.updated or 0) < since:
            continue
        if until is not None and (s.created or s.updated or 0) >= until:
            continue
        out.append(s)
    out.sort(key=lambda s: s.updated or 0, reverse=True)
    return out


def resolve_id(args, agents) -> SessionInfo:
    q = args.id.strip().lower()
    found = discover(agents, include_children=True, want=lambda sid: sid.lower().startswith(q))
    exact = [s for s in found if s.id.lower() == q]
    cands = exact or found
    if not cands:
        raise ReaderError(f"no {'/'.join(agents)} session with id or prefix {args.id!r}")
    if len(cands) > 1:
        cands.sort(key=lambda s: s.updated or 0, reverse=True)
        raise ReaderError(f"id prefix {args.id!r} is ambiguous; use a longer prefix or --agent:\n"
                          + render_list(cands[:20], {}), 2)
    return cands[0]


def pick_session(args, agents, include_raw: bool = True, include_subagents: bool = True) -> Session:
    """--id, or the most recent candidate that actually contains dialogue."""
    if args.id:
        return load(resolve_id(args, agents), include_raw, include_subagents)
    cands = candidates(args, agents)
    if not args.include_current:
        cur = current_session_ids()
        skipped = [s for s in cands if s.id in cur.get(s.agent, ())]
        if skipped:
            cands = [s for s in cands if s not in skipped]
            warn(f"skipped the current {AGENT_NAMES[skipped[0].agent]} session {skipped[0].id} "
                 "(pass --include-current to read it)")
    if not cands:
        filters = [f"agent={'/'.join(agents)}"] + [f"{k}={getattr(args, k)}" for k in ("project", "since", "until")
                                                    if getattr(args, k)]
        raise ReaderError(f"no session found ({', '.join(filters)}); try --list or --all")
    fallback = None
    # Storage metadata cannot always tell that a session is empty (e.g. opened and closed without a
    # prompt), so load candidates until one has dialogue; 10 bounds the cost of a run of empty ones.
    for info in cands[:10]:
        try:
            s = load(info, include_raw, include_subagents)
        except ReaderError as e:
            warn(f"skipping {info.agent} session {info.id}: {e}")
            continue
        if args.all or visible_turns(s.events):
            return s
        fallback = fallback or s
    if fallback is None:
        raise ReaderError("none of the most recent matching sessions could be read")
    return fallback


def load(info: SessionInfo, include_raw: bool = True, include_subagents: bool = True) -> Session:
    """Load a session; the flags let a loader skip expensive parts that will not be output."""
    opts = {"claude": {"include_subagents": include_subagents}, "pi": {"include_subagents": include_subagents},
            "agy": {"include_raw": include_raw}}.get(info.agent, {})
    s = LOAD[info.agent](info, **opts)
    stamps = [e["timestamp"] for e in s.events if e.get("timestamp") and not e.get("inherited")]
    if stamps:  # ev() writes one fixed-width UTC format, so the strings sort chronologically
        info.created = info.created or to_epoch(min(stamps))
        info.updated = max(info.updated or 0, to_epoch(max(stamps)))
    if not info.title:
        first = next((e["text"] for e in s.events if e["type"] == "message" and e.get("visible")
                      and e.get("role") == "user" and not e.get("inherited")), "")
        info.title = short(first)
    return s


# --------------------------------------------------------------------------- output

def visible_turns(events: list) -> list:
    turns = []
    for e in events:
        if e.get("type") != "message" or not e.get("visible") or e.get("role") not in ("user", "assistant"):
            continue
        text = (e.get("text") or "").strip("\n")
        if not text.strip():
            continue
        inherited = bool(e.get("inherited"))
        if turns and turns[-1]["role"] == e["role"] and turns[-1]["inherited"] == inherited:
            turns[-1]["texts"].append(text)
        else:
            turns.append({"role": e["role"], "timestamp": e.get("timestamp"), "texts": [text], "inherited": inherited})
    return turns


def render_markdown(s: Session) -> str:
    info = s.info
    lines = [f"# {info.title or 'Untitled session'}", "",
             f"- Agent: {AGENT_NAMES[info.agent]}", f"- Session ID: `{info.id}`"]
    if info.projects:
        lines.append(f"- Project: `{'`, `'.join(info.projects)}`")
    if info.created:
        lines.append(f"- Started: {local_time(info.created, tz=True)}")
    if info.updated:
        lines.append(f"- Last activity: {local_time(info.updated, tz=True)}")
    if s.meta.get("forked_from_id") and not info.is_child:
        lines.append(f"- Forked from: `{s.meta['forked_from_id']}`")
    if info.parent_id:
        lines.append(f"- Parent session: `{info.parent_id}`")
    lines.append(f"- Source: `{info.path}`")
    lines += [f"- Note: {n}" for n in s.notes]
    lines += ["", "---", ""]
    turns = visible_turns(s.events)
    # "## [n] Role · time" stays distinguishable from headings inside the messages themselves
    for n, t in enumerate(turns, 1):
        if n == 1 and t["inherited"]:
            lines += ["_Inherited history_", ""]
        elif n > 1 and turns[n - 2]["inherited"] and not t["inherited"]:
            lines += ["_This branch starts here._", ""]
        when = local_time(to_epoch(t["timestamp"])) if t["timestamp"] else ""
        lines += [f"## [{n}] {'User' if t['role'] == 'user' else 'Assistant'}" + (f" · {when}" if when else ""), "",
                  "\n\n".join(t["texts"]), ""]
    if not turns:
        lines.append("_No visible user/assistant messages in this session._")
    return "\n".join(lines).rstrip() + "\n"


def _json_default(o):
    if isinstance(o, (bytes, bytearray)):
        return {"bytes_base64": base64.b64encode(o).decode("ascii")}
    return str(o)


def render_json(s: Session, include_raw: bool = True) -> str:
    info = s.info
    counts = collections.Counter(e["type"] for e in s.events)
    doc = {
        "schema": "session-reader/1",
        "agent": info.agent,
        "agent_name": AGENT_NAMES[info.agent],
        "session_id": info.id,
        "title": info.title,
        "project": info.project,
        "projects": info.projects,
        "created_at": iso(info.created),
        "updated_at": iso(info.updated),
        "parent_id": info.parent_id,
        "is_subagent": info.is_child,
        "source": {"path": info.path, "storage": s.storage},
        "notes": s.notes,
        "stats": {"events": len(s.events), "visible_messages": sum(1 for e in s.events if e.get("visible")),
                  **dict(sorted(counts.items())),
                  "raw_records": len(s.raw) if s.raw_count is None else s.raw_count},
        "metadata": s.meta,
        "events": s.events,
    }
    if include_raw:
        doc["raw"] = s.raw
    for k, v in s.extra.items():
        if not include_raw:
            if k.startswith("raw"):
                continue
            if k == "subagents":
                v = [{kk: vv for kk, vv in sub.items() if kk != "raw"} for sub in v]
        doc[k] = v
    return json.dumps(doc, ensure_ascii=False, indent=2, default=_json_default) + "\n"


def render_list(infos: list, current: dict) -> str:
    if not infos:
        return "No sessions found.\n"
    rows = [("AGENT", "SESSION ID", "LAST ACTIVITY", "PROJECT", "TITLE")]
    for s in infos:
        proj = pretty_path(s.project)
        if len(proj) > 40:
            proj = "…" + proj[-39:]
        tags = []
        if s.id in current.get(s.agent, ()):
            tags.append("(current)")
        if s.is_child:
            tags.append(f"(subagent of {s.parent_id})" if s.parent_id else "(subagent)")
        if s.empty:
            tags.append("(empty)")
        title = " ".join([short(s.title, 70)] + tags)
        rows.append((s.agent, s.id, local_time(s.updated)[:16], proj, title))
    widths = [max(len(r[c]) for r in rows) for c in range(4)]
    return "\n".join("  ".join(r[c].ljust(widths[c]) for c in range(4)) + "  " + r[4] for r in rows) + "\n"


def write_output(text: str, output: str | None, label: str) -> None:
    if output:
        p = Path(output).expanduser()
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
        warn(f"wrote {label} to {p} ({len(text.encode('utf-8'))} bytes)")
        return
    try:
        sys.stdout.write(text)
        sys.stdout.flush()
    except BrokenPipeError:
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())


# --------------------------------------------------------------------------- CLI

EPILOG = """examples:
  %(prog)s --agent agy --latest                 # most recent agy session as Markdown
  %(prog)s --id 3f2a9c1e                        # agent auto-detected from id / id prefix
  %(prog)s --latest --project .                 # latest session of any agent in this project
  %(prog)s --list --agent claude --since yesterday --until yesterday
  %(prog)s --agent codex --latest --format json --no-raw -o /tmp/codex.json
"""


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="session_reader.py", epilog=EPILOG, formatter_class=argparse.RawDescriptionHelpFormatter,
        description="Read local sessions of Claude Code, Codex, OpenCode, Antigravity (agy) and Pi. Read-only.")
    p.add_argument("--agent", "-a",
                   help="claude | codex | opencode | agy | pi (aliases: claude-code, cc, oc, antigravity, pi-agent)")
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--id", help="session id or unique id prefix; agent is auto-detected unless --agent is given")
    mode.add_argument("--latest", action="store_true", help="most recently active matching session (the default)")
    mode.add_argument("--list", action="store_true", help="list matching sessions, newest first")
    p.add_argument("--project", "-p", help="only sessions whose working directory is PATH or inside it ('.' = cwd)")
    p.add_argument("--since", help="last activity at/after WHEN: today, yesterday, 3d, 12h, 2026-11-17, 2026-11-17T09:00")
    p.add_argument("--until", help="started before WHEN; a date (or today/yesterday) includes that whole day")
    p.add_argument("--format", "-f", choices=("markdown", "md", "json"), default="markdown",
                   help="markdown: visible dialogue (default); json: full session data")
    p.add_argument("--output", "-o", help="write to this file instead of stdout")
    p.add_argument("--no-raw", action="store_true", help="json: omit original records (normalized events are kept)")
    p.add_argument("--limit", "-n", type=int, default=20, help="--list: number of rows (0 = all, default 20)")
    p.add_argument("--all", action="store_true", help="also consider subagent/child and empty sessions")
    p.add_argument("--include-current", action="store_true",
                   help="let --latest return the session this command is running inside")
    return p


def main(argv=None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    args = build_parser().parse_args(argv)
    fmt = "json" if args.format == "json" else "markdown"
    try:
        agents = [normalize_agent(args.agent)] if args.agent else list(AGENTS)
        if args.list:
            infos = candidates(args, agents)
            if args.limit > 0:
                infos = infos[: args.limit]
            if fmt == "json":
                text = json.dumps([s.to_dict() for s in infos], ensure_ascii=False, indent=2) + "\n"
            else:
                text = render_list(infos, current_session_ids())
            write_output(text, args.output, "session list")
            return 0
        full = fmt == "json"  # Markdown shows only the dialogue of the session itself
        session = pick_session(args, agents, include_raw=full and not args.no_raw, include_subagents=full)
        text = render_json(session, include_raw=not args.no_raw) if full else render_markdown(session)
        write_output(text, args.output, f"{fmt} for {session.info.agent} session {session.info.id}")
        return 0
    except ReaderError as e:
        warn(str(e))
        return e.code


if __name__ == "__main__":
    sys.exit(main())
