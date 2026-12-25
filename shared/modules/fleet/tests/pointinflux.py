"""An InfluxDB that keeps the points written to it: tests/fakeinflux.py, and
the four queries the history copy asks, answered from those points as
InfluxDB 2.9.1 answered them (2026-12-25: a bare range in annotated CSV, a
missing bucket 404, an empty answer a lone line end, points older than the
bucket's retention dropped with a 422). It takes a query as the lead's client
sends it (``send``) and as fleet/nodeinflux.py does (``open``)."""

from __future__ import annotations

import calendar
import gzip
import io
import json
import re
import time
from decimal import Decimal
from urllib.parse import parse_qs, urlsplit

from fakeinflux import ADMIN_TOKEN, FakeInflux, flux_csv
from fakenodeinflux import Resp

from fleet.influx import Answer, FluxQuery, LineProtocol, PackedLines

NS = 10**9
UNIT = {"s": NS, "ms": 10**6, "us": 10**3, "ns": 1, "": 1}
_RANGE = re.compile(r'from\(bucket: ("[^"]+")\) \|> range\(start: ([^,)]+)(?:, stop: ([^)]+))?\)')


def split(text: str, on: str) -> list[str]:
    """``text`` at each ``on`` that no backslash escapes and no quotes hold."""
    out, piece, quoted, i = [], "", False, 0
    while i < len(text):
        if text[i] == "\\" and i + 1 < len(text):
            piece, i = piece + text[i:i + 2], i + 2
            continue
        quoted ^= text[i] == '"'
        if text[i] == on and not quoted:
            out, piece = out + [piece], ""
        else:
            piece += text[i]
        i += 1
    return out + [piece]


def plain(text: str) -> str:
    return re.sub(r"\\([,= ])", r"\1", text)


def value_of(text: str) -> tuple[str, str]:
    """(Flux type, the value as a Flux answer writes it)."""
    if text.startswith('"'):
        return "string", re.sub(r'\\(["\\])', r"\1", text[1:-1])
    if text in ("true", "false"):
        return "boolean", text
    if text[-1] in "iu":
        return {"i": "long", "u": "unsignedLong"}[text[-1]], text[:-1]
    return "double", format(Decimal(repr(float(text))).normalize(), "f")


def points_of(text: str, precision: str) -> dict:
    """(measurement, tags, field, ns) -> (type, value) of line protocol."""
    points = {}
    for line in filter(None, split(text, "\n")):
        series, fields, at = split(line, " ")
        measurement, *tags = split(series, ",")
        tags = tuple(sorted(tuple(map(plain, split(t, "="))) for t in tags))
        for pair in split(fields, ","):
            name, _, value = pair.partition("=")
            points[plain(measurement), tags, plain(name), int(at) * UNIT[precision]] = \
                value_of(value)
    return points


def seconds(text: str) -> int:
    return calendar.timegm(time.strptime(text, "%Y-%m-%dT%H:%M:%SZ"))


def stamp(ns: int) -> str:
    text = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(ns // NS))
    return text + (f".{ns % NS:09d}".rstrip("0") if ns % NS else "") + "Z"


def cell(text: str) -> str:
    """A CSV field as InfluxDB 2.9.1 writes it: a line break in it as CR LF,
    and no other CR."""
    if not re.search(r'[",\r\n]', text):
        return text
    return '"' + text.replace('"', '""').replace("\r", "").replace("\n", "\r\n") + '"'


class PointInflux(FakeInflux):
    def __init__(self, clock=time.time):
        super().__init__()
        self.clock = clock
        self.points: dict[str, dict] = {}  # by bucket name
        # The hours of the bucket each query read, in order: (bucket, start).
        self.read: list[tuple[str, int]] = []

    def put(self, name: str, text: str, precision: str = "ns") -> bool:
        """Whether every point was kept (none was older than the retention)."""
        bucket = self.bucket_named(name)[1]
        new = points_of(text, precision)
        oldest = (self.clock() - bucket["retention"]) * NS if bucket["retention"] else None
        kept = {k: v for k, v in new.items() if oldest is None or k[3] >= oldest}
        self.points.setdefault(name, {}).update(kept)
        return len(kept) == len(new)

    # -- writes, and the lead's own client -------------------------------------------

    def answer_write(self, target, headers, body):
        answer = super().answer_write(target, headers, body)
        if answer[0] == 204:
            q = {k: v[0] for k, v in parse_qs(urlsplit(target).query).items()}
            text = gzip.decompress(body) if headers.get("Content-Encoding") == "gzip" else body
            if not self.put(self.buckets[q["bucket"]]["name"], text.decode(),
                            q.get("precision", "")):
                return 422, {}, b'{"code":"unprocessable entity"}'
        return answer

    def send(self, method, path, body):
        if isinstance(body, FluxQuery) and self.query_answer is None and not self.down:
            return Answer(*self.answer_query(body.flux, annotated=False))
        if isinstance(body, PackedLines):
            body = LineProtocol(gzip.decompress(body.body).decode())
        answer = super().send(method, path, body)
        if urlsplit(path).path == "/api/v2/write" and answer.status == 204:
            q = {k: v[0] for k, v in parse_qs(urlsplit(path).query).items()}
            if not self.put(q["bucket"], body.text, q["precision"]):
                return Answer(422, b'{"code":"unprocessable entity"}')
        return answer

    # -- fleet/nodeinflux.py's client -------------------------------------------------

    def open(self, method, url, headers, body):
        if self.down:
            raise ConnectionRefusedError()
        assert headers["Authorization"] == "Token " + ADMIN_TOKEN
        parts = urlsplit(url)
        if method == "GET":
            answer = self.send(method, f"{parts.path}?{parts.query}", None)
            return Resp(answer.status, answer.body)
        asked = json.loads(body)
        status, out = self.answer_query(asked["query"],
                                        annotated=bool(asked["dialect"]["annotations"]))
        return Resp(status, chunks=list(iter(lambda f=io.BytesIO(out): f.read(4096), b"")))

    # -- queries ----------------------------------------------------------------------

    def answer_query(self, flux: str, annotated: bool) -> tuple[int, bytes]:
        self.queries.append(flux)
        found = _RANGE.match(flux)
        if found is None:
            return 200, b"\r\n"
        name, start = json.loads(found[1]), seconds(found[2])
        if self.bucket_named(name) is None:
            return 404, b'{"code":"not found","message":"could not find bucket"}'
        rest = flux[found.end():]
        stop = seconds(found[3]) if found[3] else int(self.clock()) + 1
        points = {k: v for k, v in self.points.get(name, {}).items()
                  if start * NS <= k[3] < stop * NS}
        edge = re.match(r" \|> (first|last)\(\) \|> keep", rest)
        if edge:
            at = {"first": min, "last": max}[edge[1]]((k[3] for k in points), default=None)
            return 200, b"\r\n" if at is None else flux_csv(["_time"], [[stamp(at)]])
        # Everything else is one hour, never more (a Pi stopped answering a wider one).
        assert stop - start <= 3600, flux
        if rest.startswith(" |> count()"):
            counts: dict[str, int] = {}
            for measurement, *_ in points:
                counts[measurement] = counts.get(measurement, 0) + 1
            return 200, flux_csv(["_measurement", "_value"],
                                 [[cell(m), str(n)] for m, n in counts.items()]) \
                if counts else b"\r\n"
        if rest or not annotated:
            return 200, b"\r\n"
        self.read.append((name, start))
        return 200, self.tables(points, found[2], found[3])

    @staticmethod
    def tables(points: dict, start: str, stop: str) -> bytes:
        series: dict[tuple, list] = {}
        for (measurement, tags, field, at), (kind, value) in sorted(points.items()):
            series.setdefault((kind, tuple(k for k, _ in tags), measurement, tags, field),
                              []).append((at, value))
        out, schema = "", None
        for n, ((kind, names, measurement, tags, field), rows) in enumerate(sorted(
                series.items())):
            if (kind, names) != schema:
                schema = kind, names
                out += (("\r\n" if out else "")
                        + "#datatype,string,long,dateTime:RFC3339,dateTime:RFC3339,"
                        f"dateTime:RFC3339,{kind},string,string{',string' * len(names)}\r\n"
                        "#group,false,false,true,true,false,false,true,true"
                        f"{',true' * len(names)}\r\n"
                        ",result,table,_start,_stop,_time,_value,_field,_measurement"
                        f"{''.join(',' + cell(k) for k in names)}\r\n")
            out += "".join(f",_result,{n},{start},{stop},{stamp(at)},{cell(value)},"
                           f"{','.join(cell(c) for c in (field, measurement, *dict(tags).values()))}"
                           "\r\n" for at, value in rows)
        return (out + "\r\n").encode()
