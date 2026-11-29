#!/usr/bin/env python3
"""精读 Reader —— 本地英文精读 App 的服务端。

零依赖：只用 Python 标准库。职责很小：
  * 把 www/index.html 发给浏览器
  * 存文章 / 勾选的单词和句子（data/state.json）
  * 抓网页正文（/api/import）
  * 生成给 AI 的摘录文本（/api/handoff），供网页按钮和 dsh-go 插件使用

调试：python3 server.py --debug --port 18795
"""
from __future__ import annotations

import argparse
import gzip
import html
import json
import os
import re
import sqlite3
import sys
import threading
import time
import uuid
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import URLError
from urllib.parse import parse_qs, urlparse
from urllib.request import ProxyHandler, Request, build_opener, urlopen

BASE = os.path.dirname(os.path.abspath(__file__))
WWW = os.path.join(BASE, "www")
DATA = os.path.join(BASE, "data")
STATE_PATH = os.path.join(DATA, "state.json")
SAMPLES = os.path.join(BASE, "samples.json")

LOCK = threading.Lock()
DEBUG = False


def build_id():
    """页面版本号：index.html 一改就变，前端拿它判断要不要自动刷新。"""
    try:
        st = os.stat(os.path.join(WWW, "index.html"))
        return "%x-%x" % (int(st.st_mtime), st.st_size)
    except OSError:
        return "0"


def log(*args):
    if DEBUG:
        print("[%s]" % time.strftime("%H:%M:%S"), *args, file=sys.stderr, flush=True)


# ---------------------------------------------------------------- state

def empty_state():
    return {
        "articles": [],
        "selections": [],
        "settings": {"fontSize": 19, "lineHeight": 1.72, "serif": True, "theme": "auto"},
        "progress": {},
        "lastArticleId": "",
    }


def load_state():
    try:
        with open(STATE_PATH, encoding="utf-8") as f:
            st = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        st = empty_state()
    for k, v in empty_state().items():
        st.setdefault(k, v)
    return st


def save_state(st):
    os.makedirs(DATA, exist_ok=True)
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=1)
    os.replace(tmp, STATE_PATH)


def seed_if_empty():
    st = load_state()
    if st["articles"]:
        return
    try:
        with open(SAMPLES, encoding="utf-8") as f:
            samples = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return
    for s in samples:
        st["articles"].append(make_article(s["title"], s.get("source", ""), s["text"]))
    save_state(st)
    log("seeded", len(samples), "samples")


BOILER = re.compile(
    r"(feel free to share your feedback|^cover image by|^follow us|^subscribe|"
    r"funded by community contributions|^©|^\(c\)|^share this|^related articles|"
    r"social media channels on|^sign up for|^get proton|^download proton|"
    r"free secure email account from proton|free vpn servi\s?ce|^you can get a free)", re.I)


def clean_text(t):
    t = t.replace("(new window)", "")
    t = re.sub(r"\s+([.,;:!?])(\s|$)", r"\1\2", t)
    t = re.sub(r"\s{2,}", " ", t)
    return t.strip()


def polish(title, paras):
    title = clean_text(re.sub(r"\s*\|\s*Proton.*$", "", title or ""))
    title = re.sub(r"\s*[-–—]\s*Proton$", "", title).strip(" |")
    out = []
    for p in paras:
        p = clean_text(p)
        if not p:
            continue
        head = lambda x: re.sub(r"[’'\"“”‘’\s]+", "", x.lower())[:40]
        if not out and p.lower().startswith(title.lower()[:40].strip()):
            continue  # 第一段就是标题
        if not out and head(p)[:24] == head(title)[:24] and len(p) < len(title) + 40:
            continue  # 引号写了不一样的同一句标题
        if BOILER.search(p):
            continue
        out.append(p)
    return title, out


def make_article(title, source, text):
    text = (text or "").replace("\r\n", "\n").strip()
    paras = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
    title, paras = polish(title, paras)
    words = len(re.findall(r"[A-Za-z][A-Za-z'’\-]*", text))
    return {
        "id": uuid.uuid4().hex[:12],
        "kind": "article",
        "title": (title or "未命名文章").strip()[:120],
        "source": (source or "").strip()[:300],
        "paragraphs": paras,
        "words": words,
        "createdAt": int(time.time() * 1000),
    }


WORD_RE = re.compile(r"[A-Za-z][A-Za-z'\u2019\-]*")


def make_book(title, source, chapters):
    """整本书：chapters = [{title, text}]，一个 chapter 一章。"""
    out = []
    for i, ch in enumerate(chapters or []):
        if isinstance(ch, str):
            ch = {"text": ch}
        text = (ch.get("text") or "").replace("\r\n", "\n")
        paras = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
        if not paras:
            continue
        out.append({
            "id": "c%02d" % (len(out) + 1),
            "title": (ch.get("title") or "第 %d 章" % (len(out) + 1)).strip()[:120],
            "paragraphs": paras,
        })
    if not out:
        raise ValueError("书里没有内容")
    words = sum(len(WORD_RE.findall(" ".join(c["paragraphs"]))) for c in out)
    return {
        "id": uuid.uuid4().hex[:12],
        "kind": "book",
        "title": (title or "未命名书籍").strip()[:120],
        "source": (source or "").strip()[:300],
        "chapters": out,
        "words": words,
        "createdAt": int(time.time() * 1000),
    }


def find_unit(st, unit):
    """unit = 文章 id，或书籍的 "书id/章id"。返回 (article, chapter或None)。"""
    if not unit:
        return None, None
    if "/" in unit:
        aid, cid = unit.split("/", 1)
    else:
        aid, cid = unit, None
    for a in st["articles"]:
        if a["id"] != aid:
            continue
        if not cid:
            return a, None
        for c in a.get("chapters") or []:
            if c["id"] == cid:
                return a, c
    return None, None


def unit_paragraphs(st, unit):
    art, ch = find_unit(st, unit)
    if not art:
        return []
    return ch["paragraphs"] if ch else art.get("paragraphs", [])


# ---------------------------------------------------------------- import

def _extract_paras(doc: str):
    """把 HTML 变成段落列表。先粗后细，尽量适应各种站点的结构。"""
    doc = re.sub(r"(?is)<(script|style|nav|footer|aside|form|noscript|svg|iframe)[^>]*>.*?</\1>", " ", doc)
    doc = re.sub(r"(?is)<!--.*?-->", " ", doc)

    def region(pattern):
        m = re.search(pattern, doc)
        return m.group(1) if m and len(m.group(1)) > 800 else None

    body = region(r"(?is)<article[^>]*>(.*?)</article>") or \
        region(r"(?is)<main[^>]*>(.*?)</main>") or doc

    # 行内结构 → 分隔符
    body = re.sub(r"(?i)<br\s*/?>", "\n", body)
    body = re.sub(r"(?i)</(p|div|section|h[1-6]|li|blockquote|tr|figure)\s*>", "\n\n", body)
    text = re.sub(r"(?s)<[^>]+>", " ", body)
    text = html.unescape(text)
    text = text.replace("\u00a0", " ")
    lines = [re.sub(r"[ \t\r\f\v]+", " ", ln).strip() for ln in text.split("\n")]
    paras, buf = [], []
    for ln in lines:
        if ln:
            buf.append(ln)
        elif buf:
            paras.append(" ".join(buf)); buf = []
    if buf:
        paras.append(" ".join(buf))
    paras = [p for p in paras if len(p) >= 60]
    if not paras:
        flat = re.sub(r"\s+", " ", " ".join(lines)).strip()
        # 一整块没分段：按句子攒成约 500 字的段落
        chunks, cur = [], ""
        for sent in re.split(r"(?<=[.!?])\s+", flat):
            cur = (cur + " " + sent).strip()
            if len(cur) > 500:
                chunks.append(cur); cur = ""
        if cur:
            chunks.append(cur)
        paras = [c for c in chunks if len(c) >= 80]
    return paras


def proxy_opener():
    """有代理就走代理：环境变量 READER_PROXY / HTTPS_PROXY / https_proxy 任一个。"""
    proxy = (os.environ.get("READER_PROXY") or os.environ.get("https_proxy")
             or os.environ.get("HTTPS_PROXY") or "").strip()
    if not proxy:
        return None
    return build_opener(ProxyHandler({"http": proxy, "https": proxy}))


def fetch_article(url: str):
    req = Request(url, headers={
        "User-Agent": "Mozilla/5.0 (Linux; Android 14) AppleWebKit/537.36 "
                      "(KHTML, like Gecko) Chrome/126 Mobile Safari/537.36",
        "Accept-Language": "en,zh;q=0.8",
        "Accept-Encoding": "gzip, deflate",
    })
    opener = proxy_opener()
    with (opener.open(req, timeout=25) if opener else urlopen(req, timeout=25)) as r:
        raw = r.read(6_000_000)
        enc = (r.headers.get("Content-Encoding") or "").lower()
        charset = r.headers.get_content_charset() or "utf-8"
    if "gzip" in enc:
        try:
            raw = gzip.decompress(raw)
        except OSError:
            pass
    elif "deflate" in enc:
        try:
            raw = zlib.decompress(raw)
        except zlib.error:
            try:
                raw = zlib.decompress(raw, -zlib.MAX_WBITS)
            except zlib.error:
                pass
    doc = raw.decode(charset, "replace")
    title = re.search(r"(?is)<title[^>]*>(.*?)</title>", doc)
    title = html.unescape(re.sub(r"\s+", " ", title.group(1))).strip() if title else urlparse(url).netloc
    paras = _extract_paras(doc)
    if not paras:
        raise ValueError("没能从这个页面里认出正文，可以直接把文字粘贴进来。")
    return make_article(title, url, "\n\n".join(paras))


# ---------------------------------------------------------------- 本地词典

DICT_PATH = os.path.join(DATA, "dict", "wordbank.db")
_DICT_OK = None


def dict_ready():
    global _DICT_OK
    if _DICT_OK is None:
        _DICT_OK = bool(os.path.exists(DICT_PATH)) and os.path.getsize(DICT_PATH) > 100_000
    return _DICT_OK


def word_candidates(w):
    """原形优先，然后常见屈折变化。返回候选词序列。"""
    w = w.strip().lower().replace("\u2019", "'")
    if not w:
        return []
    out = [w]
    if "-" in w:  # waistcoat-pocket 这种，先按整词找，再拆开找
        parts = [x for x in w.split("-") if len(x) > 1]
        out += [p for p in parts if p not in out]
    if w.endswith("'s"):
        out.append(w[:-2])
    m = re.match(r"^([a-z][a-z'\-]{2,})$", w)
    if not m:
        return out
    if w.endswith("ies") and len(w) > 4:
        out.append(w[:-3] + "y")
    if w.endswith("es") and len(w) > 3:
        out.append(w[:-2])
    if w.endswith("s") and not w.endswith("ss") and len(w) > 3:
        out.append(w[:-1])
    if w.endswith("ing") and len(w) > 5:
        base = w[:-3]
        out += [base, base + "e"]
        if len(base) > 2 and base[-1] == base[-2]:
            out.append(base[:-1])
    if w.endswith("ed") and len(w) > 4:
        base = w[:-2]
        out += [base, base + "e"]
        if base.endswith("i"):
            out.append(base[:-1] + "y")
        if len(base) > 2 and base[-1] == base[-2]:
            out.append(base[:-1])
    if w.endswith("ly") and len(w) > 5:
        out.append(w[:-2])
    if w.endswith("est") and len(w) > 5:
        out.append(w[:-3])
    if w.endswith("er") and len(w) > 4:
        out.append(w[:-2])
    seen, uniq = set(), []
    for c in out:
        if c not in seen and len(c) > 1:
            seen.add(c)
            uniq.append(c)
    return uniq


def dict_lookup(word):
    if not dict_ready():
        return None
    con = sqlite3.connect("file:%s?mode=ro" % DICT_PATH, uri=True, timeout=1)
    try:
        for cand in word_candidates(word):
            row = con.execute("SELECT word, disp, ph, tr FROM w WHERE word = ?", (cand,)).fetchone()
            if row:
                return {"found": True, "word": row[1] or row[0], "phonetic": row[2] or "",
                        "translation": row[3] or "", "query": word.strip().lower(),
                        "base": "" if row[0] == word.strip().lower() else (row[1] or row[0])}
    finally:
        con.close()
    return {"found": False, "query": word}


# ---------------------------------------------------------------- handoff

def handoff_text(st, ids=None, mode="plain", unit=None):
    """拼给 AI 的摘录。

    plain：标题 + 勾的单词句子，没有结尾指令 —— 直接发出来，我知道你在读哪篇。
    full ：标题 + 勾的单词句子 + 这一篇/这一章的原文 + 结尾指令。
    unit ：只导出这一篇（书籍是这一章）的勾选；不传就用最近勾过的那篇。
    """
    if not unit:
        unit = st.get("lastArticleId") or ""
    picked = [s for s in st["selections"]
              if (not unit or s.get("articleId") == unit)
              and (ids is None or s["id"] in ids)]
    words, seen = [], set()
    sents = []
    for s in picked:
        if s["kind"] == "word":
            k = s["text"].lower()
            if k not in seen:
                seen.add(k)
                words.append(s["text"])
        elif s["text"] not in sents:
            sents.append(s["text"])
    if not words and not sents:
        return ""

    art, ch = find_unit(st, unit)
    title = (picked[0].get("articleTitle") or "").strip()
    if not title:
        title = ((art["title"] + (" · " + ch["title"] if ch else "")) if art else "")
    lines = ["【精读摘录】" + title]
    if words:
        lines.append("生词（%d）：%s" % (len(words), "、".join(words)))
    if sents:
        lines.append("句子（%d）：" % len(sents))
        for i, sent in enumerate(sents, 1):
            lines.append("%d. %s" % (i, sent))

    if mode != "full":
        return "\n".join(lines)

    paras = unit_paragraphs(st, unit)
    if paras:
        lines.append("")
        lines.append("【全文 · %s】" % title)
        lines.append("\n\n".join(paras))
    lines.append("")
    lines.append("请讲解：生词给音标、词性、中文义，并结合文章语境说用法和近义辨析；"
                 "句子给中文翻译，点出结构和值得记的搭配。")
    return "\n".join(lines)


# ---------------------------------------------------------------- http

class Handler(BaseHTTPRequestHandler):
    server_version = "Reader/1.0"

    def log_message(self, fmt, *args):
        if DEBUG:
            sys.stderr.write("  %s %s\n" % (self.address_string(), fmt % args))

    # helpers
    def send_json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def send_file(self, path, ctype):
        try:
            with open(path, "rb") as f:
                body = f.read()
        except FileNotFoundError:
            self.send_json({"error": "not found"}, 404)
            return
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store, must-revalidate")
        self.send_header("ETag", '"%s"' % build_id())
        self.end_headers()
        self.wfile.write(body)

    def body_json(self):
        n = int(self.headers.get("Content-Length") or 0)
        if not n:
            return {}
        try:
            return json.loads(self.rfile.read(n).decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            return {}

    def api(self, path, payload):
        with LOCK:
            st = load_state()

            if path == "/api/state":
                return st, 200

            if path == "/api/settings":
                st["settings"].update({k: v for k, v in payload.items()
                                       if k in ("fontSize", "lineHeight", "serif", "theme")})
                save_state(st)
                return {"ok": True, "settings": st["settings"]}, 200

            if path == "/api/progress":
                st["progress"][payload.get("articleId", "")] = payload.get("ratio", 0)
                save_state(st)
                return {"ok": True}, 200

            if path == "/api/articles":
                art = make_article(payload.get("title"), payload.get("source"), payload.get("text"))
                if not art["paragraphs"]:
                    return {"error": "文章是空的"}, 400
                st["articles"].insert(0, art)
                save_state(st)
                return {"ok": True, "article": art}, 200

            if path in ("/api/book", "/api/books"):
                try:
                    book = make_book(payload.get("title"), payload.get("source"),
                                     payload.get("chapters"))
                except ValueError as e:
                    return {"error": str(e)}, 400
                st["articles"].insert(0, book)
                save_state(st)
                return {"ok": True, "article": book}, 200

            if path == "/api/import":
                url = (payload.get("url") or "").strip()
                if not re.match(r"^https?://", url):
                    return {"error": "链接要以 http:// 或 https:// 开头"}, 400
                try:
                    art = fetch_article(url)
                except (URLError, ValueError, OSError) as e:
                    return {"error": "抓取失败：%s" % e}, 200 if isinstance(e, ValueError) else 502
                st["articles"].insert(0, art)
                save_state(st)
                return {"ok": True, "article": art}, 200

            if path == "/api/article/delete":
                aid = payload.get("id")
                st["articles"] = [a for a in st["articles"] if a["id"] != aid]
                st["selections"] = [s for s in st["selections"] if s.get("articleId") != aid]
                save_state(st)
                return {"ok": True}, 200

            if path == "/api/word":
                return dict_lookup(payload.get("w") or payload.get("word") or ""), 200

            if path == "/api/selection":
                kind = payload.get("kind")
                text = re.sub(r"\s+", " ", (payload.get("text") or "")).strip()
                if kind not in ("word", "sentence") or not text:
                    return {"error": "没有内容"}, 400
                aid = payload.get("articleId", "")
                for s in st["selections"]:
                    if s["kind"] == kind and s.get("articleId") == aid and \
                            s["text"].lower() == text.lower():
                        return {"ok": True, "item": s, "duplicate": True}, 200
                if aid:
                    st["lastArticleId"] = aid
                item = {
                    "id": uuid.uuid4().hex[:10],
                    "kind": kind,
                    "text": text[:1200],
                    "articleId": aid,
                    "articleTitle": payload.get("articleTitle", "")[:120],
                    "context": (payload.get("context") or "")[:600],
                    "createdAt": int(time.time() * 1000),
                    "sent": False,
                }
                st["selections"].append(item)
                save_state(st)
                return {"ok": True, "item": item}, 200

            if path == "/api/selection/delete":
                st["selections"] = [s for s in st["selections"] if s["id"] != payload.get("id")]
                save_state(st)
                return {"ok": True}, 200

            if path == "/api/selection/clear":
                aid = payload.get("articleId")
                st["selections"] = [s for s in st["selections"] if aid and s.get("articleId") != aid]
                save_state(st)
                return {"ok": True}, 200

            if path in ("/api/handoff", "/api/consume"):
                ids = payload.get("ids")
                order = payload.get("mode")
                unit = payload.get("articleId") or payload.get("unit") or None
                text = handoff_text(st, set(ids) if ids else None,
                                    "full" if order == "full" else "plain", unit)
                if path == "/api/consume" and text:
                    for s in st["selections"]:
                        if ids is None or s["id"] in ids:
                            s["sent"] = True
                    save_state(st)
                return {"ok": True, "text": text, "count": len(st["selections"])}, 200

        return {"error": "unknown api"}, 404

    def do_GET(self):
        path = urlparse(self.path).path
        if path in ("/", "/index.html"):
            self.send_file(os.path.join(WWW, "index.html"), "text/html; charset=utf-8")
        elif path == "/manifest.webmanifest":
            self.send_file(os.path.join(WWW, "manifest.webmanifest"), "application/manifest+json")
        elif path == "/favicon.ico":
            self.send_json({}, 204)
        elif path == "/api/build":
            self.send_json({"id": build_id(), "app": "english-reader"})
        elif path == "/api/ping":
            self.send_json({"ok": True, "app": "english-reader", "port": self.server.server_port})
        elif path.startswith("/api/"):
            q = parse_qs(urlparse(self.path).query)
            data, code = self.api(path, {k: v[0] for k, v in q.items()})
            self.send_json(data, code)
        else:
            self.send_json({"error": "not found"}, 404)

    def do_POST(self):
        path = urlparse(self.path).path
        if not path.startswith("/api/"):
            self.send_json({"error": "not found"}, 404)
            return
        try:
            data, code = self.api(path, self.body_json())
        except Exception as e:  # 任何意外都别让服务挂掉
            log("api error", path, repr(e))
            data, code = {"error": "服务端出错：%s" % e}, 500
        self.send_json(data, code)


def main():
    global DEBUG
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=int(os.environ.get("PORT", 18795)))
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--debug", action="store_true")
    a = ap.parse_args()
    DEBUG = a.debug
    os.makedirs(DATA, exist_ok=True)
    seed_if_empty()
    srv = ThreadingHTTPServer((a.host, a.port), Handler)
    print("精读 Reader 已启动  http://%s:%d/" % (a.host, a.port), flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止", flush=True)


if __name__ == "__main__":
    main()
