"""ClickHouse, over its HTTP interface. Standard library only.

Checked on ClickHouse 25.8:

* **One statement.** The HTTP interface refuses multi-statements.
* **Read only.** A reading session sends ``readonly=2``: the server refuses
  every write and schema change (code 164) and any attempt to change
  ``readonly`` itself, also from a ``SETTINGS`` clause, while still accepting
  the limits below. When the user's own profile is ``readonly = 1`` the server
  refuses every setting, ``readonly`` included, so the session first asks the
  server what ``readonly`` is and sends no settings when it is 1. The server
  then enforces read-only by itself, but the plugin can set no time limit:
  such a statement keeps running on the server after the plugin stopped
  waiting. The session warns about a ``readonly = 1`` user that has no
  ``max_execution_time`` of its own; ``readonly = 2`` avoids the problem.
* **Bounded.** Rows are read line by line (``JSONCompactEachRowWithNamesAndTypes``)
  as the caller asks for them; closing the response drops the rest.
  ``max_result_rows`` with ``result_overflow_mode=break`` also stops the server.
* **Timeout.** ``max_execution_time``; the server answers with code 159.
* **No redirects.** urllib would replay the credential headers to wherever a
  redirect points, including another host.

The user and password travel in ``X-ClickHouse-User`` / ``X-ClickHouse-Key``
headers, never in the URL.
"""
from __future__ import annotations

import json
import re
import ssl
import urllib.error
import urllib.parse
import urllib.request
from decimal import Decimal
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple

from .base import CONNECT_TIMEOUT, DatabaseError, Driver, Result, Session, Target

_FORMAT = "JSONCompactEachRowWithNamesAndTypes"
_MAX_LINE = 16 * 1024 * 1024
_CODE_RE = re.compile(r"Code:\s*(\d+)")
_EXCEPTION_RE = re.compile(r"Code:\s*\d+\.\s*DB::Exception")
_VERSION_RE = re.compile(r"\s*\(version [^()]*(\([^()]*\))?\)\s*$")
_AUTH_CODES = (516, 192, 193, 194, 497)
_TIMEOUT_CODES = (159, 160, 209)

_TABLES = """
select database, name, engine, total_rows, comment from system.tables
where database = if({db:String} = '', currentDatabase(), {db:String}) and not is_temporary
  and ({q:String} = '' or positionCaseInsensitive(name, {q:String}) > 0)
order by database, name
"""
_COLUMNS = """
select table, name, type, is_in_primary_key, is_in_sorting_key, comment from system.columns
where database = if({db:String} = '', currentDatabase(), {db:String}) and has({names:Array(String)}, table)
order by table, position
"""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401
        raise urllib.error.HTTPError(
            req.full_url, code,
            f"the server redirected to {newurl}; set host and port to the final address "
            "(redirects are not followed so the credential cannot leak)", headers, fp)


def _opener(target: Target):
    if target.tls == "verify":
        context = ssl.create_default_context(cafile=target.ca_file) if target.ca_file \
            else ssl.create_default_context()
    else:
        context = ssl.create_default_context()
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
    return urllib.request.build_opener(_NoRedirect(), urllib.request.HTTPSHandler(context=context))


def _array(values: Sequence[str]) -> str:
    """A ClickHouse Array(String) literal for a query parameter."""
    return "[" + ",".join("'" + v.replace("\\", "\\\\").replace("'", "\\'") + "'" for v in values) + "]"


class ClickHouseSession(Session):
    def __init__(self, target: Target, read_only: bool):
        self.target, self.read_only = target, read_only
        scheme = "http" if target.tls == "off" else "https"
        host = f"[{target.host}]" if ":" in target.host and not target.host.startswith("[") else target.host
        self._url = f"{scheme}://{host}:{target.port}/"
        self._opener = _opener(target)
        self._open: List[Any] = []
        self._settings: Dict[str, str] = {}
        self.warnings: List[str] = []
        columns, it = self.rows("select version(), (select value from system.settings where name = 'readonly'), "
                                "(select value from system.settings where name = 'max_execution_time')")
        row = next(iter(it), None) or ["", "0", "0"]
        self.version = f"ClickHouse {row[0]}"
        self.server_readonly = str(row[1])
        if self.server_readonly != "1":
            self._settings = {"max_execution_time": str(int(target.timeout))}
            if read_only and self.server_readonly == "0":
                self._settings["readonly"] = "2"
        elif str(row[2]) in ("0", ""):
            # readonly = 1 refuses every setting, so the plugin can set no limit, and nothing stops a long
            # statement on the server after the plugin has given up waiting for it.
            self.warnings.append(
                f"the ClickHouse user {target.user} has readonly = 1 and no max_execution_time, so the plugin "
                "cannot limit how long its statements run on the server. Create the user with "
                "`SETTINGS readonly = 2` (still cannot write; the plugin then sets the limits), or add "
                "max_execution_time to the user's settings.")

    # ------------------------------------------------------------------ internal
    def _error(self, status: int, body: str, header_code: str = "") -> DatabaseError:
        text = " ".join(body.split())
        start = text.find("Code:")  # an error may arrive wrapped in the result format: [] [] ["Code: …"]
        if start > 0:
            text = text[start:].rstrip(' "]').replace('\\"', '"').replace("\\'", "'")
        text = self.target.redact(_VERSION_RE.sub("", text))[:600]
        match = _CODE_RE.search(text)
        code = int(header_code) if header_code.isdigit() else int(match.group(1)) if match else 0
        if code in _TIMEOUT_CODES:
            return DatabaseError(f"the statement ran longer than {self.target.timeout}s and was stopped: narrow it "
                                 "(a smaller date range, fewer joins) or aggregate less", "timeout")
        if code == 164:
            return DatabaseError(f"the database refused the change: this is a read-only session ({text})",
                                 "read_only")
        if code in _AUTH_CODES[:4] or status in (401, 403) and code != 497:
            return DatabaseError(f"ClickHouse refused the login of {self.target.user}: {text}", "auth")
        return DatabaseError(text or f"ClickHouse answered HTTP {status}", "query")

    def _send(self, sql: str, params: Optional[Dict[str, str]], settings: Dict[str, str]):
        query: Dict[str, str] = dict(settings)
        if self.target.database:
            query["database"] = self.target.database
        for name, value in (params or {}).items():
            query[f"param_{name}"] = value
        request = urllib.request.Request(
            self._url + ("?" + urllib.parse.urlencode(query) if query else ""), data=sql.encode("utf-8"),
            method="POST", headers={"X-ClickHouse-User": self.target.user, "X-ClickHouse-Key": self.target.password,
                                    "Content-Type": "text/plain; charset=utf-8", "User-Agent": "hermes-sql"})
        try:
            return self._opener.open(request, timeout=max(CONNECT_TIMEOUT, self.target.timeout + 15))
        except urllib.error.HTTPError as exc:
            body = exc.read(65536).decode("utf-8", "replace") if exc.fp is not None else str(exc.reason)
            raise self._error(exc.code, body or str(exc.reason),
                              str(exc.headers.get("X-ClickHouse-Exception-Code") or "")) from None
        except ssl.SSLError as exc:
            raise DatabaseError(f"TLS problem: {exc}. The connection's tls setting is {self.target.tls!r}.",
                                "tls") from None
        except (urllib.error.URLError, OSError) as exc:
            reason = getattr(exc, "reason", exc)
            if isinstance(reason, ssl.SSLError) or "SSL" in str(reason) or "CERTIFICATE" in str(reason):
                raise DatabaseError(f"TLS problem: {reason}. The connection's tls setting is "
                                    f"{self.target.tls!r}.", "tls") from None
            if isinstance(reason, TimeoutError) or "timed out" in str(reason):
                raise DatabaseError(f"no answer from ClickHouse at {self.target.host}:{self.target.port} in time",
                                    "timeout") from None
            raise DatabaseError(f"could not reach ClickHouse at {self.target.host}:{self.target.port}: {reason}",
                                "connect") from None

    def _line(self, response: Any) -> Optional[list]:
        raw = response.readline(_MAX_LINE)
        if not raw:
            return None
        try:
            value = json.loads(raw, parse_float=Decimal)
        except ValueError:
            value = None
        if not isinstance(value, list):  # an error that arrived after the answer had started
            rest = raw.decode("utf-8", "replace") + response.read(4096).decode("utf-8", "replace")
            raise self._error(200, rest)
        return value

    # ------------------------------------------------------------------ interface
    def rows(self, sql: str, params: Any = None, limit: Optional[int] = None
             ) -> Tuple[List[Dict[str, str]], Iterator[Sequence[Any]]]:
        settings = dict(self._settings)
        if limit is not None and settings:
            settings.update(max_result_rows=str(limit), result_overflow_mode="break")
        response = self._send(f"{sql}\nFORMAT {_FORMAT}", params, settings)
        self._open.append(response)
        try:
            names = self._line(response) or []
            types = self._line(response) or []
        except (OSError, DatabaseError):
            response.close()
            raise
        columns = [{"name": str(n), "type": str(t)} for n, t in zip(names, types)]

        def read() -> Optional[list]:
            try:
                return self._line(response)
            except OSError as exc:
                raise DatabaseError(f"the connection to ClickHouse broke while reading: {exc}", "connect") from None

        def more() -> Iterator[Sequence[Any]]:
            # A statement that fails after the answer has started ends the stream with one more line,
            # ["Code: N. DB::Exception: …"]. It is told from a row by its shape, and, for a result that
            # itself has one text column, by being the last line.
            try:
                row = read()
                while row is not None:
                    following = read()
                    if len(row) == 1 and isinstance(row[0], str) and _EXCEPTION_RE.match(row[0]) \
                            and (len(columns) != 1 or following is None):
                        raise self._error(200, row[0])
                    yield row
                    row = following
            finally:
                response.close()

        return columns, more()

    def fetch(self, sql: str, limit: int, params: Any = None):
        columns, it = self.rows(sql, params, limit=limit + 1)
        out: List[List[Any]] = []
        truncated = False
        try:
            for row in it:
                if len(out) >= limit:
                    truncated = True
                    break
                out.append(list(row))
        finally:
            it.close()
        return Result(columns, out, truncated)

    def execute(self, sql: str) -> Optional[int]:
        if self.read_only:
            raise DatabaseError("this is a read-only session", "read_only")
        response = self._send(sql, None, dict(self._settings))
        try:
            response.read(65536)
            summary = json.loads(response.headers.get("X-ClickHouse-Summary") or "{}")
            return int(summary["written_rows"]) if "written_rows" in summary else None
        except (ValueError, TypeError, OSError):
            return None
        finally:
            response.close()

    def run(self, sql: str, limit: int) -> Result:
        """The SQL as it is: one statement (the HTTP interface takes no more), no ``readonly``."""
        if self.read_only:
            raise DatabaseError("this is a read-only session", "read_only")
        settings = dict(self._settings)
        if settings:  # a readonly = 1 user accepts no setting; it cannot write either
            settings["default_format"] = _FORMAT
        response = self._send(sql, None, settings)
        try:
            names = self._line(response)
            if names is None:  # no result: a statement that changes something
                try:
                    summary = json.loads(response.headers.get("X-ClickHouse-Summary") or "{}")
                    changed = int(summary["written_rows"]) if "written_rows" in summary else None
                except (ValueError, TypeError):
                    changed = None
                return Result([], [], False, changed)
            types = self._line(response) or []
            columns = [{"name": str(n), "type": str(t)} for n, t in zip(names, types)]
            rows: List[List[Any]] = []
            truncated = False
            while True:
                row = self._line(response)
                if row is None:
                    break
                if len(row) == 1 and isinstance(row[0], str) and _EXCEPTION_RE.match(row[0]) and len(columns) != 1:
                    raise self._error(200, row[0])
                if len(rows) >= limit:
                    truncated = True
                    break
                rows.append(list(row))
            return Result(columns, rows, truncated, None)
        except OSError as exc:
            raise DatabaseError(f"the connection to ClickHouse broke while reading: {exc}", "connect") from None
        finally:
            response.close()

    def tables(self, contains: str = "") -> List[Dict[str, Any]]:
        columns, it = self.rows(_TABLES, {"db": self.target.database, "q": contains})
        out = []
        for db, name, engine, total, comment in it:
            kind = "view" if engine in ("View", "MaterializedView", "LiveView", "WindowView") else "table"
            item = {"schema": db, "name": name, "kind": kind, "engine": engine,
                    "rows": int(total) if total is not None else None}
            if comment:
                item["comment"] = comment
            out.append(item)
        return out

    def columns(self, tables: List[Dict[str, Any]]) -> None:
        if not tables:
            return
        by_name = {t["name"]: t for t in tables}
        for t in tables:
            t["columns"] = []
        _, it = self.rows(_COLUMNS, {"db": self.target.database, "names": _array(list(by_name))})
        for table, name, ctype, in_pk, in_sort, comment in it:
            col: Dict[str, Any] = {"name": name, "type": ctype}
            if in_pk:
                col["primary_key"] = True
            if in_sort:
                col["sorting_key"] = True
            if comment:
                col["comment"] = comment
            by_name[table]["columns"].append(col)

    def close(self) -> None:
        for response in self._open:
            try:
                response.close()
            except Exception:
                pass
        self._open = []


class ClickHouseDriver(Driver):
    engine = "clickhouse"

    def open(self, target: Target, *, read_only: bool = True) -> Session:
        return ClickHouseSession(target, read_only)


DRIVER = ClickHouseDriver()
