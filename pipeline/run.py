"""整条流水线的编排：抓取 → 去重 → 分级 → 配图 → 原文 → 判定短文/长文 → 翻译 → 中文页 → 晨报

规则（按你的要求）：
- 短文：原文能完整取到、篇幅不超过 short_text_chars → 翻中文全文 + 保存配图；
- 长文：篇幅超限 → 只出中文标题 + 摘要，不存图、不翻全文，给原文链接自己看；
- 重复：被删的条目也能点开；和以前完全一样的直接复用上次的译文，不重复翻译。

任何一步失败都不中断，能出多少出多少。
"""
import json
import os
import time
import traceback
from datetime import datetime

from . import config, steps
from .translate import Translator


def now_str():
    return datetime.now().strftime("%Y-%m-%d")


def run(date_str=None, log=print, progress=None, cfg=None):
    cfg = cfg or config.load_config()
    date_str = date_str or now_str()
    t0 = time.time()
    job = config.ensure_dirs(date_str)
    outdir = config.out_dir(cfg, date_str)
    errors = []

    def say(msg):
        log(msg)
        if progress:
            try:
                progress(-1, -1, msg)
            except Exception:
                pass

    def step(name, fn, *a, **kw):
        """跑一步并记录耗时，方便看时间花在哪。"""
        t = time.time()
        r = safe(name, fn, *a, **kw)
        say("   · %s 用了 %.1f 秒" % (name, time.time() - t))
        return r

    def safe(name, fn, *a, **kw):
        try:
            return fn(*a, **kw)
        except Exception as e:
            errors.append((name, e))
            say("   [%s] 出错，跳过：%s" % (name, e))
            traceback.print_exc()
            return None

    say("开始生成 %s 的晨报" % date_str)
    say("工作目录：%s" % job)

    # ① 抓取
    items = step("抓取", steps.step_fetch, job, cfg, log)
    if not items:
        say("没抓到任何内容，先结束。请检查网络或中转是否在线。")
        return dict(ok=False, errors=errors, path=None, date=date_str)

    # ② 去重
    result = step("去重", steps.step_dedupe, job, items, log, date_str, cfg) or items
    for x in result:
        x.setdefault("_date", date_str)
        # 去重这步万一失败，也要保证每条都有 verdict，后面才不会连锁报错
        x.setdefault("verdict", "new")
        x.setdefault("why", "去重未完成，按新料处理")

    # ③ 分级
    buckets = step("分级", steps.step_bucket, result) or {"重点": [], "产业与新奇": [], "其他": []}

    # ④⑤ 卡片配图 与 下载原文 互不依赖，同时开跑，省一半时间
    import concurrent.futures as cf
    with cf.ThreadPoolExecutor(max_workers=2) as ex:
        f_cards = ex.submit(step, "卡片配图", steps.step_card_images, job, result, log, outdir)
        f_off = ex.submit(step, "下载原文", steps.step_offline, job, result, outdir, log, None, cfg)
        f_cards.result()
        offline_rows = f_off.result() or []
    if not offline_rows:
        offline_rows = [dict(i=i, file="", full=False, fullpage=False, short=False, body="", imgs=0)
                        for i in range(len(result))]
    rows = {o["i"]: o for o in offline_rows}

    # 判定：短文 / 长文 / 只是摘要
    short_idx, long_n, digest_n = set(), 0, 0
    for i, x in enumerate(result):
        o = rows.get(i, {})
        if x.get("verdict") == "duplicate":
            continue
        if o.get("fullpage") and o.get("short"):
            short_idx.add(i)
        elif o.get("fullpage"):
            long_n += 1
            # 长文：用抓下来的正文开头当摘要依据（最多 2200 字）。
            # 以前这里只留 150 字，模型只能靠 150 字硬编摘要，所以摘要又糙又没细节。
            x["body"] = (o.get("body") or x.get("body") or "")[:2200]
        else:
            digest_n += 1
            # 取不到完整正文：也尽量给足线索，摘要才有东西可写
            x["body"] = (o.get("body") or x.get("body") or "")[:1800]
    say("   短文 %d 条（翻全文+存图），长文 %d 条（只标题+摘要+原文链接），取不到正文 %d 条"
        % (len(short_idx), long_n, digest_n))

    # ⑥ 段落骨架：只给短文切
    struct, units = {}, {}
    su = step("切分段落", steps.step_structure, job, result, outdir, log, short_idx)
    if su:
        struct, units = su

    # ⑦ 重复条目复用上次译文（不重新翻译）
    dup_titles, dup_sections = step("复用重复条目", steps.reuse_duplicates,
                                    result, cfg, date_str, log) or ({}, {})

    # ⑧ 翻译标题摘要：只翻本次所有非重复条目 + 没复用到的重复条目
    need_titles = [x for x in result
                   if x.get("verdict") != "duplicate" and x["title"] not in dup_titles]
    need_titles += [x for x in result
                    if x.get("verdict") == "duplicate"
                    and x["title"] not in dup_titles and x.get("dup_title") not in dup_titles]
    tr = Translator(cfg, log)
    say("⑥ 翻译标题与摘要（%d 条）…" % len(need_titles))
    titles = step("翻译标题", tr.titles, need_titles, progress) or {}
    titles.update(dup_titles)
    # 把这次翻好的中文标题写回存档，明天遇到同一条直接复用，不再重复翻译
    safe("存中文标题", steps.save_titles_to_archive, titles, result)

    # ⑨ 翻译全文（只有短文）
    trans_units = {}
    want = list(units.items())
    if want:
        say("⑦ 翻译短文全文（%d 段）…" % len(want))
        trans_units = step("翻译全文", tr.units, want, progress) or {}
    tr.flush()

    # ⑩ 中文全文页：短文 + 复用的重复条目
    step("中文页", steps.step_cn, job, result, struct, trans_units, titles, outdir, date_str, log)
    step("重复条目中文页", steps.step_cn_dup, result, titles, dup_sections,
         outdir, date_str, log)

    # ⑪ 晨报主页
    path = step("晨报页", steps.step_build, job, result, buckets, titles, offline_rows,
                outdir, date_str, log, cfg)

    say("完成，用时 %.1f 秒" % (time.time() - t0))
    u = tr.usage
    say("本次翻译实际消耗：输入 %s token、输出 %s token（共 %d 次请求）"
        % (f"{u['in']:,}", f"{u['out']:,}", u["calls"]))
    if errors:
        say("有 %d 步出错，其余内容照常生成。" % len(errors))
    return dict(ok=bool(path), errors=errors, path=path, date=date_str,
                count=len(result), buckets={k: len(v) for k, v in buckets.items()},
                short=len(short_idx), long=long_n, usage=u)


if __name__ == "__main__":
    import sys
    d = sys.argv[1] if len(sys.argv) > 1 else None
    r = run(d)
    print(json.dumps({k: v for k, v in r.items() if k != "errors"}, ensure_ascii=False, indent=1))
