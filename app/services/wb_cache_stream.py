"""Stream rows and reports from a WB finance cache without loading its rows array."""
import json


class _Reader:
    def __init__(self, stream):
        self.stream, self.buffer, self.pos, self.eof = stream, "", 0, False
        self.decoder = json.JSONDecoder()

    def fill(self):
        self.buffer = self.buffer[self.pos:] + self.stream.read(65536)
        self.pos = 0
        if not self.buffer:
            self.eof = True

    def char(self):
        while True:
            while self.pos < len(self.buffer) and self.buffer[self.pos].isspace():
                self.pos += 1
            if self.pos < len(self.buffer):
                return self.buffer[self.pos]
            if self.eof:
                return ""
            self.fill()

    def expect(self, char):
        if self.char() != char:
            raise ValueError(f"Invalid WB cache JSON: expected {char!r}")
        self.pos += 1

    def value(self):
        self.char()
        while True:
            try:
                value, end = self.decoder.raw_decode(self.buffer, self.pos)
                self.pos = end
                return value
            except json.JSONDecodeError:
                tail = self.buffer[self.pos:]
                chunk = self.stream.read(65536)
                if not chunk:
                    raise ValueError("Invalid or truncated WB cache JSON") from None
                self.buffer, self.pos = tail + chunk, 0


def iter_cache(path):
    """Yield (rows|reports, item); validate structure and full JSON before completion."""
    with path.open(encoding="utf-8") as stream:
        reader = _Reader(stream)
        reader.expect("{")
        first = True
        while reader.char() != "}":
            if not first:
                reader.expect(",")
            first = False
            key = reader.value()
            if not isinstance(key, str):
                raise ValueError("Invalid WB cache key")
            reader.expect(":")
            if key in ("rows", "reports") and reader.char() == "[":
                reader.expect("[")
                initial = True
                while reader.char() != "]":
                    if not initial:
                        reader.expect(",")
                    initial = False
                    item = reader.value()
                    if not isinstance(item, dict):
                        raise ValueError("Invalid WB cache item")
                    yield key, item
                reader.expect("]")
            else:
                value = reader.value()
                if key in ("rows", "reports") and value is not None:
                    raise ValueError(f"Invalid WB cache {key}: expected an array")
        reader.expect("}")
        if reader.char():
            raise ValueError("Invalid trailing WB cache JSON")
