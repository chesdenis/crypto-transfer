"""
Transfer engine for ct.point.py — no GUI dependencies.

Speaks exactly the same protocol as ct.client.py, so ct.point.py needs no changes:

  POST /initiate  body: "<b64(IV + AES-CTR(json))>"   -> plain JSON map, part entries encrypted
  POST /check     body: "<b64(IV + AES-CTR(json))>"   -> base64 SHA-256 of the plaintext range
  POST /download  body: {"FilePath","Start","End"}    -> IV(16) + AES-CTR(file bytes)

File bytes are never on the wire in plaintext. Improvements over ct.client.py:
  * parts are streamed and decrypted on the fly (no 64 MB buffers in memory)
  * pause / resume at byte level — /download accepts any Start/End, so a paused
    part continues from where it stopped instead of starting over
  * every finished part is verified against the server's /check hash and is
    re-downloaded on mismatch
  * automatic retries with back-off, persistent state across app restarts
"""
from __future__ import annotations

import base64
import hashlib
import http.client
import json
import os
import socket
import ssl
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Optional
from urllib.parse import urlparse

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

READ_BUF = 256 * 1024
HASH_BUF = 1024 * 1024
MAX_PART_ATTEMPTS = 5
SAVE_INTERVAL = 2.0


# --------------------------------------------------------------------------- #
# Protocol
# --------------------------------------------------------------------------- #
class PointError(Exception):
    def __init__(self, message: str, status: Optional[int] = None):
        super().__init__(message)
        self.status = status


class CryptoBox:
    """AES-CTR with a random IV prefix — identical to ct.point.py / ct.client.py."""

    def __init__(self, key_b64: str):
        try:
            key = base64.b64decode(key_b64.strip(), validate=True)
        except Exception:
            raise ValueError("Key is not valid Base64")
        if len(key) not in (16, 24, 32):
            raise ValueError(f"AES key must decode to 16, 24 or 32 bytes (got {len(key)})")
        self.key = key

    def stream_decryptor(self, iv: bytes):
        return Cipher(algorithms.AES(self.key), modes.CTR(iv)).decryptor()

    def encrypt_object(self, obj: Any) -> str:
        raw = json.dumps(obj, separators=(",", ":")).encode("utf-8")
        iv = os.urandom(16)
        enc = Cipher(algorithms.AES(self.key), modes.CTR(iv)).encryptor()
        return base64.b64encode(iv + enc.update(raw) + enc.finalize()).decode("ascii")

    def decrypt_object(self, data_b64: str) -> Any:
        data = base64.b64decode(data_b64)
        dec = self.stream_decryptor(data[:16])
        return json.loads((dec.update(data[16:]) + dec.finalize()).decode("utf-8"))


def remote_basename(path: str) -> str:
    return path.replace("\\", "/").rstrip("/").split("/")[-1] or path


@dataclass
class RemoteFile:
    path: Optional[str]
    size: int
    parts: list  # [(index, offset, length)]
    index: Optional[int] = None
    error: str = ""

    @property
    def name(self) -> str:
        return remote_basename(self.path) if self.path else f"#{self.index}"


class PointClient:
    def __init__(self, server_url: str, key_b64: str, timeout: float = 30.0):
        u = urlparse(server_url.strip())
        if u.scheme not in ("http", "https") or not u.hostname:
            raise ValueError("Server URL must look like http://host:8080")
        self.server_url = f"{u.scheme}://{u.netloc}{u.path.rstrip('/')}"
        self._scheme, self._host, self._port = u.scheme, u.hostname, u.port
        self._prefix = u.path.rstrip("/")
        self.crypto = CryptoBox(key_b64)
        self.timeout = timeout

    # -- low level ---------------------------------------------------------- #
    def _connection(self):
        if self._scheme == "https":
            return http.client.HTTPSConnection(
                self._host, self._port, timeout=self.timeout, context=ssl.create_default_context())
        return http.client.HTTPConnection(self._host, self._port, timeout=self.timeout)

    def _request(self, method: str, path: str, body: Optional[bytes] = None):
        conn = self._connection()
        try:
            headers = {"Content-Type": "application/json"} if body is not None else {}
            conn.request(method, self._prefix + path, body=body, headers=headers)
            resp = conn.getresponse()
        except (OSError, http.client.HTTPException) as e:
            conn.close()
            raise PointError(f"Cannot reach server: {e}") from e
        if resp.status != 200:
            reason = resp.reason
            try:
                resp.read()
            finally:
                conn.close()
            raise PointError(f"Server returned {resp.status}: {reason}", resp.status)
        return conn, resp

    def _fetch(self, method: str, path: str, body: Optional[bytes] = None) -> bytes:
        conn, resp = self._request(method, path, body)
        try:
            return resp.read()
        except (OSError, http.client.HTTPException) as e:
            raise PointError(f"Connection lost: {e}") from e
        finally:
            conn.close()

    def _post_encrypted(self, path: str, obj: Any) -> bytes:
        body = json.dumps(self.crypto.encrypt_object(obj)).encode("utf-8")
        return self._fetch("POST", path, body)

    # -- API ---------------------------------------------------------------- #
    def ping(self) -> bool:
        return self._fetch("GET", "/ping") == b"pong"

    def initiate(self, index: Optional[int] = None, path: Optional[str] = None) -> RemoteFile:
        req = {"FileIndex": index} if index is not None else {"FilePath": path}
        raw = self._post_encrypted("/initiate", req)
        try:
            m = json.loads(raw)
            parts = []
            for v_enc in m["Parts"].values():
                v = self.crypto.decrypt_object(v_enc)
                parts.append((int(v["Index"]), int(v["Offset"]), int(v["Length"])))
        except Exception as e:
            raise PointError(f"Could not decrypt the server's file map (wrong key?): {e}") from e
        parts.sort()
        return RemoteFile(path=m["FilePath"], size=int(m["FileLength"]), parts=parts, index=index)

    def check(self, path: str, start: int, end: int) -> str:
        return self._post_encrypted("/check", {"FilePath": path, "Start": start, "End": end}) \
            .decode("ascii").strip()

    def open_download(self, path: str, start: int, end: int):
        body = json.dumps({"FilePath": path, "Start": start, "End": end},
                          separators=(",", ":")).encode("utf-8")
        return self._request("POST", "/download", body)

    def test(self) -> str:
        """Checks reachability and that the server accepts our key."""
        if not self.ping():
            raise PointError("Unexpected /ping response — is this a ct.point server?")
        try:
            rf = self.initiate(index=0)
            return f"Connected — key accepted (first file: {rf.name})"
        except PointError as e:
            msg = str(e).lower()
            if "invalid file index" in msg:
                return "Connected — key accepted, but the server shares no files"
            if "file not found" in msg:
                return "Connected — key accepted"
            if e.status == 400 or "wrong key" in msg:
                raise PointError("Server is reachable but rejected the request — the key doesn't match") from e
            raise

    def list_files(self, limit: int = 100000,
                   on_item: Optional[Callable[[RemoteFile], None]] = None,
                   cancel: Optional[threading.Event] = None) -> list:
        """ct.point.py has no list endpoint: probe FileIndex 0,1,2… until it answers 'Invalid file index'."""
        items, consecutive_errors = [], 0
        for i in range(limit):
            if cancel is not None and cancel.is_set():
                break
            try:
                rf = self.initiate(index=i)
                consecutive_errors = 0
            except PointError as e:
                msg = str(e).lower()
                if "invalid file index" in msg:
                    break
                if i == 0 and "file not found" not in msg and e.status == 400:
                    raise PointError("Server rejected the request — the key probably doesn't match") from e
                consecutive_errors += 1
                if consecutive_errors >= 3:
                    raise
                rf = RemoteFile(path=None, size=0, parts=[], index=i, error=str(e))
            items.append(rf)
            if on_item:
                on_item(rf)
        return items


def hash_local(path: str, start: int, end: int) -> str:
    sha = hashlib.sha256()
    with open(path, "rb") as f:
        f.seek(start)
        remaining = end - start
        while remaining > 0:
            chunk = f.read(min(HASH_BUF, remaining))
            if not chunk:
                break
            sha.update(chunk)
            remaining -= len(chunk)
    return base64.b64encode(sha.digest()).decode("ascii")


def _read_exact(resp, n: int) -> bytes:
    buf = b""
    while len(buf) < n:
        chunk = resp.read(n - len(buf))
        if not chunk:
            raise PointError("Connection closed before data arrived")
        buf += chunk
    return buf


# --------------------------------------------------------------------------- #
# Transfers
# --------------------------------------------------------------------------- #
class Status:
    QUEUED = "queued"
    RUNNING = "running"
    PAUSING = "pausing"
    PAUSED = "paused"
    COMPLETED = "completed"
    FAILED = "failed"


@dataclass
class PartState:
    index: int
    offset: int
    length: int
    done: int = 0
    verified: bool = False
    unknown: bool = False   # local bytes may already exist (pre-existing file) — check before downloading

    def complete(self, verify: bool) -> bool:
        return self.done >= self.length and not self.unknown and (self.verified or not verify)

    def to_dict(self):
        return {"i": self.index, "o": self.offset, "l": self.length,
                "d": self.done, "v": self.verified, "u": self.unknown}

    @classmethod
    def from_dict(cls, d):
        return cls(d["i"], d["o"], d["l"], d.get("d", 0), d.get("v", False), d.get("u", False))


class Transfer:
    def __init__(self, *, server_url: str, remote_path: str, size: int, local_path: str,
                 parts: list, status: str = Status.PAUSED, error: str = "",
                 file_index: Optional[int] = None, id: Optional[str] = None,
                 added_at: Optional[float] = None, completed_at: Optional[float] = None):
        self.id = id or uuid.uuid4().hex
        self.server_url = server_url
        self.remote_path = remote_path
        self.size = size
        self.local_path = local_path
        self.parts: list[PartState] = parts
        self.status = status
        self.error = error
        self.file_index = file_index
        self.added_at = added_at or time.time()
        self.completed_at = completed_at

        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._runner: Optional[threading.Thread] = None
        self._conns: set = set()
        self.active_parts: set = set()
        self.bytes_received = 0
        self.speed = 0.0
        self._last_bytes = 0
        self._last_t: Optional[float] = None

    # -- info --------------------------------------------------------------- #
    @property
    def name(self) -> str:
        return os.path.basename(self.local_path)

    @property
    def done_bytes(self) -> int:
        return sum(min(p.done, p.length) for p in self.parts)

    @property
    def is_active(self) -> bool:
        return self._runner is not None and self._runner.is_alive()

    def eta(self) -> Optional[float]:
        if self.status != Status.RUNNING or self.speed < 1:
            return None
        return max(0, self.size - self.done_bytes) / self.speed

    def snapshot(self) -> dict:
        active = set(self.active_parts)
        return {
            "id": self.id, "name": self.name, "local_path": self.local_path,
            "remote_path": self.remote_path, "server_url": self.server_url,
            "size": self.size, "done": self.done_bytes, "status": self.status,
            "error": self.error, "speed": self.speed, "eta": self.eta(),
            "parts": [(p.length, min(p.done, p.length), p.verified, p.index in active) for p in self.parts],
            "active_parts": sorted(active), "total_parts": len(self.parts),
        }

    def to_dict(self) -> dict:
        return {"id": self.id, "server_url": self.server_url, "remote_path": self.remote_path,
                "size": self.size, "local_path": self.local_path, "status": self.status,
                "error": self.error, "file_index": self.file_index, "added_at": self.added_at,
                "completed_at": self.completed_at, "parts": [p.to_dict() for p in self.parts]}

    @classmethod
    def from_dict(cls, d) -> "Transfer":
        return cls(id=d["id"], server_url=d["server_url"], remote_path=d["remote_path"],
                   size=d["size"], local_path=d["local_path"], status=d.get("status", Status.PAUSED),
                   error=d.get("error", ""), file_index=d.get("file_index"),
                   added_at=d.get("added_at"), completed_at=d.get("completed_at"),
                   parts=[PartState.from_dict(p) for p in d.get("parts", [])])

    # -- control ------------------------------------------------------------ #
    def start(self, client: PointClient, threads: int, verify: bool):
        if self.is_active:
            return
        self._stop.clear()
        self.status = Status.RUNNING
        self.error = ""
        self._last_t = None
        self._runner = threading.Thread(target=self._run, args=(client, threads, verify),
                                        name=f"transfer-{self.name}", daemon=True)
        self._runner.start()

    def pause(self):
        if self.is_active:
            self._stop.set()
            self.status = Status.PAUSING
            with self._lock:
                conns = list(self._conns)
            for c in conns:   # unblock workers waiting in recv()
                try:
                    if c.sock is not None:
                        c.sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
        elif self.status == Status.QUEUED:
            self.status = Status.PAUSED

    def wait(self, timeout: Optional[float] = None):
        if self._runner is not None:
            self._runner.join(timeout)

    def reset(self):
        """Forget all progress and wipe the local file (used by Restart)."""
        assert not self.is_active
        for p in self.parts:
            p.done, p.verified, p.unknown = 0, False, False
        self.completed_at = None
        self.error = ""
        if os.path.exists(self.local_path):
            with open(self.local_path, "wb") as f:
                f.truncate(self.size)

    # -- worker logic ------------------------------------------------------- #
    def _ensure_local_file(self):
        os.makedirs(os.path.dirname(self.local_path) or ".", exist_ok=True)
        if not os.path.exists(self.local_path):
            if any(p.done or p.verified for p in self.parts):
                # file was deleted behind our back — start over
                for p in self.parts:
                    p.done, p.verified, p.unknown = 0, False, False
            with open(self.local_path, "wb") as f:
                f.truncate(self.size)
        elif os.path.getsize(self.local_path) != self.size:
            with open(self.local_path, "r+b") as f:
                f.truncate(self.size)

    def _run(self, client: PointClient, threads: int, verify: bool):
        try:
            self._ensure_local_file()
        except OSError as e:
            self.error = f"Cannot write {self.local_path}: {e}"
            self.status = Status.FAILED
            return

        queue = [p for p in self.parts if not p.complete(verify)]
        q_lock = threading.Lock()
        errors: list[str] = []

        def worker():
            while not self._stop.is_set():
                with q_lock:
                    if not queue:
                        return
                    part = queue.pop(0)
                try:
                    self._process_part(client, part, verify)
                except Exception as e:
                    errors.append(f"part {part.index}: {e}")

        n = max(1, min(threads, len(queue)))
        workers = [threading.Thread(target=worker, daemon=True) for _ in range(n)]
        for w in workers:
            w.start()
        for w in workers:
            w.join()

        if self._stop.is_set():
            self.status = Status.PAUSED
        elif all(p.complete(verify) for p in self.parts):
            self.completed_at = time.time()
            self.status = Status.COMPLETED
        else:
            more = f" (+{len(errors) - 1} more)" if len(errors) > 1 else ""
            self.error = (errors[0] if errors else "Unknown error") + more
            self.status = Status.FAILED

    def _process_part(self, client: PointClient, p: PartState, verify: bool):
        self.active_parts.add(p.index)
        attempts = 0

        def failed_attempt(exc: Exception):
            nonlocal attempts
            attempts += 1
            if attempts >= MAX_PART_ATTEMPTS:
                raise exc
            self._stop.wait(min(30, 2 ** attempts))

        try:
            if p.unknown:
                while not self._stop.is_set():
                    try:
                        same = client.check(self.remote_path, p.offset, p.offset + p.length) == \
                            hash_local(self.local_path, p.offset, p.offset + p.length)
                        break
                    except (PointError, OSError) as e:
                        failed_attempt(e)
                else:
                    return
                p.unknown = False
                if same:
                    p.done, p.verified = p.length, True
                    return
                p.done, p.verified = 0, False

            while not self._stop.is_set():
                if p.done < p.length:
                    try:
                        self._download_range(client, p)
                    except (PointError, OSError) as e:
                        if self._stop.is_set():
                            return
                        failed_attempt(e)
                        continue
                    if p.done < p.length:      # stopped mid-part
                        return
                if not verify or p.verified:
                    return
                try:
                    remote = client.check(self.remote_path, p.offset, p.offset + p.length)
                    local = hash_local(self.local_path, p.offset, p.offset + p.length)
                except (PointError, OSError) as e:
                    if self._stop.is_set():
                        return
                    failed_attempt(e)
                    continue
                if remote == local:
                    p.verified = True
                    return
                p.done, p.verified = 0, False
                failed_attempt(PointError("checksum mismatch persisted after several re-downloads"))
        finally:
            self.active_parts.discard(p.index)

    def _download_range(self, client: PointClient, p: PartState):
        start, end = p.offset + p.done, p.offset + p.length
        conn, resp = client.open_download(self.remote_path, start, end)
        with self._lock:
            self._conns.add(conn)
        try:
            if self._stop.is_set():
                return
            dec = client.crypto.stream_decryptor(_read_exact(resp, 16))
            with open(self.local_path, "r+b") as f:
                f.seek(start)
                remaining = end - start
                while remaining > 0:
                    chunk = resp.read(min(READ_BUF, remaining))
                    if not chunk:
                        raise PointError("Connection closed mid-transfer")
                    plain = dec.update(chunk)
                    f.write(plain)
                    n = len(plain)
                    remaining -= n
                    p.done += n
                    with self._lock:
                        self.bytes_received += n
                    if self._stop.is_set():
                        break
        except PointError:
            raise
        except OSError:
            if self._stop.is_set():
                return
            raise
        except Exception as e:      # IncompleteRead etc. — often caused by our own shutdown()
            if self._stop.is_set():
                return
            raise PointError(f"Connection error: {e}") from e
        finally:
            with self._lock:
                self._conns.discard(conn)
            conn.close()


# --------------------------------------------------------------------------- #
# Manager
# --------------------------------------------------------------------------- #
class EngineSettings:
    """Anything with these attributes works (the GUI passes its AppSettings)."""
    threads = 4
    max_active = 2
    verify = True
    auto_resume = True


class TransferManager:
    def __init__(self, state_path: str, client_factory: Callable[[str], PointClient], settings=None):
        self.state_path = state_path
        self.client_factory = client_factory
        self.settings = settings or EngineSettings()
        self.transfers: list[Transfer] = []
        self._pending_restart: set = set()
        self._pending_remove: dict = {}   # id -> delete_file
        self._last_save = 0.0
        self._last_sig = None

    # -- persistence -------------------------------------------------------- #
    def load(self):
        try:
            with open(self.state_path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            return
        for d in data.get("transfers", []):
            try:
                t = Transfer.from_dict(d)
            except (KeyError, TypeError):
                continue
            if t.status in (Status.RUNNING, Status.PAUSING, Status.QUEUED):
                t.status = Status.QUEUED if self.settings.auto_resume else Status.PAUSED
            self.transfers.append(t)

    def save(self):
        os.makedirs(os.path.dirname(self.state_path) or ".", exist_ok=True)
        tmp = self.state_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"version": 1, "transfers": [t.to_dict() for t in self.transfers]}, f)
        os.replace(tmp, self.state_path)
        self._last_save = time.monotonic()

    # -- lookup ------------------------------------------------------------- #
    def get(self, tid: str) -> Optional[Transfer]:
        return next((t for t in self.transfers if t.id == tid), None)

    def find(self, server_url: str, remote_path: str) -> Optional[Transfer]:
        return next((t for t in self.transfers
                     if t.server_url == server_url and t.remote_path == remote_path), None)

    # -- operations --------------------------------------------------------- #
    def add(self, remote: RemoteFile, server_url: str, folder: str,
            existing: str = "resume", start: bool = True) -> Transfer:
        """existing: what to do if the local file already exists — 'resume' (verify parts and
        keep matching ones), 'replace' (overwrite) or 'rename' (save as 'name (1).ext')."""
        local = os.path.join(folder, remote_basename(remote.path))
        unknown = False
        if os.path.exists(local):
            if existing == "rename":
                stem, ext = os.path.splitext(local)
                n = 1
                while os.path.exists(f"{stem} ({n}){ext}"):
                    n += 1
                local = f"{stem} ({n}){ext}"
            elif existing == "replace":
                os.remove(local)
            else:
                unknown = True
        parts = [PartState(i, o, l, unknown=unknown) for i, o, l in remote.parts]
        t = Transfer(server_url=server_url, remote_path=remote.path, size=remote.size,
                     local_path=local, parts=parts, file_index=remote.index,
                     status=Status.QUEUED if start else Status.PAUSED)
        if not parts:   # empty file
            open(local, "wb").close()
            t.status, t.completed_at = Status.COMPLETED, time.time()
        self.transfers.append(t)
        self.save()
        return t

    def start(self, t: Transfer):
        if t.status in (Status.PAUSED, Status.FAILED):
            t.status, t.error = Status.QUEUED, ""

    def pause(self, t: Transfer):
        self._pending_restart.discard(t.id)
        t.pause()

    def restart(self, t: Transfer):
        self._pending_restart.add(t.id)
        t.pause()

    def remove(self, t: Transfer, delete_file: bool = False):
        self._pending_restart.discard(t.id)
        self._pending_remove[t.id] = delete_file
        t.pause()

    def start_all(self):
        for t in self.transfers:
            self.start(t)

    def pause_all(self):
        for t in self.transfers:
            self.pause(t)

    # -- heartbeat: call a few times per second ----------------------------- #
    def tick(self):
        now = time.monotonic()

        for t in list(self.transfers):
            if t.is_active:
                continue
            if t.id in self._pending_remove:
                delete = self._pending_remove.pop(t.id)
                self.transfers.remove(t)
                if delete and os.path.exists(t.local_path):
                    try:
                        os.remove(t.local_path)
                    except OSError:
                        pass
            elif t.id in self._pending_restart:
                self._pending_restart.discard(t.id)
                try:
                    t.reset()
                    t.status = Status.QUEUED
                except OSError as e:
                    t.status, t.error = Status.FAILED, f"Cannot reset file: {e}"

        active = sum(1 for t in self.transfers if t.is_active)
        for t in self.transfers:
            if active >= max(1, int(self.settings.max_active)):
                break
            if t.status == Status.QUEUED and not t.is_active:
                try:
                    client = self.client_factory(t.server_url)
                except Exception as e:
                    t.status, t.error = Status.FAILED, str(e)
                    continue
                t.start(client, int(self.settings.threads), bool(self.settings.verify))
                active += 1

        for t in self.transfers:
            if t._last_t is None or not t.is_active:
                t._last_t, t._last_bytes = now, t.bytes_received
                if not t.is_active:
                    t.speed = 0.0
                continue
            dt = now - t._last_t
            if dt >= 0.5:
                inst = max(0, t.bytes_received - t._last_bytes) / dt
                t.speed = inst if t.speed == 0 else 0.6 * t.speed + 0.4 * inst
                t._last_t, t._last_bytes = now, t.bytes_received

        sig = tuple((t.id, t.status, t.done_bytes, sum(p.verified for p in t.parts)) for t in self.transfers)
        status_sig = tuple((t.id, t.status) for t in self.transfers)
        if sig != self._last_sig:
            status_changed = self._last_sig is None or \
                tuple((a, b) for a, b, *_ in self._last_sig) != status_sig
            if status_changed or now - self._last_save >= SAVE_INTERVAL:
                try:
                    self.save()
                    self._last_sig = sig
                except OSError:
                    pass

    def shutdown(self, timeout: float = 5.0):
        resume = {t.id for t in self.transfers
                  if t.is_active or t.status in (Status.QUEUED, Status.RUNNING)}
        for t in self.transfers:
            t.pause()
        deadline = time.monotonic() + timeout
        for t in self.transfers:
            t.wait(max(0.0, deadline - time.monotonic()))
        for t in self.transfers:
            if t.id in resume and t.status != Status.COMPLETED:
                t.status = Status.QUEUED
        self.save()
