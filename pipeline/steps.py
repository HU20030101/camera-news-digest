"""内容生产管线：抓取 → 去重 → 配图 → 离线原文 → 中文全文 → 出晨报页

每一步都是独立函数，可以单独重跑；中间文件都在当天的缓存目录里。
"""
import concurrent.futures
import html
import json
import os
import re
import shutil
import subprocess
import threading
import time
import unicodedata
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

import requests

from . import config

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "Chrome/120.0 Safari/537.36")

# 网站拦截页的特征（Cloudflare 等反爬验证页也算“没取到”）
_BLOCK_SIGNS = ("just a moment", "cf-challenge", "cf_chl", "attention required",
                "enable javascript and cookies", "checking your browser",
                "verify you are human", "are you a robot", "captcha",
                "ddos-guard", "access denied")

_SESSION = None
_SESSION_LOCK = threading.Lock()


def _session():
    """全局复用一条连接池：比每张图开一次进程快几十倍。"""
    global _SESSION
    with _SESSION_LOCK:
        if _SESSION is None:
            s = requests.Session()
            s.headers.update({"User-Agent": UA,
                              "Accept-Language": "en-US,en;q=0.9,zh-CN;q=0.8"})
            ad = requests.adapters.HTTPAdapter(pool_connections=64, pool_maxsize=64)
            s.mount("https://", ad)
            s.mount("http://", ad)
            _SESSION = s
        return _SESSION


def http_get(url, timeout=30, referer=None, retries=2):
    """返回 (内容bytes, 状态码, 是否真的取到了正文)。"""
    last = (b"", "ERR", False)
    for attempt in range(max(1, retries)):
        try:
            r = _session().get(url, timeout=timeout, allow_redirects=True,
                               headers={"Referer": referer or "https://www.google.com/"})
            body = r.content or b""
            head = body[:8000].decode("utf-8", "ignore").lower()
            blocked = (r.status_code in (403, 429, 503)
                       or any(sig in head for sig in _BLOCK_SIGNS))
            ok = r.status_code == 200 and len(body) > 1500 and not blocked
            last = (body, str(r.status_code), ok)
            if ok:
                return last
        except Exception:
            last = (b"", "ERR", False)
        time.sleep(0.4 * (attempt + 1))
    return last

FEEDS = [
    ("NEW CAMERA", "https://thenewcamera.com/feed/"),
    ("SonyAlphaRumors", "https://www.sonyalpharumors.com/feed/"),
    ("Canon Rumors", "https://www.canonrumors.com/feed/"),
    ("Fuji Rumors", "https://www.fujirumors.com/feed/"),
    ("Nikon Rumors", "https://nikonrumors.com/feed/"),
    ("Digital Camera World", "https://www.digitalcameraworld.com/feeds/all"),
    ("43 Rumors", "https://www.43rumors.com/feed/"),
    ("Phototrend(法)", "https://phototrend.fr/feed/"),
    ("Asobinet(日)", "https://asobinet.com/feed"),
    ("The Phoblographer", "https://www.thephoblographer.com/feed/"),
    ("DPReview", "https://www.dpreview.com/feeds/news.xml"),
    ("L-rumors", "https://www.l-rumors.com/feed/"),
    ("PetaPixel", "https://petapixel.com/feed/"),
    ("CineD", "https://www.cined.com/feed/"),
    ("Fstoppers", "https://fstoppers.com/feed"),
    ("Photo Rumors", "https://photorumors.com/feed/"),
    ("デジカメライフ(日)", "https://dclife.jp/feed"),
    ("CAMEOTA(日)", "https://cameota.com/feed/"),
    ("Y.M.Cinema", "https://ymcinema.com/feed/"),
]


# ---------------------------------------------------------------- 基础工具
# exe 是无控制台的，直接跑 curl 会让每个请求闪一个黑窗口（几十个一起闪）。
# 统一走 _run：加上 CREATE_NO_WINDOW + 隐藏的 STARTUPINFO，彻底不弹窗。
_NO_WINDOW = 0x08000000 if os.name == "nt" else 0


def _run(cmd, timeout):
    kw = dict(capture_output=True, timeout=timeout)
    if os.name == "nt":
        kw["creationflags"] = _NO_WINDOW
        try:
            si = subprocess.STARTUPINFO()
            si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            si.wShowWindow = subprocess.SW_HIDE
            kw["startupinfo"] = si
        except Exception:
            pass
    return subprocess.run(cmd, **kw)


def curl(url, timeout=30, referer=None):
    cmd = ["curl", "-sL", "--compressed", "-m", str(timeout), "-A", UA,
           "-e", referer or "https://www.google.com/", "-w", "\n__CODE__%{http_code}", url]
    try:
        r = _run(cmd, timeout + 8)
        b = r.stdout
        if b"\n__CODE__" in b:
            body, code = b.rsplit(b"\n__CODE__", 1)
            return body, code.strip().decode("ascii", "ignore")
        return b, "?"
    except Exception:
        return b"", "TIMEOUT"


def _valid_img(blob):
    """只有「真的是一张能打开的图」才算成功，占位图/防盗链页面一律判失败。"""
    if not blob or len(blob) < 4000:
        return False
    sig = blob[:16]
    if sig[:3] == b"\xff\xd8\xff":
        return True
    if sig[:8] == b"\x89PNG\r\n\x1a\n":
        return True
    if sig[:6] in (b"GIF87a", b"GIF89a"):
        return True
    if sig[:4] == b"RIFF" and sig[8:12] == b"WEBP":
        return True
    return False


def curl_file(url, path, referer=None, timeout=20):
    """下载图片：走 requests 连接池（不弹窗），并且校验真身；失败就删掉不留坏图。"""
    if os.path.exists(path) and os.path.getsize(path) > 8000:
        try:
            if _valid_img(open(path, "rb").read(32)):
                return True
        except Exception:
            pass
        try:
            os.remove(path)
        except Exception:
            pass
    try:
        r = _session().get(url, timeout=timeout, allow_redirects=True,
                           headers={"Referer": referer or "https://www.google.com/"})
        blob = r.content or b""
    except Exception:
        return False
    if r.status_code != 200 or not _valid_img(blob):
        return False
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        open(path, "wb").write(blob)
        return True
    except Exception:
        return False


def txt(s):
    if not s:
        return ""
    s = re.sub(r"<script.*?</script>|<style.*?</style>", " ", s, flags=re.S | re.I)
    s = re.sub(r"<[^>]+>", " ", s)
    s = html.unescape(s)
    return re.sub(r"\s+", " ", s).strip()


def norm(s):
    s = unicodedata.normalize("NFKC", s or "").lower()
    s = re.sub(r"[^a-z0-9\u4e00-\u9fff\u3040-\u30ff\u00c0-\u024f]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def img_ext(u):
    m = re.search(r"\.(png|webp|gif|jpe?g)(\?|$)", u, re.I)
    if not m:
        return ".jpg"
    e = m.group(1).lower()
    return ".jpg" if e in ("jpg", "jpeg") else "." + e


# ---------------------------------------------------------------- 1. 抓订阅源
def pdate(s):
    if not s:
        return None
    try:
        return parsedate_to_datetime(s.strip()).astimezone(timezone.utc)
    except Exception:
        pass
    for f in ("%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%dT%H:%M:%S.%f%z", "%Y-%m-%d %H:%M:%S"):
        try:
            d = datetime.strptime(s.strip().replace("Z", "+0000"), f)
            return (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)
        except Exception:
            pass
    return None


def imgs_from(block):
    import xml.etree.ElementTree as ET
    out = []
    for m in re.finditer(r"<(?:media:content|media:thumbnail|enclosure)[^>]*\burl=[\"']([^\"']+)[\"']", block, re.I):
        u = m.group(1)
        if re.search(r"\.(jpg|jpeg|png|webp|gif)(\?|$)", u, re.I):
            out.append(u)
    for m in re.finditer(r"<img[^>]+src=[\"']([^\"']+)[\"']", block, re.I):
        u = html.unescape(m.group(1))
        if u.startswith("http") and not re.search(r"(avatar|icon|logo|emoji|blank|spacer|gravatar)", u, re.I):
            out.append(u)
    seen, res = set(), []
    for u in out:
        u = re.sub(r"\?w=\d+.*$", "", u)
        if u not in seen:
            seen.add(u)
            res.append(u)
    return res[:6]


def parse_feed(name, data, cutoff, now):
    import xml.etree.ElementTree as ET
    if not data or len(data) < 200:
        return []
    raw = data.decode("utf-8", "ignore").lstrip("\ufeff")

    def local(tag):
        return tag.split("}")[-1]

    items = []
    root = None
    try:
        root = ET.fromstring(raw)
    except Exception:
        pass
    if root is not None:
        for it in root.iter():
            if local(it.tag) != "item":
                continue
            g = lambda k: next(("".join(c.itertext()) for c in it if local(c.tag) == k), "")
            body = next((c.text or "" for c in it if local(c.tag) == "encoded"), "")
            desc = next((c.text or "" for c in it if local(c.tag) == "description"), "")
            block = ET.tostring(it, encoding="unicode")
            items.append((g("title"), g("link").strip(), g("pubDate"), body or desc,
                          imgs_from(block) + imgs_from(body or "")))
        if not items:
            ns = "{http://www.w3.org/2005/Atom}"
            for it in root.iter(ns + "entry"):
                g = lambda k: next(("".join(c.itertext()) for c in it if c.tag == ns + k), "")
                link = next((c.attrib.get("href", "") for c in it if c.tag == ns + "link"), "")
                items.append((g("title"), link, g("updated") or g("published"),
                              g("content") or g("summary"),
                              imgs_from(ET.tostring(it, encoding="unicode"))))
    if not items and "<item>" in raw:
        raw2 = re.sub(r"<!\[CDATA\[.*", " ", raw, flags=re.S)
        for b in re.findall(r"<item>(.*?)</item>", raw2, re.S):
            g = lambda k: (lambda m: txt(m.group(1)))(re.search(r"<%s[^>]*>(.*?)</%s>" % (k, k), b, re.S)) \
                if re.search(r"<%s[^>]*>(.*?)</%s>" % (k, k), b, re.S) else ""
            items.append((g("title"), g("link"), g("pubDate"), g("description"), imgs_from(b)))

    out = []
    for title, link, date, body, imgs in items:
        d = pdate(date)
        if not d or d < cutoff or d > now + timedelta(hours=2):
            continue
        out.append(dict(source=name, title=txt(title), link=(link or "").strip(), date=d.isoformat(),
                        body=txt(body)[:3000], imgs=list(dict.fromkeys(imgs))[:6]))
    return out


def _oldest(items):
    ds = [pdate(x["date"] if isinstance(x, dict) else x[2]) for x in items]
    ds = [d for d in ds if d]
    return min(ds) if ds else None


def fetch_feed_deep(name, url, cutoff, now, max_pages=8):
    """订阅源一般只给最近 10 来条；几天没开电脑时，自动往后翻页把更早的也收进来。

    大多数 WordPress 站点支持 ?paged=N。不支持的分页参数会原样返回第一页，
    所以用「这一页有没有带来新链接」来判断该不该停，避免死循环。
    """
    base = url.split("?", 1)[0]
    seen, pairs, code = set(), [], "ERR"
    for page in range(1, max_pages + 1):
        u = url if page == 1 else base + "?paged=%d" % page
        b, c, ok = http_get(u, 30, retries=2)
        if page == 1:
            code = c
        if not ok:
            break
        got = parse_feed(name, b, cutoff, now)
        fresh = [g for g in got if g["link"] not in seen]
        for g in got:
            seen.add(g["link"])
        if not fresh:
            break
        pairs += fresh
        # 这一页已经翻到窗口之外的老内容 → 不用继续翻
        oldest = _oldest(fresh)
        if oldest is not None and oldest <= cutoff:
            break
    return pairs, code


def step_fetch(job, cfg, log, now=None):
    now = now or datetime.now(timezone.utc)
    hours = int(cfg["window_hours"])
    cutoff = now - timedelta(hours=hours)
    need_pages = hours > 72          # 超过 3 天，单页订阅源不够，需要往前翻页
    log("① 抓取 19 个订阅源（近 %d 天%s）…"
        % (max(1, round(hours / 24)), "，自动翻页" if need_pages else ""))

    def one(feed):
        name, url = feed
        if need_pages:
            pairs, code = fetch_feed_deep(name, url, cutoff, now)
            return name, pairs, code
        b, c, _ = http_get(url, 30, retries=2)
        return name, parse_feed(name, b, cutoff, now), c

    allitems = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(8, int(cfg["workers"]))) as ex:
        for name, got, code in ex.map(one, FEEDS):
            log("   %-22s %s  近窗口 %3d 条" % (name, code, len(got)))
            allitems += got

    # 同一链接只留一次
    seen, uniq = set(), []
    for x in allitems:
        if x["link"] in seen:
            continue
        seen.add(x["link"])
        uniq.append(x)
    uniq.sort(key=lambda x: x["date"], reverse=True)
    _save_json(os.path.join(job, "抓取.json"), uniq)
    log("   合计 %d 条（去掉了同链接的重复）" % len(uniq))
    return uniq


# ---------------------------------------------------------------- 2. 跨天去重
STOP = set("a an the and or of to in on for with at by from is are was were be been being new just now "
           "this that these those it its as has have had will would could can may might not no more "
           "first official announced released launched revealed leaked rumor rumors update updated "
           "camera cameras lens lenses review reviews vs how why what when where photo photos "
           "photography sony canon nikon fuji fujifilm panasonic lumix leica sigma tamron laowa "
           "digital world news rumors rumours 2026 2027".split())
NUM = re.compile(r"(?<!\w)(?:\d{2,5}(?:mm|mp|w|k|f/?[\d.]+)?|f/[\d.]+|\$[\d,]+|[\d.]+x|p\d{4}[a-z]?)(?!\w)", re.I)


def _toks(s):
    return set(w for w in norm(s).split() if w and w not in STOP and len(w) > 1)


def _jac(a, b):
    return len(a & b) / len(a | b) if a and b else 0.0


def _nums(x):
    txt = (x.get("title", "") + " " + (x.get("body") or x.get("body_raw") or ""))[:500]
    return set(m.group(0).lower() for m in NUM.finditer(txt))


def _fp(x):
    b = norm(x.get("body", ""))[:600]
    import hashlib
    return hashlib.md5(b.encode()).hexdigest() if len(b) > 80 else None


def _save_json(path, obj, indent=1):
    config.save_json(path, obj, indent)


def _load_json(path, default=None):
    return config.load_json(path, default)


def _compact(x):
    # body_raw 只留前 600 字：足够做重复判定，又不让存档无限膨胀
    return dict(source=x["source"], title=x["title"], link=x["link"], date=x["date"],
                fp=_fp(x), tk=sorted(_toks(x.get("title", ""))),
                body_raw=(x.get("body") or "")[:600],
                nums=sorted(_nums(x)))


def _classify(cur, prev):
    if not prev:
        return "new", "两天窗口内首次出现"
    exact = [p for p in prev if p.get("fp") and p["fp"] == cur.get("fp")]
    if exact:
        return "duplicate", "正文与%s的《%s》完全一致（纯转载）" % (exact[0]["source"], exact[0]["title"][:38])
    ct = _toks(cur.get("title", ""))
    hits = []
    for p in prev:
        s = _jac(ct, set(p.get("tk", [])))
        if s >= 0.55 or (s >= 0.34 and _nums(cur) and _nums(p) and _nums(cur) & _nums(p)):
            hits.append((s, p))
    if not hits:
        return "new", "两天窗口内首次出现"
    hits.sort(key=lambda z: -z[0])
    s, p = hits[0]
    label = "%s的《%s》" % (p["source"], p["title"][:38])
    cn, pn = _nums(cur), _nums(p)
    if cn - pn:
        return "update", "与%s同题材，但新增参数/数值：%s → 保留" % (label, "、".join(sorted(cn - pn))[:60])
    if cur.get("source") != p["source"] and len(norm(cur.get("body", ""))) > len(norm(p.get("body_raw", ""))) * 1.25:
        return "update", "与%s同题材，本条内容明显更完整 → 保留" % label
    cb, pb = norm(cur.get("body", "")), norm(p.get("body_raw", ""))
    if cb and pb and cb != pb and _jac(set(cb.split()), set(pb.split())) < 0.82:
        return "update", "与%s同题材，但说法/细节有出入 → 保留（可能是更正或新料）" % label
    return "duplicate", "与%s高度重复且无新增信息 → 删除" % label


def step_dedupe(job, items, log, date_str=None, cfg=None):
    log("② 与历史存档比对（完全重复才删）…")
    cfg = cfg or config.load_config()
    prev_all = _load_json(config.STATE_PATH)
    # 同一天重跑：不跟自己比，否则第二次会把自己的更新全判成重复
    today = date_str or datetime.now().strftime("%Y-%m-%d")
    prev = [p for p in prev_all if (p.get("saved_on") or p.get("date", "")[:10]) != today]
    result = []
    for x in items:
        c = _compact(x)
        verdict, why = _classify({**x, "fp": c["fp"], "tk": set(c["tk"])}, prev)
        # 找出这条到底跟存档里的哪一条重复（记下它的链接，后面直接复用旧译文）
        dup_link, dup_title = "", ""
        if verdict == "duplicate":
            ct = _toks(x.get("title", ""))
            for p in prev:
                s = _jac(ct, set(p.get("tk", [])))
                if (p.get("fp") and p["fp"] == c["fp"]) or s >= 0.55:
                    dup_link, dup_title = p.get("link", ""), p.get("title", "")
                    break
        result.append({**x, "verdict": verdict, "why": why,
                       "dup_link": dup_link, "dup_title": dup_title})

    dups = [r for r in result if r["verdict"] == "duplicate"]
    log("   保留 %d 条，判为完全重复 %d 条" % (len(result) - len(dups), len(dups)))

    # 存档不能比回看窗口短，否则「几天没开」这天会把前几天看过的全都当成新料
    keep_days = max(4, int(float(cfg.get("window_hours") or 48) // 24) + 1)
    keep_after = (datetime.now(timezone.utc) - timedelta(days=keep_days)).strftime("%Y-%m-%d")
    merged = {p["link"]: p for p in prev_all
              if (p.get("saved_on") or p.get("date", "")[:10]) >= keep_after}
    for x in items:
        c = _compact(x)
        c["saved_on"] = today
        merged[x["link"]] = c
    _save_json(config.STATE_PATH, list(merged.values()))
    _save_json(os.path.join(job, "去重.json"), result)
    return result


# ---------------------------------------------------------------- 3. 分级
NOISE = re.compile(r"^how to|guide|tutorial|deal|sale|black friday|promo|discount|top 10|most viewed|"
                   r"most popular|popular.*posts|news flash|Sunday Links|insurance|Lightroom|slider|burst mode|"
                   r"SD card|story of|new rumors coming|subscribe|newsletter|WhatsApp|周报|技巧|教程|促销|优惠|评测|review\b|"
                   r"lowest price|price drop|coupon|saving \$|deal of the|"
                   r"drops? (?:to|down to) \$|now (?:only )?\$|now costs?|now just \$|"
                   r"best .* of \d{4}|best .* cameras|best .* lenses|worth buying|"
                   r"best photo|best of|best gear|gear of the|roundup|"
                   r"优惠|促销|降价|最低价|好价", re.I)
STRONG_NOISE = re.compile(r"top 10|most viewed|most popular|popular.*posts|news flash|Sunday Links|"
                          r"new rumors coming|subscribe|newsletter|WhatsApp|black friday|deal of the day|"
                          r"holiday deals|sneak peek on holiday", re.I)
HOT = re.compile(r"rumor|rumored|spec|噂|延期|発表|announced|launched|registered|注册|登録|firmware|"
                 r"決算|财报|patent|专利|report|leak|leaked|confirmed|official", re.I)


def step_bucket(result):
    buckets = {"重点": [], "产业与新奇": [], "其他": []}
    for x in result:
        if x["verdict"] == "duplicate":
            continue
        t = x["title"]
        if STRONG_NOISE.search(t):
            buckets["其他"].append(x)
        elif HOT.search(t) and not NOISE.search(t):
            buckets["重点"].append(x)
        elif NOISE.search(t):
            buckets["其他"].append(x)
        else:
            buckets["产业与新奇"].append(x)
    buckets["重点"].sort(key=lambda x: x["date"], reverse=True)
    buckets["产业与新奇"].sort(key=lambda x: x["date"], reverse=True)
    buckets["其他"].sort(key=lambda x: x["date"], reverse=True)
    return buckets


# ---------------------------------------------------------------- 4. 卡片配图
BAD_IMG = re.compile(r"(topbar|bt_top|bt_about|/0\.gif|a8\.net|logo|icon|avatar|banner|button|spacer|"
                     r"blank|placeholder|gravatar|/themes/|/images/|widget|sprite|social)", re.I)


def step_card_images(job, result, log, outdir=None):
    log("③ 下载卡片配图…")
    # 必须存进成品目录（和页面引用路径一致），否则成品挪走后配图全丢
    imgdir = os.path.join(outdir, "配图") if outdir else os.path.join(job, "配图")
    os.makedirs(imgdir, exist_ok=True)
    tasks = []
    for i, x in enumerate(result):
        if x.get("verdict") == "duplicate":
            continue                       # 重复条目直接复用旧结果，不下载网页
        keep = [u for u in x.get("imgs", []) if u.startswith("https://") and not BAD_IMG.search(u)
                and re.search(r"\.(jpg|jpeg|png|webp|gif)(\?|$)", u, re.I)][:2]
        x["imgs"] = keep
        for j, u in enumerate(keep):
            fn = "p%03d_%d%s" % (i, j, img_ext(u))
            tasks.append((i, u, os.path.join(imgdir, fn), fn))

    def dl(t):
        i, u, path, fn = t
        try:
            r = _session().get(u, timeout=25, allow_redirects=True,
                               headers={"Referer": "https://www.google.com/"})
            blob = r.content or b""
        except Exception:
            return i, fn, False
        if r.status_code != 200 or not _valid_img(blob):
            return i, fn, False
        try:
            open(path, "wb").write(blob)
            return i, fn, True
        except Exception:
            return i, fn, False

    local = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=16) as ex:
        for i, fn, ok in ex.map(dl, tasks):
            if ok:
                local.setdefault(i, []).append(fn)
    for i, x in enumerate(result):
        x["local_imgs"] = sorted(local.get(i, []))
    log("   %d 张成功" % sum(len(v) for v in local.values()))
    return imgdir


# ---------------------------------------------------------------- 5. 离线原文
DROP_TAGS = ["script", "style", "noscript", "iframe", "object", "embed", "video", "audio",
             "form", "nav", "header", "footer", "aside", "svg", "button",
             "select", "input", "textarea", "link", "meta", "base"]
XPS = [
    '//*[@itemprop="articleBody"]', '//*[contains(@class,"entry-content")]',
    '//*[contains(@class,"post-content")]', '//*[contains(@class,"article-content")]',
    '//*[contains(@class,"article-body")]', '//*[contains(@class,"post-body")]',
    '//*[contains(@class,"content-body")]', '//*[contains(@class,"td-post-content")]',
    '//*[contains(@class,"single-post-content")]', '//*[contains(@class,"article__body")]',
    '//*[contains(@class,"post__content")]', '//*[contains(@class,"story-body")]',
    '//article', '//main', '//body',
]
BAD_LINK = re.compile(r"(/tag/|/tags/|/category/|/categories/|/author/|/page/|/shop|rakuten|amazon\.|amzn\.|"
                      r"bhphotovideo|adorama|ebay|mercari|/feed|/wp-login|/comment|/privacy|/terms|/contact|"
                      r"/about|/newsletter|/subscribe|/account)", re.I)
BAD_LINE = re.compile(r"(楽天市場|Amazon|キタムラ|ビックカメラ|マップカメラ|メルカリ|^\s*[|｜•·]\s*$)", re.I)
PROMO = re.compile(r"(\d+% off|discount|promo code|coupon|affiliate|voucher|クーポン)", re.I)
NOISE_LINE = re.compile(
    r"^(share this article|join the conversation|add us as a preferred source on google|"
    r"subscribe to our newsletter|copied!|view original|warning message|"
    r"join the fstoppers community.*|post comments and join.*|browse the site ad-free|"
    r"share your work and get featured.*|compete in the photo contests.*|"
    r"you must confirm your public display name.*|"
    r"latest videos? from.*|watch full video here:?|"
    r"you (?:might|may)(?: also)? like.*|関連記事|関連レンズ|おすすめ記事|"
    r"table of contents|quick answer|"
    r"\d+\s*comments?|"
    r"please log ?out and then log ?in again.*|"
    r"browse the best .*|"
    r"check out more of the best .*|"
    r"\d+% off .*|get rid of the ads!|an ad-free experience|"
    r"a free mystery box.*|all the books in our store|.*for new customers only)$", re.I)


def _para_chars(node):
    """「干净正文」字数：只算真正的段落，剔掉导航/链接墙，用来判定短文还是长文。"""
    total = 0
    for el in node.xpath(".//p|.//h2|.//h3|.//h4|.//li|.//blockquote"):
        t = re.sub(r"\s+", " ", el.text_content()).strip()
        if not t:
            continue
        ll = " ".join(a.text_content() for a in el.xpath(".//a"))
        if ll and len(re.sub(r"\s+", " ", ll)) / max(len(t), 1) >= 0.6:
            continue
        total += len(t)
    return total


def _orig_images(doc, base):
    """清理前先把原始页面的图片候选挖出来（懒加载站的地址在 srcset/data-src 里）"""
    from urllib.parse import urljoin
    og = []
    for m in doc.xpath('//meta[@property="og:image" or @name="og:image"]/@content'):
        m = html.unescape((m or "").strip())
        if m and m.startswith("http") and not BAD_IMG_OFF.search(m):
            og.append(m)
    preferred, other = [], []
    for im in doc.xpath("//img"):
        cands = []
        ss = im.attrib.get("srcset") or im.attrib.get("data-srcset") or ""
        if ss:
            cands += [p.strip().split(" ")[0] for p in ss.split(",") if p.strip()][::-1]
        for k in ("data-src", "data-lazy-src", "data-original", "data-lazyload", "src"):
            v = im.attrib.get(k)
            if v:
                cands.append(v)
        u = ""
        for c in cands:
            c = html.unescape((c or "").strip())
            if not c or c.startswith("data:"):
                continue
            if c.startswith("//"):
                c = "https:" + c
            if c.startswith("http"):
                u = urljoin(base, c)
                break
        if not u or BAD_IMG_OFF.search(u):
            continue
        if re.search(r"(fstoppers-original|/theme|/social|/share|/avatar)", u, re.I):
            continue
        if re.search(r"\.svg(\?|$)", u, re.I):
            continue
        (preferred if "/lead/" in u else other).append(u)
    seen, keep = set(), []
    for u in og + preferred + other:
        if u not in seen:
            seen.add(u)
            keep.append(u)
    return keep


BAD_IMG_OFF = re.compile(r"(avatar|icon|logo|emoji|blank|spacer|gravatar|sprite|button|banner|topbar|"
                         r"widget|/0\.gif|data:image)", re.I)


def _extract(doc):
    for tag in DROP_TAGS:
        for el in doc.xpath("//" + tag):
            p = el.getparent()
            if p is not None:
                p.remove(el)
    best = None
    for xp in XPS:
        cands = []
        for n in doc.xpath(xp):
            t = re.sub(r"\s+", " ", n.text_content()).strip()
            if len(t) >= 250:
                cands.append((len(t), n))
        if cands:
            cands.sort(key=lambda z: -z[0])
            best = cands[0][1]
            break
    if best is None:
        best = doc.find("body") if doc.find("body") is not None else doc
    for s in best.xpath(".//source"):
        s.getparent().remove(s)
    _strip_junk(best)
    for el in best.xpath('.//*[contains(@class,"popular-box") or contains(@class,"latest-articles")'
                         ' or contains(@class,"related-articles")]'):
        if el.getparent() is not None:
            el.getparent().remove(el)
    for el in best.xpath('.//div[contains(@class,"st-mybox")]'):
        t = re.sub(r"\s+", " ", el.text_content()).strip()
        if re.match(r"^(広告|广告|sponsored|advertisement)", t, re.I) and el.getparent() is not None:
            el.getparent().remove(el)
    return best


def _strip_junk(node):
    for p in list(node.xpath(".//p|.//div")):
        if p.xpath(".//img|.//figure|.//picture|.//video|.//iframe|.//table"):
            continue
        t = re.sub(r"\s+", " ", p.text_content()).strip()
        if not t:
            for c in list(p):
                p.remove(c)
            continue
        links = p.xpath(".//a")
        if links and len(t) < 900:
            lk = sum(len(re.sub(r"\s+", " ", a.text_content()).strip()) for a in links)
            if lk / max(len(t), 1) > 0.9 and len(links) >= 3:
                par = p.getparent()
                if par is not None:
                    par.remove(p)
                continue
        if BAD_LINE.search(t) and len(t) < 400:
            par = p.getparent()
            if par is not None:
                par.remove(p)


def _clean_links(node, base):
    from urllib.parse import urljoin
    for a in list(node.xpath(".//a")):
        h = a.get("href", "") or ""
        if BAD_LINK.search(h):
            a.drop_tag()
    for p in list(node.xpath(".//p")):
        as_ = p.xpath(".//a")
        t = re.sub(r"\s+", " ", p.text_content()).strip()
        if len(as_) >= 3 and len(t) <= 1500:
            items = []
            for a in as_:
                tx = re.sub(r"\s+", " ", a.text_content()).strip()
                if 6 <= len(tx) <= 200:
                    items.append((tx, a.get("href", "")))
            par = p.getparent()
            if par is None:
                continue
            if len(items) >= 2:
                from lxml import etree
                ul = etree.Element("ul")
                for tx, h in items:
                    li = etree.SubElement(ul, "li")
                    aa = etree.SubElement(li, "a")
                    aa.text = tx
                    if h:
                        aa.set("href", h)
                    aa.set("target", "_blank")
                    aa.set("rel", "noopener")
                idx = par.index(p)
                par.remove(p)
                par.insert(idx, ul)
            else:
                par.remove(p)


def _strip_promo_lists(node):
    for ul in list(node.xpath(".//ul|.//ol")):
        lis = [re.sub(r"\s+", " ", li.text_content()).strip() for li in ul.xpath("./li")]
        if not lis:
            continue
        hit = sum(1 for x in lis if PROMO.search(x))
        if hit >= 1 and hit / len(lis) >= 0.5:
            par = ul.getparent()
            if par is not None:
                par.remove(ul)


def _strip_noise_blocks(node):
    prev_share = False
    for el in list(node.xpath(".//p|.//li|.//h1|.//h2|.//h3|.//h4|.//div")):
        if el.getparent() is None:
            continue
        t = re.sub(r"\s+", " ", el.text_content()).strip()
        if not t:
            continue
        if len(t) <= 95 and NOISE_LINE.match(t):
            prev_share = bool(re.match(r"^share this article", t, re.I))
            el.getparent().remove(el)
            continue
        if prev_share and len(t) <= 4 and t.isdigit():
            el.getparent().remove(el)
        prev_share = False


def _trim_noise(frag):
    frag = re.sub(r"The post[\s\S]{0,320}?(first appeared on|appeared first on)[^<]{0,90}?\.", "", frag)
    frag = re.sub(r"^\s*Copied!\s*", "", frag)
    frag = re.sub(r"Related posts:[\s\S]*$", "", frag, flags=re.I)
    frag = re.sub(r"Source:\s*E8M_8888\s*", "", frag)
    return frag


def _cache_name(url):
    """原始网页缓存文件名：用链接的 md5，保证同一条永远是同一个文件。"""
    import hashlib
    h = hashlib.md5((url or "").encode("utf-8", "ignore")).hexdigest()[:16]
    return "h%s.html" % h


def step_offline(job, result, outdir, log, progress=None, cfg=None):
    """把每条原文整页存到本地，返回 [{i,file,full,fullpage,short,body,imgs,structure}]"""
    from lxml import html as LH, etree
    from urllib.parse import urljoin

    cfg = cfg or config.load_config()
    thr = int(cfg.get("short_text_chars") or 1200)

    log("④ 读取原文网页（判定短文/长文）…")
    page_dir = os.path.join(outdir, "原文")
    img_dir = os.path.join(outdir, "原文配图")
    raw_dir = os.path.join(job, "原始网页")
    os.makedirs(raw_dir, exist_ok=True)

    def _url_of(blob):
        """从缓存网页里取出它自己的真实链接（canonical / og:url），用来校验有没有张冠李戴。"""
        try:
            doc = LH.fromstring(blob.decode("utf-8", "ignore"))
        except Exception:
            return ""
        for xp in ('//link[@rel="canonical"]/@href', '//meta[@property="og:url"]/@content'):
            v = doc.xpath(xp)
            if v and v[0]:
                return v[0].strip()
        return ""

    def _same_article(a, b):
        """两个链接是不是同一篇：去掉查询串和末尾斜杠再比。"""
        def key(u):
            u = (u or "").strip().split("?")[0].split("#")[0].rstrip("/")
            return u.lower()
        ka, kb = key(a), key(b)
        return bool(ka) and bool(kb) and (ka == kb or ka.endswith(kb) or kb.endswith(ka))

    def get(i):
        x = result[i]
        if x.get("verdict") == "duplicate":
            return i, b"", "SKIP", False      # 重复条目复用旧译文，不重下网页
        # 缓存文件用「链接哈希」命名，不能用序号：
        # 序号会随订阅源排序变化，跨次运行同一序号可能是另一篇文章，
        # 就会出现「标题配着别人的正文」这种张冠李戴（2026-11-30 抓到 147/164 条错位）。
        cf = os.path.join(raw_dir, _cache_name(x["link"]))
        if os.path.exists(cf) and os.path.getsize(cf) > 20000:
            blob = open(cf, "rb").read()
            # 再校验一次网页自己的链接：不是这篇就当缓存无效，重新下
            if not _same_article(_url_of(blob), x["link"]):
                b, code, ok = http_get(x["link"], 25, retries=2)
                if ok and len(b) > 20000:
                    open(cf, "wb").write(b)
                    return i, b, code, ok
            else:
                return i, blob, "200", True
        b, code, ok = http_get(x["link"], 25, retries=2)
        if ok and len(b) > 20000:
            open(cf, "wb").write(b)
        return i, b, code, ok

    pages = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=10) as ex:
        for i, b, code, ok in ex.map(get, range(len(result))):
            pages[i] = (b, code, ok)
    bad = [i for i, (b, c, ok) in pages.items() if c not in ("SKIP",) and (not ok or len(b) < 2000)]
    skipped = sum(1 for (b, code, ok) in pages.values() if code == "SKIP")
    log("   取到 %d 页，被拦/失败 %d 页（重复条目 %d 条直接复用，未重下）"
        % (len(result) - len(bad) - skipped, len(bad), skipped))

    node_cache, raw_imgs, img_tasks = {}, {}, []
    for i, x in enumerate(result):
        b, code, ok = pages.get(i, (b"", "?", False))
        if not ok or not b or len(b) < 2000:
            node_cache[i] = None
            continue
        try:
            doc = LH.fromstring(b.decode("utf-8", "ignore"))
        except Exception:
            node_cache[i] = None
            continue
        raw_imgs[i] = _orig_images(doc, x["link"])
        node = _extract(doc)
        if node is None:
            node_cache[i] = None
            continue
        _clean_links(node, x["link"])
        _strip_promo_lists(node)
        _strip_noise_blocks(node)
        # 先判定长短，再决定要不要花时间下配图（长文不存图，省最多时间）
        body_pre = re.sub(r"\s+", " ", node.text_content()).strip()
        lk0 = " ".join(a.text_content() for a in node.xpath(".//a"))
        ratio0 = len(re.sub(r"\s+", " ", lk0)) / max(len(body_pre), 1)
        para_chars = _para_chars(node)
        fullpage0 = len(body_pre) >= 250 and ratio0 <= 0.5
        if not (fullpage0 and 50 < para_chars <= thr):
            node_cache[i] = ("digest", body_pre[:3000], fullpage0, para_chars)
            continue
        urls = []
        for el in node.xpath(".//*"):
            for a in list(el.attrib):
                if a.startswith("on") or a in ("loading", "sizes"):
                    el.attrib.pop(a, None)
            if el.tag == "a":
                h = el.attrib.get("href", "")
                if h.startswith("javascript:") or h.startswith("#"):
                    el.attrib.pop("href", None)
                elif h and not h.startswith("http"):
                    el.attrib["href"] = urljoin(x["link"], h)
                el.attrib["target"] = "_blank"
                el.attrib["rel"] = "noopener"
            if el.tag == "img":
                cands = []
                ss = el.attrib.get("srcset") or el.attrib.get("data-srcset") or ""
                if ss:
                    cands += [p.strip().split(" ")[0] for p in ss.split(",") if p.strip()][::-1]
                for k in ("data-src", "data-lazy-src", "data-original", "data-lazyload", "src"):
                    v = el.attrib.get(k)
                    if v:
                        cands.append(v)
                u = ""
                for c in cands:
                    c = html.unescape(c.strip())
                    if not c or c.startswith("data:"):
                        continue
                    if c.startswith("//"):
                        c = "https:" + c
                    if c.startswith("http"):
                        u = urljoin(x["link"], c)
                        break
                if not u or BAD_IMG_OFF.search(u):
                    p = el.getparent()
                    if p is not None:
                        p.remove(el)
                    continue
                urls.append(u)
        seen, keep = set(), []
        for u in urls:
            if u not in seen:
                seen.add(u)
                keep.append(u)
        if not keep:
            keep = list(raw_imgs.get(i, [])[:5])
        for j, u in enumerate(keep[:5]):
            img_tasks.append((i, j, u, "w%03d_%d%s" % (i, j, img_ext(u))))
        node_cache[i] = (node, keep[:5])

    def dl(t):
        i, j, u, fn = t
        return i, j, fn, curl_file(u, os.path.join(img_dir, fn), referer=result[i]["link"], timeout=20)

    local = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=10) as ex:
        for i, j, fn, ok in ex.map(dl, img_tasks):
            if ok:
                local.setdefault(i, {})[j] = fn
    log("   正文配图 %d 张" % sum(len(v) for v in local.values()))

    CSS = """body{margin:0;background:#fff;color:#222;font-family:"Microsoft YaHei",Georgia,serif;line-height:1.85}
.wrap{max-width:820px;margin:0 auto;padding:26px 20px 80px}
.bar{background:#eef6ff;border-left:4px solid #2b6cd4;padding:10px 14px;font-size:13.5px;color:#1b3f7a;border-radius:0 6px 6px 0;margin-bottom:20px}
.bar a{color:#2b6cd4} h1{font-size:22px;line-height:1.5;margin:0 0 8px}
.meta{color:#888;font-size:13px;margin-bottom:22px;padding-bottom:14px;border-bottom:1px solid #e3e5e9}
.art{font-size:16px;line-height:1.9} .art p{margin:0 0 15px} .art li{margin:0 0 7px}
.art ul,.art ol{padding-left:24px}
.art img{max-width:100%;height:auto;display:block;margin:18px auto;border-radius:4px}
.art a{color:#2b6cd4;word-break:break-word}
.art table{max-width:100%;overflow:auto;display:block}
.supp{margin-top:26px;padding:14px 16px;background:#f7f8fa;border-radius:6px;font-size:14px;color:#444}
.supp b{display:block;margin-bottom:6px}
.foot{margin-top:34px;font-size:13px;color:#888;border-top:1px solid #e3e5e9;padding-top:14px}
.foot a{color:#2b6cd4;text-decoration:none;background:#eef6ff;padding:6px 12px;border-radius:5px}
"""

    out = []
    for i, x in enumerate(result):
        fn = "原文-%03d.html" % i
        ok, full_page, frag, body_text, body_short, frag_short = False, False, "", "", "", ""
        clean_chars = 0
        got = node_cache.get(i)
        if isinstance(got, tuple) and got and got[0] == "digest":
            # 长文 / 取不到正文：不做本地原文页，只留一句摘要，正文请点原网站
            _, body_pre, fp0, pc = got
            feed_body = (x.get("body") or "").strip()
            body_text = (body_pre or feed_body)[:3000]
            if body_text:
                frag = "<p>" + html.escape(body_text[:900]) + "…</p>"
                ok = True
            full_page, clean_chars = fp0, pc
        elif got:
            node, urls = got
            for j, el in enumerate(node.xpath(".//img")):
                lf = local.get(i, {}).get(j)
                if lf:
                    el.attrib["src"] = "../原文配图/" + lf
                    for k in ("srcset", "data-src", "data-srcset", "data-lazy-src",
                              "data-original", "data-lazyload", "data-lazyloaded"):
                        el.attrib.pop(k, None)
                else:
                    p = el.getparent()
                    if p is not None:
                        p.remove(el)
            body_text = re.sub(r"\s+", " ", node.text_content()).strip()
            if not node.xpath(".//img"):
                cands = list(raw_imgs.get(i, []))
                for u2 in cands:
                    u2 = html.unescape((u2 or "").strip())
                    if u2.startswith("//"):
                        u2 = "https:" + u2
                    if not u2.startswith("http"):
                        continue
                    u2 = urljoin(x["link"], u2)
                    if BAD_IMG_OFF.search(u2):
                        continue
                    ff, fp = None, None
                    for (ii, jj, uu, fname) in img_tasks:
                        if ii == i and uu == u2:
                            ff = fname
                            break
                    if not ff:
                        ff = "w%03d_0%s" % (i, img_ext(u2))
                        fp = os.path.join(img_dir, ff)
                        if not curl_file(u2, fp, referer=x["link"], timeout=20):
                            continue
                    else:
                        fp = os.path.join(img_dir, ff)
                    if os.path.exists(fp):
                        fig = etree.Element("img")
                        fig.set("src", "../原文配图/" + ff)
                        first = node[0] if len(node) else None
                        if first is not None and first.tag == "p":
                            first.insert(0, fig)
                        else:
                            node.insert(0, fig)
                        local.setdefault(i, {})[99] = ff
                        break
            lk = " ".join(a.text_content() for a in node.xpath(".//a"))
            ratio = len(re.sub(r"\s+", " ", lk)) / max(len(body_text), 1)
            # 「干净正文」字数：只算真正的段落，剔掉导航/链接墙，用来判定短文还是长文
            para_chars = 0
            for el in node.xpath(".//p|.//h2|.//h3|.//h4|.//li|.//blockquote"):
                t = re.sub(r"\s+", " ", el.text_content()).strip()
                if not t:
                    continue
                ll = " ".join(a.text_content() for a in el.xpath(".//a"))
                if ll and len(re.sub(r"\s+", " ", ll)) / max(len(t), 1) >= 0.6:
                    continue
                para_chars += len(t)
            if len(body_text) >= 250 and ratio <= 0.5:
                frag = _trim_noise(LH.tostring(node, encoding="unicode", method="html"))
                ok, full_page = True, True
                clean_chars = para_chars
            elif body_text:
                body_short = body_text
                frag_short = _trim_noise(LH.tostring(node, encoding="unicode", method="html"))
                body_text = ""
                clean_chars = para_chars
            else:
                clean_chars = 0

        feed_body = (x.get("body") or "").strip()
        extra = ""
        if not ok and body_short and feed_body and feed_body not in body_short:
            frag = frag_short
            extra = '<div class="supp"><b>订阅源里还有这些内容（补齐用）：</b><p>' + html.escape(feed_body) + "</p></div>"
            body_text = body_short + " " + feed_body
            ok = True
        elif not ok:
            body_text = feed_body
            if body_text:
                frag = "<p>" + html.escape(body_text) + "</p>"
            ok = bool(body_text)

        note = ("这一页是<b>已提前下载到本地的原文</b>，点开即看，不用联网等加载。正文为外文原文，中文译文见同一条的「中文全文」。"
                if full_page else "已保存订阅源里的原文正文；想看完整版可点下方「去原网站核对」。")
        page = ('<!DOCTYPE html><html lang="zh-CN"><head><meta charset="UTF-8">'
                '<meta name="viewport" content="width=device-width,initial-scale=1">'
                '<title>%s · 本地原文</title><style>%s</style></head><body><div class="wrap">'
                '<div class="bar">%s</div><h1>%s</h1>'
                '<div class="meta">来源：%s　·　%s　·　原标题：%s</div>'
                '<div class="art">%s</div>%s'
                '<div class="foot"><a href="../晨报-%s.html">← 返回晨报</a>'
                '<a href="%s" target="_blank" rel="noopener">去原网站核对 ↗</a></div></div></body></html>'
                ) % (html.escape(x["title"]), CSS, note, html.escape(x["title"]),
                     html.escape(x["source"]), x["date"][:16].replace("T", " "),
                     html.escape(x["title"]), frag, extra,
                     x.get("_date", ""), html.escape(x["link"]))
        open(os.path.join(page_dir, fn), "w", encoding="utf-8").write(page)
        short = full_page and 50 < clean_chars <= thr
        out.append(dict(i=i, file="原文/" + fn, full=ok, fullpage=full_page,
                        short=short, body=body_text[:12000],
                        imgs=len(local.get(i, {}))))
    if progress:
        progress(len(result), len(result), "原文页 %d/%d" % (len(result), len(result)))
    return out


# ---------------------------------------------------------------- 6. 段落骨架
def br_paras(el):
    from lxml import html as LH
    frag = LH.tostring(el, encoding="unicode")
    frag = re.sub(r"(?is)(<br\s*/?>\s*){2,}", "\n@@P@@\n", frag)
    frag = re.sub(r"(?i)<br\s*/?>", " ", frag)
    try:
        tmp = LH.fragment_fromstring(frag, create_parent="div") if frag.strip() else None
    except Exception:
        tmp = None
    text = tmp.text_content() if tmp is not None else el.text_content()
    return [re.sub(r"\s+", " ", p).strip() for p in text.split("@@P@@") if len(re.sub(r"\s+", " ", p).strip()) >= 2]


TRAIL = re.compile(r"(The post[\s\S]{0,320}?(?:first appeared on|appeared first on)[^.]{0,90}\.)\s*(Related posts:[\s\S]*)?$", re.I)


def clean_feed(t):
    t = TRAIL.sub("", t)
    t = re.sub(r"\s*Related posts:[\s\S]*$", "", t, flags=re.I)
    return re.sub(r"\s+", " ", t or "").strip()


def step_structure(job, result, outdir, log, only_idx=None):
    from lxml import html as LH
    log("⑤ 切分段落（为中文全文排版）…")
    # 这一步直接读刚生成的原文页，保证段落顺序与原文页一致
    # only_idx：只有「短文」才需要中文全文，长文只出标题+摘要，切段就跳过，省时间
    struct = {}
    pages = os.path.join(outdir, "原文")
    for i, x in enumerate(result):
        if only_idx is not None and i not in only_idx:
            continue
        p = os.path.join(pages, "原文-%03d.html" % i)
        if not os.path.exists(p):
            continue
        doc = LH.fromstring(open(p, encoding="utf-8").read())
        art = doc.find('.//div[@class="art"]')
        if art is None:
            continue
        blocks = []
        for el in art.xpath(".//p|.//li|.//h2|.//h3|.//h4|.//blockquote|.//img"):
            if el.tag == "img":
                blocks.append({"t": "img", "src": os.path.basename(el.get("src", ""))})
                continue
            t = re.sub(r"\s+", " ", el.text_content()).strip()
            if not t:
                continue
            kind = {"h2": "h", "h3": "h", "h4": "h", "li": "li", "blockquote": "q"}.get(el.tag, "p")
            blocks.append({"t": kind, "x": t})
        if len([b for b in blocks if b["t"] != "img"]) < 5:
            blocks = []
            for el in art.xpath("./*"):
                if el.tag == "img":
                    blocks.append({"t": "img", "src": os.path.basename(el.get("src", ""))})
                    continue
                for im in el.xpath(".//img"):
                    blocks.append({"t": "img", "src": os.path.basename(im.get("src", ""))})
                for para in br_paras(el):
                    blocks.append({"t": "p", "x": para})
        seen, dedup = set(), []
        for b in blocks:
            if b["t"] == "img":
                dedup.append(b)
                continue
            t = clean_feed(b["x"])
            if not t:
                continue
            k = re.sub(r"[\W_]+", "", t).lower()[:220]
            if len(k) > 40 and k in seen:
                continue
            seen.add(k)
            dedup.append({"t": b["t"], "x": t})
        struct[i] = dedup
    units = {}
    for i, bl in struct.items():
        n = 0
        for b in bl:
            if b["t"] != "img":
                n += 1
                units["%d#%d" % (i, n)] = b["x"]
    log("   %d 段" % len(units))
    return struct, units


# ---------------------------------------------------------------- 7. 中文全文页
CN_CSS = """body{margin:0;background:#f5f6f8;color:#222;font-family:"Microsoft YaHei","PingFang SC",sans-serif;line-height:1.9}
.wrap{max-width:840px;margin:0 auto;padding:24px 20px 70px}
.bar{background:#eef6ff;border-left:4px solid #2b6cd4;padding:11px 15px;font-size:13.5px;color:#1b3f7a;border-radius:0 6px 6px 0;margin-bottom:20px;display:flex;gap:12px;flex-wrap:wrap;align-items:center}
.bar a{background:#2b6cd4;color:#fff;padding:5px 13px;border-radius:5px;text-decoration:none;font-size:13px}
.bar a.ghost{background:#fff;color:#2b6cd4}
h1{font-size:23px;line-height:1.55;margin:0 0 8px}
.meta{color:#888;font-size:12.8px;margin-bottom:20px;padding-bottom:13px;border-bottom:1px solid #e3e5e9}
.meta b{color:#2b6cd4;font-weight:600}
.art{background:#fff;border:1px solid #e3e5e9;border-radius:9px;padding:22px 24px;font-size:16px}
.art p{margin:0 0 16px}
.art h2,.art h3{font-size:18px;margin:24px 0 12px;padding-left:9px;border-left:3px solid #2b6cd4}
.art blockquote{margin:0 0 16px;padding:8px 14px;background:#f8f9fb;border-left:3px solid #d5d8de;color:#555;font-size:15px}
.art li{margin:0 0 8px} .art ul,.art ol{padding-left:24px}
.art figure{margin:20px 0}
.art img{max-width:100%;height:auto;display:block;margin:0 auto;border-radius:5px;background:#fafafa}
.art figcaption{font-size:11.5px;color:#999;text-align:center;margin-top:6px}
details.orig{background:#fff;border:1px solid #e3e5e9;border-radius:9px;padding:14px 18px;margin-top:18px;font-size:14px;color:#555;line-height:1.8}
details.orig summary{cursor:pointer;color:#2b6cd4;font-size:14px}
details.orig .ob{margin-top:12px;max-height:520px;overflow:auto;padding-top:6px;border-top:1px dashed #e3e5e9}
details.orig .ob p{margin:0 0 11px}
.foot{margin-top:26px;font-size:12.8px;color:#888;display:flex;gap:12px;flex-wrap:wrap;align-items:center}
.foot a{color:#2b6cd4;text-decoration:none;background:#eef6ff;padding:6px 13px;border-radius:5px}
"""


def _cn_page(zh_title, blocks, trans_units, x, i, date_str, cn_dir, img_dir, card_img_dir,
             tag="中文全文"):
    """把一段已切好的段落 + 译文渲染成中文页；banner 文案由 tag 决定。"""
    if not zh_title or not blocks:
        return False
    htmls, pic_n, n = [], 0, 0
    for b in blocks:
        if b["t"] == "img":
            fn = os.path.basename(b["src"])
            if not os.path.exists(os.path.join(img_dir, fn)):
                continue
            pic_n += 1
            htmls.append('<figure><img src="../原文配图/%s" loading="lazy" alt="原文配图 %d">'
                         '<figcaption>原文配图 %d</figcaption></figure>' % (fn, pic_n, pic_n))
            continue
        n += 1
        t = trans_units.get("%d#%d" % (i, n)) or b["x"]
        if b["t"] == "h":
            htmls.append("<h2>%s</h2>" % html.escape(t))
        elif b["t"] == "li":
            htmls.append("<p>· %s</p>" % html.escape(t))
        elif b["t"] == "q":
            htmls.append("<blockquote>%s</blockquote>" % html.escape(t))
        else:
            htmls.append("<p>%s</p>" % html.escape(t))
    if pic_n == 0:
        figs = []
        for fn in (x.get("local_imgs") or [])[:2]:
            if os.path.exists(os.path.join(card_img_dir, fn)):
                figs.append('<figure><img src="../配图/%s" loading="lazy" alt="原文配图">'
                            '<figcaption>原文配图</figcaption></figure>' % fn)
        if figs:
            htmls = htmls[:1] + figs + htmls[1:]

    orig = "".join("<p>%s</p>" % html.escape(b["x"]) for b in blocks if b["t"] != "img")
    page = ('<!DOCTYPE html><html lang="zh-CN"><head><meta charset="UTF-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            '<title>%s · %s</title><style>%s</style></head><body><div class="wrap">'
            '<div class="bar"><b>%s（可直接当写稿底子）</b>'
            '<a href="../原文/原文-%03d.html">看外文原网页</a>'
            '<a class="ghost" href="../晨报-%s.html">← 回晨报</a></div>'
            '<h1>%s</h1><div class="meta">来源：<b>%s</b>　·　%s 原文时间　·　原标题：%s</div>'
            '<div class="art">%s</div>'
            '<details class="orig"><summary>对照外文原文（逐段，方便核对细节）</summary><div class="ob">%s</div></details>'
            '<div class="foot"><a href="../原文/原文-%03d.html">打开外文原网页（本地）</a>'
            '<a href="%s" target="_blank" rel="noopener">去原网站核对 ↗</a></div>'
            '</div></body></html>'
            ) % (html.escape(zh_title), html.escape(tag), CN_CSS, html.escape(tag), i, date_str,
                 html.escape(zh_title), html.escape(x["source"]),
                 x["date"][:16].replace("T", " "), html.escape(x["title"]),
                 "".join(htmls), orig, i, html.escape(x["link"]))
    open(os.path.join(cn_dir, "中文-%03d.html" % i), "w", encoding="utf-8").write(page)
    return True


def step_cn(job, result, struct, trans_units, titles, outdir, date_str, log):
    log("⑥ 生成中文全文页（只给短文做）…")
    cn_dir = os.path.join(outdir, "中文")
    img_dir = os.path.join(outdir, "原文配图")
    card_img_dir = os.path.join(outdir, "配图")
    made = 0
    for i, x in enumerate(result):
        if x.get("verdict") == "duplicate":
            continue                      # 重复条目由 step_cn_dup 处理
        zh_title, _ = titles.get(x["title"], ("", ""))
        if not zh_title:
            continue                      # 没翻的不做中文页
        if _cn_page(zh_title, struct.get(i, []), trans_units, x, i, date_str,
                    cn_dir, img_dir, card_img_dir):
            made += 1
    log("   %d 个中文全文页" % made)
    return made


# ---------------------------------------------------------------- 7.5 复用上次的重复条目
def save_titles_to_archive(titles, result):
    """把这次翻好的中文标题/摘要写回存档，明天遇到同一条就能直接复用，不再重复翻译。"""
    p = config.STATE_PATH
    if not os.path.exists(p) or not titles:
        return 0
    try:
        arr = _load_json(p)
    except Exception:
        return 0
    by_link = {a.get("link"): a for a in arr}
    by_title = {a.get("title"): a for a in arr}
    n = 0
    for x in result:
        if x.get("verdict") == "duplicate":
            continue
        v = titles.get(x["title"])
        if not v or not v[0]:
            continue
        a = by_link.get(x["link"]) or by_title.get(x["title"])
        if a is None:
            continue
        a["cn_title"], a["cn_summary"] = v[0], v[1] or ""
        n += 1
    if n:
        _save_json(p, arr)
    return n


def _prev_index(root, today):
    """扫以前日期的成品，建「原标题 → (日期文件夹, 序号)」索引，用于复用旧译文。"""
    idx = {}
    try:
        names = sorted(os.listdir(root), reverse=True)
    except Exception:
        return idx
    for name in names:
        if name == today:
            continue
        d = os.path.join(root, name)
        pdir = os.path.join(d, "原文")
        if not os.path.isdir(pdir):
            continue
        for fn in os.listdir(pdir):
            m = re.match(r"原文-(\d+)\.html$", fn)
            if not m:
                continue
            try:
                head = open(os.path.join(pdir, fn), encoding="utf-8").read(4000)
            except Exception:
                continue
            mm = re.search(r"<title>(.*?) · 本地原文</title>", head, re.S)
            if not mm:
                continue
            t = html.unescape(mm.group(1))
            idx.setdefault(norm(t) or t, (d, int(m.group(1))))
    return idx


def reuse_duplicates(result, cfg, date_str, log):
    """已删除的重复条目：直接拿上次翻好的中文标题、摘要和段落，不再花钱花时间重翻。"""
    from lxml import html as LH
    if not any(x.get("verdict") == "duplicate" for x in result):
        return {}, {}
    idx = _prev_index(cfg["output_dir"], date_str)
    titles_patch, sections = {}, {}
    hit = 0
    for i, x in enumerate(result):
        if x.get("verdict") != "duplicate":
            continue
        # 优先用存档里记着的中文标题（上一轮翻译时已写回，直接拿来用、零成本）
        st_title, st_summary = "", ""
        try:
            arr = _load_json(config.STATE_PATH)
            for a in arr:
                if (x.get("dup_link") and a.get("link") == x.get("dup_link")) or \
                        (x.get("dup_title") and a.get("title") == x.get("dup_title")):
                    st_title, st_summary = a.get("cn_title") or "", a.get("cn_summary") or ""
                    break
        except Exception:
            pass
        if st_title:
            titles_patch[x["title"]] = (st_title, st_summary)
            hit += 1
        loc = idx.get(norm(x.get("dup_title") or x["title"])) or idx.get(norm(x["title"]))
        if not loc:
            continue
        folder, pidx = loc
        cnp = os.path.join(folder, "中文", "中文-%03d.html" % pidx)
        if os.path.exists(cnp):
            try:
                doc = LH.fromstring(open(cnp, encoding="utf-8").read())
                h1 = doc.find(".//h1")
                zh = re.sub(r"\s+", " ", h1.text_content()).strip() if h1 is not None else ""
                ps = doc.xpath('.//*[contains(@class,"art")]//p')
                summary = " ".join(re.sub(r"\s+", " ", p.text_content()).strip()
                                   for p in ps[:2])[:260]
                if zh:
                    titles_patch[x["title"]] = (zh, summary)
                    hit += 1
            except Exception:
                pass
        pp = os.path.join(folder, "原文", "原文-%03d.html" % pidx)
        if os.path.exists(pp):
            try:
                doc = LH.fromstring(open(pp, encoding="utf-8").read())
                art = doc.find('.//div[@class="art"]')
                if art is not None:
                    blocks = []
                    for el in art.xpath(".//p|.//li|.//h2|.//h3|.//h4|.//blockquote|.//img"):
                        if el.tag == "img":
                            blocks.append({"t": "img", "src": os.path.basename(el.get("src", ""))})
                            continue
                        t = re.sub(r"\s+", " ", el.text_content()).strip()
                        if not t:
                            continue
                        kind = {"h2": "h", "h3": "h", "h4": "h", "li": "li",
                                "blockquote": "q"}.get(el.tag, "p")
                        blocks.append({"t": kind, "x": t})
                    if blocks:
                        sections[i] = blocks
            except Exception:
                pass
    if hit or sections:
        log("   重复条目复用上次的译文 %d 条、段落 %d 条（不重新翻译）" % (hit, len(sections)))
    return titles_patch, sections


def step_cn_dup(result, titles, dup_sections, outdir, date_str, log):
    """被删的重复条目也生成中文页，方便回头翻看（用的是之前翻好的结果）。"""
    cn_dir = os.path.join(outdir, "中文")
    img_dir = os.path.join(outdir, "原文配图")
    card_img_dir = os.path.join(outdir, "配图")
    made = 0
    for i, x in enumerate(result):
        if x.get("verdict") != "duplicate":
            continue
        zh, _ = titles.get(x["title"], ("", ""))
        if not zh:
            continue
        if _cn_page(zh, dup_sections.get(i, []), {}, x, i, date_str,
                    cn_dir, img_dir, card_img_dir, tag="中文全文（重复条目）"):
            made += 1
    if made:
        log("   %d 个重复条目的中文页" % made)
    return made


# ---------------------------------------------------------------- 8. 晨报主页
MAIN_CSS = """
:root{
  --bg:#f6f7f9; --card:#fff; --ink:#14171c; --ink2:#5b6470; --ink3:#8b95a3;
  --line:#e6e9ee; --line2:#eef1f5; --accent:#1f6feb; --accent-soft:#eaf2ff;
  --warn:#b7791f; --warn-soft:#fdf3e0; --ok:#1a7a35; --ok-soft:#e7f5ea;
  --radius:12px; --shadow:0 1px 2px rgba(16,24,40,.05),0 1px 3px rgba(16,24,40,.06);
}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);
  font-family:"Microsoft YaHei","PingFang SC","Segoe UI",sans-serif;
  font-size:15px;line-height:1.7;-webkit-font-smoothing:antialiased}
.wrap{max-width:860px;margin:0 auto;padding:0 20px 100px}

/* ---- 页头 ---- */
.hero{position:sticky;top:0;z-index:20;background:rgba(246,247,249,.92);
  backdrop-filter:saturate(180%) blur(8px);border-bottom:1px solid var(--line);
  margin:0 -20px 26px;padding:18px 20px 14px}
.hero-top{display:flex;align-items:baseline;gap:12px;flex-wrap:wrap}
h1{font-size:23px;margin:0;letter-spacing:.3px;font-weight:700}
.sub{color:var(--ink3);font-size:12.5px;margin-top:3px}
.stats{display:flex;gap:8px;margin-top:12px;flex-wrap:wrap}
.stat{background:var(--card);border:1px solid var(--line);border-radius:8px;
  padding:5px 11px;font-size:12px;color:var(--ink2);box-shadow:var(--shadow)}
.stat b{color:var(--ink);font-size:14px;font-weight:700;margin-right:3px}

.toolbar{display:flex;gap:8px;align-items:center;margin-top:11px;flex-wrap:wrap}
.search{flex:1;min-width:200px;position:relative}
.search input{width:100%;padding:7px 12px 7px 32px;border:1px solid var(--line);border-radius:8px;
  font-family:inherit;font-size:13px;background:var(--card);color:var(--ink);outline:none;
  transition:border-color .15s,box-shadow .15s}
.search input:focus{border-color:var(--accent);box-shadow:0 0 0 3px var(--accent-soft)}
.search svg{position:absolute;left:10px;top:50%;transform:translateY(-50%);
  width:15px;height:15px;stroke:var(--ink3);fill:none;stroke-width:2}
.mini{background:var(--card);border:1px solid var(--line);border-radius:8px;color:var(--ink2);
  font-family:inherit;font-size:12px;padding:7px 12px;cursor:pointer;transition:.15s}
.mini:hover{border-color:var(--accent);color:var(--accent)}
.hint{font-size:11.5px;color:var(--ink3);margin-left:auto}

/* ---- 说明条 ---- */
.note{background:var(--accent-soft);border:1px solid #d6e6ff;border-radius:var(--radius);
  padding:11px 15px;font-size:13px;color:#1b3f7a;margin-bottom:26px;line-height:1.65}
.note b{color:#12356b}

/* ---- 分区 ---- */
h2,.h2{font-size:16.5px;margin:34px 0 12px;display:flex;align-items:center;gap:9px;font-weight:700}
h2::before,.h2::before{content:"";width:3px;height:16px;background:var(--accent);border-radius:2px;flex:none}
h2 .n{color:var(--ink3);font-weight:400;font-size:13px}
h2 .n.hide{display:none}
.sec.hide{display:none}
details.sec.fold{background:var(--card);border:1px solid var(--line);border-radius:var(--radius);
  box-shadow:var(--shadow);margin-top:16px}
details.sec.fold>summary{list-style:none;cursor:pointer;padding:14px 16px;display:flex;
  align-items:center;gap:9px;font-size:16.5px;font-weight:700;margin:0}
details.sec.fold>summary.h2{margin:0}
details.sec.fold>summary::-webkit-details-marker{display:none}
details.sec.fold>summary::before{content:"";width:3px;height:16px;background:var(--ink3);
  border-radius:2px;flex:none;transition:.2s}
details.sec.fold[open]>summary::before{background:var(--accent)}
details.sec.fold>summary .n{color:var(--ink3);font-weight:400;font-size:13px;margin-left:auto}
details.sec.fold>.secbody{padding:0 16px 12px}
details.sec.fold[open]>summary .n{color:var(--accent)}
details.sec.fold>.card{margin-left:0;margin-right:0;border-radius:8px}
details.sec.fold>*{margin-left:0}

/* ---- 卡片 ---- */
.card{background:var(--card);border:1px solid var(--line);border-radius:var(--radius);
  margin-bottom:8px;box-shadow:var(--shadow);overflow:hidden;transition:box-shadow .15s,border-color .15s}
.card:hover{box-shadow:0 2px 6px rgba(16,24,40,.08),0 4px 12px rgba(16,24,40,.05)}
.card.open{border-color:#d0dcff;box-shadow:0 2px 8px rgba(31,111,235,.10)}
.ch{padding:13px 16px;cursor:pointer;display:flex;gap:11px;align-items:flex-start}
.ch:hover{background:#fbfcfe}
.ar{color:var(--ink3);transition:transform .18s;font-size:13px;margin-top:4px;flex:none}
.card.open .ar{transform:rotate(90deg);color:var(--accent)}
.ct{flex:1;min-width:0}
.zh{font-size:15.5px;font-weight:600;color:var(--ink);line-height:1.55}
.card.open .zh{color:var(--accent)}
.meta{font-size:12px;color:var(--ink3);margin-top:5px;display:flex;gap:9px;
  flex-wrap:wrap;align-items:center}
.src{color:var(--accent);font-weight:600}
.b{font-size:10.5px;padding:1.5px 7px;border-radius:20px;font-weight:500;letter-spacing:.2px;white-space:nowrap}
.b.new{background:var(--ok-soft);color:var(--ok)}
.b.upd{background:var(--warn-soft);color:var(--warn)}
.b.short{background:var(--accent-soft);color:var(--accent)}
.b.long{background:#f1f3f6;color:var(--ink3)}
.cb{display:none;border-top:1px solid var(--line2);padding:15px 16px 16px 40px}
.card.open .cb{display:block}
.tr{font-size:14px;color:#333;background:#f8fafc;border-left:3px solid #dbe4f0;
  border-radius:0 8px 8px 0;padding:11px 14px;margin-bottom:14px;line-height:1.75}
.gals{display:flex;gap:10px;flex-wrap:wrap;margin-bottom:13px}
figure{margin:0;width:216px;border:1px solid var(--line);border-radius:8px;overflow:hidden;background:#fff}
figure img{width:100%;display:block;max-height:180px;object-fit:cover}
figcaption{font-size:11px;color:var(--ink3);padding:5px 8px;background:#fbfcfd}
.noimg{font-size:12.5px;color:var(--ink3);background:#fafbfc;border:1px dashed var(--line);
  padding:9px 12px;border-radius:8px;margin-bottom:13px}
.links{font-size:12.5px;display:flex;gap:9px;align-items:center;flex-wrap:wrap}
.links a{color:#fff;background:var(--accent);padding:6px 13px;border-radius:7px;
  text-decoration:none;transition:.15s}
.links a:hover{background:#1a5fd0}
.links a.web{color:var(--accent);background:var(--accent-soft)}
.links a.web:hover{background:#dceaff}
.ot{color:var(--ink3);font-size:11.5px;flex-basis:100%;margin-top:2px;line-height:1.6}

details.dups{background:var(--card);border:1px dashed var(--line);border-radius:var(--radius);padding:4px 8px}
details.dups>summary{padding:11px 12px;cursor:pointer;font-size:13px;color:var(--ink2)}
.dcard{border-top:1px solid var(--line2);padding:11px 13px}
.dcard .dh{font-size:13.5px;color:var(--ink);font-weight:600}
.dcard .dm{font-size:12px;color:var(--ink3);margin-top:3px}
.dcard .dl{margin-top:9px;font-size:12.5px;display:flex;gap:9px;flex-wrap:wrap}
.dcard .dl a{color:var(--accent);text-decoration:none;background:var(--accent-soft);
  padding:5px 12px;border-radius:7px}
.foot{margin-top:40px;font-size:12px;color:var(--ink3);border-top:1px solid var(--line);padding-top:15px;line-height:1.8}
.empty{display:none;padding:26px;text-align:center;color:var(--ink3);font-size:13.5px}
.empty.show{display:block}
@media(max-width:560px){
  .wrap{padding:0 12px 70px} .hero{margin:0 -12px 20px;padding:14px 12px}
  .cb{padding-left:16px} .zh{font-size:14.5px}
}
"""



MAIN_JS = """
function tog(e){e.parentNode.classList.toggle("open")}
(function(){
  // 全部展开 / 全部收起
  function setAll(open){
    document.querySelectorAll('.card').forEach(function(c){c.classList.toggle('open',open)});
  }
  var be=document.getElementById('expandAll'), bc=document.getElementById('collapseAll');
  if(be) be.onclick=function(){setAll(true)};
  if(bc) bc.onclick=function(){setAll(false)};

  // 搜索：按中文标题、来源、原标题、摘要一起找
  var q=document.getElementById('q'), empty=document.getElementById('noHit');
  if(!q) return;
  var timer=null;
  function apply(){
    var kw=q.value.trim().toLowerCase();
    var hit=0;
    document.querySelectorAll('.sec').forEach(function(sec){
      var shown=0;
      sec.querySelectorAll('.card').forEach(function(c){
        var ok = !kw || c.textContent.toLowerCase().indexOf(kw)>=0;
        c.style.display = ok ? '' : 'none';
        if(ok) shown++;
      });
      sec.style.display = shown ? '' : 'none';
      // 命中的内容在折叠区里（默认收起），自动展开，否则搜到了却看不见
      if(sec.tagName==='DETAILS' && shown && kw) sec.open = true;
      var n=sec.querySelector('.n');
      if(n) n.textContent = shown + (kw ? ' / ' : '') + (sec.querySelectorAll('.card').length) + ' 条';
      hit+=shown;
    });
    if(empty) empty.classList.toggle('show', hit===0 && kw!=='');
  }
  q.addEventListener('input', function(){clearTimeout(timer);timer=setTimeout(apply,140)});
  q.addEventListener('keydown', function(e){if(e.key==='Escape'){q.value='';apply();q.blur()}});
})();
"""

def _md5(s):
    import hashlib
    return hashlib.md5(re.sub(r"\s+", " ", s or "").encode()).hexdigest()


def step_build(job, result, buckets, titles, offline_rows, outdir, date_str, log, cfg=None):
    log("⑦ 生成晨报主页…")
    cfg = cfg or config.load_config()
    win_days = max(1, round(float((cfg or {}).get("window_hours") or 48) / 24))
    off = {o["i"]: o for o in offline_rows}
    cn_made = set()
    for i in range(len(result)):
        if os.path.exists(os.path.join(outdir, "中文", "中文-%03d.html" % i)):
            cn_made.add(i)

    def cn_for(x):
        zh, body = titles.get(x["title"], ("", ""))
        if zh:
            return zh, body
        return (x["title"], "这条暂缺中文摘要，可展开看原文要点，或点下方「打开原文」。")

    def to_bj(s):
        try:
            d = datetime.fromisoformat(s) + timedelta(hours=8)
            return d.strftime("%m-%d %H:%M")
        except Exception:
            return s[:16]

    def card(x):
        i = x["_id"]
        zh, body = cn_for(x)
        o = off.get(i, {})
        # 篇幅标识：短文=已翻好全文；长文=只有标题+摘要；取不到=要看摘要
        if i in cn_made and o.get("short"):
            tag = '<span class="b short">短文 · 已翻全文</span>'
        elif i in cn_made:
            tag = '<span class="b short">已翻全文</span>'
        elif o.get("full"):
            tag = '<span class="b long">长文 · 摘要</span>'
        else:
            tag = '<span class="b long">摘要</span>'
        imgs = "".join(
            '<figure><img src="配图/%s" loading="lazy" onerror="this.parentNode.style.display=\'none\'">'
            '<figcaption>原文配图 %d</figcaption></figure>' % (html.escape(fn), j + 1)
            for j, fn in enumerate((x.get("local_imgs") or [])[:3]))
        if not imgs:
            imgs = '<div class="noimg">这条没取到配图，可直接看中文摘要或点原文。</div>'
        badge = {"new": '<span class="b new">新料</span>',
                 "update": '<span class="b upd">与昨日同题材 · 有增量</span>',
                 "duplicate": ""}.get(x["verdict"], "")
        links = []
        if i in cn_made:
            links.append('<a href="中文/中文-%03d.html" target="_blank">看中文全文（配图在原位置）↗</a>' % i)
        if o.get("file"):
            if o.get("short"):
                links.append('<a class="web" href="%s" target="_blank">看外文原文（本地全文）↗</a>'
                             % html.escape(o["file"]))
            else:
                links.append('<a class="web" href="%s" target="_blank">看本地摘要页 ↗</a>'
                             % html.escape(o["file"]))
        links.append('<a class="web" href="%s" target="_blank">去原网站看全文 ↗</a>' % html.escape(x["link"]))
        links.append('<span class="ot">原标题：%s</span>' % html.escape(x["title"][:110]))
        return ('<div class="card"><div class="ch" onclick="tog(this)"><span class="ar">▸</span>'
                '<div class="ct"><div class="zh">%s</div><div class="meta">%s %s<span class="src">%s</span>'
                '<span>%s 北京时间</span><span>%s</span></div></div></div>'
                '<div class="cb"><div class="tr">%s</div><div class="gals">%s</div>'
                '<div class="links">%s</div></div></div>'
                ) % (html.escape(zh), tag, badge, html.escape(x["source"]), to_bj(x["date"]),
                     html.escape(x["why"]), html.escape(body or "这条暂缺中文摘要，可展开看原文。"), imgs,
                     "".join(links))

    def dup_card(x):
        """被删的重复条目：也能展开看摘要、中文全文、原文，不是死名单。"""
        i = x["_id"]
        zh, body = cn_for(x)
        o = off.get(i, {})
        links = []
        if i in cn_made:
            links.append('<a href="中文/中文-%03d.html" target="_blank">看中文全文 ↗</a>' % i)
        if o.get("file"):
            links.append('<a href="%s" target="_blank">看外文原文 ↗</a>' % html.escape(o["file"]))
        links.append('<a href="%s" target="_blank">去原网站 ↗</a>' % html.escape(x["link"]))
        return ('<div class="dcard"><div class="dh">%s ｜ %s</div>'
                '<div class="dm">%s · %s</div>'
                '<div class="dm" style="margin-top:5px;color:#555">%s</div>'
                '<div class="dl">%s</div></div>'
                ) % (html.escape(x["source"]), html.escape(zh), to_bj(x["date"]),
                     html.escape(x["why"]), html.escape(body or ""), "".join(links))

    for i, x in enumerate(result):
        x["_id"] = i
    dups = [x for x in result if x["verdict"] == "duplicate"]

    def sec(key, title):
        items = buckets.get(key, [])
        body = "".join(card(x) for x in items)
        if not items:
            return ""
        if key == "其他":
            # 教程/评测/促销类量大，默认折叠，别把重点埋在下面
            return ('<details class="sec fold" data-sec="%s"><summary class="h2"><span>%s</span>'
                    '<span class="n">%d 条，点击展开</span></summary>'
                    '<div class="secbody">%s</div></details>'
                    % (key, title, len(items), body))
        return ('<section class="sec" data-sec="%s"><h2>%s<span class="n">%d 条</span></h2>%s</section>'
                % (key, title, len(items), body))

    duphtml = "".join(dup_card(x) for x in dups)
    sec_html = (sec("重点", "今日重点") + sec("产业与新奇", "产业与新奇")
                + sec("其他", "其他更新（教程 / 评测 / 促销类）"))

    n_short = sum(1 for x in result if off.get(x["_id"], {}).get("short"))
    n_long = sum(1 for x in result
                 if x.get("verdict") != "duplicate" and off.get(x["_id"], {}).get("fullpage")
                 and not off.get(x["_id"], {}).get("short"))

    page = ('<!DOCTYPE html><html lang="zh-CN"><head><meta charset="UTF-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            '<title>相机资讯晨报 · %s</title><style>%s</style></head><body>'
            '<div class="hero"><div class="hero-top"><h1>相机资讯晨报</h1>'
            '<div class="sub">%s · 抓取窗口：近 %d 天 · 已与历史存档自动比对</div></div>'
            '<div class="stats">'
            '<span class="stat"><b>%d</b>条资讯</span>'
            '<span class="stat"><b>%d</b>条重点</span>'
            '<span class="stat"><b>%d</b>条已翻全文</span>'
            '<span class="stat"><b>%d</b>条长文</span>'
            '<span class="stat"><b>%d</b>条已去重</span>'
            '</div>'
            '<div class="toolbar">'
            '<div class="search"><svg viewBox="0 0 24 24"><circle cx="11" cy="11" r="7"/>'
            '<path d="M20 20l-4-4"/></svg>'
            '<input id="q" type="text" placeholder="搜索标题、来源、原标题…" autocomplete="off"></div>'
            '<button class="mini" id="expandAll">全部展开</button>'
            '<button class="mini" id="collapseAll">全部收起</button>'
            '<span class="hint">点标题展开摘要与配图</span>'
            '</div></div>'
            '<div class="wrap">'
            '<div class="note">点任意一条标题展开，看中文摘要和原文配图。'
            '<b>已翻全文</b>的条目配图按原位置排好；<b>长文</b>只给中文标题+摘要，点原文链接自己看。'
            '本次共 %d 条，删掉完全重复 <b>%d</b> 条（下面也能点开看）。</div>'
            '%s'
            '<h2>已自动删除的「完全重复」<span class="n">%d 条，点开仍可查看</span></h2>'
            '<details class="dups"><summary>展开看看删了什么（每条都写了理由，并提供原文/中文入口）</summary>%s</details>'
            '<div class="empty" id="noHit">没有匹配的内容，换个关键词试试。</div>'
            '<div class="foot">本页 +「配图」「原文」「原文配图」「中文」五个部分要一起挪动才不会丢图。'
            '日文站、法文站单独标了来源。短文全文和配图都已存在本机，离线可看。</div>'
            '</div><script>%s</script></body></html>'
            ) % (date_str, MAIN_CSS, date_str, win_days,
                 len(result), len(buckets["重点"]), n_short, n_long, len(dups),
                 len(result), len(dups),
                 sec_html, len(dups), duphtml, MAIN_JS)
    path = os.path.join(outdir, "晨报-%s.html" % date_str)
    open(path, "w", encoding="utf-8").write(page)
    log("   %s" % path)
    return path
