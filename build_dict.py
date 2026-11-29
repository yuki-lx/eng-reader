#!/usr/bin/env python3
"""把 ECDICT 的 csv 裁成一个小词典库（SQLite），供 server.py 查词用。

ECDICT: https://github.com/skywind3000/ECDICT （MIT）
完整库 66MB、77 万词条，手机上没必要全带。这里只留常用词：
COCA/BNC 排名前 30000，加上自己文章里出现过的词，大约 5 万个词条、十几 MB。

用法：
  python3 build_dict.py /path/to/ecdict.csv
  python3 build_dict.py /path/to/ecdict.csv --all      # 全量（约 300MB，不建议）
"""
import argparse
import csv
import os
import re
import sqlite3
import sys

BASE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(BASE, "data", "dict", "wordbank.db")
STATE = os.path.join(BASE, "data", "state.json")
RANK_LIMIT = 30000

WORD_OK = re.compile(r"^[A-Za-z][A-Za-z'\- ]{0,40}$")


def shelf_words():
    """书架里出现过的词，优先收进来。"""
    try:
        import json
        st = json.load(open(STATE, encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    out = set()
    for a in st.get("articles", []):
        chunks = a.get("paragraphs") or []
        for c in a.get("chapters") or []:
            chunks = chunks + c.get("paragraphs", [])
        for p in chunks:
            out.update(w.lower() for w in re.findall(r"[A-Za-z][A-Za-z'\-]*", p))
    return out


def tidy(tr):
    tr = tr.replace("\\n", "；").replace("\n", "；")
    tr = re.sub(r"\s*；\s*", "；", tr)
    tr = re.sub(r"；{2,}", "；", tr).strip("； ")
    return tr[:220]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("csv")
    ap.add_argument("--all", action="store_true")
    a = ap.parse_args()

    keep_ids = shelf_words()
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    if os.path.exists(OUT):
        os.remove(OUT)
    db = sqlite3.connect(OUT)
    db.execute("PRAGMA journal_mode=OFF")
    db.execute("CREATE TABLE w (word TEXT PRIMARY KEY, disp TEXT, ph TEXT, tr TEXT, frq INT)")

    n, kept = 0, 0
    with open(a.csv, encoding="utf-8", errors="replace", newline="") as f:
        r = csv.DictReader(f)
        batch = []
        for row in r:
            n += 1
            w = (row.get("word") or "").strip()
            tr = (row.get("translation") or "").strip()
            if not w or not tr or not WORD_OK.match(w):
                continue
            frq = 10**9
            for k in ("frq", "bnc"):
                try:
                    v = int(float(row.get(k) or 0))
                except ValueError:
                    v = 0
                if v > 0:
                    frq = min(frq, v)
            collins = (row.get("collins") or "0").strip() not in ("", "0")
            oxford = (row.get("oxford") or "0").strip() == "1"
            if not a.all and frq > RANK_LIMIT and not collins and not oxford \
                    and w.lower() not in keep_ids:
                continue
            batch.append((w.lower(), w, (row.get("phonetic") or "").strip()[:60],
                          tidy(tr), frq if frq < 10**9 else 0))
            kept += 1
            if len(batch) >= 5000:
                db.executemany("INSERT OR REPLACE INTO w VALUES (?,?,?,?,?)", batch)
                batch.clear()
        if batch:
            db.executemany("INSERT OR REPLACE INTO w VALUES (?,?,?,?,?)", batch)
    db.execute("CREATE INDEX IF NOT EXISTS i_frq ON w(frq)")
    db.commit()
    db.execute("VACUUM")
    db.close()
    size = os.path.getsize(OUT) / 1e6
    print("读取 %d 行，收录 %d 词条，%.1f MB -> %s" % (n, kept, size, OUT))


if __name__ == "__main__":
    main()
