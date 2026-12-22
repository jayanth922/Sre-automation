"""Take the noise out of a tool result before a model reads it.

The size limits in ``context_compaction`` cut by length, so a wall of repeated
envelope text could push the one useful line out of view. This runs first and
rewrites a result into the same facts with less text:

* log lines: labels every line shares are stated once, JSON envelopes are
  opened, repeats become one row with a count and its first and last time, and
  successful reads (GET/HEAD answered 2xx or 3xx) move to a short tally;
* Kubernetes objects: identifiers nobody queries by (uids, image digests) go;
* metric series: shared labels are stated once, long decimals are rounded, and
  a run of equal readings keeps its two ends.

Rules it keeps, because a specialist's conclusion can turn on them:

* every line is either shown or counted, and the result says what was folded;
* scope and truncation notes from the tool pass through word for word;
* anything it does not recognise is returned exactly as it came;
* the same input always gives the same output, so prompt caching still works.

Only the model's view changes. Graph state and the evidence artifact keep the
original.
"""

import json
import re
from datetime import datetime, timezone
from functools import lru_cache
from typing import Any, Dict, List, Optional, Tuple

# Below this a rewrite saves nothing worth a changed shape.
_MIN_CHARS = 600
# Differing ids listed for one folded row; the full number is always given.
_MAX_EXAMPLES = 8
# A shipper can deliver a line long after it was written. Past this gap the
# line's own time is shown next to the time the log store filed it under.
_LATE_SECONDS = 5

_ACCESS_RE = re.compile(
    r'(?P<client>\d+(?:\.\d+){3})(?::\d+)? - "(?P<method>[A-Z]+) (?P<path>\S+) '
    r'HTTP/[\d.]+" (?P<status>\d{3})'
)
_PORT_RE = re.compile(r"(\d+(?:\.\d+){3}):\d+")
# An id: six or more characters mixing letters and digits. A plain number is
# never one (it may be a byte count), nor is a number with a unit (4096MiB).
_ID_RE = re.compile(r"\b(?=[\w-]*\d)(?=[\w-]*[A-Za-z])(?!\d+[A-Za-z]{1,3}\b)[\w-]{6,}")
# The same id scheme can also draw one with no digit in it: ord-gvebazzu beside
# ord-yrqcpb72. Known only once a sibling has shown the prefix and the length.
_WORD_ID_RE = re.compile(r"\b([A-Za-z]+-)([a-z]{6,})\b")
_LINE_TIME_RE = re.compile(r"^(\d{4}-\d\d-\d\dT[\d:.]+(?:Z|[+-]\d\d:\d\d)) (.*)$", re.S)
_POD_LOG_RE = re.compile(r"^/var/log/pods/[^_/]+_([^_/]+)_[^/]+/(.+)$")

_ENVELOPE_KEYS = {"timestamp", "time", "ts", "level", "severity", "message", "msg"}
_NOISE_KEYS = {
    "uid",
    "image_id",
    "pod-template-hash",
    "kubectl.kubernetes.io/last-applied-configuration",
}


def strip_tool_output(text: str) -> str:
    """``text`` with the noise folded, or ``text`` itself when there is none."""
    if len(text) < _MIN_CHARS or text.lstrip()[:1] not in ("{", "["):
        return text
    return _strip(text)


@lru_cache(maxsize=128)
def _strip(text: str) -> str:
    # Every earlier result is fitted again before each model call.
    try:
        stripped = json.dumps(
            _walk(json.loads(text)), ensure_ascii=False, separators=(",", ":")
        )
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError, OverflowError):
        return text
    return stripped if len(stripped) < len(text) else text


def _walk(node: Any) -> Any:
    if isinstance(node, list):
        return [_walk(item) for item in node]
    if not isinstance(node, dict):
        return node
    if _is_event(node):
        return _event(node)

    out: Dict[str, Any] = {}
    for key, value in node.items():
        if key in _NOISE_KEYS:
            continue
        if _is_log_list(value):
            out.update(_fold_logs(key, value))
        elif _is_series(value):
            shared, series = _fold_series(value)
            if shared:
                out[f"{key}_labels_shared_by_all"] = shared
            out[key] = series
        elif key == "conditions" and isinstance(value, list):
            out[key] = [_without_nulls(item) for item in value]
        elif key == "first_match_line" and isinstance(value, str):
            level, message, _, extras = _open_line(value)
            out[key] = _plain(level, message, extras)
        elif key == "content" and isinstance(value, str) and "pod_name" in node:
            out.update(_fold_pod_log(value))
        else:
            out[key] = _walk(value)
    return out


# --------------------------------------------------------------------------
# Logs
# --------------------------------------------------------------------------


def _is_log_list(value: Any) -> bool:
    """Log lines, and not a metric query's samples: those carry unix seconds."""
    return bool(value) and isinstance(value, list) and all(
        isinstance(item, dict)
        and isinstance(item.get("message"), str)
        and isinstance(item.get("labels"), dict)
        and len(str(item.get("timestamp", ""))) == 19
        and str(item["timestamp"]).isdigit()
        for item in value
    )


def _open_line(raw: str) -> Tuple[Optional[str], str, Optional[str], Dict[str, Any]]:
    """Level, text, own time and other fields, out of the JSON envelopes."""
    text, level, moment = raw, None, None
    extras: Dict[str, Any] = {}
    for _ in range(3):
        if not text.startswith("{"):
            break
        try:
            parsed = json.loads(text)
        except ValueError:
            break
        if not isinstance(parsed, dict):
            break
        if isinstance(parsed.get("log"), str):  # the container runtime's
            moment = parsed.get("time") or moment
            text = parsed["log"].rstrip()
            continue
        body = next(
            (parsed[key] for key in ("message", "msg") if isinstance(parsed.get(key), str)),
            None,
        )
        if body is None:
            break
        level = parsed.get("level") or parsed.get("severity") or level
        extras.update({k: v for k, v in parsed.items() if k not in _ENVELOPE_KEYS})
        text = body
    return level, text, moment, extras


def _plain(level: Optional[str], message: str, extras: Dict[str, Any]) -> str:
    fields = " ".join(f"{key}={_compact(value)}" for key, value in extras.items())
    return " ".join(part for part in (level, message, fields) if part)


def _compact(value: Any) -> str:
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)


def _iso(ns: int) -> str:
    moment = datetime.fromtimestamp(ns // 1_000_000_000, tz=timezone.utc)
    return f"{moment:%Y-%m-%dT%H:%M:%S}.{ns // 1_000_000 % 1000:03d}Z"


def _late(moment: Optional[str], ns: int) -> bool:
    if not moment:
        return False
    try:
        own = datetime.fromisoformat(re.sub(r"\.\d+", "", moment).replace("Z", "+00:00"))
        return abs(own.timestamp() - ns / 1e9) > _LATE_SECONDS
    except (ValueError, TypeError):
        return False


def _shared(maps: List[Dict[str, Any]]) -> Dict[str, Any]:
    first = maps[0]
    return {
        key: value
        for key, value in first.items()
        if all(key in other and other[key] == value for other in maps)
    }


def _labels(labels: Dict[str, Any]) -> Dict[str, Any]:
    """A pod log path as pod/container/restart, without its uid."""
    path = _POD_LOG_RE.match(str(labels.get("filename", "")))
    if not path:
        return labels
    return {**labels, "filename": f"{path.group(1)}/{path.group(2)}"}


class _Rows:
    """Lines folded by what they say, in the order they first appear."""

    def __init__(self, texts: List[str]) -> None:
        self._id_shapes = {
            (prefix + "-", len(tail))
            for text in texts
            for found in _ID_RE.findall(text)
            for prefix, _, tail in [found.rpartition("-")]
            if prefix and any(char.isdigit() for char in tail)
        }
        self.rows: List[Dict[str, Any]] = []
        self.reads: Dict[Tuple, Dict[str, Any]] = {}
        self._by_key: Dict[Tuple, Dict[str, Any]] = {}
        self.lines = 0

    def add(
        self,
        when: str,
        level: Optional[str],
        message: str,
        *,
        structured: bool,
        own_time: Optional[str] = None,
        labels: Optional[Dict[str, Any]] = None,
    ) -> None:
        self.lines += 1
        where = json.dumps(labels or {}, sort_keys=True, default=str)
        access = _ACCESS_RE.search(message)
        if access and access["method"] in ("GET", "HEAD") and access["status"][0] in "23":
            path = _ID_RE.sub("{id}", access["path"].split("?")[0])
            key = (access["method"], path, access["status"], access["client"], where)
            row = self.reads.get(key)
            if row is None:
                row = self.reads[key] = {
                    "request": f"{access['method']} {path} {access['status']}",
                    "client": access["client"],
                    **({"labels": labels} if labels else {}),
                    "count": 0,
                    "first": when,
                    "last": when,
                }
            self._count(row, when)
            return

        ids: List[str] = []

        def mask(found: "re.Match[str]") -> str:
            ids.append(found.group(0))
            return "#"

        def mask_word(found: "re.Match[str]") -> str:
            shape = (found.group(1), len(found.group(2)))
            return mask(found) if shape in self._id_shapes else found.group(0)

        template = _ID_RE.sub(mask, _PORT_RE.sub(r"\1", message))
        template = _WORD_ID_RE.sub(mask_word, template)
        # A stack trace reads line by line; two of them can share lines, so a
        # line with no structure of its own is never folded into another.
        key = (level, template, where) if structured or access else (self.lines,)
        row = self._by_key.get(key)
        if row is None:
            row = self._by_key[key] = {
                "count": 0,
                "first": when,
                "last": when,
                "level": level,
                "message": message,
                "logged": [],
                "labels": labels,
                "ids": {},
            }
            self.rows.append(row)
        self._count(row, when)
        if own_time:
            row["logged"].append(own_time)
        if ids:
            row["ids"][" ".join(ids)] = None

    @staticmethod
    def _count(row: Dict[str, Any], when: str) -> None:
        row["count"] += 1
        row["first"] = min(row["first"], when)
        row["last"] = max(row["last"], when)

    @property
    def folded(self) -> bool:
        return bool(self.reads) or len(self.rows) < self.lines

    def note(self) -> str:
        return (
            f"{self.lines} lines, none left out here: `count` lines with the same "
            "text are one row, from `first` to `last`; `message` is one of them "
            "word for word. They differ only in `ids` (all counted, a few shown) "
            "and in a client's port. Successful reads are tallied in "
            "`routine_requests`."
        )


def _ids(row: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    values = list(row["ids"])
    if len(values) < 2:
        return None
    return {"distinct": len(values), "examples": values[:_MAX_EXAMPLES]}


def _fold_logs(key: str, entries: List[Dict[str, Any]]) -> Dict[str, Any]:
    labels = [_labels(entry["labels"]) for entry in entries]
    shared = _shared(labels)
    opened = [_open_line(entry["message"]) for entry in entries]
    rows = _Rows([message for _, message, _, _ in opened])
    for entry, own, (level, message, moment, extras) in zip(entries, labels, opened):
        structured = level is not None or bool(extras)
        if extras.get("service") == own.get("service"):
            extras.pop("service", None)
        stamp = int(entry["timestamp"])
        rows.add(
            _iso(stamp),
            level,
            _plain(None, message, extras),
            structured=structured,
            own_time=moment if _late(moment, stamp) else None,
            labels={k: v for k, v in own.items() if k not in shared},
        )

    out: Dict[str, Any] = {}
    if rows.folded:
        out[f"{key}_note"] = rows.note()
    if shared:
        out[f"{key}_labels_shared_by_all"] = shared
    shown = []
    for row in rows.rows:
        when = (
            {"time": row["last"]}
            if row["count"] == 1
            else {"count": row["count"], "first": row["first"], "last": row["last"]}
        )
        rest = {
            "level": row["level"],
            # Written well before the log store filed it.
            "logged_at": " to ".join(
                dict.fromkeys([min(row["logged"]), max(row["logged"])])
            )
            if row["logged"]
            else None,
            "labels": row["labels"],
        }
        shown.append(
            _without_nulls({**when, **rest, "message": row["message"], "ids": _ids(row)})
        )
    out[key] = shown
    if rows.reads:
        out["routine_requests"] = list(rows.reads.values())
    return out


def _fold_pod_log(content: str) -> Dict[str, Any]:
    """The same for a container's raw text, which stays text."""
    rows = _Rows([content])
    for line in content.splitlines():
        if not line.strip():
            continue
        timed = _LINE_TIME_RE.match(line)
        when, body = timed.groups() if timed else ("", line)
        level, message, _, extras = _open_line(body)
        rows.add(
            when,
            level,
            _plain(None, message, extras),
            structured=level is not None or bool(extras),
        )

    lines = []
    for row in rows.rows:
        parts = [row["last"], row["level"], row["message"]]
        if row["count"] > 1:
            since = f", first {row['first']}" if row["first"] else ""
            ids = _ids(row)
            differ = (
                f"; {ids['distinct']} different ids, e.g. {', '.join(ids['examples'])}"
                if ids
                else ""
            )
            parts.append(f"[{row['count']} lines{since}{differ}]")
        lines.append(" ".join(part for part in parts if part))
    out: Dict[str, Any] = {}
    if rows.folded:
        out["content_note"] = (
            f"{rows.lines} lines, none left out here: lines with the same text are "
            "one line with a count and the time of the last, and successful reads are tallied in "
            "`routine_requests`."
        )
    out["content"] = "\n".join(lines)
    if rows.reads:
        out["routine_requests"] = [_without_blanks(row) for row in rows.reads.values()]
    return out


# --------------------------------------------------------------------------
# Kubernetes
# --------------------------------------------------------------------------


def _without_nulls(item: Any) -> Any:
    if not isinstance(item, dict):
        return item
    return {k: v for k, v in item.items() if v is not None and v != {}}


def _without_blanks(item: Dict[str, Any]) -> Dict[str, Any]:
    return {k: v for k, v in item.items() if v != ""}


def _is_event(node: Dict[str, Any]) -> bool:
    return isinstance(node.get("involved_object"), dict) and "reason" in node


def _event(node: Dict[str, Any]) -> Dict[str, Any]:
    """One event as kubectl shows it: what happened, to which object, when."""
    thing = node["involved_object"]
    source = node.get("source") or {}
    known = {
        "name", "namespace", "involved_object", "source", "type", "reason",
        "message", "count", "first_timestamp", "last_timestamp",
    }
    first, last = node.get("first_timestamp"), node.get("last_timestamp")
    return _without_nulls(
        {
            "type": node.get("type"),
            "reason": node["reason"],
            "object": f"{thing.get('kind')}/{thing.get('name')}",
            "namespace": thing.get("namespace"),
            "message": node.get("message"),
            "count": node.get("count"),
            "first_timestamp": first if first != last else None,
            "last_timestamp": last,
            "node": source.get("host"),
            **{key: _walk(value) for key, value in node.items() if key not in known},
        }
    )


# --------------------------------------------------------------------------
# Metrics
# --------------------------------------------------------------------------


def _is_series(value: Any) -> bool:
    return bool(value) and isinstance(value, list) and all(
        isinstance(item, dict)
        and isinstance(item.get("metric"), dict)
        and ("value" in item or "values" in item)
        for item in value
    )


def _number(value: Any) -> Any:
    """A reading with the digits a person could use. Whole numbers are exact."""
    if not isinstance(value, str) or "." not in value:
        return value
    try:
        number = float(value)
    except ValueError:
        return value
    short = f"{number:.4f}".rstrip("0").rstrip(".") if abs(number) >= 1 else f"{number:.6g}"
    return short if len(short) < len(value) else value


def _point(point: Any) -> Any:
    if isinstance(point, list) and len(point) == 2:
        return [point[0], _number(point[1])]
    return point


def _fold_series(series: List[Dict[str, Any]]) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    # One series keeps its labels beside its values.
    shared = _shared([item["metric"] for item in series]) if len(series) > 1 else {}
    out = []
    for item in series:
        folded = {
            **item,
            "metric": {k: v for k, v in item["metric"].items() if k not in shared},
        }
        if "value" in item:
            folded["value"] = _point(item["value"])
        if isinstance(item.get("values"), list):
            points = [_point(point) for point in item["values"]]
            kept = [
                point
                for index, point in enumerate(points)
                if index in (0, len(points) - 1)
                or not (
                    _reading(points[index - 1])
                    == _reading(point)
                    == _reading(points[index + 1])
                )
            ]
            folded["values"] = kept
            if len(kept) < len(points):
                folded["values_note"] = (
                    f"{len(points)} readings: those between two equal neighbours "
                    "had the same value and are not listed"
                )
        out.append(folded)
    return shared, out


def _reading(point: Any) -> Any:
    return point[1] if isinstance(point, list) and len(point) == 2 else point
