"""翻译：走本机 cc-switch 中转（Anthropic 兼容接口），带缓存和重试。

几个要点：
1. 中转是多账号池，并发一高就 503 no_healthy_account → 只开 2 路并发，实测覆盖率最高；
2. 结果按内容 md5 缓存，同一天重跑不会重复花钱花时间；
3. 模型偶尔把额度全花在「思考」上导致正文为空 → 自动放大 max_tokens 重试。
"""
import concurrent.futures
import json, os, re, time, hashlib, threading, urllib.request, urllib.error

from . import config


class Translator:
    def __init__(self, cfg, log=print):
        self.cfg = cfg
        self.log = log
        self.cache = {}
        self.lock = threading.Lock()
        if os.path.exists(config.TRANS_CACHE):
            try:
                self.cache = json.load(open(config.TRANS_CACHE, encoding="utf-8"))
            except Exception:
                self.cache = config.load_json(config.TRANS_CACHE, {}) or {}
                if not isinstance(self.cache, dict):
                    self.cache = {}
        self.dirty = 0
        self.fails = 0
        # 记账用：累计这次运行真实花掉的 token
        self.usage = {"in": 0, "out": 0, "calls": 0}
        # 实测：中转是多账号池，2 路并发覆盖率最高（4 路会掉约 17%）
        self.workers = max(1, min(3, int(cfg.get("trans_workers") or 2)))

    # ---------- 底层请求 ----------
    def _call(self, system, user, max_tokens=2000, json_mode=False, tries=6, cache_key=None):
        key = cache_key or hashlib.md5((system + "\u0000" + user + str(max_tokens)).encode()).hexdigest()
        with self.lock:
            if key in self.cache:
                return self.cache[key]

        body = {
            "model": self.cfg["api_model"],
            "max_tokens": max_tokens,
            "system": system,
            "messages": [{"role": "user", "content": user}],
        }
        if json_mode:
            body["messages"][0]["content"] += "\n\n只输出 JSON，不要任何解释、不要代码块围栏。"
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        url = self.cfg["api_base"].rstrip("/") + "/v1/messages"
        hdr = {
            "content-type": "application/json",
            "anthropic-version": "2023-06-01",
            "x-api-key": self.cfg.get("api_key") or "PROXY_MANAGED",
        }
        last = ""
        for attempt in range(tries):
            try:
                req = urllib.request.Request(url, data=data, headers=hdr)
                with urllib.request.urlopen(req, timeout=self.cfg["timeout"]) as r:
                    obj = json.loads(r.read().decode("utf-8", "ignore"))
                u = obj.get("usage") or {}
                with self.lock:
                    self.usage["in"] += int(u.get("input_tokens") or 0)
                    self.usage["out"] += int(u.get("output_tokens") or 0)
                    self.usage["calls"] += 1
                texts = [c.get("text", "") for c in obj.get("content", []) if c.get("type") == "text"]
                out = "".join(texts).strip()
                if out:
                    with self.lock:
                        self.cache[key] = out
                        self.dirty += 1
                    return out
                # 正文空 → 多半是额度全用在思考上，放大上限再来
                think = "".join(c.get("thinking", "") for c in obj.get("content", [])
                                if c.get("type") == "thinking")
                max_tokens = min(max_tokens * 2, 16000)
                body["max_tokens"] = max_tokens
                data = json.dumps(body, ensure_ascii=False).encode("utf-8")
                last = "空回复（思考 %d 字）" % len(think)
            except urllib.error.HTTPError as e:
                last = "HTTP %s" % e.code
                try:
                    last += " " + e.read().decode("utf-8", "ignore")[:110]
                except Exception:
                    pass
            except Exception as e:
                last = "%s: %s" % (type(e).__name__, e)
            time.sleep(1.2 * (attempt + 1))
        with self.lock:
            self.fails += 1
        self.log("  翻译请求失败（%s），这段先用原文" % last[:90])
        return ""

    def flush(self):
        with self.lock:
            if not self.dirty:
                return
            config.save_json(config.TRANS_CACHE, self.cache)
            self.dirty = 0

    # ---------- 内部：并发跑一批批任务 ----------
    def _map(self, chunks, work, total, label, progress):
        result = {}
        done = [0]
        lock = threading.Lock()

        def one(idx):
            out = work(chunks[idx])
            with lock:
                done[0] += 1
                d = done[0]
            if progress:
                progress(d, total, "%s %d/%d" % (label, d, total))
            if d % 3 == 0:
                self.flush()
            return out

        with concurrent.futures.ThreadPoolExecutor(max_workers=self.workers) as ex:
            for part in ex.map(one, range(len(chunks))):
                if part:
                    result.update(part)
        self.flush()
        return result

    # ---------- 标题 + 摘要 ----------
    BODY_CHARS = 1800   # 送给模型的正文长度：太短摘要必然糙，太长白烧钱
    # 摘要提示词版本：改提示词就把版本号 +1，缓存自动失效重翻
    # （否则改了写法，旧糙摘要仍被缓存命中，用户看到的还是老样子）
    SUMMARY_VER = "v3"

    def _tkey(self, x):
        body = re.sub(r"\s+", " ", x.get("body") or "")[:self.BODY_CHARS]
        # 缓存键带模型名：换模型后旧译文不会被误命中（否则换模型也不重翻，
        # 用户看到的还是老模型的糙摘要）；旧缓存条目自然失效但不清除，
        # 切回旧模型仍能秒命中。
        return "t:" + self.cfg.get("api_model", "") + ":" + self.SUMMARY_VER + ":" + \
            hashlib.md5((x["title"] + "\u0000" + body).encode()).hexdigest()

    def _ukey(self, text):
        return "u:" + self.cfg.get("api_model", "") + ":" + \
            hashlib.md5(re.sub(r"\s+", " ", text).encode()).hexdigest()

    def titles(self, items, progress=None):
        """items: [{source,title,body}] → {title: (中文标题, 中文摘要)}"""
        result = {}
        todo = []
        for x in items:
            v = self.cache.get(self._tkey(x))
            if isinstance(v, (list, tuple)) and len(v) == 2:
                result[x["title"]] = (v[0], v[1])
            elif isinstance(v, str) and v:
                # 兼容旧格式（只存了摘要）
                result[x["title"]] = (x["title"], v)
        todo = [x for x in items if x["title"] not in result]
        if not todo:
            if progress:
                progress(1, 1, "标题摘要 全部命中缓存")
            return result

        B = 8
        chunks = [todo[i:i + B] for i in range(0, len(todo), B)]
        system = (
            "你是中文数码摄影媒体的编辑，负责把外文相机资讯改写成中文备料。"
            "要求：标题译成简洁准确的中文标题，保留品牌与型号的英文写法（如 Nikon Z70、XF50-140mm、f/1.4、GFX、LUT），"
            "但要用简体中文，不要日文汉字或繁体字；"
            "摘要用 4-6 句中文说清这条讲什么：核心看点是什么、有哪些具体参数或价格、日期和实锤状态是传闻还是官宣；"
            "正文里出现的型号、参数、价格、日期、人名、机身规格都要保留，但整段摘要**不超过 220 个字**，"
            "参数多的时候挑最重要的写，不要把整张价格表抄进来；"
            "全文用中文行文，专业术语用行业通行说法，但普通单词不要留英文；"
            "不要夸张、不要加评论、不要编造原文没有的信息；原文没提到的信息一律不写。"
        )

        def work(chunk):
            lines = []
            for n, x in enumerate(chunk, 1):
                body = re.sub(r"\s+", " ", x.get("body") or "")[:self.BODY_CHARS]
                lines.append("%d. 来源：%s\n标题：%s\n摘要：%s" % (n, x["source"], x["title"], body))
            user = (
                "把下面 %d 条译成中文，输出 JSON 对象，键是序号（字符串），"
                "值是 {\"cn_title\": 中文标题, \"cn_summary\": 中文摘要}。"
                "cn_summary 要写成完整的一段话，把原文里的型号、参数、价格、日期都写进去，"
                "不要写成一句概括性的短句。\n\n%s"
                % (len(chunk), "\n\n".join(lines))
            )
            got = _parse_json(self._call(system, user, max_tokens=4000, json_mode=True,
                                        cache_key=hashlib.md5(
                                            (self.cfg.get("api_model", "") + ":" + self.SUMMARY_VER
                                             + "\n\n".join(lines)).encode()).hexdigest()))
            out = {}
            for n, x in enumerate(chunk, 1):
                v = got.get(str(n)) or got.get(n) or {}
                if isinstance(v, dict) and v.get("cn_summary"):
                    out[x["title"]] = (v.get("cn_title") or x["title"], v["cn_summary"])
                    with self.lock:
                        self.cache[self._tkey(x)] = [out[x["title"]][0], out[x["title"]][1]]
                        self.dirty += 1
            return out

        got = self._map(chunks, work, len(chunks), "标题摘要", progress)

        # 模型偶尔漏条：把没翻到的再小批量补一次、再单条补一次
        for size, tag in ((3, "补译"), (1, "单条补译")):
            miss = [x for x in todo if x["title"] not in got]
            if not miss:
                break
            small = [miss[i:i + size] for i in range(0, len(miss), size)]
            got.update(self._map(small, work, len(small), tag, None))
        self.flush()

        # 兜底：批次里混进「已翻过」的条目时，直接从缓存补回，保证一条不漏
        for x in items:
            if x["title"] in result:
                continue
            v = self.cache.get(self._tkey(x))
            if isinstance(v, (list, tuple)) and len(v) == 2:
                got[x["title"]] = (v[0], v[1])
        result.update(got)
        return result

    # ---------- 全文逐段 ----------
    def units(self, units, progress=None):
        """units: [(key, 外文段落)] → {key: 中文段落}；按编号原样返回"""
        result = {}
        todo = []
        for k, v in units:
            hit = self.cache.get(self._ukey(v))
            if isinstance(hit, str) and hit:
                result[k] = hit
            else:
                todo.append((k, v))
        if not todo:
            if progress:
                progress(1, 1, "全文翻译 全部命中缓存")
            return result

        B = 8
        chunks = [todo[i:i + B] for i in range(0, len(todo), B)]
        system = (
            "你是专业的中文译者，负责把外文相机资讯全文逐段译成中文，供编辑当写稿底子。"
            "要求：逐段一一对应翻译，不合并、不拆分、不增删、不概括；品牌型号、参数、价格、日期、人名保留原样；"
            "技术术语用数码摄影行业的通用中文说法（传感器、光圈、卡口、机身防抖、等效全画幅等）；"
            "保留原有引号。输出格式与输入一致：每段一行，以 [编号] 开头。"
        )

        def work(chunk):
            # 用批次内序号当标记，段落文本才是真正的缓存键：换天、换顺序都能命中
            local = {}
            lines = []
            for n, (k, v) in enumerate(chunk, 1):
                local[str(n)] = (k, v)
                lines.append("[%s] %s" % (n, v))
            user = "逐段翻译下面的段落，编号必须原样保留：\n\n" + "\n".join(lines)
            raw = self._call(system, user, max_tokens=6000,
                             cache_key=hashlib.md5(
                                 (self.cfg.get("api_model", "") + "\n" + "\n".join(lines)).encode()).hexdigest())
            out = {}
            for line in (raw or "").splitlines():
                m = re.match(r"^\s*\[([\w#]+)\]\s*(.*)$", line)
                if not m or not m.group(2).strip():
                    continue
                tag = m.group(1)
                pair = local.get(tag)
                if not pair:
                    continue
                k, v = pair
                out[k] = m.group(2).strip()
                with self.lock:
                    self.cache[self._ukey(v)] = out[k]
                    self.dirty += 1
            return out

        got = self._map(chunks, work, len(chunks), "全文翻译", progress)

        # 漏掉的段落再单段补一次，避免中文页出现大段外文
        miss = [(k, v) for k, v in todo if k not in got]
        if miss:
            small = [[kv] for kv in miss]
            got.update(self._map(small, work, len(small), "段落补译", None))
        self.flush()

        # 兜底：批次里混进「已翻过」的段落时，直接从缓存补回
        for k, v in units:
            if k not in got:
                hit = self.cache.get(self._ukey(v))
                if isinstance(hit, str) and hit:
                    got[k] = hit
        result.update(got)
        return result


def _parse_json(raw):
    if not raw:
        return {}
    s = raw.strip()
    s = re.sub(r"^```(?:json)?\s*|\s*```$", "", s, flags=re.S)
    i, j = s.find("{"), s.rfind("}")
    if i >= 0 and j > i:
        s = s[i:j + 1]
    try:
        v = json.loads(s)
        return v if isinstance(v, dict) else {}
    except Exception:
        return {}
