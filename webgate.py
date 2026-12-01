#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
墨铎 · 联网网关（webgate）
==========================
「匣藏墨于内，铎采言于外」——墨匣收着本地模型，墨铎负责出去把网页采回来。
名字出自《尚书·胤征》「每岁孟春，遒人以木铎徇于路」：遒人摇铎沿路采言，
跟"检索 → 抓正文 → 塞进上下文"是同一件事。

一个文件两种活：
  1) 替代 `python -m http.server`，把 D:\\ai\\ui 端出去（同一个 8765）；
  2) 给页面提供联网接口，让本地模型能"看到"真实网页。

接口（全部 POST，JSON；浏览器走会话 cookie + CSRF 头，命令行走 X-Mozha-Token，见下面的「鉴权」段）：
  /api/health   {}                       -> {ok, auth, engine, ui, ollama}   免会话
  /api/research {q, urls?, depth}        -> {query, engine, took, results:[{i,title,url,snippet,text,chars,date,err}]}
  /api/read     {url, max?}              -> {title, url, text, chars, date}
  /api/engines  {}                       -> 各搜索引擎连通性自检（用中文多词探针，判 ok/degraded/empty）
  /api/logout   {all?}                   -> {ok, killed}  吊销会话并清 cookie
  /api/agent/*  {..}                     -> 墨役：tool_calls 转发 Ollama / 执行单个工具 / 读配置

只用标准库。搜索：360 → 必应 → 百度 → 必应 RSS → ddg，中文查询必须带引号/+ 保护符，
否则必应中国索引会拆词只认首词（"国产开源大模型"能返回国产影视站）。抓正文用自写的 HTML 去标签器。

文件地图（行号会漂，动手前按 banner 关键词搜；这是 2026-11-28 的样子）
  ~  80  [取网页]      http_get / decode_body / TextExtract / extract_page / 页缓存
  ~ 206  [搜索]        查询变体、bigram 覆盖率、五个引擎（360 打头，ddg 兜底）
  ~ 454  search()      多引擎合并：墙上时间预算、失败冷却、去重、相关性过滤
  ~ 520  [检索编排]    research()：择词 → 搜 → 抓正文 → 覆盖率筛 → 按字数预算截
  ~ 738  [墨役]        配置、审计、白名单、备份、21 个工具的实现
  ~1709  [工具声明]    TOOL_SPECS 单表，加工具只改这里
  ~1892  [鉴权]        令牌、Host/Origin 白名单、BOOT_JS 注入
  ~1967  [HTTP 层]     Handler：路由、静态页、/api/*
  ~2185  main()        起 ThreadingHTTPServer

加一个新工具的顺序：写 tool_xxx(args) 返回 (out, err) → TOOL_SPECS 里加一行。
前端不用动——envPrimer 的工具名是从 /api/agent/config 读的，不是手抄的。
"""
import base64
import fnmatch
import gzip
import hmac
import io
import ipaddress
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from html.parser import HTMLParser
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

UI_DIR = os.path.dirname(os.path.abspath(__file__)) + os.sep + "ui"
if not os.path.isdir(UI_DIR):
    UI_DIR = "D:\\ai\\ui"

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
BASE_HEADERS = {
    "User-Agent": UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    "Accept-Encoding": "gzip",
    "Connection": "close",
}
TIMEOUT = 12
CACHE_TTL = 600
_cache = {}
_cache_lock = threading.Lock()
_blocked = {}          # 引擎名 -> 解禁时间戳（被验证码/限流后冷却）
_fails = {}            # 引擎名 -> 连续失败次数


def _mark_blocked(name, secs=900):
    _blocked[name] = time.time() + secs


def _is_blocked(name):
    return time.time() < _blocked.get(name, 0)


def _blocked_left(name):
    return max(0, int(_blocked.get(name, 0) - time.time()))


# ----------------------------------------------------------------- 取网页
def http_get(url, timeout=TIMEOUT, max_bytes=3 * 1024 * 1024):
    req = urllib.request.Request(url, headers=BASE_HEADERS)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read(max_bytes)
        if r.headers.get("Content-Encoding", "").lower() == "gzip":
            try:
                raw = gzip.decompress(raw)
            except OSError:
                pass
        ctype = (r.headers.get("Content-Type") or "").lower()
        charset = None
        m = re.search(r"charset=([\w-]+)", ctype)
        if m:
            charset = m.group(1)
        return raw, ctype, charset, r.geturl()


def decode_body(raw, charset):
    if not charset:
        head = raw[:4096].decode("ascii", "ignore")
        m = re.search(r"""charset\s*=\s*["']?([\w-]+)""", head, re.I)
        charset = m.group(1) if m else "utf-8"
    for enc in (charset, "utf-8", "gb18030"):
        try:
            return raw.decode(enc, "replace")
        except (LookupError, UnicodeDecodeError):
            continue
    return raw.decode("utf-8", "replace")


class TextExtract(HTMLParser):
    """粗暴但够用的正文抽取：丢掉 script/style/导航，按块标签断行。"""
    SKIP = {"script", "style", "noscript", "svg", "iframe", "header", "footer",
            "nav", "aside", "form", "template", "button", "select", "canvas"}
    BLOCK = {"p", "div", "br", "li", "ul", "ol", "h1", "h2", "h3", "h4", "h5", "h6",
             "tr", "td", "th", "section", "article", "pre", "blockquote", "dl", "dd", "dt"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.buf = []
        self.skip = 0
        self.in_title = False
        self.title = ""
        self.ogtitle = ""
        self._grab_og = False

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self.skip += 1
        if tag == "title":
            self.in_title = True
        if tag == "meta":
            a = dict(attrs)
            if (a.get("property") or a.get("name") or "").lower() in ("og:title", "twitter:title"):
                self.ogtitle = (a.get("content") or "").strip()
        if tag in self.BLOCK and self.buf:
            self.buf.append("\n")

    def handle_endtag(self, tag):
        if tag in self.SKIP and self.skip:
            self.skip -= 1
        if tag == "title":
            self.in_title = False
        if tag in self.BLOCK:
            self.buf.append("\n")

    def handle_data(self, data):
        if self.in_title:
            self.title += data
            return
        if self.skip:
            return
        self.buf.append(data)

    def text(self):
        s = "".join(self.buf)
        s = s.replace("\r", "\n")
        s = re.sub(r"[ \t\u00a0\u3000]+", " ", s)
        s = re.sub(r"\n[ \t]*", "\n", s)
        # 去掉重复超过 3 次的样板行（导航、面包屑、页脚）
        lines, seen = [], {}
        for ln in s.split("\n"):
            ln = ln.strip()
            if not ln:
                continue
            seen[ln] = seen.get(ln, 0) + 1
            lines.append(ln)
        out = [ln for ln in lines if seen[ln] <= 3 and len(ln) > 1]
        return "\n".join(out)


def extract_page(url, max_chars=3000):
    key = "page|" + url
    hit = _cache_get(key)
    if hit:
        # 缓存里是全文，按本次请求的上限现裁——不能返回上一份被裁过的
        return _clip_page(hit, max_chars)
    raw, ctype, charset, final = http_get(url)
    if ctype and not re.search(r"text/|html|xml|json|plain", ctype):
        raise ValueError("不是网页内容：" + ctype.split(";")[0])
    html = decode_body(raw, charset)
    p = TextExtract()
    try:
        p.feed(html)
    except Exception:
        pass
    title = (p.ogtitle or p.title or "").strip()
    title = re.sub(r"\s+", " ", title)
    text = p.text()
    # 顺手把发布时间捞出来：模型很爱把 2025 年的旧文说成"最近"
    date = ""
    m = re.search(r'<meta[^>]+(?:property|name)=["\'](?:article:published_time|article:modified_time|'
                  r'pubdate|publishdate|og:release_date)["\'][^>]+content=["\']([^"\']+)', html, re.I)
    if m:
        date = m.group(1)[:19]
    if not date:
        m = re.search(r"(20\d{2})[-/年]\s?(\d{1,2})[-/月]\s?(\d{1,2})", text[:2500])
        if m:
            date = "%s-%02d-%02d" % (m.group(1), int(m.group(2)), int(m.group(3)))
    out = {"title": title, "url": final or url, "text": text, "chars": len(text), "date": date}
    _cache_put(key, out)          # 存全文；裁剪放到 _clip_page，别把短请求的截断结果写进缓存
    return _clip_page(out, max_chars)


def _clip_page(pg, max_chars):
    """按本次请求的字数上限现裁。缓存永远存全文，不同 max 的请求不会互相污染。"""
    t = pg.get("text") or ""
    if len(t) <= max_chars:
        return dict(pg, chars=len(t))
    t = t[:max_chars].rstrip() + "\n…（后文截断）"
    return dict(pg, text=t, chars=len(t))


# ----------------------------------------------------------------- 搜索
def _cache_get(key):
    with _cache_lock:
        v = _cache.get(key)
        if not v:
            return None
        ttl = v[2] if len(v) > 2 else CACHE_TTL
        if time.time() - v[0] < ttl:
            return v[1]
    return None


def _cache_put(key, val, ttl=None):
    with _cache_lock:
        if len(_cache) > 400:
            _cache.clear()
        _cache[key] = (time.time(), val, ttl or CACHE_TTL)


def _unwrap_bing(u):
    """bing 有时把真实地址包在 /ck/a?...&u=a1<base64url> 里。"""
    if "bing.com/ck/a" not in u and "/ck/a" not in u:
        return u
    m = re.search(r"[?&]u=a1([A-Za-z0-9_\-]+)", u)
    if not m:
        return u
    b = m.group(1).replace("-", "+").replace("_", "/")
    b += "=" * (-len(b) % 4)
    try:
        return base64.b64decode(b).decode("utf-8", "replace")
    except Exception:
        return u


def _clean(s):
    s = re.sub(r"<[^>]+>", "", s)
    s = (s.replace("&ensp;", " ").replace("&nbsp;", " ").replace("&#0183;", "·")
         .replace("&amp;", "&").replace("&quot;", '"').replace("&#39;", "'")
         .replace("&lt;", "<").replace("&gt;", ">"))
    return re.sub(r"\s+", " ", s).strip()


def _query_variants(q):
    """中文多词查询必须加保护符：bing/360 遇到裸多词会拆词只认首词。
    实测 "国产开源大模型 有哪些" 返回国产影视站，而 "国产开源大模型" 返回正解。
    所以先去掉设问虚词，再给短语加引号 / 用 + 连接。"""
    q = (q or "").strip()
    toks = [t for t in re.split(r"\s+", q) if t]
    VIRTUAL = re.compile(r"^(有?哪些|有?什么|怎[么样]|如何|为什么|是否|能不能|可以吗|多少|几个)$")
    keep = [t for t in toks
            if t.lower() not in STOPWORDS and t not in STOPWORDS and not VIRTUAL.match(t)]
    out = [q]
    if keep and keep != toks:
        out.append(" ".join(keep))
    if len(keep) > 1:
        out.append(" ".join('"%s"' % t if re.search(r"[\u4e00-\u9fa5]", t) else t for t in keep))
        out.append("+".join(keep))
    elif keep and re.search(r"[\u4e00-\u9fa5]", keep[0]) and len(keep[0]) >= 4:
        out.append('"%s"' % keep[0])
    seen, uniq = set(), []
    for v in out:
        if v and v not in seen:
            seen.add(v)
            uniq.append(v)
    return uniq


def _avg_tokens(toks, hits):
    if not toks or not hits:
        return 0.0
    return sum(token_score(toks, h["title"] + " " + h.get("snippet", "")) for h in hits) / float(len(hits))


def _best_variant(fetch_one, q, n, toks, good=0.5):
    """按变体依次试，取核心词命中率最高的一批；命中率打平就取条数多的；够好就停。"""
    best, best_sc = [], -1.0
    for v in _query_variants(q):
        try:
            r = fetch_one(v, n)
        except Exception:
            continue
        if not r:
            continue
        sc = _avg_tokens(toks, r)
        if sc > best_sc + 1e-9 or (abs(sc - best_sc) <= 1e-9 and len(r) > len(best)):
            best, best_sc = r, sc
        if sc >= good:
            break
    return best


def search_so360(q, n=8, toks=None):
    """360 搜索：结果块里带 data-mdurl（真实地址），不用解跳转。"""
    def fetch_one(qq, k):
        out, page = [], 1
        while len(out) < k and page <= 3:
            url = "https://www.so.com/s?q=" + urllib.parse.quote(qq) + ("&pn=%d" % page if page > 1 else "")
            raw, ctype, charset, final = http_get(url, timeout=12)
            if "qcaptcha" in (final or "") or "captcha" in (final or ""):
                raise RuntimeError("360 触发验证码，冷却中")
            html = decode_body(raw, charset)
            if "访问异常" in html[:3000]:
                raise RuntimeError("360 访问异常（限流），冷却中")
            parts = re.split(r'<li class="res-list', html)
            got = 0
            for blk in parts[1:]:
                m = re.search(r'<h3[^>]*class="[^"]*res-title[^"]*"[^>]*>\s*<a[^>]*?data-mdurl="([^"]+)"[^>]*>(.*?)</a>',
                              blk, re.S)
                if not m:
                    continue
                real = m.group(1).replace("&amp;", "&")
                if not real.startswith("http"):
                    continue
                title = _clean(m.group(2))
                sn = (re.search(r'<p[^>]*class="[^"]*res-desc[^"]*"[^>]*>(.*?)</p>', blk, re.S)
                      or re.search(r'class="[^"]*res-desc[^"]*"[^>]*>(.*?)</(?:p|div|span)>', blk, re.S))
                snippet = _clean(sn.group(1))[:240] if sn else ""
                if "广告" in title or snippet.startswith("广告"):
                    continue
                if any(x["url"] == real for x in out):
                    continue
                out.append({"title": title, "url": real, "snippet": snippet})
                got += 1
                if len(out) >= k:
                    break
            if got == 0:
                break          # 这页一条都没有，翻页也没用（省掉两次白跑）
            page += 1
        return out

    return _best_variant(fetch_one, q, n, toks)


def search_baidu(q, n=8, toks=None):
    """百度：href 是 /link?url= 跳转，得逐条跟一次才能拿到真地址。
    先访问首页拿 BAIDUID，否则经常只回一个 2KB 的空壳页。"""
    import http.cookiejar
    cj = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
    try:
        opener.open(urllib.request.Request("https://www.baidu.com/", headers=BASE_HEADERS), timeout=10).read()
    except Exception:
        pass
    url = "https://www.baidu.com/s?wd=" + urllib.parse.quote(q) + "&ie=utf-8&rn=20"
    req = urllib.request.Request(url, headers=dict(BASE_HEADERS, Referer="https://www.baidu.com/"))
    with opener.open(req, timeout=10) as r:
        raw = r.read()
        final = r.geturl()
        if r.headers.get("Content-Encoding", "").lower() == "gzip":
            try:
                raw = gzip.decompress(raw)
            except OSError:
                pass
        html = decode_body(raw, None)
    if "百度安全验证" in html[:4000] or "wappass" in (final or "") or "verify" in (final or ""):
        raise RuntimeError("百度安全验证，冷却中")
    out = []
    for m in re.finditer(r'<h3[^>]*class="[^"]*\bt\b[^"]*"[^>]*>\s*(?:<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>)', html, re.S):
        href, title = m.group(1).replace("&amp;", "&"), _clean(m.group(2))
        if "baidu.com/link?url=" in href:
            href = _resolve_baidu(href)
        if not href.startswith("http") or "baidu.com" in href.split("/")[2]:
            continue
        out.append({"title": title, "url": href, "snippet": ""})
        if len(out) >= n:
            break
    return out


def _resolve_baidu(u, timeout=6):
    try:
        req = urllib.request.Request(u, headers=BASE_HEADERS)
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.geturl()
    except Exception:
        return ""


def search_bing(q, n=8, toks=None):
    def fetch_one(qq, k):
        url = ("https://cn.bing.com/search?q=" + urllib.parse.quote(qq) +
               "&mkt=zh-CN&setlang=zh-Hans&count=%d" % max(k, 10))
        raw, ctype, charset, _ = http_get(url)
        html = decode_body(raw, charset)
        items = re.findall(r'<li class="b_algo".*?</li>', html, re.S)
        out = []
        for it in items:
            m = re.search(r'<h2[^>]*>\s*<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>', it, re.S)
            if not m:
                continue
            href = _unwrap_bing(m.group(1))
            if not href.startswith("http"):
                continue
            title = _clean(m.group(2))
            sn = re.search(r'<p[^>]*>(.*?)</p>', it, re.S)
            snippet = _clean(sn.group(1))[:240] if sn else ""
            out.append({"title": title, "url": href, "snippet": snippet})
            if len(out) >= k:
                break
        return out

    return _best_variant(fetch_one, q, n, toks)


def search_bing_rss(q, n=8, toks=None):
    url = "https://cn.bing.com/search?format=rss&q=" + urllib.parse.quote(q) + "&count=20&mkt=zh-CN"
    raw, ctype, charset, _ = http_get(url)
    xml = decode_body(raw, charset)
    out = []
    for m in re.finditer(r"<item>(.*?)</item>", xml, re.S):
        blk = m.group(1)
        t = re.search(r"<title>(.*?)</title>", blk, re.S)
        l = re.search(r"<link>(.*?)</link>", blk, re.S)
        d = re.search(r"<description>(.*?)</description>", blk, re.S)
        if not (t and l):
            continue
        href = _clean(l.group(1))
        if not href.startswith("http"):
            continue
        out.append({"title": _clean(t.group(1)), "url": href,
                    "snippet": _clean(d.group(1))[:240] if d else ""})
        if len(out) >= n:
            break
    return out


def search_duckduckgo(q, n=8, toks=None):
    """ddg 在本机常超时（HTML 端点被墙），只给 4 秒，失败就熔断。"""
    url = "https://html.duckduckgo.com/html/?q=" + urllib.parse.quote(q)
    raw, ctype, charset, _ = http_get(url, timeout=4)
    html = decode_body(raw, charset)
    out = []
    for m in re.finditer(r'<a[^>]+class="result__a"[^>]+href="([^"]+)"[^>]*>(.*?)</a>', html, re.S):
        href = _clean(m.group(1))
        if href.startswith("//"):
            href = "https:" + href
        if not href.startswith("http"):
            continue
        out.append({"title": _clean(m.group(2)), "url": href, "snippet": ""})
        if len(out) >= n:
            break
    return out


ENGINES = [("so360", search_so360), ("bing", search_bing), ("baidu", search_baidu),
           ("bing-rss", search_bing_rss), ("ddg", search_duckduckgo)]


def search(q, n=8, toks=None, budget=9.0):
    """多引擎合并：360 打头，不够再用百度、必应补，够数就停。
    每个引擎回来先按核心词校验，命中率 0 的整批丢掉（bing 曾把"国产开源大模型"匹配成国产影视站）。
    budget：整轮搜索的墙上时间上限，超了就收工，别为一个补位引擎等到天荒地老。"""
    out, errs, used, dropped = [], [], [], 0
    seen = set()
    ckey = "s|%s|%d|%s" % (q, n, "".join(toks or [])[:40])
    hit = _cache_get(ckey)
    if hit:
        return hit
    t_start = time.time()
    for name, fn in ENGINES:
        if len(out) >= n:
            break
        if time.time() - t_start > budget:
            errs.append("搜索超时 %.1fs，跳过 %s" % (time.time() - t_start, name))
            break
        if _is_blocked(name):
            errs.append("%s: 冷却中（还剩 %ds）" % (name, _blocked_left(name)))
            continue
        # 百度要热身+逐条解跳转，慢；已经捞到一半就不去麻烦它
        if name == "baidu" and len(out) >= max(3, n // 2):
            continue
        # ddg 在本机基本连不上，只有别的引擎几乎没货时才试，免得每轮白等一轮超时
        if name == "ddg" and len(out) >= 3:
            continue
        try:
            res = fn(q, n, toks)
        except Exception as e:
            msg = str(e)
            if "验证码" in msg or "验证" in msg or "限流" in msg:
                _mark_blocked(name)
            else:
                _fails[name] = _fails.get(name, 0) + 1
                if _fails[name] >= 2:
                    _mark_blocked(name, 600)
            errs.append("%s: %s" % (name, (e.__class__.__name__ + " " + msg)[:70]))
            continue
        if not res:
            errs.append("%s: 0 条" % name)
            _fails[name] = _fails.get(name, 0) + 1
            if _fails[name] >= 3:
                _mark_blocked(name, 600)
            continue
        _fails[name] = 0
        if toks:
            keep = [h for h in res if token_score(toks, h["title"] + " " + h.get("snippet", "")) > 0]
            if not keep:
                dropped += len(res)
                errs.append("%s: %d 条全部与查询无关，丢弃" % (name, len(res)))
                continue
            res = keep
        used.append(name)
        for h in res:
            if h["url"] in seen:
                continue
            seen.add(h["url"])
            out.append(h)
            if len(out) >= n:
                break
    result = ("+".join(used) or None), out, errs
    if out:
        _cache_put(ckey, result, ttl=300)
    return result


# ----------------------------------------------------------------- 检索编排
DEPTH = {
    1: {"k": 6, "pages": 3, "per_page": 2400, "budget": 7000, "fetch_budget": 8},    # 常
    2: {"k": 10, "pages": 6, "per_page": 4000, "budget": 16000, "fetch_budget": 15},  # 深
}


def craft_query(text):
    """把用户那句话收拾成搜索词：去代码块、去附件头、去设问虚词、压长度。"""
    s = re.sub(r"```.*?```", " ", text, flags=re.S)
    s = re.sub(r"^文件 [^\n]*：\s*$", " ", s, flags=re.M)
    s = re.sub(r"https?://\S+", " ", s)
    # 设问词会让 bing 把整句当实体，删掉后主题词才浮出来
    s = re.sub(r"(请问|帮我|麻烦|想了解|想知道|告诉我|说一下|说具体|具体点|具体情况|相关信息|"
               r"有哪些|有什么|哪些|怎么样|怎么|如何|为什么|是什么|是不是|能否|可以吗|"
               r"值得关注|值得|推荐|关注一下|名字|时间|最新|吗|呢|吧|啊|的话)", " ", s)
    s = re.sub(r"[？?！!。，,、；;：:…]+", " ", s)
    s = re.sub(r"(?<=[\s])(和|与|及|或|等|的|了)(?=[\s]|$)", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    if len(s) > 160:
        s = s[:80] + " " + s[-60:]
    return s[:200]


def _bigrams(s):
    s = re.sub(r"[^\u4e00-\u9fa5A-Za-z0-9]+", "", s or "")
    return set(s[i:i + 2] for i in range(max(len(s) - 1, 0))) or set(s[:1])


# 这些词在检索词里几乎不携带主题信息，参与打分只会把无关页抬上来
STOPWORDS = {
    "更新", "最新", "版本", "发布", "介绍", "下载", "官网", "什么", "怎么", "如何", "哪些",
    "值得", "关注", "具体", "时间", "名字", "情况", "相关", "问题", "内容", "方面",
    "release", "notes", "update", "updates", "latest", "version", "versions", "new",
    "what", "how", "why", "the", "and", "for", "with", "about",
}


def core_tokens(*queries):
    """从检索词里抽"核心词"：中文 2-8 字串、英文/型号 3 字以上，去掉虚词。
    含虚词的自然语言碎片（"名字和时间""怎么回事"）也丢掉——它们命中不了任何页面，
    只会把打分分母撑大，让真正相关的页拿不到分。"""
    toks, seen = [], set()
    for q in queries:
        for t in re.findall(r"[\u4e00-\u9fa5]{2,8}|[A-Za-z][A-Za-z0-9.+#_-]{2,}", q or ""):
            tl = t.lower()
            if tl in STOPWORDS or tl in seen:
                continue
            if len(t) <= 6 and any(sw in t for sw in STOPWORDS if len(sw) >= 2):
                continue
            if re.match(r"^[年月日号]", t) or t in ("国内", "目前", "最近", "现在"):
                continue
            seen.add(tl)
            toks.append(t)
    return toks[:12]


def relevance(qb, text):
    """查询词 bigram 在文本里的覆盖率，0~1。核心词抽不出来时的兜底。"""
    if not qb:
        return 0.0
    tb = _bigrams(text)
    if not tb:
        return 0.0
    return len(qb & tb) / float(len(qb))


def token_score(toks, text):
    """核心词命中率：命中几个核心词 / 一共几个。比 bigram 抗「release notes」这种噪音。"""
    if not toks:
        return 0.0
    low = (text or "").lower()
    hit = sum(1 for t in toks if t.lower() in low)
    return hit / float(len(toks))


def find_urls(text, limit=3):
    urls = re.findall(r"https?://[^\s<>\"'）)】]+", text)
    out = []
    for u in urls:
        u = u.rstrip(".,;、。")
        if u not in out:
            out.append(u)
        if len(out) >= limit:
            break
    return out


def research(q, urls=None, depth=1, queries=None):
    cfg = DEPTH.get(int(depth or 1), DEPTH[1])
    t0 = time.time()
    qlist = []
    for x in (queries or []):
        x = re.sub(r"\s+", " ", str(x or "")).strip()
        if x and x not in qlist:
            qlist.append(x[:120])
    query = craft_query(q)
    if not qlist and query:
        qlist = [query]

    # 核心词先算出来：搜索层就要用它筛"引擎是否把查询匹配歪了"
    qb = set()
    for qq in qlist[:3]:
        qb |= _bigrams(qq)
    toks = core_tokens(*qlist)

    engine, hits, errs = None, [], []
    seen = set()
    if qlist:
        # 几条检索词并行搜，别串行等（3 条串行实测 36s，并行 10s 出头）；
        # 之前 qlist[:2] 把并发锁死在 2 条，「驰」档拆 1-3 条检索词时第 3 条根本没并行
        with ThreadPoolExecutor(max_workers=min(3, len(qlist))) as ex:
            round_results = list(ex.map(lambda qq: search(qq, cfg["k"], toks), qlist))
        for name, res, e in round_results:
            errs.extend(e)
            if name and not engine:
                engine = name
            for h in res:
                if h["url"] in seen:
                    continue
                seen.add(h["url"])
                hits.append(h)
    if not qlist:
        errs.append("空查询")

    # 一条都没捞到时，退一步用核心词重搜一次（人也会这么干：把问句砍成关键词）
    if not hits and toks:
        fallback = " ".join(toks[:3])
        name, res, e = search(fallback, cfg["k"], toks)
        errs.append("改用核心词重搜：%s -> %s 条" % (fallback, len(res)))
        if name and not engine:
            engine = name
        for h in res:
            if h["url"] in seen:
                continue
            seen.add(h["url"])
            hits.append(h)

    direct = [u for u in (urls or []) if re.match(r"^https?://", u) and egress_ok(u)]

    scored = []
    for h in hits:
        sc = token_score(toks, h.get("title", "") + " " + h.get("snippet", ""))
        if toks:
            sc = max(sc, relevance(qb, (h.get("title", "") + " " + h.get("snippet", ""))) * 0.5)
        else:
            sc = relevance(qb, (h.get("title", "") + " " + h.get("snippet", "")))
        scored.append((sc, h))
    scored.sort(key=lambda x: -x[0])

    targets = []
    for u in direct:
        targets.append({"title": u, "url": u, "snippet": "（用户直接给出的链接）", "score": 1.0})
    for sc, h in scored:
        if h["url"] not in [t["url"] for t in targets]:
            targets.append(dict(h, score=round(sc, 3)))

    def work(t):
        try:
            pg = extract_page(t["url"], max_chars=cfg["per_page"])
            body = pg["text"] or ""
            if len(body) < 300:
                return dict(t, text="", chars=0, err="正文太短（%d 字）" % len(body))
            body_sc = token_score(toks, body[:6000]) if toks else relevance(qb, body[:8000])
            return dict(t, text=pg["text"], title=pg["title"] or t["title"],
                        final_url=pg["url"], chars=pg["chars"],
                        score=round(max(t.get("score", 0), body_sc), 3))
        except Exception as e:
            return dict(t, text="", chars=0, err=e.__class__.__name__ + ": " + str(e)[:90])

    # 分批抓：抓够 pages 篇合格页面就停；403/被墙/离题都不占名额。
    # 再加一道墙上时间闸：被墙的站会一直挂到 timeout（页抓 12s），不能让它拖住整轮。
    MIN_SCORE = 0.34 if toks else 0.12
    need = cfg["pages"] + len(direct)
    deadline = time.time() + cfg.get("fetch_budget", 10)
    pages, idx, fails, off_topic, timed_out = [], 0, [], 0, 0
    with ThreadPoolExecutor(max_workers=6) as ex:
        while idx < len(targets) and len([p for p in pages if p.get("text")]) < need:
            if time.time() > deadline:
                timed_out = len(targets) - idx
                break
            batch = targets[idx: idx + 6]   # 每批 6 个，和 6 个 worker 对齐，别再只开 4 路
            idx += 6
            for p in ex.map(work, batch):
                if not p.get("text"):
                    fails.append(p)
                    continue
                if p.get("score", 0) < MIN_SCORE and not p["url"] in direct:
                    off_topic += 1
                    continue
                pages.append(p)
    errs.extend(["抓取失败 %s（%s）" % (f["url"][:80], f.get("err", "")[:60]) for f in fails[:4]])
    if off_topic:
        errs.append("丢弃离题页 %d 篇（相关度低于 %.2f）" % (off_topic, MIN_SCORE))
    if timed_out:
        errs.append("抓取超时，放弃剩余 %d 个候选" % timed_out)

    # 相关度高的排前面，再按总预算裁剪
    pages.sort(key=lambda p: -p.get("score", 0))
    budget, kept = cfg["budget"], []
    for i, p in enumerate(pages, 1):
        p["i"] = i
        if p.get("text"):
            room = budget - sum(len(x["text"]) for x in kept)
            if room <= 200:
                p["text"] = ""
                p["err"] = "超出上下文预算，未纳入"
            elif len(p["text"]) > room:
                p["text"] = p["text"][:room] + "\n…（截断）"
        kept.append(p)

    return {
        "query": query, "queries": qlist, "engine": engine, "depth": cfg,
        "took": round(time.time() - t0, 2),
        "results": kept, "errors": errs,
        "note": "资料来自公开网页，可能过期或与问题无关；冲突时以多个来源一致的说法为准。",
    }


# ----------------------------------------------------------------- 墨役
# 「墨匣」存着模型，「墨铎」出去取东西，「墨役」替你在本机动手：
# 读文件、写文件、改文件、搜内容、跑命令、跑 Python。
# 它只听模型的 tool_calls，所有动作都要过白名单 / 黑名单 / 备份 / 审计四道关。
ROOT = os.path.dirname(os.path.abspath(__file__))
AGENT_CFG_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "agent-config.json")
WORKSPACE_DIR = os.path.join(ROOT, "work")
# 墨役执行档：0 歇（网关拒绝执行）/ 1 循 / 2 禀 / 3 专。由前端 /api/agent/mode 同步。
# 以前只在前端 localStorage 里，后端完全不知道，拿到会话的脚本能直接调 /api/agent/tool 绕过。
AGENT_MODE = 0

DEFAULT_CFG = {
    "allowed_roots": [os.path.join(ROOT, "work"), r"D:\notes", WORKSPACE_DIR],
    "deny_globs": [r"c:\windows*", r"c:\program files*", r"c:\programdata*",
                   r"*\.ssh*", r"*\.credentials*", r"*\appdata*"],
    "backup_dir": os.path.join(ROOT, ".backup"),
    "audit": os.path.join(ROOT, "agent-audit.jsonl"),
    "run_timeout": 60,
    "max_output": 8000,
    "max_rounds": 8,
    "deny_cmd": [r"remove-item\s+-recurse", r"rm\s+-rf",
                 # 只拦「格式化卷」，别拦 PowerShell 的 Format-Table / Format-List：
                 # 旧写法 \bformat\b 会把所有管道格式化命令一起拒掉
                 r"\bformat(?:\.com)?\s+[a-z]:", r"\bformat-volume\b", r"diskpart",
                 r"\bshutdown\b", r"reg\s+add", r"sc\s+create", r"set-executionpolicy",
                 r"net\s+user", r"takeown", r"icacls", r"invoke-expression", r"\biex\b",
                 r"downloadstring", r"frombase64string", r"start-process\s+.*-verb\s+runas",
                 r"remove-item\s+.*-force"],
    "allow_write": True,
    "allow_run": True,
}


_cfg_cache = {"mtime": None, "cfg": None, "bad": None}


def agent_cfg():
    """读配置。按文件 mtime 缓存（一个工具调用会问四五次，别每次都读盘+深拷贝）；
    改完存盘即生效，不用重启。JSON 写坏了不静默放宽权限——沿用上一份好配置并在 stderr 说一句。"""
    global _cfg_cache
    try:
        mtime = os.path.getmtime(AGENT_CFG_FILE)
    except OSError:
        mtime = None
    if _cfg_cache["cfg"] is not None and mtime == _cfg_cache["mtime"]:
        return dict(_cfg_cache["cfg"])

    cfg = json.loads(json.dumps(DEFAULT_CFG))
    if mtime is None:
        # 首次启动：把默认值落盘，方便直接改
        try:
            os.makedirs(os.path.dirname(AGENT_CFG_FILE) or ".", exist_ok=True)
            with open(AGENT_CFG_FILE, "w", encoding="utf-8") as f:
                json.dump(DEFAULT_CFG, f, ensure_ascii=False, indent=2)
            mtime = os.path.getmtime(AGENT_CFG_FILE)
        except OSError:
            pass
    else:
        try:
            with open(AGENT_CFG_FILE, encoding="utf-8") as f:
                cfg.update(json.load(f))
        except Exception as e:
            if _cfg_cache["bad"] != mtime:
                sys.stderr.write("agent-config.json 解析失败（%s），沿用上一份配置\n" % e)
                _cfg_cache["bad"] = mtime
            if _cfg_cache["cfg"] is not None:
                return dict(_cfg_cache["cfg"])
            return cfg
    _cfg_cache = {"mtime": mtime, "cfg": cfg, "bad": None}
    return dict(cfg)


def _audit(rec):
    cfg = agent_cfg()
    rec = dict(rec, ts=time.strftime("%Y-%m-%dT%H:%M:%S"))
    try:
        os.makedirs(os.path.dirname(cfg["audit"]), exist_ok=True)
        with open(cfg["audit"], "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass


def _norm(p):
    return os.path.abspath(os.path.expandvars(os.path.expanduser(str(p or ""))))


def _denied_path(ap, cfg):
    low = ap.lower().replace("/", "\\")
    for g in cfg.get("deny_globs", []):
        if fnmatch.fnmatch(low, g.lower()):
            return g
    return None


def resolve_path(p, must_exist=False, need_dir=False):
    """白名单校验：返回 (绝对路径, 错误)。写在白名单外的路径一律不执行。"""
    cfg = agent_cfg()
    if not str(p or "").strip():
        return None, "路径为空"
    ap = _norm(p)
    # junction / 符号链接能把白名单根指到别处（work\link -> C:\Windows）。
    # 只比对字符串会被绕过，所以真实路径也要过一遍 denylist 和白名单。
    real = os.path.realpath(ap)
    bad = _denied_path(ap, cfg) or _denied_path(real, cfg)
    if bad:
        return None, "禁止访问该位置（命中 denylist：%s）" % bad
    roots = [os.path.realpath(_norm(r)) for r in cfg.get("allowed_roots", [])]
    inside = any(real == r or real.startswith(r.rstrip("\\") + "\\") for r in roots)
    if not inside:
        return None, "超出白名单。允许的根目录：%s" % "；".join(roots)
    if must_exist and not os.path.exists(ap):
        return None, "不存在：%s" % ap
    if need_dir and os.path.exists(ap) and not os.path.isdir(ap):
        return None, "不是目录：%s" % ap
    return ap, None


def backup_file(ap):
    """写之前先留一份，出问题能捞回来。"""
    cfg = agent_cfg()
    if not os.path.isfile(ap):
        return None
    # 毫秒后缀：同一秒内连写同一个文件很常见，秒级目录会让第二份备份覆盖第一份
    ts = time.strftime("%Y%m%d-%H%M%S") + "-%03d" % (int(time.time() * 1000) % 1000)
    rel = ap.replace(":", "").lstrip("\\")
    dst = os.path.join(cfg["backup_dir"], ts, rel)
    try:
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.copy2(ap, dst)
        return dst
    except Exception:
        return None


BACKUP_RETENTION_DAYS = 30


def prune_backups(retention_days=BACKUP_RETENTION_DAYS):
    """滚动清理 .backup 里的旧快照：只删形如 <backup_dir>/<YYYYMMDD-HHMMSS-mmm> 的
    顶层时间戳目录，且只删超过 retention_days 的。绝不碰 logs/shots/_tmp 或配置、审计。"""
    cfg = agent_cfg()
    root = cfg.get("backup_dir")
    if not root or not os.path.isdir(root):
        return 0
    cutoff = time.time() - retention_days * 86400
    ts_re = re.compile(r"^\d{8}-\d{6}-\d{3}$")
    removed = 0
    try:
        for name in os.listdir(root):
            full = os.path.join(root, name)
            if not os.path.isdir(full) or not ts_re.match(name):
                continue
            try:
                if os.path.getmtime(full) < cutoff:
                    shutil.rmtree(full, ignore_errors=True)
                    removed += 1
            except OSError:
                pass
    except OSError:
        pass
    if removed:
        sys.stderr.write("已清理 %d 个超过 %d 天的旧备份目录\n" % (removed, retention_days))
    return removed


def _cmd_denied(cmd):
    low = (cmd or "").lower()
    for pat in agent_cfg().get("deny_cmd", []):
        if re.search(pat, low):
            return pat
    rx = _policy_regex()
    if rx:
        m = rx.search(cmd or "")
        if m:
            return "risk-gate: " + m.group(0)[:60]
    return None


def _clip(s, cfg=None):
    cfg = cfg or agent_cfg()
    s = str(s or "")
    lim = int(cfg.get("max_output", 8000))
    if len(s) > lim:
        return s[:lim] + "\n…（输出已截断，共 %d 字符）" % len(s)
    return s


def tool_list_dir(args):
    ap, err = resolve_path(args.get("path"), must_exist=True, need_dir=True)
    if err:
        return None, err
    rows, n = [], 0
    with os.scandir(ap) as it:
        entries = sorted(it, key=lambda e: (not e.is_dir(), e.name.lower()))
        for e in entries:
            n += 1
            if n > 300:
                rows.append("…（还有更多，已截断）")
                break
            try:
                st = e.stat()
                if e.is_dir():
                    rows.append("[目录] %s" % e.name)
                else:
                    rows.append("%-46s %10.1f KB  %s" % (e.name, st.st_size / 1024.0,
                            time.strftime("%m-%d %H:%M", time.localtime(st.st_mtime))))
            except OSError:
                rows.append("(无法读取) %s" % e.name)
    return "目录 %s 共 %d 项：\n%s" % (ap, n, "\n".join(rows)), None


def tool_read_file(args):
    ap, err = resolve_path(args.get("path"), must_exist=True)
    if err:
        return None, err
    if os.path.isdir(ap):
        return None, "这是目录，不是文件：%s" % ap
    size = os.path.getsize(ap)
    if size > 4 * 1024 * 1024:
        return None, "文件 %.1f MB，太大，改用 search_text 或指定行范围" % (size / 1048576.0)
    try:
        with open(ap, encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
    except Exception as e:
        return None, "读取失败：%s" % e

    total = len(lines)
    if total == 0:
        return "%s（空文件，0 行）" % ap, None

    cfg = agent_cfg()
    budget = max(1200, int(cfg.get("max_output", 8000)) - 500)   # 给头部和尾部提示留位置
    numbered = args.get("numbered")
    if numbered is None:
        numbered = True
    want = int(args.get("lines") or 0)          # 0 = 读到末尾（仍受 budget 限制）
    if args.get("tail"):
        start = max(1, total - (want if want > 0 else total) + 1)
    else:
        start = max(1, int(args.get("start") or 1))
    if start > total:
        return None, "起始行 %d 超过文件总行数 %d" % (start, total)
    end = total if want <= 0 else min(total, start + want - 1)

    # 按字符预算逐行累加：宁可少返回，也不让 agent_exec 的 _clip 在后面偷偷砍掉尾巴
    body, used, i = [], 0, start
    while i <= end:
        piece = ("%4d| %s" % (i, lines[i - 1])) if numbered else lines[i - 1]
        if body and used + len(piece) > budget:
            break
        body.append(piece)
        used += len(piece)
        i += 1
    shown_end = i - 1

    head = "%s（共 %d 行，已返回 %d–%d 行%s）：\n" % (
        ap, total, start, shown_end,
        "，每行前是行号，编辑时可直接用 line_from/line_to" if numbered else "")
    tail_msg = ""
    rest = total - shown_end
    if rest > 0:
        tail_msg = ("\n…（还有 %d 行没返回：用 start=%d 接着读，或 lines=N 只读一段；"
                    "末尾用 tail=true。一次读不完是常态，别当成读全了。）"
                    % (rest, shown_end + 1))
    return head + "".join(body) + tail_msg, None


_write_hist = {}      # path -> {"text","lines","chars","ts"}
_edit_fails = {}      # path -> 连续失败次数


def _read_text(p):
    try:
        with open(p, encoding="utf-8", errors="replace") as f:
            return f.read()
    except Exception:
        return None


def _detect_eol(path):
    """沿用目标文件原来的行尾；新文件用 LF。
    改一行就把整个 CRLF 文件翻成 LF，是最脏的一种 diff，git 上看着像全文件重写。"""
    try:
        with open(path, "rb") as f:
            head = f.read(65536)
    except OSError:
        return "\n"
    crlf = head.count(b"\r\n")
    if crlf == 0:
        return "\n"
    return "\r\n" if crlf >= (head.count(b"\n") - crlf) else "\n"


def _apply_eol(text, eol):
    return text if eol == "\n" else text.replace("\r\n", "\n").replace("\n", eol)


def _changed_lines(a, b):
    """按行算改动量，返回 (增加, 删除)。"""
    import difflib
    if a is None:
        return (len(b.splitlines()), 0)
    sm = difflib.SequenceMatcher(None, a.splitlines(), b.splitlines())
    add = dele = 0
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag in ("replace", "delete"):
            dele += i2 - i1
        if tag in ("replace", "insert"):
            add += j2 - j1
    return add, dele


def _nlines(s):
    """按 read_file 的口径数行（read_file 用 len(readlines)）：末尾换行不额外算一行。"""
    s = s or ""
    if not s:
        return 0
    return s.count("\n") + (0 if s.endswith("\n") else 1)


def tool_write_file(args):
    cfg = agent_cfg()
    if not cfg.get("allow_write"):
        return None, "配置里关了写操作（agent-config.json → allow_write）"
    p = str(args.get("path") or "").strip()
    if not p:
        hint = ""
        body_len = len(str(args.get("content") or ""))
        if body_len > 1500:
            hint = ("\n内容有 %d 字符，很可能是生成太长、参数被截断，path 字段丢了。"
                    "大文件不要整份重写：先 read_file 拿行号，用 edit_file 的 line_from/line_to 分段改。" % body_len)
        return None, "path 为空：请给绝对路径，例如 D:\\ai\\work\\main.js" + hint
    ap, err = resolve_path(p)
    if err:
        return None, err
    content = str(args.get("content") or "")
    if not content.strip():
        return None, "content 为空：write_file 会整份覆盖，空内容等于清空文件。想清空请显式传 content=\" \" 或用 edit_file 删行。"

    old_text = _read_text(ap) if os.path.isfile(ap) else None
    prev = _write_hist.get(ap)
    mode = (args.get("mode") or "overwrite").lower()
    # append 的落盘结果是「原文 + 片段」；后面所有统计都按最终全文算，
    # 否则会报「100 行 → 4 行，少了 96%」这种假警报，原地踏步检测也会失效
    final = ((old_text or "") + content) if mode == "append" else content

    # 原地踏步检测：5 分钟内重复写同一文件、内容一字不差 → 直接拒绝。
    # 只差 1-2 行不再拦（那往往就是"改个 typo"的正常需求），改成写完附一句提醒。
    step_note = ""
    if prev and time.time() - prev["ts"] < 300:
        if prev["text"] == final:
            return None, ("这次写入和 %d 秒前那次一模一样，等于没改。"
                          "先 read_file 看清现在的文件，再决定到底改哪里。"
                          % int(time.time() - prev["ts"]))
        add0, del0 = _changed_lines(prev["text"], final)
        if add0 + del0 <= 2:
            step_note = ("\n（提醒：和 %d 秒前那版只差 %d 行（+%d/-%d）。如果其实没改到位，"
                         "先 read_file 确认现状；只改一两行用 edit_file 更省。）"
                         % (int(time.time() - prev["ts"]), add0 + del0, add0, del0))

    add, dele = _changed_lines(old_text, final)
    eol = _detect_eol(ap) if old_text is not None else "\n"
    bak = backup_file(ap)
    if old_text is not None and bak is None:
        # 备份失败却仍覆盖 = 无法回滚。宁可拒写，也别让模型把文件改坏后救不回来
        return None, "备份失败，已拒绝覆盖原文件（避免无法回滚）：%s" % ap
    try:
        os.makedirs(os.path.dirname(ap) or ".", exist_ok=True)
        with open(ap, "a" if mode == "append" else "w", encoding="utf-8", newline="") as f:
            f.write(_apply_eol(content, eol))
    except Exception as e:
        return None, "写入失败：%s" % e

    _write_hist[ap] = {"text": final, "lines": _nlines(final),
                       "chars": len(final), "ts": time.time()}

    old_lines = _nlines(old_text) if old_text is not None else 0
    new_lines = _nlines(final)
    msg = "%s %s（本次 %d 字符，全文 %d 行）" % (
        "已追加到" if mode == "append" else "已写入", ap, len(content), new_lines)
    if old_text is not None:
        msg += "\n变化：%d 行 → %d 行（+%d/-%d）" % (old_lines, new_lines, add, dele)
        if old_lines > 4 and new_lines < old_lines * 0.6:
            msg += "\n⚠ 行数少了 %d%%，确认不是把代码写丢了？上一版在 %s" % (
                int((1 - new_lines / max(old_lines, 1)) * 100), bak or "(无备份)")
    else:
        msg += "\n（新文件）"
    if bak:
        msg += "\n原文件备份：" + bak
    return msg + step_note, None


def tool_edit_file(args):
    cfg = agent_cfg()
    if not cfg.get("allow_write"):
        return None, "配置里关了写操作"
    p = str(args.get("path") or "").strip()
    if not p:
        return None, "path 为空：请给绝对路径，例如 D:\\ai\\work\\main.js"
    ap, err = resolve_path(p, must_exist=True)
    if err:
        return None, err
    try:
        with open(ap, encoding="utf-8") as f:
            src = f.read()
    except Exception as e:
        return None, "读取失败：%s" % e
    lines = src.splitlines(keepends=True)
    eol = _detect_eol(ap)
    bak = None

    # 方式一：按行号替换（模型记不住精确空白，但记得住行号）
    lf = args.get("line_from")
    if lf:
        try:
            a = int(lf)
            b = int(args.get("line_to") or a)
        except Exception:
            return None, "line_from / line_to 必须是整数"
        if not (1 <= a <= b <= len(lines)):
            return None, "行号越界：文件共 %d 行，收到 %d-%d" % (len(lines), a, b)
        new_raw = str(args.get("new") or "")
        new_lines = [ln if ln.endswith("\n") else ln + "\n" for ln in new_raw.splitlines()]
        if new_raw == "":
            new_lines = []          # 空字符串 = 删掉这几行
        out = "".join(lines[:a - 1] + new_lines + lines[b:])
        bak = backup_file(ap)
        if bak is None:
            return None, "备份失败，已拒绝修改原文件（避免无法回滚）：%s" % ap
        try:
            with open(ap, "w", encoding="utf-8", newline="") as f:
                f.write(_apply_eol(out, eol))
        except Exception as e:
            return None, "写入失败：%s" % e
        _edit_fails[ap] = 0
        return ("已把第 %d–%d 行（原 %d 行）替换为 %d 行，保存 %s%s" % (
            a, b, b - a + 1, len(new_lines), ap, ("\n原文件备份：" + bak) if bak else "")), None

    # 方式二：按文本替换（old 允许带 "  12| " 这样的行号前缀，会自动剥掉）
    old = str(args.get("old") or "")
    new = str(args.get("new") or "")
    if not old:
        return None, "要么给 old（原文），要么给 line_from/line_to（行号）"

    def strip_numbers(t):
        return "".join(re.sub(r"^\s*\d+\|\s?", "", ln, flags=re.M) if re.match(r"^\s*\d+\|", ln) else ln
                       for ln in t.splitlines(keepends=True))

    candidates = [old, strip_numbers(old)]
    hit = None
    for cand in candidates:
        if cand and src.count(cand):
            hit = cand
            break
    if hit is None:
        n = _edit_fails.get(ap, 0) + 1
        _edit_fails[ap] = n
        if n >= 2:
            return None, ("连续 %d 次找不到原文，别再猜了：先 read_file %s，"
                          "拿到行号后用 line_from/line_to 按行改。" % (n, ap))
        # 找不到就把最接近的几行捞出来给模型纠正，而不是只回一句"没找到"
        import difflib
        first = (old.strip().splitlines() or [""])[0].strip()
        flat = [ln.rstrip("\r\n") for ln in lines]
        near = difflib.get_close_matches(first, flat, n=3, cutoff=0.35) if first else []
        hints = []
        for s in near:
            idx = next((i for i, ln in enumerate(flat, 1) if ln == s), None)
            hints.append("  %4d| %s" % (idx or 0, s))
        msg = "没找到要替换的原文，未改动。"
        if hints:
            msg += "\n最接近的几行（请照抄，或改用 line_from/line_to 按行号改）：\n" + "\n".join(hints)
        else:
            msg += "\n建议先 read_file 把文件读回来（带行号），再用 line_from/line_to 按行号替换。"
        return None, msg

    cnt = src.count(hit)
    if cnt > 1 and not args.get("all"):
        return None, "原文出现 %d 次，为避免误改：请给更长的上下文，或加 all=true，或改用 line_from/line_to" % cnt
    bak = backup_file(ap)
    if bak is None:
        return None, "备份失败，已拒绝修改原文件（避免无法回滚）：%s" % ap
    out = src.replace(hit, new) if args.get("all") else src.replace(hit, new, 1)
    try:
        with open(ap, "w", encoding="utf-8", newline="") as f:
            f.write(_apply_eol(out, eol))
    except Exception as e:
        return None, "写入失败：%s" % e
    _edit_fails[ap] = 0
    return "已替换 %d 处并保存 %s%s" % (cnt, ap, ("\n原文件备份：" + bak) if bak else ""), None


def tool_search_text(args):
    ap, err = resolve_path(args.get("path"), must_exist=True)
    if err:
        return None, err
    pat = str(args.get("pattern") or "")
    if not pat:
        return None, "pattern 不能为空"
    by_name = bool(args.get("by_name"))
    exts = args.get("ext")
    limit = int(args.get("limit") or 40)
    budget = float(args.get("budget") or 20)     # 秒：目录很大时别把请求线程卡死
    t0 = time.time()
    hits, scanned, cut = [], 0, ""
    for root, dirs, files in os.walk(ap):
        dirs[:] = [d for d in dirs if d not in (".git", "node_modules", "__pycache__", ".venv", ".backup")]
        for fn in files:
            if len(hits) >= limit:
                cut = "到条数上限"
                break
            if scanned >= 3000:
                cut = "到 3000 文件上限"
                break
            if time.time() - t0 > budget:
                cut = "到 %.0fs 时间预算" % budget
                break
            if exts:
                if not any(fn.lower().endswith("." + e.lower().lstrip(".")) for e in
                           ([exts] if isinstance(exts, str) else exts)):
                    continue
            fp = os.path.join(root, fn)
            scanned += 1
            if by_name:
                if pat.lower() in fn.lower():
                    hits.append(fp)
                continue
            try:
                if os.path.getsize(fp) > 2 * 1024 * 1024:
                    continue
                with open(fp, encoding="utf-8", errors="ignore") as f:
                    for i, line in enumerate(f, 1):
                        if pat in line:
                            hits.append("%s:%d: %s" % (fp, i, line.strip()[:200]))
                            if len(hits) >= limit:
                                break
            except OSError:
                continue
        if cut:
            break
    note = ("，" + cut) if cut else ""
    if not hits:
        return "没有找到「%s」（扫了 %d 个文件%s）" % (pat, scanned, note), None
    return "命中 %d 处（扫了 %d 个文件%s）：\n%s" % (len(hits), scanned, note, "\n".join(hits)), None


def _run_capture(argv, cwd=None, timeout=60):
    """跑子进程并抓输出。超时就连同子进程树一起杀——subprocess 自带的 timeout 只杀外壳
    （powershell/python），它拉起来的服务器会留在后台，下次端口就被占住。
    返回 (stdout_bytes, stderr_bytes, returncode, timed_out)。"""
    proc = subprocess.Popen(argv, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            stdin=subprocess.DEVNULL)
    try:
        out, err = proc.communicate(timeout=timeout)
        return out, err, proc.returncode, False
    except subprocess.TimeoutExpired:
        try:
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                           capture_output=True, timeout=15)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        try:
            out, err = proc.communicate(timeout=5)
        except Exception:
            out, err = b"", b""
        return out, err, proc.returncode, True


def tool_run_cmd(args):
    cfg = agent_cfg()
    if not cfg.get("allow_run"):
        return None, "配置里关了命令执行（agent-config.json → allow_run）"
    cmd = str(args.get("command") or "").strip()
    if not cmd:
        return None, "command 不能为空"
    bad = _cmd_denied(cmd)
    if bad:
        return None, "拒绝执行：命中危险模式「%s」。这类命令请在终端里手动确认后再跑。" % bad
    cwd, err = resolve_path(args.get("cwd") or cfg["allowed_roots"][0])
    if err:
        return None, "工作目录不在白名单：" + err
    t0 = time.time()
    limit = int(cfg.get("run_timeout", 60))
    try:
        out_b, err_b, rc, timed_out = _run_capture(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", _ps_prefix() + _fix_interp(cmd)],
            cwd=cwd, timeout=limit)
    except Exception as e:
        return None, "执行失败：%s" % e
    if timed_out:
        return None, ("命令超时（%ds），已连同子进程一起终止。长驻进程（服务器、watch）改用 run_bg。"
                      % limit)
    out = out_b.decode("utf-8", "replace")
    errout = err_b.decode("utf-8", "replace")
    body = out
    if errout.strip():
        body += ("\n[stderr]\n" + errout)
    if not body.strip():
        body = "（无输出，退出码 %d）" % rc
    head = "[%s] 退出码 %d，%.1fs\n" % (cmd, rc, time.time() - t0)
    return head + body, None


def tool_run_python(args):
    cfg = agent_cfg()
    if not cfg.get("allow_run"):
        return None, "配置里关了执行"
    code = str(args.get("code") or "")
    if not code.strip():
        return None, "code 不能为空"
    bad = _cmd_denied(code)
    if bad:
        return None, "拒绝执行：代码里含「%s」" % bad
    tmpdir = os.path.join(cfg["backup_dir"], "_tmp")
    os.makedirs(tmpdir, exist_ok=True)
    fd, path = tempfile.mkstemp(suffix=".py", dir=tmpdir, text=True)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(code)
        out_b, err_b, rc, timed_out = _run_capture([sys.executable, path], cwd=tmpdir,
                                                   timeout=int(cfg.get("run_timeout", 60)))
        if timed_out:
            return None, "Python 超时（%ds），已连同子进程一起终止" % int(cfg.get("run_timeout", 60))
        out = out_b.decode("utf-8", "replace")
        errout = err_b.decode("utf-8", "replace")
        body = ("[python] 退出码 %d\n" % rc) + out
        if errout.strip():
            body += "\n[stderr]\n" + errout
        return body, None
    except Exception as e:
        return None, "执行失败：%s" % e
    finally:
        try:
            os.remove(path)
        except OSError:
            pass


_METADATA_HOSTS = {"metadata.google.internal", "metadata", "instance-data", "169.254.169.254"}


def _is_blocked_ip(ip_str, allow_loopback=False):
    """SSRF 出口判定：回环/私网/链路本地/组播/保留地址都算「内网」，要拦。"""
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    if allow_loopback and ip.is_loopback:
        return False
    return (ip.is_private or ip.is_loopback or ip.is_link_local or
            ip.is_multicast or ip.is_reserved or ip.is_unspecified)


def egress_ok(url, allow_loopback=False):
    """SSRF 出口策略：拒绝回环/私网/链路本地/云元数据地址。DNS 解析后对每个结果 IP 都验一遍。
    allow_loopback 供本地服务器自检（http_probe/check_page）保留 127.0.0.1 通路，仍拦私网/元数据。"""
    u = urllib.parse.urlparse(url)
    host = (u.hostname or "").lower().rstrip(".")
    if not host:
        return False
    if host in _METADATA_HOSTS or host.endswith(".internal") or host.endswith(".local"):
        return False
    try:
        ipaddress.ip_address(host)
        is_ip = True
    except ValueError:
        is_ip = False
    if is_ip:
        return not _is_blocked_ip(host, allow_loopback)
    try:
        infos = socket.getaddrinfo(host, u.port or (443 if u.scheme == "https" else 80),
                                   type=socket.SOCK_STREAM)
    except Exception:
        return False
    for info in infos:
        if _is_blocked_ip(info[4][0], allow_loopback):
            return False
    return True


def tool_web_fetch(args):
    u = str(args.get("url") or "")
    if not re.match(r"^https?://", u):
        return None, "只接受 http(s) 链接"
    if not egress_ok(u):
        return None, "拒绝访问本机/内网地址（SSRF 防护）：" + u
    pg = extract_page(u, max_chars=int(args.get("max") or 4000))
    return "%s\n%s\n\n%s" % (pg.get("title") or u, pg.get("url") or u, pg.get("text") or ""), None


# ---- 可选外部能力：找不到就自动禁用，不影响主体 ----
# 想要就用环境变量指过去；都没配的话，对应工具会返回「未安装」，不会崩。
NODE_EXE = os.environ.get("MOHE_NODE") or (shutil.which("node") or "")
WD_LINT = os.environ.get("MOHE_WD_LINT", "")
MEM_PS1 = os.environ.get("MOHE_MEM_PS1", "")
RISK_POLICY = os.environ.get("MOHE_RISK_POLICY", "")
_policy_re = None
_policy_patterns = None


def _risk_policy_patterns():
    """从 risk-gate 的 policy.json 抽出并入墨役的规则模式（R1/R2/R3/R6/R7/R8），
    返回原始 pattern 字符串列表。R8（子进程）以前漏了——README 里 subprocess/os.system
    明明列在危险清单里，后端却拦不住；补上，和前端口径一致。"""
    global _policy_patterns
    if _policy_patterns is not None:
        return _policy_patterns
    pats = []
    try:
        with open(RISK_POLICY, encoding="utf-8") as f:
            pol = json.load(f)
        keep = {"R1", "R2", "R3", "R6", "R7", "R8"}   # 破坏性 / 仓库历史 / 系统 / 下载即执行 / 强杀 / 子进程
        for r in pol.get("rules", []):
            if r.get("id") in keep and r.get("pattern"):
                pats.append(r["pattern"])
    except Exception:
        pass
    _policy_patterns = pats
    return pats


def _policy_regex():
    """把 risk-gate 的规则并进来，让墨役和 DSH 自己的闸门口径一致。"""
    global _policy_re
    if _policy_re is not None:
        return _policy_re
    pats = _risk_policy_patterns()
    _policy_re = re.compile("|".join("(?:%s)" % p for p in pats), re.I | re.M) if pats else False
    return _policy_re


def deny_patterns():
    """前端 needAsk 和后端 _cmd_denied 共用的唯一危险模式清单（原始正则字符串）。
    前端通过 /api/agent/config 读它，不再手抄一份 DANGER_RE，口径从此只有这一份。"""
    return list(agent_cfg().get("deny_cmd", [])) + _risk_policy_patterns()


def tool_wd_scan(args):
    """复用 dsh-writing-discipline 的扫描器：本地模型写完先自查一遍口语/防御性写作。"""
    text = str(args.get("text") or "")
    if not text.strip():
        return None, "text 为空"
    if not os.path.exists(WD_LINT):
        return None, "找不到 wd-lint.mjs"
    profile = str(args.get("profile") or "unknown")
    try:
        p = subprocess.run([NODE_EXE, WD_LINT, "-", "--json", "-p", profile],
                           input=text.encode("utf-8"), capture_output=True, timeout=40)
    except subprocess.TimeoutExpired:
        return None, "扫描超时"
    out = p.stdout.decode("utf-8", "replace").strip()
    err = p.stderr.decode("utf-8", "replace").strip()
    if not out:
        return None, "扫描器无输出" + (("：" + err[:200]) if err else "")
    return out, None


def tool_mem(args):
    """复用 user-memory：跨会话记住 YG 的偏好、踩过的坑。"""
    if not os.path.exists(MEM_PS1):
        return None, "找不到 mem.ps1"
    action = str(args.get("action") or "recall").lower()
    if action == "remember":
        kind = str(args.get("kind") or "event")
        title = str(args.get("title") or "").strip()
        body = str(args.get("body") or "").strip()
        if not title or not body:
            return None, "remember 需要 title 和 body"
        cmd = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", MEM_PS1,
               "remember", kind, title, body]
        if args.get("tags"):
            cmd += ["-tags", str(args["tags"])]
    else:
        q = str(args.get("query") or "").strip()
        cmd = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", MEM_PS1, "recall", q]
    try:
        p = subprocess.run(cmd, capture_output=True, timeout=40)
    except subprocess.TimeoutExpired:
        return None, "记忆操作超时"
    out = p.stdout.decode("utf-8", "replace").strip()
    err = p.stderr.decode("utf-8", "replace").strip()
    if not out and err:
        return None, err[:400]
    return out or "（无输出）", None


def tool_open_url(args):
    """把网址交给系统默认程序打开——起完本地服务后，模型自己把页面开出来。"""
    u = str(args.get("url") or "").strip()
    if not re.match(r"^(https?://|file:///)", u):
        return None, "只接受 http(s):// 或 file:/// 开头的地址"
    try:
        os.startfile(u)
    except Exception as e:
        return None, "打不开：%s" % e
    return ("已交给系统打开：%s\n（如果是本地服务器，请确认服务已在自己那边跑起来）" % u), None


def tool_shot(args):
    """截屏存盘，返回路径；模型看不见图，但用户能直接看。"""
    try:
        from PIL import ImageGrab
    except Exception as e:
        return None, "截图组件不可用：%s" % e
    d = os.path.join(agent_cfg()["backup_dir"], "shots")
    os.makedirs(d, exist_ok=True)
    name = (str(args.get("name") or "") or time.strftime("%H%M%S")).replace("/", "_")
    p = os.path.join(d, name + ".png")
    try:
        img = ImageGrab.grab()
        img.save(p)
    except Exception as e:
        return None, "截图失败：%s" % e
    return "已截图 %dx%d，存到 %s" % (img.width, img.height, p), None


UI_KEYS = {
    "F5": "{F5}", "Ctrl+R": "^r", "Ctrl+Shift+R": "^+r", "Ctrl+W": "^w",
    "Ctrl+T": "^t", "Ctrl+Tab": "^{TAB}", "Alt+Tab": "%{TAB}",
    "Esc": "{ESC}", "Enter": "{ENTER}", "Space": " ", "Ctrl+S": "^s",
}


def tool_ui_key(args):
    """发一个按键组合给当前活动窗口（只允许白名单里的组合）。"""
    keys = str(args.get("keys") or "").strip()
    if keys not in UI_KEYS:
        return None, "只允许这些组合：%s（防止乱按）" % "、".join(sorted(UI_KEYS))
    ps = ("Add-Type -AssemblyName System.Windows.Forms; "
          "[System.Windows.Forms.SendKeys]::SendWait('%s')" % UI_KEYS[keys])
    try:
        subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps], timeout=15)
    except Exception as e:
        return None, "发送失败：%s" % e
    return "已发送按键 %s（作用在当时的活动窗口）" % keys, None


def tool_window_list(args):
    """列出当前可见的窗口标题，确认浏览器/编辑器到底开没开。"""
    import ctypes
    from ctypes import wintypes
    user32 = ctypes.windll.user32
    rows = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def cb(hwnd, _):
        if not user32.IsWindowVisible(hwnd):
            return True
        n = user32.GetWindowTextLengthW(hwnd)
        if n <= 0:
            return True
        buf = ctypes.create_unicode_buffer(n + 1)
        user32.GetWindowTextW(hwnd, buf, n + 1)
        t = buf.value.strip()
        if t:
            pid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            rows.append("%s  (pid %d)" % (t[:70], pid.value))
        return True

    try:
        user32.EnumWindows(cb, 0)
    except Exception as e:
        return None, "枚举失败：%s" % e
    if not rows:
        return "没有可见窗口", None
    return "当前可见窗口 %d 个：\n%s" % (len(rows), "\n".join(rows[:40])), None


BG_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".backup", "logs")
BG_STATE = os.path.join(BG_DIR, "bg.json")


def _bg_load():
    try:
        with open(BG_STATE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _bg_save(d):
    os.makedirs(BG_DIR, exist_ok=True)
    with open(BG_STATE, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=1)


def _pid_alive(pid):
    import ctypes
    SYNCHRONIZE = 0x00100000
    h = ctypes.windll.kernel32.OpenProcess(SYNCHRONIZE, False, int(pid))
    if not h:
        return False
    ctypes.windll.kernel32.CloseHandle(h)
    return True


def _ps_prefix():
    """墨匣由绝对路径启动，PATH 里通常没有 python/node；执行命令前先补进去。"""
    cand = [os.path.dirname(os.path.abspath(sys.executable))]
    if NODE_EXE:
        cand.append(os.path.dirname(NODE_EXE))
    cand = [c for c in cand if os.path.isdir(c)]
    if not cand:
        return ""
    return "$env:PATH = '%s;' + $env:PATH; " % ";".join(cand)


def _fix_interp(cmd):
    """把命令里的裸 python / python3 指向当前解释器；PowerShell 里带引号的路径要用 & 调用。"""
    py = sys.executable
    return re.sub(r"(^|[\s;&|(])python(?:3)?(?=\s|$)",
                  lambda m: m.group(1) + '& "' + py + '"', cmd)


def tool_run_bg(args):
    """把长驻进程（本地服务器、watch、爬虫）放到后台跑，立刻返回 pid 和日志路径。"""
    cfg = agent_cfg()
    if not cfg.get("allow_run"):
        return None, "配置里关了命令执行（agent-config.json → allow_run）"
    cmd = str(args.get("command") or "").strip()
    if not cmd:
        return None, "command 不能为空"
    bad = _cmd_denied(cmd)
    if bad:
        return None, "拒绝执行：命中危险模式「%s」" % bad
    cwd, err = resolve_path(args.get("cwd") or cfg["allowed_roots"][0])
    if err:
        return None, "工作目录不在白名单：" + err
    if not os.path.isdir(cwd):
        return None, "工作目录不存在：%s" % cwd
    real = _fix_interp(cmd)
    name = re.sub(r"[^\w\u4e00-\u9fa5-]+", "_", str(args.get("name") or "bg"))[:40] or "bg"
    os.makedirs(BG_DIR, exist_ok=True)
    log = os.path.join(BG_DIR, "%s-%s.log" % (name, time.strftime("%H%M%S")))
    flags = 0x00000200 | 0x08000000        # CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW
    try:
        f = open(log, "ab", buffering=0)
        p = subprocess.Popen(["powershell", "-NoProfile", "-NonInteractive", "-Command",
                              _ps_prefix() + real],
                             cwd=cwd, stdout=f, stderr=f, stdin=subprocess.DEVNULL,
                             creationflags=flags)
    except Exception as e:
        return None, "启动失败：%s" % e
    st = _bg_load()
    st[name] = {"pid": p.pid, "cmd": cmd, "cwd": cwd, "log": log,
                "started": time.strftime("%Y-%m-%d %H:%M:%S")}
    _bg_save(st)
    time.sleep(1.5)
    alive = _pid_alive(p.pid)
    tail = ""
    try:
        with open(log, "rb") as lf:
            raw = lf.read()[-1200:]
        for enc in ("utf-8", "gb18030"):
            try:
                tail = raw.decode(enc).strip()
                break
            except UnicodeDecodeError:
                continue
    except Exception:
        pass
    msg = "已在后台启动「%s」\npid %d（%s）\n日志 %s\n命令：%s" % (
        name, p.pid, "仍在运行" if alive else "已退出，看日志", log, cmd)
    if real != cmd:
        msg += "\n实际执行：%s" % real
    if tail:
        msg += "\n输出：\n" + tail
    if not alive:
        return None, msg
    return msg, None


def tool_bg_list(args):
    st = _bg_load()
    if not st:
        return "当前没有后台任务记录", None
    rows = []
    for name, v in st.items():
        alive = _pid_alive(v.get("pid", 0))
        rows.append("%-16s pid %-7s %s  %s\n    日志 %s" % (
            name, v.get("pid"), "运行中" if alive else "已结束", v.get("started", ""), v.get("log")))
    return "后台任务 %d 个：\n%s" % (len(rows), "\n".join(rows)), None


def tool_bg_kill(args):
    st = _bg_load()
    key = str(args.get("name") or args.get("pid") or "").strip()
    if not key:
        return None, "给一个 name 或 pid"
    pid = None
    for name, v in list(st.items()):
        if name == key or str(v.get("pid")) == key:
            pid = v.get("pid")
            st.pop(name, None)
            break
    if not pid:
        # 只允许停自己登记过的后台任务；裸 PID 一律拒绝——否则能 taskkill /F 任意进程
        return None, "没找到这个后台任务：%s（只能停墨役自己起的任务，不能用裸 PID 杀任意进程）" % key
    # 用 taskkill /T 杀整棵树：powershell 只是外壳，真正的 python 是它的子进程
    try:
        r = subprocess.run(["taskkill", "/T", "/F", "/PID", str(pid)],
                           capture_output=True, timeout=15)
    except Exception as e:
        return None, "停止失败：%s" % e
    _bg_save(st)
    msg = r.stdout.decode("gb18030", "replace").strip() or r.stderr.decode("gb18030", "replace").strip()
    return "已停止 pid %s（含子进程）\n%s" % (pid, msg[:300]), None


def tool_port_check(args):
    """看某个本机端口有没有人在监听——模型自己确认服务器起没起，不用问用户。"""
    port = int(args.get("port") or 0)
    if not (0 < port < 65536):
        return None, "端口不合法"
    s = socket.socket()
    s.settimeout(1.5)
    try:
        ok = s.connect_ex(("127.0.0.1", port)) == 0
    finally:
        s.close()
    return ("端口 %d 正在监听" % port) if ok else ("端口 %d 没有服务在监听（服务器可能没起来或已退出）" % port), None


def tool_http_probe(args):
    u = str(args.get("url") or "").strip()
    if not re.match(r"^https?://", u):
        return None, "只接受 http(s) 链接"
    if not egress_ok(u, allow_loopback=True):
        return None, "拒绝访问内网/元数据地址（SSRF 防护，仅放行本机回环）：" + u
    t0 = time.time()
    try:
        req = urllib.request.Request(u, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=8) as r:
            body = r.read(2000).decode("utf-8", "replace")
            return "HTTP %d，%d ms，前 200 字：\n%s" % (
                r.status, int((time.time() - t0) * 1000), body[:200].replace("\n", " ")), None
    except urllib.error.HTTPError as e:
        return "HTTP %d（服务在，但这个路径报错）" % e.code, None
    except Exception as e:
        return None, "连不上：%s（服务没起来？）" % e


EDGE_EXE = r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"


def tool_check_page(args):
    """真·渲染校验：用无头 Edge 打开页面、截图，判断是"有画面"还是"黑屏/白屏"。
    模型没法再拿 HTTP 200 冒充"页面能跑"。"""
    url = str(args.get("url") or "").strip()
    if not re.match(r"^https?://", url):
        return None, "只接受 http(s) 链接，例如 http://localhost:8000/index.html"
    if not egress_ok(url, allow_loopback=True):
        return None, "拒绝访问内网/元数据地址（SSRF 防护，仅放行本机回环）：" + url
    if not os.path.exists(EDGE_EXE):
        return None, "找不到 Edge，无法渲染校验"
    d = os.path.join(BG_DIR, "shots")
    os.makedirs(d, exist_ok=True)
    name = re.sub(r"[^\w\u4e00-\u9fa5-]+", "_", str(args.get("name") or "page"))[:30] or "page"
    shot = os.path.join(d, "%s-%s.png" % (name, time.strftime("%H%M%S")))
    try:
        subprocess.run([EDGE_EXE, "--headless=new", "--disable-gpu",
                        "--hide-scrollbars", "--window-size=1280,800",
                        "--virtual-time-budget=8000",
                        "--screenshot=" + shot, url],
                       capture_output=True, timeout=90)
    except subprocess.TimeoutExpired:
        return None, "无头浏览器超时（90s）"
    except Exception as e:
        return None, "启动无头浏览器失败：%s" % e
    if not os.path.exists(shot):
        return None, "没有生成截图，可能是页面直接崩了"

    try:
        from PIL import Image
        im = Image.open(shot).convert("RGB")
        small = im.resize((160, 100))
        colors = small.getcolors(160 * 100) or []
        uniq = len(colors)
        total = 160 * 100
        dark = sum(c for c, (r, g, b) in colors if r < 15 and g < 15 and b < 15) / float(total)
        bright = sum(c for c, (r, g, b) in colors if r > 240 and g > 240 and b > 240) / float(total)
    except Exception as e:
        return None, "截图分析失败：%s" % e

    if uniq <= 4 or dark > 0.92:
        verdict = "⚠ 疑似黑屏"
        tip = ("页面几乎是纯黑：脚本很可能没执行（importmap 缺失？模块解析失败？）"
               "或 canvas 没创建。截图：%s" % shot)
    elif bright > 0.92:
        verdict = "⚠ 疑似白屏"
        tip = "页面几乎全白：可能是脚本报错后只剩背景。截图：%s" % shot
    else:
        verdict = "✓ 有画面"
        tip = "页面渲染出了内容（颜色种类 %d，暗像素 %.0f%%）。截图：%s" % (uniq, dark * 100, shot)
    return "%s ｜ %s\n%s\n截图 %dx%d" % (url, verdict, tip, im.width, im.height), None


# ----------------------------------------------------------------- 工具声明
# 唯一真源：加一个工具只改这一张表。AGENT_TOOLS（名字→实现）、agent_tool_schemas()
# （喂给模型的 JSON Schema）都从它生成；网页里的工具清单则从 /api/agent/config 读它。
# 以前同一个名字散在四个地方（字典、schema、envPrimer 的字符串、前端摘要分支），加工具必漏一处。
TOOL_SPECS = [
    ("list_dir", tool_list_dir, "列出一个目录下的文件和子目录（含大小、修改时间）", {
        "path": {"type": "string", "description": "目录绝对路径，必须在白名单内"}}, ["path"]),

    ("read_file", tool_read_file,
     "读取文本文件，默认带行号（行号可直接用于 edit_file 的 line_from/line_to）。"
     "一次读不完会明确返回「已返回 a–b 行，还剩 N 行」，用 start 接着读——别把部分当全部。",
     {
        "path": {"type": "string", "description": "文件绝对路径"},
        "start": {"type": "integer", "description": "从第几行开始，默认 1"},
        "lines": {"type": "integer", "description": "读多少行；0 或不填=读到末尾（仍受输出上限约束）"},
        "numbered": {"type": "boolean", "description": "是否带行号，默认 true"},
        "tail": {"type": "boolean", "description": "true 表示读末尾（配合 lines）"}}, ["path"]),

    ("write_file", tool_write_file,
     "把文本写入文件。整份覆盖用 overwrite，追加用 append。目录不存在会自动创建，写前自动备份原文件。"
     "超过三百行的文件别整份重写，用 edit_file 分段改。", {
        "path": {"type": "string", "description": "文件绝对路径"},
        "content": {"type": "string", "description": "完整文本内容"},
        "mode": {"type": "string", "enum": ["overwrite", "append"], "description": "默认 overwrite"}},
     ["path", "content"]),

    ("edit_file", tool_edit_file,
     "改文件。两种方式：① 按行号替换（推荐）——先 read_file 拿到行号，用 line_from/line_to 指定要换掉的行，"
     "new 写新内容，空字符串表示删掉这几行；② 按文本替换——old 必须与原文逐字一致（可带上 read_file 返回的"
     "「 12| 」行号前缀，会自动剥掉）。找不到原文时会返回最接近的几行供你纠正。", {
        "path": {"type": "string"},
        "line_from": {"type": "integer", "description": "起始行号（1 起）"},
        "line_to": {"type": "integer", "description": "结束行号，默认等于 line_from"},
        "old": {"type": "string", "description": "方式②：原样文本"},
        "new": {"type": "string", "description": "替换成的内容"},
        "all": {"type": "boolean", "description": "方式②：是否替换全部出现"}}, ["path"]),

    ("search_text", tool_search_text,
     "在目录里按内容或文件名搜索，返回命中的文件与行号", {
        "path": {"type": "string", "description": "搜索根目录"},
        "pattern": {"type": "string", "description": "要找的文本或文件名片段"},
        "by_name": {"type": "boolean", "description": "true 表示只按文件名匹配"},
        "ext": {"type": "string", "description": "限定后缀，如 ps1 或 py"},
        "limit": {"type": "integer", "description": "最多返回多少条，默认 40"}},
     ["path", "pattern"]),

    ("run_cmd", tool_run_cmd,
     "用 PowerShell 执行一条命令并返回输出。非交互，默认超时 60 秒。"
     "危险命令（删除、格式化、改注册表/服务等）会被拒绝。长驻进程用 run_bg，不要用这个。", {
        "command": {"type": "string", "description": "要执行的 PowerShell 命令"},
        "cwd": {"type": "string", "description": "工作目录，默认白名单第一个根目录"}}, ["command"]),

    ("run_python", tool_run_python,
     "执行一段 Python 代码并返回 stdout/stderr", {
        "code": {"type": "string", "description": "Python 源码"}}, ["code"]),

    ("web_fetch", tool_web_fetch,
     "抓取一个网页并转成纯文本", {
        "url": {"type": "string"},
        "max": {"type": "integer", "description": "最多取多少字符，默认 4000"}}, ["url"]),

    ("wd_scan", tool_wd_scan,
     "检查一段中文写作有没有「AI 味」/防御性写作（套话、对冲、说教、客套开场）。"
     "写完长文或正式稿子后用它自查，返回命中项与修改建议。", {
        "text": {"type": "string", "description": "要检查的文本"},
        "profile": {"type": "string",
                    "enum": ["chat", "report", "readme", "email", "academic", "comment",
                             "gov", "tech", "support", "marketing", "media", "unknown"],
                    "description": "文档类型，默认 unknown"}}, ["text"]),

    ("mem_recall", tool_mem,
     "从长期记忆里按关键词召回：YG 的偏好/禁忌、这类任务的正确工序、这台机器的坑。开工前先查。", {
        "action": {"type": "string", "enum": ["recall"], "description": "固定 recall"},
        "query": {"type": "string", "description": "关键词，空则给画像全景"}}, ["action"]),

    ("mem_remember", tool_mem,
     "把一条值得长期记住的事实写进记忆（工序、踩过的坑、确认过的偏好）。不存密钥/密码/他人隐私。", {
        "action": {"type": "string", "enum": ["remember"], "description": "固定 remember"},
        "kind": {"type": "string", "enum": ["profile", "workflow", "project", "event"]},
        "title": {"type": "string", "description": "短标题"},
        "body": {"type": "string", "description": "正文，要含命令、路径、判据"},
        "tags": {"type": "string", "description": "逗号分隔的标签"}}, ["action", "title", "body"]),

    ("open_url", tool_open_url,
     "用系统默认程序打开一个网址（浏览器）。起完本地服务器、或要让用户直接看到页面时用它，"
     "不要叫用户自己去开。", {
        "url": {"type": "string", "description": "http(s):// 或 file:/// 地址"}}, ["url"]),

    ("shot", tool_shot,
     "截取当前整个屏幕并保存成 PNG，返回路径。用于确认页面真的渲染出来了。", {
        "name": {"type": "string", "description": "文件名（不含后缀），默认用时间"}}, []),

    ("ui_key", tool_ui_key,
     "给当前活动窗口发一个按键组合，例如刷新浏览器、关闭标签。只允许白名单组合。", {
        "keys": {"type": "string", "enum": list(UI_KEYS), "description": "按键组合"}}, ["keys"]),

    ("window_list", tool_window_list,
     "列出当前可见窗口的标题和 pid，用来确认浏览器/编辑器开没开。", {}, []),

    ("run_bg", tool_run_bg,
     "把长驻进程放到后台跑并立刻返回（本地服务器、watch、爬虫）。起服务器必须用这个，"
     "不要用 run_cmd——run_cmd 是同步的，会被 60 秒超时杀掉。", {
        "command": {"type": "string", "description": "要后台运行的命令，如 python -m http.server 8000"},
        "cwd": {"type": "string", "description": "工作目录，默认白名单根目录"},
        "name": {"type": "string", "description": "给这个后台任务起个短名字，便于之后停止"}}, ["command"]),

    ("bg_list", tool_bg_list,
     "列出所有后台任务及其 pid、状态、日志路径", {}, []),

    ("bg_kill", tool_bg_kill,
     "停止一个后台任务（按名字或 pid）", {
        "name": {"type": "string", "description": "后台任务名"},
        "pid": {"type": "integer"}}, []),

    ("port_check", tool_port_check,
     "检查本机某个端口是否在监听，用来确认服务器是否已经起来", {
        "port": {"type": "integer", "description": "端口号"}}, ["port"]),

    ("http_probe", tool_http_probe,
     "请求一个 URL，返回状态码和开头内容。只能证明服务器活着，不能证明页面能跑——"
     "要证明渲染必须用 check_page。", {
        "url": {"type": "string"}}, ["url"]),

    ("check_page", tool_check_page,
     "真·渲染校验：用无头浏览器打开页面并截图，判断是「有画面」还是「黑屏/白屏」。"
     "改完网页必须用它验证，HTTP 200 不算数。", {
        "url": {"type": "string", "description": "http(s) 地址"},
        "name": {"type": "string", "description": "截图文件名前缀"}}, ["url"]),
]

AGENT_TOOLS = {name: fn for name, fn, _desc, _props, _req in TOOL_SPECS}
TOOL_NAMES = [name for name, _fn, _desc, _props, _req in TOOL_SPECS]

# 自检：不许重名，schema 与实现必须一一对应（表里少写一个参数、多写一个函数都会在这里炸）
assert len(TOOL_NAMES) == len(set(TOOL_NAMES)), "TOOL_SPECS 里有重名工具"
assert all(callable(fn) for _n, fn, _d, _p, _r in TOOL_SPECS), "TOOL_SPECS 里有不可调用的实现"


def agent_tool_schemas():
    """从 TOOL_SPECS 生成喂给模型的 tools 数组。改描述/加参数只动上面的表。"""
    out = []
    for name, _fn, desc, props, required in TOOL_SPECS:
        out.append({"type": "function", "function": {
            "name": name,
            "description": desc,
            "parameters": {"type": "object", "properties": props, "required": required},
        }})
    return out


def agent_exec(name, args, auto=False, via="local"):
    fn = AGENT_TOOLS.get(name)
    t0 = time.time()
    if not fn:
        return {"ok": False, "output": "未知工具：%s" % name}
    try:
        out, err = fn(args or {})
    except Exception as e:
        out, err = None, "%s: %s" % (e.__class__.__name__, str(e)[:200])
    ok = err is None
    text = _clip(out if ok else "失败：" + str(err))
    # approve 由服务端判定：只有本机 CLI 通道（via 以 cli 开头）才可能记 auto。
    # HTTP 请求里传什么 auto 都不算数——审计字段不能由调用方自述。
    approve = "auto" if (auto and str(via or "").startswith("cli")) else "user"
    _audit({"tool": name, "args": args, "ok": ok, "ms": int((time.time() - t0) * 1000),
            "chars": len(text), "approve": approve, "via": via})
    return {"ok": ok, "output": text, "tool": name, "ms": int((time.time() - t0) * 1000)}


def ollama_alive(timeout=0.8):
    """真去敲一下 11434。健康检查不能写死 returns ok——那样 launch-ui 的探活就没有鉴别力。"""
    try:
        with urllib.request.urlopen("http://127.0.0.1:11434/api/version", timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8")).get("version") or "ok"
    except Exception:
        return False


def ollama_chat(body, timeout=600):
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(OLLAMA_URL + "/api/chat", data=data,
                                 headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def agent_config_payload():
    """do_GET / do_POST 共用的配置响应体。deny_patterns 下发给前端，
    替代前端手抄的 DANGER_RE；工具清单也是从这里生成，加工具只改 TOOL_SPECS。"""
    cfg = agent_cfg()
    return {"ok": True, "allowed_roots": cfg["allowed_roots"],
            "allow_write": cfg["allow_write"], "allow_run": cfg["allow_run"],
            "max_rounds": cfg["max_rounds"], "backup_dir": cfg["backup_dir"],
            "audit": cfg["audit"], "tools": list(AGENT_TOOLS),
            "deny_patterns": deny_patterns()}


# ----------------------------------------------------------------- 鉴权
# 为什么要这一层：浏览器里任何一个页面（广告、钓鱼站、被挂马的博客）都能跨域
# POST 到 127.0.0.1:8765。以前 end_headers 无条件回 Access-Control-Allow-Origin: *，
# /api/agent/tool 又没有令牌，等于把墨役的读写文件和跑命令接口挂在公网上——
# 危险命令黑名单拦不住，因为请求根本不经过模型。
#
# 现在五道闸（2026-11-29 换成会话 + CSRF，令牌只留给命令行）：
#   1) Host 必须是回环地址（挡 DNS rebinding；静态页也查，因为页面会下发会话 cookie）
#   2) 带 Origin 时必须是同源；Sec-Fetch-Site: cross-site 直接拒（OWASP Fetch Metadata）
#   3) 浏览器通道：HttpOnly 的 mozha_sid + 双提交 CSRF（HMAC(SESSION_KEY, sid)，只认请求头）
#   4) 命令行通道：X-Mozha-Token，值在 webgate.token 里
#   5) POST 必须是 JSON；/api/* 按路径限流
# 只有 /api/health 免会话（launch-ui.ps1 拿它探活，返回内容不含路径和密钥）。
PORT = 8765
OLLAMA_URL = "http://127.0.0.1:11434"
_MAX_CONN = 64                        # 网关并发连接上限：过载直接关连接，别让线程数无上限涨
_conn_sem = threading.BoundedSemaphore(_MAX_CONN)
MAX_BODY = 16 * 1024 * 1024          # 16 MB，够 write_file 写大文件，挡住无上限灌包
OPEN_PATHS = ("/api/health",)
CSP = ("default-src 'self'; "
       "script-src 'self' 'unsafe-inline'; "     # 页面是单文件内联脚本，暂时只能放行 inline
       "style-src 'self' 'unsafe-inline'; "
       "img-src 'self' data: blob:; "
       "font-src 'self' data:; "
       "connect-src 'self'; "
       "object-src 'none'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")

# 每分钟粗略配额：防本机脚本/页面误循环把 Ollama 和检索接口刷爆（不是防外网，外网进不来）
RATE_LIMITS = {"/api/agent/tool": 240, "/api/agent/step": 240,
               "/api/research": 40, "/api/read": 120, "/api/engines": 12,
               "/ollama/api/chat": 120, "/ollama/api/generate": 120,
               "/ollama/api/embed": 240}
_rate = {}
_rate_lock = threading.Lock()


def _rate_ok(path):
    lim = RATE_LIMITS.get(path)
    if not lim:
        return True
    win = int(time.time() // 60)
    key = (path, win)
    with _rate_lock:
        n = _rate.get(key, 0) + 1
        if len(_rate) > 600:
            # 只淘汰过期的窗口，别整表清空——清空等于给限流自己开后门
            for k in [k for k in _rate if k[1] < win - 1]:
                _rate.pop(k, None)
        _rate[key] = n
    return n <= lim
TOKEN_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "webgate.token")


def allowed_origins():
    return {"http://127.0.0.1:%d" % PORT, "http://localhost:%d" % PORT}


def allowed_hosts():
    return {"127.0.0.1:%d" % PORT, "localhost:%d" % PORT}


def _load_token():
    """令牌落盘复用：重启后页面不必换新值，命令行也能读同一个文件。"""
    try:
        with open(TOKEN_FILE, "r", encoding="utf-8") as f:
            t = f.read().strip()
        if len(t) >= 16:
            return t, False
    except Exception:
        pass
    t = secrets.token_urlsafe(24)
    try:
        with open(TOKEN_FILE, "w", encoding="utf-8") as f:
            f.write(t)
        os.chmod(TOKEN_FILE, 0o600)
    except Exception:
        pass
    return t, True


TOKEN, TOKEN_IS_NEW = _load_token()

# ---- 会话：HttpOnly cookie + 双提交 CSRF（OWASP 会话管理 / CSRF 备忘单的做法）----
# 为什么把令牌从页面里挪走：页面里能读到的东西，XSS 都能读走；HttpOnly cookie 读不到。
# 本机是 http，cookie 不能带 Secure（带了浏览器直接不发）；将来上 https 再补。
COOKIE_SID = "mozha_sid"
COOKIE_CSRF = "mozha_csrf"
SESSION_TTL = 12 * 3600                  # 闲置多久失效（滑动）
SESSION_MAX = 24 * 3600                  # 从建立算起最长活多久（绝对上限，两道闸都要有）
MAX_SESSIONS = 500                       # 内存里最多留多少个会话，防止刷 / 把表撑爆
SESSIONS = {}                            # sid -> (建立时间, 最近活动时间)
_sess_lock = threading.Lock()
SESSION_KEY = secrets.token_bytes(32)    # 重启即失效：旧 cookie 会被 403 顶回自动刷新


def _csrf_for(sid):
    return hmac.new(SESSION_KEY, sid.encode("utf-8"), "sha256").hexdigest()[:32]


def _new_session():
    sid = secrets.token_urlsafe(32)
    now = time.time()
    with _sess_lock:
        for k, (created, last) in list(SESSIONS.items()):
            if now - last > SESSION_TTL or now - created > SESSION_MAX:
                SESSIONS.pop(k, None)
        # 清完还超上限：按「最久没活动」淘汰，别让一张表无限长
        if len(SESSIONS) >= MAX_SESSIONS:
            order = sorted(SESSIONS.items(), key=lambda kv: kv[1][1])
            for k, _v in order[:len(SESSIONS) - MAX_SESSIONS + 1]:
                SESSIONS.pop(k, None)
        SESSIONS[sid] = (now, now)
    return sid, _csrf_for(sid)


def _touch_session(sid):
    """两道闸：闲置超过 TTL，或从建立算起超过 SESSION_MAX，都失效。"""
    now = time.time()
    with _sess_lock:
        ent = SESSIONS.get(sid)
        if ent is None:
            return False
        created, last = ent
        if now - last > SESSION_TTL or now - created > SESSION_MAX:
            SESSIONS.pop(sid, None)
            return False
        SESSIONS[sid] = (created, now)
        return True


def _drop_session(sid):
    """吊销一个会话（注销用）。返回是不是真的删掉了。"""
    with _sess_lock:
        return SESSIONS.pop(sid, None) is not None


def _drop_all_sessions():
    """一次踢掉所有会话：换机器、怀疑被人碰过、或者只是想重新发牌。"""
    with _sess_lock:
        n = len(SESSIONS)
        SESSIONS.clear()
    return n


def _cookie_header(name, val, http_only=False, max_age=None):
    """max_age=0 就是让浏览器立刻删掉这个 cookie（注销用）。"""
    age = SESSION_TTL if max_age is None else max_age
    parts = ["%s=%s" % (name, val), "Path=/", "SameSite=Strict", "Max-Age=%d" % age]
    if http_only:
        parts.append("HttpOnly")
    return "; ".join(parts)


# 注入到 index.html 的引导脚本：同源请求补 CSRF 头，值来自非 HttpOnly 的那个 cookie。
# 会话 ID 在 HttpOnly cookie 里，JS 拿不到，外带不走。
BOOT_JS = """<script>
/* 墨匣 · 同源会话引导 —— 由 webgate 在响应时注入，磁盘上的 index.html 不含它 */
(function () {
  function ck(n) {
    var parts = ("; " + document.cookie).split("; " + n + "=");
    return parts.length === 2 ? decodeURIComponent(parts[1].split(";")[0]) : "";
  }
  window.__MOZHA_CSRF__ = ck("mozha_csrf");
  var raw = window.fetch.bind(window);
  window.fetch = function (input, init) {
    init = init || {};
    var url = null;
    try { url = new URL(typeof input === "string" ? input : input.url, location.href); } catch (e) { return raw(input, init); }
    if (url.origin !== location.origin) {           /* 直连 11434 的请求不加头，加了会触发预检被 CORS 挡 */
      return raw(input, init);
    }
    var h = new Headers(init.headers || (input && input.headers) || {});
    if (window.__MOZHA_CSRF__) h.set("X-Mozha-CSRF", window.__MOZHA_CSRF__);
    init.headers = h;
    init.credentials = "same-origin";
    return raw(input, init).then(function (r) {
      if (r.status === 403 && !window.__mozhaReload) {   /* 服务重启过、页面还是旧的：刷一次就好 */
        window.__mozhaReload = 1;
        setTimeout(function () { location.reload(); }, 60);
      }
      return r;
    });
  };
})();
</script>
"""


# ----------------------------------------------------------------- HTTP 层
class Handler(SimpleHTTPRequestHandler):
    server_version = "webgate/1.0"

    def __init__(self, *a, **kw):
        super().__init__(*a, directory=UI_DIR, **kw)

    def log_message(self, fmt, *args):
        line = "%s %s" % (time.strftime("%H:%M:%S"), fmt % args)
        sys.stderr.write(line + "\n")
        try:
            with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "webgate-req.log"),
                      "a", encoding="utf-8") as f:
                f.write("%s %s\n" % (time.strftime("%Y-%m-%d"), line))
        except Exception:
            pass

    # ---- 鉴权
    def _deny(self, reason, code):
        return self._json({"error": reason, "code": code, "reload": code == "token_required"}, 403)

    def _host_ok(self):
        """Host 必须是回环地址。静态页也要过这一关——页面里注入了令牌，
        DNS rebinding 的 evil.com:8765 只要拿到 HTML 就等于拿到令牌。"""
        host = (self.headers.get("Host") or "").lower()
        if host in allowed_hosts():
            return True
        # 缺 Host 也拒：HTTP/1.0 或 raw socket 可以不带 Host
        self._deny("Host 不在回环白名单（DNS rebinding 防护）：%s" % host, "bad_host")
        return False

    def _cookies(self):
        raw = self.headers.get("Cookie") or ""
        out = {}
        for part in raw.split(";"):
            if "=" in part:
                k, v = part.split("=", 1)
                out[k.strip()] = v.strip()
        return out

    def _guard(self):
        """放行返回 None；拒绝时已经回包，返回拒绝码。
        两条通道：浏览器走 HttpOnly 会话 cookie + CSRF 头；命令行走 X-Mozha-Token。"""
        if not self._host_ok():
            return "bad_host"
        origin = (self.headers.get("Origin") or "").lower()
        if origin and origin not in allowed_origins():
            return self._deny("跨源请求已拒绝：%s" % origin, "bad_origin") or "bad_origin"
        # 现代浏览器会带 Sec-Fetch-Site；cross-site 一律拒（OWASP 的 Fetch Metadata 建议）
        if (self.headers.get("Sec-Fetch-Site") or "").lower() == "cross-site":
            return self._deny("Sec-Fetch-Site: cross-site 已拒绝", "bad_fetch_site") or "bad_fetch_site"

        sid = self._cookies().get(COOKIE_SID) or ""
        if sid and _touch_session(sid):
            # CSRF 只认请求头，不认 cookie 里的同名值——否则等于没校验
            got = self.headers.get("X-Mozha-CSRF") or ""
            if hmac.compare_digest(got, _csrf_for(sid)):
                return None
            return self._deny("CSRF 校验失败（刷新页面一次）", "csrf") or "csrf"

        tok = self.headers.get("X-Mozha-Token") or ""
        try:
            ok = hmac.compare_digest(tok, TOKEN)
        except Exception:
            ok = False
        if not ok:
            return self._deny("缺会话。刷新页面一次；命令行见 D:\\ai\\webgate.token",
                              "token_required") or "token_required"
        return None

    def _ctype_json(self):
        ct = (self.headers.get("Content-Type") or "").lower()
        return (not ct) or ("json" in ct)

    def _json(self, obj, code=200, cookies=None):
        # 客户端中途断开（关标签页、模型还在生成时刷新）会让 send/write 抛 WinError 10053。
        # 这里必须自己吞掉：否则异常处理器里再调一次 _json，同一个死连接二次抛，
        # traceback 直接冒到 socketserver.handle_error，日志被刷满。
        if getattr(self, "_dead", False):
            return None
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        try:
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            for c in (cookies or []):
                self.send_header("Set-Cookie", c)
            self.end_headers()
            self.wfile.write(body)
        except (ConnectionError, OSError):
            self._dead = True
        return None

    def _body(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except Exception:
            n = 0
        if n <= 0:
            return {}
        if n > MAX_BODY:                      # 不再无条件 read 进内存
            try:
                self.rfile.read(min(n, 65536))
            except Exception:
                pass
            return {}
        try:
            return json.loads(self.rfile.read(n).decode("utf-8", "replace") or "{}")
        except Exception:
            return {}

    def _ollama_proxy(self, method):
        """把 /ollama/* 反向代理到本机 Ollama（11434）。浏览器不再直连 11434，
        所有模型调用都过网关鉴权 + 限流。流式响应（stream:true）逐块透传、不定长，
        非流式读完整段转发。客户端中途断开时，上游连接在 finally 里关掉，让 Ollama 停止生成。"""
        raw_path = urllib.parse.urlparse(self.path).path
        if not raw_path.startswith("/ollama/"):
            return self._json({"error": "bad proxy path"}, 404)
        rest = raw_path[len("/ollama/"):]
        qs = urllib.parse.urlparse(self.path).query
        url = OLLAMA_URL + "/" + rest + (("?" + qs) if qs else "")
        if not _rate_ok(raw_path):
            return self._json({"error": "请求过于频繁，稍后再试", "code": "rate_limited"}, 429)
        body = self._body()
        data = None
        if method == "POST":
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(url, data=data, method=method)
        if data is not None:
            req.add_header("Content-Type", "application/json")
        stream = isinstance(body, dict) and bool(body.get("stream"))
        try:
            upstream = urllib.request.urlopen(req, timeout=900)
        except urllib.error.HTTPError as e:
            upstream = e            # HTTPError 也是 file-like，带 headers/status/body
        except Exception as e:
            return self._json({"error": "ollama 代理失败：%s" % e}, 502)
        status = getattr(upstream, "status", None) or getattr(upstream, "code", 200)
        try:
            self.send_response(status)
            ct = upstream.headers.get("Content-Type") or "application/json"
            self.send_header("Content-Type", ct)
            self.send_header("Cache-Control", "no-store")
            if not stream:
                raw_body = upstream.read()
                self.send_header("Content-Length", str(len(raw_body)))
                self.end_headers()
                self.wfile.write(raw_body)
            else:
                # 流式 NDJSON：不定长，逐行透传并 flush；客户端中止时 write 抛异常，由 _dead 兜住
                self.send_header("Connection", "close")
                self.end_headers()
                for line in upstream:
                    self.wfile.write(line)
                    self.wfile.flush()
        except (ConnectionError, OSError):
            self._dead = True
        finally:
            try:
                upstream.close()
            except Exception:
                pass
        return None

    def _serve_html(self, path):
        """首页在响应时下发会话 cookie 并注入引导脚本；磁盘上的 index.html 保持干净。"""
        rel = "index.html" if path in ("/", "/index.html") else path.lstrip("/")
        root = os.path.normpath(UI_DIR)
        full = os.path.normpath(os.path.join(root, rel))
        # 结尾补分隔符再比：否则 <root>\ui.bak\x.html 也能通过 startswith("<root>\ui")
        root_p = root.rstrip("\\") + "\\"
        if not (full + "\\").lower().startswith(root_p.lower()) or not os.path.isfile(full):
            return self._json({"error": "not found " + rel}, 404)
        try:
            with open(full, "r", encoding="utf-8", errors="replace") as f:
                html = f.read()
        except Exception as e:
            return self._json({"error": str(e)[:120]}, 500)
        i = html.lower().find("<head>")
        html = (html[:i + 6] + "\n" + BOOT_JS + html[i + 6:]) if i >= 0 else BOOT_JS + html
        body = html.encode("utf-8")
        sid = self._cookies().get(COOKIE_SID) or ""
        if sid and _touch_session(sid):
            csrf = _csrf_for(sid)          # 老会话沿用，刷新页面不会把别的标签页踢掉
        else:
            sid, csrf = _new_session()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Set-Cookie", _cookie_header(COOKIE_SID, sid, http_only=True))
        self.send_header("Set-Cookie", _cookie_header(COOKIE_CSRF, csrf))
        self.end_headers()
        self.wfile.write(body)

    def end_headers(self):
        # 只有白名单来源才回 CORS 头。同源请求本来不需要它，跨源请求则一律拿不到。
        origin = (self.headers.get("Origin") or "").lower()
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")          # 配合 CSP 的 frame-ancestors，防点击劫持
        self.send_header("Cross-Origin-Opener-Policy", "same-origin")
        self.send_header("Permissions-Policy", "geolocation=(), microphone=(), camera=()")
        # CSP 的真正价值在这里：connect-src 只放行 'self'（模型调用走 /ollama 代理），
        # img-src 只放行 data/blob。就算页面里混进了脚本，也发不出去——外带出口被堵死，
        # 也没法绕过网关直连 11434。
        self.send_header("Content-Security-Policy", CSP)
        if origin and origin in allowed_origins():
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Mozha-Token")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        p = urllib.parse.urlparse(self.path).path
        if p in ("/", "/index.html") or p.endswith(".html"):
            # 改完页面别让浏览器拿旧的
            self.send_header("Cache-Control", "no-store, must-revalidate")
        super().end_headers()

    def do_OPTIONS(self):
        # 预检一律 204；跨源预检因为拿不到 Allow-Origin 会被浏览器自己拦掉
        self.send_response(204)
        self.end_headers()

    def do_GET(self):
        p = urllib.parse.urlparse(self.path).path
        if not self._host_ok():        # 静态页也要查：HTML 里有令牌
            return
        if (p.startswith("/api/") and p not in OPEN_PATHS or p.startswith("/ollama/")) and self._guard():
            return
        if p.startswith("/ollama/"):
            return self._ollama_proxy("GET")
        if p.startswith("/api/health"):
            return self._json({"ok": True, "auth": "token", "ui": UI_DIR,
                               "engine": [e[0] for e in ENGINES],
                               "ollama": ollama_alive()})
        if p.startswith("/api/agent/config"):
            return self._json(agent_config_payload())
        if p.startswith("/api/agent/mode"):
            return self._json({"ok": True, "mode": AGENT_MODE})
        if p in ("/", "/index.html") or p.endswith(".html"):
            return self._serve_html(p)
        return super().do_GET()

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        if not self._host_ok():
            return
        if (path.startswith("/api/") and path not in OPEN_PATHS or path.startswith("/ollama/")) and self._guard():
            return
        if path.startswith("/ollama/"):
            return self._ollama_proxy("POST")
        if not _rate_ok(path):
            return self._json({"error": "请求过于频繁，稍后再试", "code": "rate_limited"}, 429)
        if not self._ctype_json():
            return self._json({"error": "Content-Type 必须是 application/json"}, 415)
        data = self._body()
        try:
            if path == "/api/research":
                return self._json(research(data.get("q") or "", data.get("urls"),
                                           data.get("depth") or 1, data.get("queries")))
            if path == "/api/read":
                u = data.get("url") or ""
                if not re.match(r"^https?://", u):
                    return self._json({"error": "只接受 http(s) 链接"}, 400)
                if not egress_ok(u):
                    return self._json({"error": "拒绝访问本机/内网地址（SSRF 防护）"}, 400)
                pg = extract_page(u, max_chars=int(data.get("max") or 4000))
                return self._json(dict(pg, ok=True))
            if path == "/api/engines":
                return self._json(engines_diag())
            if path == "/api/logout":
                # 只有过得了 _guard 的才能进来，删自己那个；all=true 是一锅端
                sid = self._cookies().get(COOKIE_SID) or ""
                killed = _drop_all_sessions() if data.get("all") else (1 if _drop_session(sid) else 0)
                return self._json({"ok": True, "killed": killed},
                                  cookies=[_cookie_header(COOKIE_SID, "", http_only=True, max_age=0),
                                           _cookie_header(COOKIE_CSRF, "", max_age=0)])
            # ---- 墨役 ----
            if path == "/api/agent/config":
                return self._json(agent_config_payload())
            if path == "/api/agent/mode":
                try:
                    m = int(data.get("mode") or 0)
                except (TypeError, ValueError):
                    m = -1
                if m not in (0, 1, 2, 3):
                    return self._json({"error": "mode 必须是 0-3"}, 400)
                global AGENT_MODE
                AGENT_MODE = m
                return self._json({"ok": True, "mode": AGENT_MODE})
            if path == "/api/agent/step":
                body = {
                    "model": data.get("model"),
                    # 墨役每轮之间常要等人点「允许」，走服务端默认的 30s 会把模型反复卸载重载
                    "keep_alive": data.get("keep_alive") or "30m",
                    "messages": data.get("messages") or [],
                    "tools": agent_tool_schemas(),
                    "stream": False,
                    "think": False,
                    "options": {"temperature": 0.2, "num_ctx": int(data.get("num_ctx") or 16384),
                                "num_predict": int(data.get("num_predict") or 3000)},
                }
                if data.get("no_tools"):
                    body.pop("tools", None)      # 收尾总结轮：禁止它再调工具，逼它说话
                if not body["model"]:
                    return self._json({"error": "缺少 model"}, 400)
                j = ollama_chat(body)
                msg = j.get("message") or {}
                return self._json({"ok": True, "message": msg,
                                   "tool_calls": msg.get("tool_calls") or [],
                                   "content": msg.get("content") or "",
                                   "eval_count": j.get("eval_count") or 0,
                                   "prompt_eval_count": j.get("prompt_eval_count") or 0})
            if path == "/api/agent/tool":
                if AGENT_MODE == 0:
                    return self._json({"error": "墨役歇着，网关拒绝执行。先在界面把墨役开到「循/禀/专」。",
                                       "code": "agent_off"}, 403)
                name = data.get("name")
                args = data.get("args") or {}
                if isinstance(args, str):
                    try:
                        args = json.loads(args)
                    except Exception:
                        args = {}
                return self._json(agent_exec(name, args, bool(data.get("auto")),
                                             via="http:" + (self.headers.get("Origin") or "-")))
        except Exception as e:
            return self._json({"error": e.__class__.__name__ + ": " + str(e)[:200]}, 500)
        return self._json({"error": "unknown endpoint " + path}, 404)


PROBE_Q = "国产开源大模型"
PROBE_TOKS = ["国产", "开源", "大模型"]


def engines_diag():
    """引擎自检：用中文多词探针，看的是"结果是否真的相关"，不是"有没有返回"。
    以前用英文 ollama 探针，bing 永远显示 ok，把中文退化全掩盖了。"""
    out = {"probe": PROBE_Q, "engines": {}}
    for name, fn in ENGINES:
        t0 = time.time()
        try:
            r = fn(PROBE_Q, 5, PROBE_TOKS)
        except Exception as e:
            out["engines"][name] = {"verdict": "error", "err": str(e)[:120]}
            continue
        sc = _avg_tokens(PROBE_TOKS, r)
        verdict = "ok" if sc >= 0.5 else ("degraded" if r else "empty")
        out["engines"][name] = {
            "verdict": verdict, "n": len(r), "relevance": round(sc, 2),
            "ms": int((time.time() - t0) * 1000),
            "sample": [x["title"][:40] for x in r[:3]],
        }
    return out


class BoundedThreadingHTTPServer(ThreadingHTTPServer):
    """带并发上限的 ThreadingHTTPServer：线程数被 _conn_sem 卡住，
    过载时新连接直接关闭，而不是无上限地起线程。"""
    daemon_threads = True
    request_queue_size = 64

    def __init__(self, server_address, RequestHandlerClass):
        super().__init__(server_address, RequestHandlerClass)
        self._conn_sem = threading.BoundedSemaphore(_MAX_CONN)

    def process_request(self, request, client_address):
        if not self._conn_sem.acquire(blocking=False):
            try:
                request.close()
            except Exception:
                pass
            return
        t = threading.Thread(target=self._process_request_thread,
                             args=(request, client_address))
        t.daemon = self.daemon_threads
        t.start()

    def _process_request_thread(self, request, client_address):
        try:
            self.finish_request(request, client_address)
        except Exception:
            self.handle_error(request, client_address)
        finally:
            self._conn_sem.release()
            try:
                self.shutdown_request(request)
            except Exception:
                pass


def main():
    global PORT, TOKEN
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8765
    PORT = port
    host = "127.0.0.1"
    prune_backups()
    srv = BoundedThreadingHTTPServer((host, port), Handler)
    print("墨匣网关 http://%s:%d/  UI=%s" % (host, port, UI_DIR), flush=True)
    print("鉴权：Origin 白名单 %s ｜ 令牌 %s（%s）" %
          (" ".join(sorted(allowed_origins())), TOKEN_FILE,
           "新建" if TOKEN_IS_NEW else "复用"), flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
