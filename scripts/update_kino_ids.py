"""Refresh the sorted TMDB -> Kinopoisk snapshot without dropping older matches."""
import struct
import xml.etree.ElementTree as ET
from collections import defaultdict
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request, urlopen

INDEX = Path(__file__).resolve().parents[1] / "data" / "kino_ids.bin"
RECORD = struct.Struct(">II")


def download(prop):
    query = f"SELECT ?tmdb ?kp WHERE {{ ?item wdt:{prop} ?tmdb ; wdt:P2603 ?kp . }}"
    request = Request("https://query.wikidata.org/sparql?" + urlencode({"query": query}),
                      headers={"User-Agent": "KrafenCatalog/1.0 (https://github.com/krafenx/krafen)",
                               "Accept": "application/sparql-results+xml"})
    with urlopen(request, timeout=120) as response:
        yield from parse(response)


def parse(stream):
    for _, row in ET.iterparse(stream):
        if row.tag != "{http://www.w3.org/2005/sparql-results#}result":
            continue
        values = {field.attrib["name"]: field[0].text or "" for field in row}
        row.clear()
        a, b = values["tmdb"], values["kp"]
        if a.isascii() and a.isdecimal() and b.isascii() and b.isdecimal():
            if 0 < int(a) < 2**31 and 0 < int(b) < 2**32:
                yield int(a), int(b)


def refresh(path=INDEX, source=download):
    original = path.read_bytes()
    rows = dict(RECORD.iter_unpack(original))
    if not rows or len(rows) * RECORD.size != len(original):
        raise ValueError("Invalid existing index")
    for tv, prop in enumerate(("P4947", "P4983")):
        matches = defaultdict(set)
        for tmdb, kp in source(prop):
            matches[2 * tmdb + tv].add(kp)
        expected = sum(key % 2 == tv for key in rows)
        if not matches or len(rows.keys() & matches.keys()) < expected * 0.95:
            raise ValueError(f"Incomplete Wikidata response for {prop}")
        unique = {k: next(iter(v)) for k, v in matches.items() if len(v) == 1}
        print(prop, "added", len(unique.keys() - rows.keys()),
              "changed", sum(rows[k] != unique[k] for k in rows.keys() & unique.keys()),
              "ambiguous", len(matches) - len(unique))
        rows.update(unique)
    result = b"".join(RECORD.pack(k, v) for k, v in sorted(rows.items()))
    if result != original:
        temp = path.with_suffix(".bin.tmp")
        temp.write_bytes(result)
        temp.replace(path)


if __name__ == "__main__":
    refresh()
