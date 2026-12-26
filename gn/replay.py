"""Read historical exports in memory, never change the running watch."""

import json
import sys
from pathlib import Path

import feed
import registry
import watch

if __name__ == "__main__":
    cfg = json.loads(Path("local/config.json").read_text(encoding="utf-8"))
    data = feed.decode(Path(sys.argv[1]).read_text(encoding="utf-8-sig"))
    doc = registry.parse(
        Path(sys.argv[2]).read_text(encoding="utf-8-sig"), cfg["ags_offset"]
    )
    t = watch.epoch(data["timestamp"])
    db = watch.connect(":memory:")
    watch.sync(db, doc, t, cfg["prefixes"])
    watch.observe(db, data, t, cfg["routes"])
    print(
        "OFFLINE",
        data["timestamp"],
        "Players",
        len(data["players"]),
        "Permits",
        len(json.loads(doc)["permits"]),
    )
    for label, systems in cfg["areas"].items():
        print(label, *watch.report(db, t, systems)[1:], sep="\n")
