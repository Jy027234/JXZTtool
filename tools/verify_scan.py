"""Check generated expectations independently against persisted blocks, not baseline counts."""

from pathlib import Path
import argparse
import json
import re
import sqlite3
import sys
from collections import defaultdict, Counter
if __package__:
    from .scan_benchmark import kind, COUNT
else:
    from scan_benchmark import kind, COUNT


def ordered(s, keys):
    at = 0
    for key in keys:
        pos = s.find(key, at)
        if pos < 0:
            return False
        at = pos + len(key)
    return True


def main():
    count = COUNT
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=Path(f"qa-{count}.json"))
    args = parser.parse_args()
    key = f"regression:synthetic-{count}.pdf"
    baseline = (
        Path(__file__).resolve().parents[1]
        / "var/regression/baseline.synthetic-rc1.json"
    )
    digest = json.loads(baseline.read_text(encoding="utf8"))["fixtures"][0][
        "fixture_sha256"
    ]
    db = sqlite3.connect("file:var/parsecore.db?mode=ro", uri=True)
    record = db.execute(
        "select parse_run_id,source_version,execution_status from parse_runs where doc_id=? order by created_at desc limit 1",
        (key,),
    ).fetchone()
    if not record or record[1:] != (digest, "succeeded"):
        sys.exit("Missing, failed or mismatched synthetic input")
    run = record[0]
    pages = defaultdict(list)
    tables = defaultdict(list)
    for (payload,) in db.execute(
        "select payload_json from run_blocks where parse_run_id=? order by position",
        (run,),
    ):
        block = json.loads(payload)
        m = block["metadata"]
        if block["type"] == "title":
            continue
        if m.get("page"):
            pages[m["page"]].append(block["content"])
            if block["type"] == "table":
                tables[m["page"]].append(m)

    c = Counter()
    failures = defaultdict(list)

    def check(n, key, passed):
        c[key + "_tested"] += 1
        if passed:
            c[key + "_passed"] += 1
        else:
            failures[key].append(n)

    for n in range(1, count + 1):
        s = re.sub("[^A-Z0-9]", "", "".join(pages.get(n, [])).upper())
        check(n, "start_page_present", bool(s))
        check(n, "page_control", f"CONTROL{100000 + n * 17}" in s)
        if kind(n) == "columns":
            words = "ALPHA BRAVO CHARLIE DELTA ECHO FOXTROT GOLF HOTEL JULIET KILO LIMA MIKE NOVEMBER OSCAR PAPA QUEBEC".split()
            check(n, "column_words", all(w in s for w in words))
            check(n, "column_order", ordered(s, words))
            if all(w in s for w in words):
                check(n, "order_when_complete", ordered(s, words))
        elif kind(n) == "grid":
            keys = "ROTOR SEAL FILTER VALVE FRAME PANEL SENSOR".split()
            vals = [str((n + i) * 13 % 997) for i in range(1, 8)]
            check(n, "table_values", ordered(s, vals))
            expected = [[k, v, "REVIEW"] for k, v in zip(keys, vals)]
            meta = tables[n][0] if len(tables[n]) == 1 else {}
            cells = [
                [str(cell).strip().upper() for cell in row]
                for row in meta.get("cells", [])
            ]
            check(n, "table_cells", cells == [["STATION", "COUNT", "STATE"], *expected])
            locations = {
                (line["row_index"], line["col_index"]): line["text"].strip().upper()
                for line in meta.get("lines", [])
                if line.get("bbox") and "row_index" in line and "col_index" in line
            }
            check(
                n,
                "table_locators",
                all(
                    locations.get((i, j)) == value
                    for i, row in enumerate(expected, 1)
                    for j, value in enumerate(row)
                ),
            )
            check(
                n,
                "table_triplets",
                ordered(s, [a for k, v in zip(keys, vals) for a in (k, v, "REVIEW")]),
            )
        else:
            check(
                n,
                "body_order",
                ordered(
                    s,
                    [
                        "SERVICE",
                        "INSTALLATION",
                        "PANEL",
                        "DAMAGE",
                        "HOUSING",
                        "CLEARANCE",
                        "ASSEMBLY",
                        "FINDINGS",
                    ],
                ),
            )
    result = dict(counts=c, failed_pages=failures)
    args.out.write_text(json.dumps(result, indent=2), encoding="utf-8")
    print(json.dumps(c))

    # A completed parse alone does not satisfy the generated checkpoints.
    if failures:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
