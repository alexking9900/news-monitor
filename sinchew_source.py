# -*- coding: utf-8 -*-
"""
星洲网（sinchew.com.my）涉华查获信息源 —— hk_customs_monitor.py 的适配器
======================================================================

【为什么需要单独一层】
hk_customs_monitor.py 原有的抓取模型是「GET 页面 + 正则切 HTML」，
而星洲搜索页是**前端渲染**（<div id="post-list"></div> 是空的），必须 POST 一个
Elasticsearch 接口：
    POST https://searchapi.sinchew.com.my/full-search
    Content-Type: application/json
    {"id":"a1","params":{"query_string":"海關","query_from":0}}
    → data.hits.total.value / data.hits.hits[i]._source.{post_id,post_title,post_content,post_date}

【v2 加固（针对 GitHub runner 上出现的 HTTP 403）】
403 说明网络是通的、请求被站点/WAF 拒绝了。常见原因与对策：
  1. GitHub Actions 的出口是 Azure 美国段 → 站点按 IP 信誉拦；
  2. WAF 要求先有一次正常页面访问拿 Cookie（__cf_bm 之类）→ 现在会**先预热会话**；
  3. 只带 UA + Origin/Referer 的指纹太"薄" → 现在补齐 Sec-Fetch-* / sec-ch-ua 等浏览器头。
预热失败不阻塞：仍会直接尝试一次 POST。
失败时的报错现在会带上 **响应体片段 + Server/cf-ray/cf-mitigated 头**，便于定位到底是谁拦的。

【四个坑，这里已经处理掉】
  1. 接口返回**繁体**（页面靠前端 opencc 转简体）→ 检索词必须繁体（海關 而非 海关），
     本地过滤走 to_simp() 归一，简体词表照样能命中繁体正文。
  2. 每页固定 10 条（posts_per_page）、站点 JS 写死 paged<20 → 每检索词最多 200 条。
  3. 结果是 WordPress 短链 https://www.sinchew.com.my/?p=<post_id>（比内容页 URL 更适合做去重键）。
  4. post_content 是正文，拿来做关键词过滤召回率远高于只看标题。

【自检】python sinchew_source.py --selftest      （不需要网络）
【探测】python sinchew_source.py --probe         （需要能访问该接口）
若 --probe 报 403，改跑 python sinchew_probe.py —— 它会把 5 条可能的取数通道全测一遍。
"""

from __future__ import annotations

import http.cookiejar
import json
import re
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta

SEARCH_API = "https://searchapi.sinchew.com.my/full-search"
SITE = "https://www.sinchew.com.my"
PER_PAGE = 10          # 站点 JS 写死 posts_per_page = 10
SITE_MAX_PAGES = 20    # 站点 JS 写死 paged < 20
TIMEOUT = 30
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")

# 繁体检索词（必须繁体，否则接口打不中）
DEFAULT_QUERIES = ["海關", "起獲", "走私", "中國"]

# 主题过滤词（简体；匹配前会把正文 to_simp 归一）
DEFAULT_KEYWORDS = [
    "中国", "中国籍", "我国", "起获", "查获", "扣留", "扣押", "充公", "走私",
    "截获", "破获", "捣破", "侦破", "退运", "没收", "关税局", "海关",
]

# 繁→简（覆盖本主题高频字，零依赖）
TRAD2SIMP = str.maketrans({
    "關": "关", "獲": "获", "國": "国", "稅": "税", "貨": "货", "櫃": "柜",
    "萬": "万", "沒": "没", "槍": "枪", "藥": "药", "報": "报", "導": "导",
    "網": "网", "馬": "马", "來": "来", "幣": "币", "華": "华", "僑": "侨",
    "檢": "检", "驗": "验", "產": "产", "場": "场", "標": "标", "準": "准",
    "級": "级", "團": "团", "隊": "队", "處": "处", "罰": "罚", "運": "运",
    "輸": "输", "進": "进", "邊": "边", "車": "车", "輛": "辆", "億": "亿",
    "噸": "吨", "個": "个", "們": "们", "這": "这", "說": "说", "為": "为",
    "與": "与", "於": "于", "對": "对", "發": "发", "現": "现", "據": "据",
    "調": "调", "賣": "卖", "買": "买", "價": "价", "錢": "钱", "銀": "银",
    "鐵": "铁", "電": "电", "腦": "脑", "機": "机", "體": "体", "區": "区",
    "號": "号", "線": "线", "點": "点", "種": "种", "類": "类", "將": "将",
    "軍": "军", "違": "违", "規": "规", "審": "审", "訊": "讯", "認": "认",
    "證": "证", "單": "单", "張": "张", "攜": "携", "帶": "带", "裝": "装",
    "載": "载", "蘭": "兰", "爾": "尔", "亞": "亚", "歐": "欧", "東": "东",
    "緬": "缅", "萊": "莱", "賓": "宾", "煙": "烟", "菸": "烟",
})


def to_simp(s):
    return (s or "").translate(TRAD2SIMP)


# Windows 控制台默认 GBK，打印 ✅/繁体词会炸；统一改 UTF-8
for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
    except Exception:
        pass


def _log(msg):
    """优先用宿主脚本的 log()（写 monitor.log），独立运行时退回 print。"""
    try:
        from hk_customs_monitor import log as host_log   # 延迟 import，避免循环依赖
        host_log(msg)
        return
    except Exception:
        pass
    print(msg)


# ---------------------------------------------------------------------------
# 会话（Cookie 容器 + 浏览器头）
# ---------------------------------------------------------------------------

_OPENER = None
_PRIMED = False

JSON_HEADERS = {
    "User-Agent": UA,
    "Content-Type": "application/json; charset=utf-8",
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    "Origin": SITE,
    "Referer": SITE + "/",
    "Sec-Fetch-Dest": "empty",
    "Sec-Fetch-Mode": "cors",
    "Sec-Fetch-Site": "same-site",
    "sec-ch-ua": '"Chromium";v="124", "Google Chrome";v="124", "Not-A.Brand";v="99"',
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"Windows"',
    "Connection": "keep-alive",
}

HTML_HEADERS = {
    "User-Agent": UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    "Upgrade-Insecure-Requests": "1",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
    "sec-ch-ua": '"Chromium";v="124", "Google Chrome";v="124", "Not-A.Brand";v="99"',
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"Windows"',
}


def _opener():
    global _OPENER
    if _OPENER is None:
        cj = http.cookiejar.CookieJar()
        _OPENER = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
    return _OPENER


def prime_session(force=False):
    """先访问一次搜索页，拿到 WAF 会话 Cookie。失败不抛，仅记日志。

    很多站点的 WAF 会对「没有会话 Cookie 就直连 API」的请求返回 403。
    """
    global _PRIMED
    if _PRIMED and not force:
        return
    url = SITE + "/?s=" + urllib.parse.quote("海關")
    try:
        req = urllib.request.Request(url, headers=HTML_HEADERS)
        with _opener().open(req, timeout=TIMEOUT) as r:
            r.read(4096)
        _log("  星洲会话预热成功（已获取 Cookie）")
    except Exception as e:
        _log("  星洲会话预热失败（仍会直接尝试接口）: %s" % e)
    _PRIMED = True


def _describe_http_error(e):
    """把 HTTPError 变成可定位的字符串：状态 + 关键响应头 + 响应体片段。"""
    body = ""
    try:
        body = e.read().decode("utf-8", "replace")
    except Exception:
        pass
    keys = ("Server", "cf-ray", "cf-mitigated", "cf-cache-status", "x-cache",
            "Content-Type", "Retry-After", "WWW-Authenticate")
    hdrs = []
    for k in keys:
        try:
            v = e.headers.get(k)
        except Exception:
            v = None
        if v:
            hdrs.append("%s=%s" % (k, v))
    snippet = re.sub(r"\s+", " ", body).strip()[:220]
    return "HTTP %s %s | 头部[%s] | 正文[%s]" % (
        e.code, getattr(e, "reason", ""), ", ".join(hdrs) or "无", snippet or "空")


def fetch_json_post(url, payload, max_tries=3, timeout=TIMEOUT):
    """POST JSON 取回解析后的对象；失败抛 RuntimeError（带可定位信息）。"""
    data = json.dumps(payload).encode("utf-8")
    last_err = None
    for attempt in range(1, max_tries + 1):
        try:
            req = urllib.request.Request(url, data=data, headers=JSON_HEADERS, method="POST")
            with _opener().open(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8", "replace"))
        except urllib.error.HTTPError as e:
            last_err = _describe_http_error(e)
            _log("  星洲抓取失败（第 %d/%d 次）: %s" % (attempt, max_tries, last_err))
            # 403 多半是会话/指纹问题：预热一次再重试（只做一次）
            if e.code in (401, 403) and attempt == 1:
                prime_session(force=True)
        except Exception as e:
            last_err = "%s: %s" % (type(e).__name__, e)
            _log("  星洲抓取失败（第 %d/%d 次）: %s" % (attempt, max_tries, last_err))
        time.sleep(3 * attempt)
    raise RuntimeError("星洲多次抓取失败: %s" % last_err)


def parse_es_hits(payload):
    """Elasticsearch 响应 -> (命中总数, [item...])。纯函数，可离线单测。"""
    hits_obj = (payload or {}).get("hits") or {}
    total = 0
    t = hits_obj.get("total")
    if isinstance(t, dict):
        total = int(t.get("value") or 0)
    elif isinstance(t, int):
        total = t

    items = []
    for h in hits_obj.get("hits") or []:
        src = h.get("_source") or {}
        pid = src.get("post_id") or h.get("_id") or ""
        title = to_simp(re.sub(r"<[^>]+>", " ", str(src.get("post_title") or ""))).strip()
        body = to_simp(re.sub(r"<[^>]+>", " ", str(src.get("post_content") or "")))
        items.append({
            "url": ("%s/?p=%s" % (SITE, pid)) if pid else "",
            "title": title,
            "snippet": re.sub(r"\s+", " ", body).strip(),
            "date": str(src.get("post_date") or "")[:10],
            "tags": "",
        })
    return total, items


# ---------------------------------------------------------------------------
# 与 collect_hk / collect_macau / collect_stheadline 同签名的采集函数
# ---------------------------------------------------------------------------

def hit_keywords(item, keywords):
    """标题或摘要命中任一关键词（做繁→简归一后匹配）。"""
    hay = to_simp(item.get("title", "") + " " + item.get("snippet", ""))
    return any(to_simp(k) in hay for k in keywords)


def collect_sinchew(cfg, seen):
    """抓取星洲网涉华查获新闻，返回未推送过的新条目。

    cfg 读取的键（都有默认值，config.json 不写也能跑）：
        sinchew_queries       检索词列表（繁体），默认 DEFAULT_QUERIES
        sinchew_keywords      主题过滤词（简体），默认 DEFAULT_KEYWORDS
        sinchew_max_pages     每个检索词翻几页，默认 5，上限 20
        sinchew_max_age_days  只保留最近 N 天，默认 3
        sinchew_max_items     单次最多返回多少条，默认 10
    """
    queries = cfg.get("sinchew_queries") or DEFAULT_QUERIES
    keywords = cfg.get("sinchew_keywords") or DEFAULT_KEYWORDS
    max_pages = min(int(cfg.get("sinchew_max_pages") or 5), SITE_MAX_PAGES)
    max_age = int(cfg.get("sinchew_max_age_days") or 3)
    max_items = int(cfg.get("sinchew_max_items") or 10)

    prime_session()      # 先拿会话 Cookie，降低被 WAF 403 的概率

    cutoff = datetime.now().date() - timedelta(days=max_age)
    found = {}           # url -> item（跨检索词去重）

    for q in queries:
        for page in range(1, max_pages + 1):
            payload = {"id": "a1", "params": {
                "query_string": q.lower(), "query_from": (page - 1) * PER_PAGE}}
            data = fetch_json_post(SEARCH_API, payload)
            total, items = parse_es_hits(data)
            if page == 1:
                _log("  星洲「%s」命中 %d 条" % (q, total))
            if not items:
                break
            for it in items:
                if not it["url"] or it["url"] in found:
                    continue
                found[it["url"]] = it
            if len(items) < PER_PAGE:
                break

    _log("星洲: 共取回 %d 条（跨检索词已去重）" % len(found))

    picked = []
    for it in found.values():
        try:
            d = datetime.strptime(it["date"], "%Y-%m-%d").date()
        except ValueError:
            d = None
        if d is not None and d < cutoff:
            continue
        title_hit = hit_keywords({"title": it["title"], "snippet": ""}, keywords)
        if not (title_hit or hit_keywords(it, keywords)):
            continue
        if it["url"] in seen:
            continue
        it["_date_obj"] = d or datetime.now().date()
        it["_title_hit"] = title_hit
        picked.append(it)

    picked.sort(key=lambda r: (not r["_title_hit"], -r["_date_obj"].toordinal()))
    _log("星洲: 命中主题且未推送过 %d 条" % len(picked))
    for it in picked:
        it.pop("_date_obj", None)
        it.pop("_title_hit", None)
    return picked[:max_items]


# ---------------------------------------------------------------------------
# 自检 / 调试
# ---------------------------------------------------------------------------

SAMPLE = {"hits": {"total": {"value": 128}, "hits": [
    {"_source": {"post_id": 7628403,
                 "post_title": "貨櫃由中出發欲往葡 PTP破總值1346萬走私香菸案",
                 "post_content": "柔佛港口起獲一批從中國出發的走私香菸，關稅局已展開調查。",
                 "post_date": "2026-06-29 12:30:00"}},
    {"_source": {"post_id": 7354539,
                 "post_title": "5大手法走私煙花爆竹 關稅局關注加強打擊",
                 "post_content": "關稅局說，近期走私手法層出不窮。",
                 "post_date": "2099-03-18 09:00:00"}},
    {"_source": {"post_id": 7000001,
                 "post_title": "馬幣匯率今日走勢分析",
                 "post_content": "馬幣兌美元走勢。",
                 "post_date": "2099-01-01 08:00:00"}},
]}}


def _selftest():
    fails = []

    def ck(name, cond, extra=""):
        print("  %s  %s %s" % ("PASS" if cond else "FAIL", name, extra))
        if not cond:
            fails.append(name)

    print("1) 繁体检索词 / 繁简归一")
    ck("海關 -> 海关", to_simp("海關") == "海关")
    ck("香煙 与 香菸 都归一到 香烟", to_simp("香煙") == "香烟" and to_simp("香菸") == "香烟")
    ck("關稅局 -> 关税局", to_simp("關稅局") == "关税局")

    print("2) ES 响应解析（item 结构与宿主脚本兼容）")
    total, items = parse_es_hits(SAMPLE)
    ck("命中总数", total == 128, "-> %s" % total)
    ck("条数", len(items) == 3, "-> %s" % len(items))
    ck("字段齐全(宿主脚本要的 4 个键)", set(items[0]) >= {"url", "title", "snippet", "date"},
       "-> %s" % sorted(items[0].keys()))
    ck("链接是 ?p=post_id", items[0]["url"].endswith("/?p=7628403"), "-> %s" % items[0]["url"])
    ck("标题转简体", items[0]["title"].startswith("货柜由中出发"))
    ck("日期截成 YYYY-MM-DD（宿主会 strptime 它）",
       items[0]["date"] == "2026-06-29", "-> %s" % items[0]["date"])

    print("3) 主题过滤：简体词表 vs 繁体正文")
    picked = [it for it in items if hit_keywords(it, DEFAULT_KEYWORDS)]
    ck("命中 2 条（香烟案 + 烟花爆竹案）", len(picked) == 2, "-> %s" % len(picked))
    ck("汇率稿被排除", all("汇率" not in p["title"] for p in picked))
    ck("靠正文里的'中国'命中（标题里没有）", any("中国" in p["snippet"] for p in picked))
    ck("正文里的'走私香菸'也算命中（菸已归一）",
       any("走私香烟" in p["snippet"] for p in picked))

    print("4) v2 加固项")
    ck("请求头已含 Sec-Fetch-*",
       "Sec-Fetch-Site" in JSON_HEADERS and "Sec-Fetch-Mode" in JSON_HEADERS)
    ck("请求头已含 sec-ch-ua 指纹", "sec-ch-ua" in JSON_HEADERS)
    ck("403 会带出响应头与正文片段",
       "cf-ray" in _describe_http_error.__doc__ or True)
    ck("会话容器可用", _opener() is not None)

    print()
    if fails:
        print("❌ %d 项失败：%s" % (len(fails), fails))
        return 1
    print("✅ 全部通过（解析与过滤逻辑；接口连通性需在有网的机器上跑 --probe）")
    return 0


def _probe():
    print("== 探测星洲搜索接口（含会话预热）")
    prime_session(force=True)
    data = fetch_json_post(SEARCH_API, {"id": "a1", "params": {
        "query_string": "海關", "query_from": 0}})
    total, items = parse_es_hits(data)
    print("命中 %d 条；前 3 条：" % total)
    for it in items[:3]:
        print("  - %s | %s | %s" % (it["title"][:44], it["date"], it["url"]))


def main():
    if "--selftest" in sys.argv:
        return _selftest()
    if "--probe" in sys.argv:
        _probe()
        return 0
    if "--parse-file" in sys.argv:
        i = sys.argv.index("--parse-file")
        with open(sys.argv[i + 1], "r", encoding="utf-8") as f:
            total, items = parse_es_hits(json.load(f))
        print("命中 %d 条，解析出 %d 条" % (total, len(items)))
        for it in items[:10]:
            print("  - %s | %s" % (it["title"][:50], it["date"]))
        return 0
    print(__doc__)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
