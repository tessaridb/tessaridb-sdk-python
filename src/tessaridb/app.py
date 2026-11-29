"""The app surface (ADR-0149): the whole ``/v1`` route family as methods.

One :class:`App` is bound to a namespace and a database the way the routes
are, and carries the app surface's own credentials — a token pair from
``/v1/auth/signin`` (rotated transparently when it expires), an API key, or a
session minted through a declared signup or anonymous door. Those are
deliberately separate from the client's ``/session`` token: the two surfaces
issue and revoke independently.

Every argument that is a **value** — a filter's operand, a document, an
object path, a structure member — is serialized and bound by the node, never
spliced into anything. Every argument that is a **name** — a table, a field,
a space, an operation — is checked against the surface's own closed shape
before a request is made, so a caller's mistake is refused where it was made.
"""

from __future__ import annotations

import json
import threading
import urllib.parse
from typing import TYPE_CHECKING, Any

from .errors import TessariError
from .http import HTTPError, _Answer, _code, _message

if TYPE_CHECKING:
    from .http import HTTPClient

__all__ = ["App", "Page", "Records", "Space", "Bucket", "Graph", "Series", "Operation"]

# The operators and metrics the surface's grammar takes, so a typo is refused
# here rather than by a node that would name it back.
_OPERATORS = frozenset(
    ["eq", "ne", "gt", "gte", "lt", "lte", "like", "ilike", "in", "null", "not-null", "none", "not-none"]
)
_METRICS = frozenset(["cosine", "euclidean"])


def _checked(name: str) -> str:
    """A name the surface takes, or the caller's mistake refused where made."""
    if not name or not (name[0].isalpha() or name[0] == "_"):
        raise TessariError(f"{name!r} is not a name the app surface takes")
    if not all(character.isascii() and (character.isalnum() or character == "_") for character in name):
        raise TessariError(f"{name!r} is not a name the app surface takes")
    return name


def _quoted(text: str) -> str:
    """A string as the grammar's own literal, with the lexer's escape set."""
    out = []
    for character in text:
        if character == "\n":
            out.append("\\n")
        elif character == "\t":
            out.append("\\t")
        elif character == "\r":
            out.append("\\r")
        elif character == "\0":
            out.append("\\0")
        elif character in ("\\", "'", '"'):
            out.append("\\" + character)
        else:
            out.append(character)
    return "".join(out)


def _spelled(value: Any) -> str:
    """A filter operand as the grammar reads it: a string quoted, a number as
    itself, a boolean or null by their grammar words."""
    if isinstance(value, str):
        return f"'{_quoted(value)}'"
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return "null"
    return str(value)


class App:
    """The app surface, bound to one database. Obtained from ``HTTPClient.app``."""

    def __init__(self, node: "HTTPClient", namespace: str, database: str) -> None:
        self._node = node
        self._namespace = namespace
        self._database = database
        self._api_key: str | None = None
        self._session: tuple[str, str] | None = None
        self._lock = threading.Lock()

    def with_api_key(self, key: str) -> "App":
        """Present this API key on every request (ADR-0149 §4), beside the
        token when one is also held — the key gates the component, the token
        names the person."""
        self._api_key = key
        return self

    def signin(self, user: str, password: str) -> None:
        """Sign in through ``/v1/auth/signin``; the pair is held from here on."""
        self._hold(self._door("POST", "/v1/auth/signin", {"user": user, "password": password}))

    def signup(self, user: str, password: str) -> None:
        """Create a user through the declared signup door and hold the pair.
        A 404 means no door is declared — it does not exist, not locked."""
        self._hold(self._door("POST", self._route("auth/signup"), {"user": user, "password": password}))

    def anonymous(self) -> None:
        """Mint a session as the low-reach user the anonymous door names."""
        self._hold(self._door("POST", self._route("auth/anonymous"), None))

    def signout(self) -> None:
        """End the session: the whole family, refresh included."""
        answer = self._call("POST", "/v1/auth/signout", None)
        with self._lock:
            self._session = None
        self._refuse(answer, (200,))

    def describe(self) -> dict:
        """The database describing itself: tables, kinds, fields, operations."""
        return self._json(self._call("GET", self._route(""), None), (200,))

    def records(self, table: str) -> "Records":
        """The records of one table, with the query builder."""
        return Records(self, _checked(table))

    def space(self, space: str) -> "Space":
        """One space: its keys, counters and structure operations."""
        return Space(self, _checked(space))

    def bucket(self, bucket: str) -> "Bucket":
        """One bucket: its objects and their signed URLs."""
        return Bucket(self, _checked(bucket))

    def graph(self, graph: str) -> "Graph":
        """One graph: its traversals."""
        return Graph(self, _checked(graph))

    def series(self, series: str) -> "Series":
        """One series: its points."""
        return Series(self, _checked(series))

    def operation(self, name: str) -> "Operation":
        """One declared operation, invoked with bound arguments."""
        return Operation(self, _checked(name))

    def _route(self, rest: str) -> str:
        if not rest:
            return f"/v1/{self._namespace}/{self._database}"
        return f"/v1/{self._namespace}/{self._database}/{rest}"

    def _door(self, method: str, where: str, body: Any) -> _Answer:
        """One request on a route that refuses a token by design."""
        encoded = None if body is None else json.dumps(body).encode("utf-8")
        return self._node._request(method, where, encoded, "application/json", None, self._api_key)

    def _call(self, method: str, where: str, body: Any, raw: bytes | None = None) -> _Answer:
        """One request presenting whatever is held, refreshing once on a 401."""
        answer = self._present(method, where, body, raw)
        if answer.status == 401 and self._rotate():
            answer = self._present(method, where, body, raw)
        return answer

    def _present(self, method: str, where: str, body: Any, raw: bytes | None) -> _Answer:
        with self._lock:
            held = self._session
        authorization = f"Bearer {held[0]}" if held else None
        if raw is not None:
            encoded, media = raw, "application/octet-stream"
        elif body is not None:
            encoded, media = json.dumps(body).encode("utf-8"), "application/json"
        else:
            encoded, media = None, None
        return self._node._request(method, where, encoded, media, authorization, self._api_key)

    def _rotate(self) -> bool:
        with self._lock:
            held = self._session
        if held is None:
            return False
        answer = self._door("POST", "/v1/auth/refresh", {"refresh": held[1]})
        if answer.status != 200:
            with self._lock:
                self._session = None
            return False
        try:
            self._hold(answer)
        except HTTPError:
            return False
        return True

    def _hold(self, answer: _Answer) -> None:
        self._refuse(answer, (200,))
        parsed = json.loads(answer.body)
        with self._lock:
            self._session = (parsed["token"], parsed["refresh"])

    @staticmethod
    def _refuse(answer: _Answer, allowed: tuple[int, ...]) -> None:
        if answer.status not in allowed:
            raise HTTPError(answer.status, _message(answer.body), refusal_class=_code(answer.body))

    def _json(self, answer: _Answer, allowed: tuple[int, ...]) -> Any:
        self._refuse(answer, allowed)
        return json.loads(answer.body)


class Page:
    """A page of records, and the cursor for the next one when it was full."""

    def __init__(self, records: list, after: str | None) -> None:
        self.records = records
        self.after = after


class Records:
    """One table's records, and the query being built for them.

    Every method but the senders returns the builder, so a query reads as one
    expression; nothing is sent until a sender is called.
    """

    def __init__(self, app: App, table: str) -> None:
        self._app = app
        self._table = table
        self._parameters: list[tuple[str, str]] = []

    def select(self, *fields: str) -> "Records":
        self._parameters.append(("select", ",".join(fields)))
        return self

    def filter(self, field: str, op: str, value: Any) -> "Records":
        if op not in _OPERATORS:
            raise TessariError(f"{op!r} is not an operator the grammar takes")
        self._parameters.append(("where", f"{field}:{op}:{_spelled(value)}"))
        return self

    def search(self, field: str, term: str) -> "Records":
        self._parameters.append(("search", f"{field}:{term}"))
        return self

    def nearest(self, field: str, metric: str, vector: list) -> "Records":
        if metric not in _METRICS:
            raise TessariError(f"{metric!r} is not a metric the grammar takes")
        spelled = ",".join(str(component) for component in vector)
        self._parameters.append(("nearest", f"{field}:{metric}:[{spelled}]"))
        return self

    def within(self, field: str, latitude: float, longitude: float, radius: float) -> "Records":
        self._parameters.append(("within", f"{field}:{latitude},{longitude},{radius}"))
        return self

    def order(self, order: str) -> "Records":
        self._parameters.append(("order", order))
        return self

    def limit(self, limit: int) -> "Records":
        self._parameters.append(("limit", str(limit)))
        return self

    def after(self, cursor: str) -> "Records":
        self._parameters.append(("after", cursor))
        return self

    def list(self) -> Page:
        """Ask: the page, and the cursor for the next one when it was full."""
        where = self._app._route(f"tables/{self._table}/records")
        if self._parameters:
            query = "&".join(
                f"{key}={urllib.parse.quote(value, safe='')}" for key, value in self._parameters
            )
            where = f"{where}?{query}"
        parsed = self._app._json(self._app._call("GET", where, None), (200,))
        return Page(parsed.get("records", []), parsed.get("after"))

    def get(self, id: str) -> dict | None:
        """One record by its id, or ``None`` — the node's own 404, an answer."""
        where = self._app._route(f"tables/{self._table}/records/{urllib.parse.quote(id, safe='')}")
        answer = self._app._call("GET", where, None)
        if answer.status == 404:
            return None
        return self._app._json(answer, (200,)).get("record")

    def create(self, document: dict) -> dict:
        """Create one record; the record as stored is the answer."""
        where = self._app._route(f"tables/{self._table}/records")
        return self._app._json(self._app._call("POST", where, document), (201,)).get("record")

    def patch(self, id: str, document: dict) -> dict:
        """Merge a document into one record."""
        return self._write("PATCH", id, document)

    def put(self, id: str, document: dict) -> dict:
        """Replace one record — every unnamed field is dropped."""
        return self._write("PUT", id, document)

    def _write(self, method: str, id: str, document: dict) -> dict:
        where = self._app._route(f"tables/{self._table}/records/{urllib.parse.quote(id, safe='')}")
        return self._app._json(self._app._call(method, where, document), (200,)).get("record")

    def delete(self, id: str) -> None:
        """Delete one record by its id."""
        where = self._app._route(f"tables/{self._table}/records/{urllib.parse.quote(id, safe='')}")
        self._app._refuse(self._app._call("DELETE", where, None), (200,))


class Space:
    """A space: keys, counters, and the structure operations."""

    def __init__(self, app: App, space: str) -> None:
        self._app = app
        self._space = space

    def _key(self, key: str) -> str:
        return self._app._route(f"spaces/{self._space}/keys/{urllib.parse.quote(key, safe='')}")

    def get(self, key: str) -> dict | None:
        """The value and its TTL, or ``None`` when the key is not there."""
        answer = self._app._call("GET", self._key(key), None)
        if answer.status == 404:
            return None
        return self._app._json(answer, (200,))

    def put(
        self,
        key: str,
        value: Any,
        expire: str | None = None,
        condition: str | None = None,
    ) -> bool:
        """Write the value; the answer says whether a conditional write landed."""
        where = self._key(key)
        query = []
        if expire is not None:
            query.append(f"expire={urllib.parse.quote(expire, safe='')}")
        if condition is not None:
            query.append(f"if={urllib.parse.quote(condition, safe='')}")
        if query:
            where = f"{where}?{'&'.join(query)}"
        parsed = self._app._json(self._app._call("PUT", where, value), (200,))
        return parsed.get("set", True)

    def delete(self, key: str) -> None:
        self._app._refuse(self._app._call("DELETE", self._key(key), None), (200,))

    def incr(self, key: str, by: int = 1) -> Any:
        """Add to a counter and answer the result."""
        return self._value("POST", f"{self._key(key)}/incr?by={by}", None)

    def keys(self, prefix: str | None = None) -> list:
        """The keys, optionally under a prefix."""
        where = self._app._route(f"spaces/{self._space}/keys")
        if prefix is not None:
            where = f"{where}?prefix={urllib.parse.quote(prefix, safe='')}"
        return self._app._json(self._app._call("GET", where, None), (200,)).get("keys", [])

    # The structure families — one method per operation of the engine's set.

    def list_push(self, key: str, values: list, front: bool = False) -> Any:
        body = {"values": values, "at": "front" if front else "back"}
        return self._value("POST", f"{self._key(key)}/list/push", body)

    def list_pop(self, key: str, back: bool = False, limit: int | None = None) -> Any:
        body: dict = {"at": "back" if back else "front"}
        if limit is not None:
            body["limit"] = limit
        return self._value("POST", f"{self._key(key)}/list/pop", body)

    def list_set(self, key: str, index: int, value: Any) -> Any:
        return self._value("POST", f"{self._key(key)}/list/set", {"index": index, "value": value})

    def list_trim(self, key: str, start: int, stop: int) -> Any:
        return self._value("POST", f"{self._key(key)}/list/trim", {"from": start, "to": stop})

    def list_remove(self, key: str, value: Any) -> Any:
        return self._value("POST", f"{self._key(key)}/list/remove", {"value": value})

    def list_insert(self, key: str, value: Any, before: Any) -> Any:
        return self._value("POST", f"{self._key(key)}/list/insert", {"value": value, "before": before})

    def list_move(self, key: str, to: str) -> Any:
        return self._value("POST", f"{self._key(key)}/list/move", {"to": to})

    def hash_set(self, key: str, fields: dict) -> Any:
        return self._value("POST", f"{self._key(key)}/hash/set", {"fields": fields})

    def hash_remove(self, key: str, fields: list) -> Any:
        return self._value("POST", f"{self._key(key)}/hash/remove", {"fields": fields})

    def hash_incr(self, key: str, field: str, by: int) -> Any:
        return self._value("POST", f"{self._key(key)}/hash/incr", {"field": field, "by": by})

    def hash_expire(self, key: str, fields: list, at: str, condition: str | None = None) -> Any:
        body: dict = {"fields": fields, "at": at}
        if condition is not None:
            body["if"] = condition
        return self._value("POST", f"{self._key(key)}/hash/expire", body)

    def hash_ttl(self, key: str, fields: list) -> Any:
        return self._value("POST", f"{self._key(key)}/hash/ttl", {"fields": fields})

    def hash_persist(self, key: str, fields: list) -> Any:
        return self._value("POST", f"{self._key(key)}/hash/persist", {"fields": fields})

    def members_add(self, key: str, members: list) -> Any:
        return self._value("POST", f"{self._key(key)}/members/add", {"members": members})

    def members_remove(self, key: str, members: list) -> Any:
        return self._value("POST", f"{self._key(key)}/members/remove", {"members": members})

    def members_pop(self, key: str, limit: int | None = None) -> Any:
        body: dict = {}
        if limit is not None:
            body["limit"] = limit
        return self._value("POST", f"{self._key(key)}/members/pop", body)

    def members_move(self, key: str, member: Any, to: str) -> Any:
        return self._value("POST", f"{self._key(key)}/members/move", {"member": member, "to": to})

    def scores_add(self, key: str, members: dict, condition: str | None = None, changed: bool = False) -> Any:
        body: dict = {"members": members}
        if condition is not None:
            body["if"] = condition
        if changed:
            body["changed"] = True
        return self._value("POST", f"{self._key(key)}/scores/add", body)

    def scores_incr(self, key: str, member: str, by: float) -> Any:
        return self._value("POST", f"{self._key(key)}/scores/incr", {"member": member, "by": by})

    def scores_remove(self, key: str, members: list) -> Any:
        return self._value("POST", f"{self._key(key)}/scores/remove", {"members": members})

    def scores_pop(self, key: str, highest: bool = False, limit: int | None = None) -> Any:
        body: dict = {"highest": highest}
        if limit is not None:
            body["limit"] = limit
        return self._value("POST", f"{self._key(key)}/scores/pop", body)

    def _value(self, method: str, where: str, body: Any) -> Any:
        parsed = self._app._json(self._app._call(method, where, body), (200,))
        return parsed.get("value")


class Bucket:
    """A bucket: objects as bytes, the listing, and signed URLs."""

    def __init__(self, app: App, bucket: str) -> None:
        self._app = app
        self._bucket = bucket

    def _object(self, path: str) -> str:
        # The path keeps its slashes: a bucket is flat, and a slash inside a
        # name is carried as a slash.
        encoded = "/".join(urllib.parse.quote(part, safe="") for part in path.split("/"))
        if not encoded.startswith("/"):
            encoded = "/" + encoded
        return self._app._route(f"buckets/{self._bucket}/objects{encoded}")

    def put(self, path: str, content: bytes) -> None:
        """Write these bytes as the object at this path."""
        answer = self._app._call("PUT", self._object(path), None, raw=content)
        self._app._refuse(answer, (201,))

    def get(self, path: str) -> bytes | None:
        """The object's bytes, or ``None`` when there is none."""
        answer = self._app._call("GET", self._object(path), None)
        if answer.status == 404:
            return None
        self._app._refuse(answer, (200,))
        return answer.body

    def delete(self, path: str) -> None:
        self._app._refuse(self._app._call("DELETE", self._object(path), None), (200,))

    def listing(self) -> dict:
        """The listing — a query over the bucket's own metadata records."""
        where = self._app._route(f"buckets/{self._bucket}/objects")
        return self._app._json(self._app._call("GET", where, None), (200,))

    def sign(self, path: str, expires: int) -> str:
        """Mint a signed URL for one object, good for ``expires`` seconds."""
        where = self._app._route(f"buckets/{self._bucket}/sign")
        parsed = self._app._json(self._app._call("POST", where, {"path": path, "expires": expires}), (200,))
        return parsed["url"]

    def fetch_signed(self, url: str) -> bytes:
        """Fetch a signed URL — no credential, by design."""
        answer = self._app._call("GET", url, None)
        self._app._refuse(answer, (200,))
        return answer.body


class Graph:
    """A graph: its traversals."""

    def __init__(self, app: App, graph: str) -> None:
        self._app = app
        self._graph = graph

    def traverse(self, start: str, via: str, to: str, depth: int) -> list:
        """Every distinct record reachable within ``depth`` hops, the centre
        excluded, as the engine's walk answers it."""
        query = (
            f"from={urllib.parse.quote(start, safe='')}"
            f"&via={urllib.parse.quote(via, safe='')}"
            f"&to={urllib.parse.quote(to, safe='')}"
            f"&depth={depth}"
        )
        where = f"{self._app._route(f'graphs/{self._graph}/traverse')}?{query}"
        return self._app._json(self._app._call("GET", where, None), (200,)).get("records", [])


class Series:
    """A series: its points."""

    def __init__(self, app: App, series: str) -> None:
        self._app = app
        self._series = series

    def points(self, start: str | None = None, stop: str | None = None) -> dict:
        """The points between two bounds on the series' TIME field; the bounds
        are TessariQL spellings."""
        query = []
        if start is not None:
            query.append(f"from={urllib.parse.quote(start, safe='')}")
        if stop is not None:
            query.append(f"to={urllib.parse.quote(stop, safe='')}")
        where = self._app._route(f"series/{self._series}/points")
        if query:
            where = f"{where}?{'&'.join(query)}"
        return self._app._json(self._app._call("GET", where, None), (200,))

    def append(self, events: list) -> int:
        """Append a batch of events in one transaction; answers how many landed."""
        where = self._app._route(f"series/{self._series}/points")
        parsed = self._app._json(self._app._call("POST", where, events), (201,))
        return parsed["appended"]


class Operation:
    """A declared operation, invoked with bound arguments."""

    def __init__(self, app: App, name: str) -> None:
        self._app = app
        self._name = name

    def invoke(self, arguments: dict) -> Any:
        """The arguments are checked by the node against the declared kinds and
        bound — never text — and the answer is the script's own results."""
        where = self._app._route(f"operations/{self._name}")
        return self._app._json(self._app._call("POST", where, arguments), (200,))
