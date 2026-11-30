"""A small asyncpg-compatible PostgreSQL driver, used ONLY by the test suite
when the real `asyncpg` package is not installed.

It speaks the PostgreSQL v3 wire protocol against a real server, so SQL
semantics (SKIP LOCKED, advisory locks, ON CONFLICT, arrays) are exercised
for real. It mirrors the subset of the asyncpg API the application uses:

    pool = await create_pool(dsn, min_size=, max_size=)
    async with pool.acquire() as conn:
        async with conn.transaction(): ...
        await conn.fetch / fetchrow / fetchval / execute(sql, *args)
    await pool.fetch / fetchrow / fetchval / execute(...)

Like asyncpg it checks Python argument types against the parameter types the
server infers, so code that would raise DataError under asyncpg fails here too.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import decimal
import hashlib
import struct
import uuid
from contextlib import asynccontextmanager
from urllib.parse import unquote, urlparse


class PostgresError(Exception):
    sqlstate = None

    def __init__(self, fields: dict):
        self.fields = fields
        self.sqlstate = fields.get("C")
        super().__init__(f"{fields.get('S', 'ERROR')}: {fields.get('M', '')} (SQLSTATE {self.sqlstate})")


class UniqueViolationError(PostgresError):
    pass


class DataError(Exception):
    pass


class InterfaceError(Exception):
    pass


class Record(dict):
    def __getitem__(self, key):
        if isinstance(key, int):
            return list(self.values())[key]
        return super().__getitem__(key)


# ---------------------------------------------------------------- encoding
TEXTLIKE = {25, 1043, 19, 18, 705, 0, 1042}
INTS = {20, 21, 23}
ARRAYS = {1009: 25, 1015: 1043, 2951: 2950, 1007: 23, 1016: 20, 1000: 16}


def _check(oid: int, v, idx: int):
    def bad(expected):
        raise DataError(f"invalid input for query argument ${idx}: {v!r} (expected {expected}, got {type(v).__name__})")

    if v is None:
        return
    if oid in TEXTLIKE and oid not in (0, 705):
        if not isinstance(v, str):
            bad("str")
    elif oid in INTS:
        if isinstance(v, bool) or not isinstance(v, int):
            bad("int")
    elif oid == 16:
        if not isinstance(v, bool):
            bad("bool")
    elif oid == 2950:
        if not isinstance(v, (uuid.UUID, str)):
            bad("uuid.UUID or str")
    elif oid in (1184, 1114):
        if not isinstance(v, dt.datetime):
            bad("datetime")
    elif oid == 17:
        if not isinstance(v, (bytes, bytearray, memoryview)):
            bad("bytes")
    elif oid in (700, 701):
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            bad("float")
    elif oid == 1700:
        if isinstance(v, bool) or not isinstance(v, (int, float, decimal.Decimal)):
            bad("Decimal")
    elif oid == 1186:
        if not isinstance(v, dt.timedelta):
            bad("timedelta")
    elif oid in (114, 3802):
        if not isinstance(v, str):
            bad("str (json)")
    elif oid in ARRAYS:
        if not isinstance(v, (list, tuple)):
            bad("list")
        for e in v:
            _check(ARRAYS[oid], e, idx)


def _enc_scalar(v) -> str:
    if isinstance(v, bool):
        return "t" if v else "f"
    if isinstance(v, (bytes, bytearray, memoryview)):
        return "\\x" + bytes(v).hex()
    if isinstance(v, dt.datetime):
        if v.tzinfo is None:
            v = v.replace(tzinfo=dt.timezone.utc)
        return v.isoformat()
    if isinstance(v, dt.timedelta):
        return f"{v.total_seconds()} seconds"
    return str(v)


def _enc(v):
    if v is None:
        return None
    if isinstance(v, (list, tuple)):
        parts = []
        for e in v:
            if e is None:
                parts.append("NULL")
            else:
                s = _enc_scalar(e).replace("\\", "\\\\").replace('"', '\\"')
                parts.append(f'"{s}"')
        return ("{" + ",".join(parts) + "}").encode()
    return _enc_scalar(v).encode()


def _parse_array(s: str):
    assert s[0] == "{" and s[-1] == "}"
    body, out, i = s[1:-1], [], 0
    if not body:
        return out
    while i < len(body):
        if body[i] == '"':
            i += 1
            buf = []
            while body[i] != '"':
                if body[i] == "\\":
                    i += 1
                buf.append(body[i])
                i += 1
            out.append("".join(buf))
            i += 1
        else:
            j = body.find(",", i)
            j = len(body) if j < 0 else j
            tok = body[i:j]
            out.append(None if tok == "NULL" else tok)
            i = j
        if i < len(body) and body[i] == ",":
            i += 1
    return out


def _dec(oid: int, raw: bytes | None):
    if raw is None:
        return None
    s = raw.decode()
    if oid == 16:
        return s == "t"
    if oid in INTS or oid == 26:
        return int(s)
    if oid in (700, 701):
        return float(s)
    if oid == 1700:
        return decimal.Decimal(s)
    if oid == 2950:
        return uuid.UUID(s)
    if oid in (1184, 1114):
        if s.endswith(("+00", "-00")) or (len(s) > 3 and s[-3] in "+-" and s[-2:].isdigit()):
            s = s + ":00"
        return dt.datetime.fromisoformat(s)
    if oid == 17:
        return bytes.fromhex(s[2:])
    if oid in ARRAYS:
        return [_dec(ARRAYS[oid], None if e is None else e.encode()) for e in _parse_array(s)]
    return s


# ---------------------------------------------------------------- protocol
class Connection:
    def __init__(self, reader, writer):
        self._r, self._w = reader, writer
        self._lock = asyncio.Lock()
        self._in_tx = False
        self._closed = False

    # -- low level
    def _send(self, kind: bytes, payload: bytes = b""):
        self._w.write(kind + struct.pack("!I", len(payload) + 4) + payload)

    async def _recv(self):
        head = await self._r.readexactly(5)
        kind, ln = head[:1], struct.unpack("!I", head[1:])[0]
        body = await self._r.readexactly(ln - 4) if ln > 4 else b""
        return kind, body

    @staticmethod
    def _err_fields(body: bytes) -> dict:
        fields = {}
        for part in body.split(b"\x00"):
            if part:
                fields[chr(part[0])] = part[1:].decode(errors="replace")
        return fields

    def _raise(self, fields):
        if fields.get("C") == "23505":
            raise UniqueViolationError(fields)
        raise PostgresError(fields)

    async def _until_ready(self, collect=None):
        err = None
        while True:
            kind, body = await self._recv()
            if kind == b"E":
                err = self._err_fields(body)
            elif kind == b"Z":
                self._in_tx = body in (b"T", b"E")
                if err:
                    self._raise(err)
                return
            elif kind in (b"N", b"S"):
                continue
            elif collect is not None:
                collect(kind, body)

    async def _startup(self, user, password, database):
        params = b""
        for k, v in (("user", user), ("database", database), ("TimeZone", "UTC"), ("client_encoding", "UTF8")):
            params += k.encode() + b"\x00" + v.encode() + b"\x00"
        payload = struct.pack("!I", 196608) + params + b"\x00"
        self._w.write(struct.pack("!I", len(payload) + 4) + payload)
        while True:
            kind, body = await self._recv()
            if kind == b"R":
                code = struct.unpack("!I", body[:4])[0]
                if code == 0:
                    continue
                if code == 3:
                    self._send(b"p", (password or "").encode() + b"\x00")
                elif code == 5:
                    salt = body[4:8]
                    inner = hashlib.md5(((password or "") + user).encode()).hexdigest().encode()
                    self._send(b"p", b"md5" + hashlib.md5(inner + salt).hexdigest().encode() + b"\x00")
                else:
                    raise InterfaceError(f"unsupported auth method {code} (use trust/password/md5 for tests)")
                await self._w.drain()
            elif kind == b"E":
                self._raise(self._err_fields(body))
            elif kind == b"Z":
                return

    # -- query paths
    async def _simple(self, sql: str) -> str:
        tag = []
        self._send(b"Q", sql.encode() + b"\x00")
        await self._w.drain()
        await self._until_ready(lambda k, b: tag.append(b[:-1].decode()) if k == b"C" else None)
        return tag[-1] if tag else ""

    async def _extended(self, sql: str, args):
        # 1) parse + describe to learn parameter / result types
        self._send(b"P", b"\x00" + sql.encode() + b"\x00" + struct.pack("!H", 0))
        self._send(b"D", b"S\x00")
        self._send(b"S")
        await self._w.drain()
        meta = {"params": [], "cols": []}

        def on_meta(kind, body):
            if kind == b"t":
                n = struct.unpack("!H", body[:2])[0]
                meta["params"] = list(struct.unpack(f"!{n}I", body[2:2 + 4 * n]))
            elif kind == b"T":
                n = struct.unpack("!H", body[:2])[0]
                pos, cols = 2, []
                for _ in range(n):
                    end = body.index(b"\x00", pos)
                    name = body[pos:end].decode()
                    pos = end + 1
                    _tbl, _col, oid, _sz, _mod, _fmt = struct.unpack("!IhIhih", body[pos:pos + 18])
                    pos += 18
                    cols.append((name, oid))
                meta["cols"] = cols

        await self._until_ready(on_meta)
        if len(meta["params"]) != len(args):
            raise InterfaceError(f"the server expects {len(meta['params'])} arguments for this query, {len(args)} were passed")
        for i, (oid, v) in enumerate(zip(meta["params"], args), 1):
            _check(oid, v, i)

        # 2) bind + execute
        bind = b"\x00\x00" + struct.pack("!H", 0) + struct.pack("!H", len(args))
        for v in args:
            e = _enc(v)
            bind += struct.pack("!i", -1) if e is None else struct.pack("!i", len(e)) + e
        bind += struct.pack("!H", 0)
        self._send(b"B", bind)
        self._send(b"E", b"\x00" + struct.pack("!I", 0))
        self._send(b"S")
        await self._w.drain()
        rows, tag = [], []
        cols = meta["cols"]

        def on_data(kind, body):
            if kind == b"D":
                n = struct.unpack("!H", body[:2])[0]
                pos, vals = 2, []
                for _ in range(n):
                    ln = struct.unpack("!i", body[pos:pos + 4])[0]
                    pos += 4
                    if ln < 0:
                        vals.append(None)
                    else:
                        vals.append(body[pos:pos + ln])
                        pos += ln
                rows.append(Record((c[0], _dec(c[1], v)) for c, v in zip(cols, vals)))
            elif kind == b"C":
                tag.append(body[:-1].decode())

        await self._until_ready(on_data)
        return rows, (tag[-1] if tag else "")

    # -- public API (asyncpg subset)
    async def execute(self, sql: str, *args) -> str:
        async with self._lock:
            if not args:
                return await self._simple(sql)
            _rows, tag = await self._extended(sql, args)
            return tag

    async def fetch(self, sql: str, *args):
        async with self._lock:
            rows, _ = await self._extended(sql, args)
            return rows

    async def fetchrow(self, sql: str, *args):
        rows = await self.fetch(sql, *args)
        return rows[0] if rows else None

    async def fetchval(self, sql: str, *args, column: int = 0):
        row = await self.fetchrow(sql, *args)
        return None if row is None else row[column]

    def is_in_transaction(self) -> bool:
        return self._in_tx

    @asynccontextmanager
    async def transaction(self):
        await self.execute("BEGIN")
        try:
            yield
        except BaseException:
            await self.execute("ROLLBACK")
            raise
        else:
            await self.execute("COMMIT")

    async def close(self):
        if not self._closed:
            self._closed = True
            try:
                self._send(b"X")
                await self._w.drain()
            except Exception:
                pass
            self._w.close()

    def is_closed(self):
        return self._closed


def _parse_dsn(dsn: str):
    u = urlparse(dsn.replace("postgresql+asyncpg://", "postgresql://"))
    return dict(host=u.hostname or "127.0.0.1", port=u.port or 5432, user=unquote(u.username or "postgres"),
                password=unquote(u.password or ""), database=(u.path or "/postgres").lstrip("/") or "postgres")


async def connect(dsn: str) -> Connection:
    p = _parse_dsn(dsn)
    reader, writer = await asyncio.open_connection(p["host"], p["port"])
    conn = Connection(reader, writer)
    await conn._startup(p["user"], p["password"], p["database"])
    return conn


class Pool:
    def __init__(self, dsn, min_size, max_size):
        self._dsn, self._min, self._max = dsn, min_size, max_size
        self._idle: asyncio.Queue = asyncio.Queue()
        self._all: list[Connection] = []
        self._sem = asyncio.Semaphore(max_size)

    async def _init(self):
        for _ in range(self._min):
            c = await connect(self._dsn)
            self._all.append(c)
            self._idle.put_nowait(c)
        return self

    def __await__(self):
        return self._init().__await__()

    @asynccontextmanager
    async def acquire(self):
        await self._sem.acquire()
        try:
            try:
                conn = self._idle.get_nowait()
            except asyncio.QueueEmpty:
                conn = await connect(self._dsn)
                self._all.append(conn)
            try:
                yield conn
            finally:
                if conn.is_in_transaction():
                    await conn.execute("ROLLBACK")
                self._idle.put_nowait(conn)
        finally:
            self._sem.release()

    async def execute(self, sql, *args):
        async with self.acquire() as c:
            return await c.execute(sql, *args)

    async def fetch(self, sql, *args):
        async with self.acquire() as c:
            return await c.fetch(sql, *args)

    async def fetchrow(self, sql, *args):
        async with self.acquire() as c:
            return await c.fetchrow(sql, *args)

    async def fetchval(self, sql, *args, column: int = 0):
        async with self.acquire() as c:
            return await c.fetchval(sql, *args, column=column)

    async def close(self):
        for c in self._all:
            await c.close()


def create_pool(dsn: str, *, min_size: int = 1, max_size: int = 10, **_kw) -> Pool:
    return Pool(dsn, min_size, max_size)
