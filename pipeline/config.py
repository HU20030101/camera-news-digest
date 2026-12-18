"""路径与配置：所有目录在这里算一次，其他模块只管用"""
import os, json, sys, time

if getattr(sys, "frozen", False):
    # 打包成 exe 后：配置放在 exe 旁边，数据仍然在 LocalAppData
    TOOL_DIR = os.path.dirname(os.path.abspath(sys.executable))
else:
    TOOL_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP_DIR = os.path.join(TOOL_DIR, "app")          # 旧脚本，仅作参考
CONFIG_PATH = os.path.join(TOOL_DIR, "config.json")

# 用户数据放在 LocalAppData，不往桌面堆临时文件
BASE = os.path.join(os.environ.get("LOCALAPPDATA", os.path.expanduser("~")), "相机晨报")
CACHE_DIR = os.path.join(BASE, "缓存")
ARCHIVE_DIR = os.path.join(BASE, "存档")
WORK_ROOT = os.path.join(BASE, "工作区")
STATE_PATH = os.path.join(ARCHIVE_DIR, "seen.json")
TRANS_CACHE = os.path.join(CACHE_DIR, "翻译缓存.json")
RUN_LOG = os.path.join(BASE, "运行记录.log")

DEFAULT_CONFIG = {
    # 成品放在哪里：每天一个日期子文件夹
    "output_dir": os.path.join(os.path.expanduser("~"), "Desktop", "相机资讯晨报"),
    # 翻译接口：Anthropic 兼容的 /v1/messages；默认是本机 cc-switch 中转
    "api_base": "http://127.0.0.1:15721",
    "api_model": "cn:minimax-m3.1-flash",
    "api_key": "PROXY_MANAGED",
    "timeout": 120,
    # 抓取窗口（小时）：电脑晚上关机，早上补抓过去这段
    "window_hours": 48,
    # 全文翻译范围：重点+产业 默认翻，其余不出中文全文
    "fulltext_buckets": ["重点", "产业与新奇"],
    # 短文/长文判定：不超过这么多字的算「短文」，直接出中文全文；超过只出标题+摘要
    "short_text_chars": 1200,
    # 取文方式：auto=先试正文提取库、失败再开浏览器兜底；fast=只试库，不浏览器（最快）
    "section_mode": "auto",
    # 每种站点请求并发数
    "workers": 8,
}


def load_config():
    cfg = dict(DEFAULT_CONFIG)
    if os.path.exists(CONFIG_PATH):
        try:
            cfg.update(json.load(open(CONFIG_PATH, encoding="utf-8")))
        except Exception:
            pass
    # 兼容老配置：以前用 fulltext_buckets 决定翻全文，现在改成按篇幅自动判断
    if "section_mode" not in cfg:
        cfg["section_mode"] = "auto"
    return cfg


def save_json(path, obj, indent=1):
    """先写临时文件再整体替换：中途断电/关程序也不会留下写坏的半个文件。

    Windows 上安全软件可能刚写完就扫描这个新文件，导致替换瞬间被占用（WinError 5），
    所以这里自动重试几次；实在不行就直接覆盖写，保证不丢数据。
    """
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=indent)
        f.flush()
        try:
            os.fsync(f.fileno())
        except Exception:
            pass
    last = None
    for i in range(8):
        try:
            os.replace(tmp, path)
            return True
        except Exception as e:
            last = e
            time.sleep(0.12 * (i + 1))
    # 兜底：直接写目标文件（宁可冒极小概率写一半的风险，也不能让整步失败）
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, indent=indent)
        try:
            os.remove(tmp)
        except Exception:
            pass
        return True
    except Exception:
        raise last or IOError("保存失败")


def load_json(path, default=None):
    """读 JSON：文件坏了也不崩，尽量把还能用的条目抢救出来。"""
    if not os.path.exists(path):
        return default if default is not None else []
    try:
        return json.load(open(path, encoding="utf-8"))
    except Exception:
        pass
    try:
        raw = open(path, encoding="utf-8").read()
        dec = json.JSONDecoder()
        i = raw.find("[") + 1
        out = []
        while i < len(raw):
            while i < len(raw) and raw[i] in " \r\n\t,":
                i += 1
            if i >= len(raw) or raw[i] == "]":
                break
            try:
                obj, i = dec.raw_decode(raw, i)
            except Exception:
                break
            if isinstance(obj, dict):
                out.append(obj)
        if out:
            save_json(path, out)
        return out
    except Exception:
        return default if default is not None else {}


def save_config(cfg):
    save_json(CONFIG_PATH, cfg)


def ensure_dirs(date_str=None):
    for d in (BASE, CACHE_DIR, ARCHIVE_DIR, WORK_ROOT):
        os.makedirs(d, exist_ok=True)
    job = os.path.join(WORK_ROOT, date_str) if date_str else WORK_ROOT
    os.makedirs(job, exist_ok=True)
    return job


def out_dir(cfg, date_str):
    d = os.path.join(cfg["output_dir"], date_str)
    os.makedirs(d, exist_ok=True)
    for sub in ("配图", "原文", "原文配图", "中文"):
        os.makedirs(os.path.join(d, sub), exist_ok=True)
    return d
