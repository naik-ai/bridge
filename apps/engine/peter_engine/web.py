"""Web pages as a source: fetch a snapshot, then read records out of the stored HTML.

A page is saved once and never re-read from the network during a build. What to take from it is a recipe (CSS
selectors), so the same snapshot and recipe always give the same rows. Recipes come from the detector below, from
Claude, or from a person. Page scripts are never run.
"""

from __future__ import annotations

import atexit
import base64
import fnmatch
import ipaddress
import json
import re
import socket
import threading
import time
from collections import Counter
from functools import cache
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urljoin, urlsplit
from urllib.robotparser import RobotFileParser

import httpx
from selectolax.lexbor import LexborHTMLParser, LexborNode

from .readers import Grid, Unreadable, from_doc, text

AGENT = "PeterDataEngine/0.1"
MAX_BYTES = 200 * 1024**2
PAUSE = 0.5  # seconds between pages on one site
CHROME = ("script", "style", "template", "noscript", "svg", "nav", "header", "footer", "aside", "form", "iframe")
TYPES = {
    "text/html": "html", "application/xhtml+xml": "html", "text/csv": "csv", "application/json": "json",
    "application/pdf": "pdf", "text/tab-separated-values": "tsv", "application/xml": "xml", "text/xml": "xml",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": "xlsx", "application/vnd.ms-excel": "xls",
    "application/zip": "zip", "application/gzip": "gz", "text/plain": "txt",
}  # fmt: skip
KNOWN = {"csv", "tsv", "json", "jsonl", "xlsx", "xls", "xlsb", "xlsm", "pdf", "xml", "zip", "gz", "parquet", "docx"}
INLINE = {"a", "abbr", "b", "br", "code", "em", "i", "mark", "s", "small", "span", "strong", "sub", "sup", "time", "u"}
SITE_FURNITURE = {"WebSite", "WebPage", "Organization", "BreadcrumbList", "SearchAction", "ImageObject", "Person",
                  "SiteNavigationElement", "ListItem", "CollectionPage"}  # fmt: skip


# ---- fetching --------------------------------------------------------------
def check_url(url: str) -> str:
    """Only public web addresses: a page must not be able to point the engine at this machine or its network."""
    u = urlsplit(url.strip())
    if u.scheme not in ("http", "https") or not u.hostname:
        raise ValueError("Enter a full web address starting with https://")
    if u.username or u.password:
        raise ValueError("Web addresses with a password in them are not supported")
    try:
        found = [ipaddress.ip_address(u.hostname)]
    except ValueError:
        try:
            found = [ipaddress.ip_address(a[4][0]) for a in socket.getaddrinfo(u.hostname, None)]
        except OSError:
            found = []  # behind a proxy only the proxy can look names up
    if u.hostname == "localhost" or any(not a.is_global for a in found):
        raise ValueError(f"{u.hostname} is on this computer or a private network, so it was not opened")
    return u._replace(fragment="").geturl()


def _get(client: httpx.Client, url: str) -> tuple[str, bytes, str]:
    for _ in range(6):
        url = check_url(url)
        with client.stream("GET", url) as r:
            if r.is_redirect:
                url = urljoin(url, r.headers.get("location", ""))
                continue
            if r.status_code in (401, 403, 429):
                raise ValueError(
                    f"The site refused automated access ({r.status_code}). Save the page and add the file."
                )
            if r.status_code >= 400:
                raise ValueError(f"The site returned an error ({r.status_code}) for {url}")
            data = bytearray()
            for chunk in r.iter_bytes():
                data += chunk
                if len(data) > MAX_BYTES:
                    raise ValueError("The file is larger than 200 MB. Download it and add it from disk.")
            return url, bytes(data), r.headers.get("content-type", "")
    raise ValueError("Too many redirects")


def _allowed(client: httpx.Client, url: str, seen: dict[str, RobotFileParser]) -> bool:
    u = urlsplit(url)
    root = f"{u.scheme}://{u.netloc}"
    if root not in seen:
        rp = RobotFileParser()
        try:
            body = _get(client, f"{root}/robots.txt")[1].decode("utf-8", "replace")
            rp.parse([] if body.lstrip().startswith("<") else body.splitlines())
        except ValueError:
            rp.parse([])  # no usable rules file means no rules
        seen[root] = rp
    return seen[root].can_fetch(AGENT, url)


def _ext(url: str, ctype: str) -> str:
    tail = unquote(urlsplit(url).path).rsplit(".", 1)[-1].lower()
    by_type = TYPES.get(ctype.split(";")[0].strip().lower())
    return tail if tail in KNOWN and by_type != "html" else by_type or "html"


def next_link(html: str, url: str) -> str | None:
    tree = LexborHTMLParser(html)
    n = tree.css_first("link[rel=next], a[rel~=next]")
    if n is None:  # many sites only say so in words
        said = lambda a: " ".join((a.attributes.get("aria-label") or a.text() or "").split()).lower().strip(" ›»>→")
        n = next((a for a in tree.css("a[href]") if said(a) in ("next", "next page")), None)
    href = n and n.attributes.get("href")
    to = urljoin(url, href) if href else None
    return to if to and urlsplit(to).netloc == urlsplit(url).netloc and to != url else None


def add(ws: Any, url: str, pages: int = 1) -> dict:
    """Save a page, or a file it points to, and follow its "next page" links up to `pages`."""
    done: list[str] = []
    counts = {"new": 0, "duplicate": 0, "already_known": 0, "failed": 0}
    robots: dict[str, RobotFileParser] = {}
    at: str | None = check_url(url)
    try:
        with httpx.Client(headers={"user-agent": AGENT}, timeout=30, follow_redirects=False) as c:
            while at and len(done) < pages and at not in done:
                if done:
                    time.sleep(PAUSE)
                if not _allowed(c, at, robots):
                    raise ValueError(f"{urlsplit(at).netloc} asks automated tools not to open this page")
                done.append(at)
                final, data, ctype = _get(c, at)
                ext = _ext(final, ctype)
                for k, n in ws.add_page(at, data, ext).items():
                    counts[k] = counts.get(k, 0) + n
                at = next_link(data.decode("utf-8", "replace"), final) if ext == "html" else None
    except httpx.HTTPError as e:
        if not done or not sum(counts.values()):
            raise ValueError(f"Could not reach {urlsplit(url).netloc}: {e}") from e
        return counts | {"pages": len(done), "stopped": str(e), "next": at}
    return counts | {"pages": len(done), "next": at}


# ---- reading ---------------------------------------------------------------
def _tree(html: str) -> LexborHTMLParser:
    return LexborHTMLParser(html)


def _value(n: LexborNode, attr: str | None, base: str) -> str | None:
    v = n.attributes.get(attr) if attr else n.text(separator=" ")
    v = " ".join((v or "").split())
    return text(urljoin(base, v) if v and attr in ("href", "src") else v)


def check_recipe(r: Any) -> dict:
    """{match, name, rows, fields: {name: {css, attr?, n?}}} or {match, name, json, path} for data in a script tag."""
    if not isinstance(r, dict) or not str(r.get("name") or "").strip() or not r.get("match"):
        raise ValueError("A web recipe needs a name and the page address it applies to")
    out: dict = {"match": str(r["match"]), "name": str(r["name"]).strip()}
    if r.get("json"):
        out |= {"json": str(r["json"]), "path": str(r.get("path") or "")}
        selectors = [out["json"]]
    else:
        if not r.get("rows") or not isinstance(r.get("fields"), dict) or not r["fields"]:
            raise ValueError("A web recipe needs a selector for the rows and at least one field")
        out |= {"rows": str(r["rows"]), "fields": {}}
        for k, f in r["fields"].items():
            f = {"css": f} if isinstance(f, str) else dict(f)
            out["fields"][str(k)] = {"css": str(f.get("css") or ""), "attr": f.get("attr"), "n": int(f.get("n") or 0)}
        selectors = [out["rows"], *(f["css"] for f in out["fields"].values() if f["css"])]
    for s in selectors:
        try:
            _tree("<p></p>").css(s)
        except Exception as e:
            raise ValueError(f"Not a valid CSS selector: {s}") from e
    return out


def matches(recipe: dict, label: str) -> bool:
    bare = lambda s: re.sub(r"^https?://", "", s)
    return fnmatch.fnmatchcase(bare(label), bare(recipe["match"]).replace("[", "[[]").replace("?", "[?]"))


def apply(html: str, base: str, r: dict) -> Grid | list[Grid]:
    tree = _tree(html)
    if r.get("json"):
        n = tree.css_first(r["json"])
        try:
            doc = json.loads(n.text() if n else "")
            for k in filter(None, r["path"].split(".")):
                doc = doc[int(k)] if isinstance(doc, list) else doc[k]
            grids = from_doc(doc, "web")
        except (ValueError, KeyError, IndexError, TypeError) as e:
            raise Unreadable(
                f"Recipe “{r['name']}” found no data at {r['path'] or r['json']}", "needs_extraction"
            ) from e
        for g in grids:
            g.sheet = f"{r['name']}.{g.sheet}" if g.sheet else r["name"]
        return grids
    rows = []
    for rec in tree.css(r["rows"]):
        line = []
        for f in r["fields"].values():
            hits = rec.css(f["css"]) if f["css"] else [rec]
            line.append(_value(hits[f["n"]], f["attr"], base) if len(hits) > f["n"] else None)
        rows.append(line)
    if not any(any(x) for x in rows):
        raise Unreadable(f"Recipe “{r['name']}” found nothing on this page", "needs_extraction")
    return Grid(r["name"], "web", rows, list(range(1, len(rows) + 1)), header=list(r["fields"]))


# ---- finding repeated records ----------------------------------------------
def _sig(n: LexborNode, depth: int = 3) -> str:
    cls = [c for c in (n.attributes.get("class") or "").split() if re.fullmatch(r"[A-Za-z][\w-]*", c)]
    varies = re.compile(r"(^|[-_])(first|last|odd|even|active|selected|\d+)$")
    return ".".join([n.tag, *[c for c in cls if not varies.search(c)][:depth]])


def _leaves(rec: LexborNode) -> list[tuple[str, LexborNode]]:
    """Elements that hold text of their own, with the chain of tags and classes leading to them."""
    out: list[tuple[str, LexborNode]] = []

    def walk(n: LexborNode, chain: str) -> None:
        kids = [c for c in n.iter() if c.tag not in CHROME]
        own = "".join(c.text(deep=False) or "" for c in n.iter(include_text=True) if c.tag == "-text").strip()
        if chain and own:
            out.append((chain, n))
            if all(c.tag in INLINE for c in n.css("*") if c is not n and c.tag != n.tag):
                return  # its text already includes what is inside
        for c in kids:
            walk(c, f"{chain} > {_sig(c)}" if chain else _sig(c))

    walk(rec, "")
    return out


def _name(chain: str, node: LexborNode, label: str | None) -> str:
    if label:
        return label
    for raw in (node.attributes.get("itemprop"), node.attributes.get("data-label")):
        if raw:
            return raw
    last = chain.split(" > ")[-1].split(".")
    if len(last) > 1:
        said = re.sub(r"[-_]+", " ", last[-1].split("__")[-1])
        return "title" if re.fullmatch(r"h[1-6]", last[0]) or re.fullmatch(r"h[1-6]", said) else said
    above = chain.split(" > ")[-2:-1]
    if above and re.match(r"h[1-6]\b", above[0]):
        return "title"
    named = {"a": "link text", "time": "date"} | dict.fromkeys(["h1", "h2", "h3", "h4", "h5"], "title")
    return named.get(last[0], "text")


def detect(html: str, base: str) -> dict | None:
    """The strongest run of similar blocks on the page, as a recipe. None when nothing repeats convincingly."""
    tree = _tree(html)
    tree.strip_tags(list(CHROME))
    if not tree.body:
        return None
    groups: dict[str, int] = {}
    for parent in tree.body.css("*"):
        kids = list(parent.iter())
        if len(kids) < 4:
            continue
        # Fewer classes give a wider net: sites often mark item types with extra classes.
        for depth in (1, 2, 3):
            for sig, n in Counter(_sig(k, depth) for k in kids).items():
                css = sig if "." in sig else f"{_sig(parent)} > {sig}"
                if n >= 4 and css not in groups:
                    groups[css] = sum(len((k.text() or "").strip()) for k in kids if _sig(k, depth) == sig)
    best: tuple[float, dict] | None = None
    for css in sorted(groups, key=lambda c: -groups[c])[:40]:
        recs = tree.css(css)
        if any(r.css_first(css) not in (None, r) for r in recs):
            continue  # blocks inside blocks would count things twice
        seen: Counter[tuple[str, int]] = Counter()
        first: dict[tuple[str, int], LexborNode] = {}
        texts: dict[tuple[str, int], list[str]] = {}
        for rec in recs:
            nth: Counter[str] = Counter()
            for chain, n in _leaves(rec):
                key = (chain, nth[chain])
                nth[chain] += 1
                seen[key] += 1
                first.setdefault(key, n)
                texts.setdefault(key, []).append(" ".join((n.text(separator=" ") or "").split()))
        fields: dict[str, dict] = {}
        repeats = 0
        label = None
        for key in sorted(seen, key=lambda k: list(first).index(k)):
            if seen[key] < max(3, len(recs) * 0.4):
                continue
            if len(set(texts[key])) == 1 and seen[key] > 3:  # the same words on every item: a label for what follows
                label = texts[key][0].rstrip(": ")[:60] or None
                continue
            name = base_name = _name(key[0], first[key], label).strip() or "text"
            label = None
            i = 2
            while name in fields:
                name, i = f"{base_name} {i}", i + 1
            repeats += i > 2
            fields[name] = {"css": key[0], "attr": None, "n": key[1]}
        links = [a for r in recs if (a := r.css_first("a[href]"))]
        if len(links) >= len(recs) * 0.8 and len({a.attributes["href"] for a in links}) > len(links) * 0.8:
            fields["link"] = {"css": "a[href]", "attr": "href", "n": 0}
        if len(fields) < 2:
            continue
        recipe = {"match": base, "name": "items", "rows": css, "fields": fields}
        got = apply(tree.html, base, recipe)
        full = sum(v is not None for row in got.rows for v in row) / (len(got.rows) * len(fields))
        varied = len({tuple(r) for r in got.rows}) / len(got.rows)
        score = len(got.rows) ** 0.5 * min(len(fields) - repeats, 12) * full * varied
        if varied > 0.6 and full > 0.5 and (best is None or score > best[0]):
            best = (score, recipe)
    return best[1] if best else None


def _linked_data(tree: LexborHTMLParser) -> list[Grid]:
    """schema.org records that sites publish for search engines."""
    found: dict[str, list[dict]] = {}

    def take(x: Any) -> None:
        if isinstance(x, list):
            for i in x:
                take(i)
        elif isinstance(x, dict):
            kind = x.get("@type")
            kind = kind[0] if isinstance(kind, list) and kind else kind
            for k in ("@graph", "itemListElement", "item", "mainEntity"):
                if isinstance(x.get(k), (list, dict)):
                    take(x[k])
            if isinstance(kind, str) and kind not in SITE_FURNITURE and not kind.endswith(("Article", "List")):
                found.setdefault(kind, []).append({k: v for k, v in x.items() if not k.startswith("@")})

    for s in tree.css('script[type="application/ld+json"]'):
        try:
            take(json.loads(s.text()))
        except (json.JSONDecodeError, RecursionError):
            continue
    out = []
    for kind, recs in found.items():
        for g in from_doc(recs, "web"):
            g.sheet = f"{kind}.{g.sheet}" if g.sheet else kind
            g.parent = None if g.parent is None else g.parent + len(out) - [x.sheet for x in out].count(None)
            out.append(g)
    return out


# ---- articles --------------------------------------------------------------
_lock = threading.Lock()


@cache
def _webxtract() -> Any:
    """webxtract (MIT, Tae Kim) finds the title, authors, date and body of an article with small local models."""
    import brotli
    from py_mini_racer import MiniRacer

    src = (Path(__file__).parent / "vendor/webxtract/webxtract-0.0.6.js").read_text(encoding="utf-8")
    blobs = [
        [*brotli.decompress(base64.b64decode(b))] for b in re.findall(r'\w+\(Buffer\.from\("([A-Za-z0-9+/=]+)"', src)
    ]
    src = re.sub(r'import\{brotliDecompressSync as (\w+)\}from"node:zlib";', r"const \1=x=>x;", src)
    n = iter(range(len(blobs)))
    src = re.sub(r'(\w+)\(Buffer\.from\("[A-Za-z0-9+/=]+","base64"\)\)', lambda m: f"BLOB[{next(n)}]", src)
    src = re.sub(r"export\{.*?(\w+) as extract,.*?\};?\s*$", r"globalThis.__extract=\1;", src, flags=re.S)
    js = MiniRacer()
    atexit.register(js.close)  # left to the interpreter, closing waits for ever
    js.eval(HOST + f"const BLOB={json.dumps(blobs)}.map(bytes);")
    js.eval("(()=>{" + src + "})()")
    return js


# The few browser features webxtract expects. It is given no network, disk or timers.
HOST = r"""
globalThis.performance={now:()=>Date.now()};
const bytes=a=>{const u=Uint8Array.from(a);u.toString=()=>{let s='',i=0;while(i<u.length){const b=u[i++];
 if(b<128)s+=String.fromCharCode(b);
 else if(b<224)s+=String.fromCharCode((b&31)<<6|u[i++]&63);
 else if(b<240)s+=String.fromCharCode((b&15)<<12|(u[i++]&63)<<6|u[i++]&63);
 else s+=String.fromCodePoint((b&7)<<18|(u[i++]&63)<<12|(u[i++]&63)<<6|u[i++]&63)}return s};return u};
globalThis.TextEncoder=class{encode(s){const o=[];for(const ch of String(s)){const c=ch.codePointAt(0);
 if(c<128)o.push(c);else if(c<2048)o.push(192|c>>6,128|c&63);else if(c<65536)o.push(224|c>>12,128|c>>6&63,128|c&63);
 else o.push(240|c>>18,128|c>>12&63,128|c>>6&63,128|c&63)}return Uint8Array.from(o)}};
globalThis.TextDecoder=class{decode(u){return bytes(u||[]).toString()}};
globalThis.atob=s=>{const A='ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/';let o='',b=0,n=0;
 for(const c of s.replace(/[=\s]/g,'')){b=b<<6|A.indexOf(c);n+=6;if(n>=8){n-=8;o+=String.fromCharCode(b>>n&255)}}return o};
globalThis.URL=class{constructor(u,base){let m=/^([a-z][\w+.-]*:)(?:\/\/([^\/?#]*))?([^?#]*)(\?[^#]*)?(#.*)?$/i.exec(u);
 if(!m){if(!base)throw new TypeError('Invalid URL');const b=new URL(base);
  if(u.startsWith('//'))return new URL(b.protocol+u);
  const p=u.startsWith('/')?u:u.startsWith('?')?b.pathname+u:u.startsWith('#')?b.pathname+b.search+u:b.pathname.replace(/[^\/]*$/,'')+u;
  return new URL(b.protocol+'//'+b.host+p)}
 this.protocol=m[1].toLowerCase();this.host=(m[2]||'').replace(/^.*@/,'').toLowerCase();
 const seg=[];for(const s of (m[3]||'/').split('/')){if(s==='..'){if(seg.length>1)seg.pop()}else if(s!=='.')seg.push(s)}
 this.pathname=seg.join('/')||'/';this.search=m[4]||'';this.hash=m[5]||'';
 const q=(this.search.slice(1)).split('&').filter(Boolean).map(x=>x.split('=').map(y=>{try{return decodeURIComponent(y.replace(/\+/g,' '))}catch{return y}}));
 this.searchParams={get:k=>{const f=q.find(x=>x[0]===k);return f?f[1]??'':null},has:k=>q.some(x=>x[0]===k),
  set:(k,v)=>{const f=q.find(x=>x[0]===k);f?f[1]=v:q.push([k,v]);this.search='?'+q.map(x=>x.map(encodeURIComponent).join('=')).join('&')}}}
 get hostname(){return this.host.replace(/:\d+$/,'')} get origin(){return this.protocol+'//'+this.host}
 get href(){return this.protocol+(this.host||/^https?:$/.test(this.protocol)?'//'+this.host:'')+this.pathname+this.search+this.hash}
 toString(){return this.href}};
"""


def article(html: str, url: str) -> dict:
    from py_mini_racer import JSEvalException

    with _lock:
        try:
            js = _webxtract()
            js.eval(
                f"globalThis.__out=null;__extract({json.dumps(html)},{{url:{json.dumps(url or None)}}})"
                ".then(r=>{__out=JSON.stringify(r)},e=>{__out=JSON.stringify({error:String(e&&e.message||e)})});0",
                timeout_sec=30,
            )
            for _ in range(200):
                if out := js.eval("__out"):
                    return json.loads(out)
                time.sleep(0.005)
        except (JSEvalException, RuntimeError, TimeoutError) as e:
            return {"error": str(e)[:200]}
    return {"error": "timed out"}


def read(html: str, label: str, recipes: list[dict]) -> list[Grid]:
    """Everything worth taking from a page that has no ordinary tables, or that a recipe covers."""
    base = label if label.startswith("http") else ""
    if recipes:
        out: list[Grid] = []
        for r in recipes:
            got = apply(html, base, r)
            for g in got if isinstance(got, list) else [got]:
                g.parent = None if g.parent is None else g.parent + len(out)
                out.append(g)
        return out
    tree = _tree(html)
    if grids := _linked_data(tree):
        return grids
    art = article(html, base)
    found = detect(html, base)
    if found:
        g = apply(html, base, found)
        listed = sum(len(v) for row in g.rows for v in row if v and not v.startswith("http"))
        if not art.get("isArticle") or listed > 0.5 * len(art.get("bodyText") or ""):
            g.meta["auto"] = {"kind": "items", "recipe": found}
            return [g]
    if art.get("isArticle"):
        sure = lambda k, v: v if (art.get(k) or 0) >= 0.5 else None
        row = {
            "title": sure("titleConfidence", art.get("title")),
            "authors": "; ".join(art.get("authors") or []) or None,
            "published": sure("publishedAtConfidence", art.get("publishedAt")),
            "page": base or None,
            "text": art.get("bodyText"),
        }
        return [Grid("article", "web", [[text(v) for v in row.values()]], [1], header=[*row],
                     meta={"auto": {"kind": "article"}})]  # fmt: skip
    scripts = len(tree.css("script"))
    tree.strip_tags(["script", "style", "noscript", "template"])
    if scripts and len((tree.body.text() if tree.body else "").strip()) < 300:
        raise Unreadable(
            "This page builds its content in the browser, so the saved copy has almost no text", "needs_extraction"
        )
    raise Unreadable("No table, list of items or article found on this page", "needs_extraction")


# ---- what Claude sees ------------------------------------------------------
def outline(html: str, base: str, find: str = "", offset: int = 0, limit: int = 24_000) -> dict:
    """A page reduced to tags, classes and short text, so selectors can be written against it."""
    tree = _tree(html)
    data = []
    for i, s in enumerate(tree.css('script[type*="json"]')):
        try:
            doc = json.loads(s.text())
        except (json.JSONDecodeError, RecursionError):
            continue
        lists: list[str] = []

        def walk(x: Any, path: str, depth: int, lists: list[str] = lists) -> None:
            if isinstance(x, list) and len(x) > 1 and isinstance(x[0], dict):
                lists.append(f"{path or '(top)'}: {len(x)} records with {list(x[0])[:12]}")
            if depth < 8 and isinstance(x, dict):
                for k, v in x.items():
                    walk(v, f"{path}.{k}" if path else k, depth + 1)

        walk(doc, "", 0)
        sid = s.attributes.get("id")
        data.append({"css": f"script#{sid}" if sid else f"script[type*=json] (number {i + 1})", "lists": lists[:20]})
    tree.strip_tags(["script", "style", "noscript", "template", "svg", "iframe"])
    lines: list[str] = []

    def show(n: LexborNode, d: int) -> None:
        own = " ".join("".join(c.text(deep=False) or "" for c in n.iter(include_text=True) if c.tag == "-text").split())
        a = {k: v for k, v in n.attributes.items() if k in ("id", "href", "itemprop", "data-label", "rel", "datetime")}
        cls = "." + ".".join((n.attributes.get("class") or "").split()) if n.attributes.get("class") else ""
        extra = "".join(f' {k}="{(v or "")[:120]}"' for k, v in a.items())
        lines.append(f"{' ' * min(d, 20)}{n.tag}{cls}{extra}{': ' + own[:160] if own else ''}")
        for c in n.iter():
            show(c, d + 1)

    if tree.body:
        show(tree.body, 0)
    if find:
        near: set[int] = set()
        for i, ln in enumerate(lines):
            if find.lower() in ln.lower():
                near |= set(range(max(0, i - 12), min(len(lines), i + 25)))
        lines = [lines[i] for i in sorted(near)]
    body = "\n".join(lines)
    return {
        "page": base,
        "total_characters": len(body),
        "offset": offset,
        "outline": body[offset : offset + limit],
        "embedded_data": data,
        "detected": detect(html, base),
    }


def links(html: str, base: str) -> set[str]:
    return {
        urljoin(base, h).split("#")[0] for a in _tree(html).css("a[href]") if (h := (a.attributes.get("href") or ""))
    }
