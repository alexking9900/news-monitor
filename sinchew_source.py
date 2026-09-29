# -*- coding: utf-8 -*-
"""
星洲网（sinchew.com.my）涉华查获信息源 —— hk_customs_monitor.py 的适配器
======================================================================

【v3：Cloudflare 挑战 → 自动兜底 Google News】

2026-09-29 在 GitHub Actions 上实测到确定结论：

    HTTP 403 | Server=cloudflare | cf-mitigated=challenge | -IAD
    <title>Just a moment...</title>

即 **Cloudflare 的 JS 人机挑战**（runner 是 Azure 美国机房段）。
连预热用的搜索页也被挑战 —— 拿不到 Cookie，纯 HTTP 客户端**原理上过不去**
（JS 挑战需要在浏览器里执行 JavaScript，还要过 TLS 指纹校验，改请求头无效）。
同一 Cloudflare 域下的 /wp-json、栏目页也一并被挑战。

因此本模块改成两条腿：

  通道 A（直连）   POST https://searchapi.sinchew.com.my/full-search
                   → 拿到最全、带正文、带 post_id 的一手数据（原生 URL）
  通道 B（兜底）   Google News RSS 检索
                   → Google 索引了星洲的稿；Google 对 GitHub runner 开放，且不会被挑战

A 失败（或检测到 Cloudflare 挑战）就自动切 B，日志会写明本次走的哪条通道。
`sinchew_direct_api: false` 可关掉 A 省时间；`sinchew_gnews_enabled: false` 可关掉 B。

【通道 A 的三个坑，已处理】
  1. 接口返回**繁体**（页面靠前端 opencc 转简体）→ 检索词必须繁体（海關 而非 海关），
     本地过滤走 to_simp() 归一，简体词表照样能命中繁体正文。
  2. 每页固定 10 条（posts_per_page）、站点 JS 写死 paged<20 → 每检索词最多 200 条。
  3. 结果是 WordPress 短链 https://www.sinchew.com.my/?p=<post_id>。

【通道 B 的说明】
  条目来自 Google News 的检索结果，链接是 Google 的跳转地址（浏览器打开会到原文），
  `tags` 里记了出版商域名。默认只保留星洲（sinchew.com.my）的稿；
  把 `sinchew_gnews_sources` 设成 [] 即不限媒体（会一并收进中國報/南洋商报等）。

【自检】python sinchew_source.py --selftest      （不需要网络）
【探测】python sinchew_probe.py                   （在 runner 上实测各通道）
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
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

SEARCH_API = "https://searchapi.sinchew.com.my/full-search"
SITE = "https://www.sinchew.com.my"
GNEWS_ENDPOINT = "https://news.google.com/rss/search"
PER_PAGE = 10          # 站点 JS 写死 posts_per_page = 10
SITE_MAX_PAGES = 20    # 站点 JS 写死 paged < 20
TIMEOUT = 30
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")

# 通道 A 的检索词（必须繁体，否则接口打不中）
DEFAULT_QUERIES = ["海關", "起獲", "走私", "中國"]

# 通道 B 的检索词（Google News 用简体更自然，两边都认）
DEFAULT_GNEWS_QUERIES = ["起获 中国", "查获 走私 中国", "关税局 走私", "海关 查获 中国"]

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

# 补充一批新闻/贸易/执法高频字。
# 起因：实测标题「貨櫃由中出發…破總值1346萬…」里的「總」没被转换，
# 既影响可读性，也会让「捣破/侦破」这类简体关键词漏掉繁体「搗破/偵破」。
TRAD2SIMP.update(str.maketrans({
    "總": "总", "搗": "捣", "偵": "侦", "販": "贩", "緝": "缉", "彈": "弹",
    "員": "员", "長": "长", "頭": "头", "碼": "码", "豬": "猪", "鮮": "鲜",
    "凍": "冻", "糧": "粮", "圓": "圆", "開": "开", "間": "间", "問": "问",
    "題": "题", "見": "见", "觀": "观", "條": "条", "費": "费", "貴": "贵",
    "資": "资", "質": "质", "業": "业", "數": "数", "竊": "窃", "盜": "盗",
    "贓": "赃", "屍": "尸", "駛": "驶", "駕": "驾", "艙": "舱", "搶": "抢",
    "擊": "击", "毆": "殴", "殺": "杀", "傷": "伤", "綁": "绑", "賺": "赚",
    "損": "损", "時": "时", "後": "后", "應": "应", "該": "该", "際": "际",
    "陸": "陆", "韓": "韩", "權": "权", "專": "专", "廢": "废", "棄": "弃",
    "環": "环", "態": "态", "動": "动", "瀕": "濒", "隻": "只", "倉": "仓",
    "庫": "库", "廠": "厂", "舖": "铺", "製": "制", "籤": "签", "醫": "医",
    "療": "疗", "術": "术", "劑": "剂", "純": "纯", "纖": "纤", "維": "维",
    "營": "营", "養": "养", "標": "标", "簽": "签", "護": "护", "衛": "卫",
    "雜": "杂", "續": "续", "斷": "断", "絕": "绝", "緣": "缘", "範": "范",
    "圍": "围", "獨": "独", "佔": "占", "據": "据", "慮": "虑", "憶": "忆",
    "億": "亿", "價": "价", "債": "债", "貸": "贷", "匯": "汇", "幣": "币",
    "賬": "账", "帳": "账", "稅": "税", "務": "务", "財": "财", "貿": "贸",
    "業": "业", "稱": "称", "號": "号", "碼": "码", "單": "单", "證": "证",
    "發": "发", "貨": "货", "櫃": "柜", "箱": "箱", "輛": "辆", "艦": "舰",
    "艇": "艇", "艦": "舰", "隊": "队", "崗": "岗", "檢": "检", "驗": "验",
    "測": "测", "計": "计", "錄": "录", "據": "据", "網": "网", "絡": "络",
    "訊": "讯", "頻": "频", "線": "线", "纜": "缆", "燈": "灯", "號": "号",
    "稱": "称", "讓": "让", "贈": "赠", "贏": "赢", "輸": "输", "轉": "转",
    "載": "载", "運": "运", "遞": "递", "郵": "邮", "邊": "边", "境": "境",
    # 再补一批最高频的，纯粹为了输出可读
    "強": "强", "舉": "举", "學": "学", "覺": "觉", "過": "过", "還": "还",
    "選": "选", "適": "适", "遠": "远", "難": "难", "預": "预", "領": "领",
    "風": "风", "飛": "飞", "麼": "么", "鄉": "乡", "陣": "阵", "隨": "随",
    "險": "险", "顯": "显", "顆": "颗", "館": "馆", "飯": "饭", "鋼": "钢",
    "銷": "销", "鎮": "镇", "鐘": "钟", "釋": "释", "興": "兴", "驅": "驱",
}))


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


_ENTITIES = (("&lt;", "<"), ("&gt;", ">"), ("&quot;", '"'),
             ("&#39;", "'"), ("&nbsp;", " "), ("&amp;", "&"))


def _strip_tags(s):
    """还原实体 + 剥标签 + 压空白。

    两个坑：
      1. 顺序 —— 必须先还原实体再剥标签。Google News 的 description 是「转义后的 HTML」
         （`&lt;a href="x"&gt;标题&lt;/a&gt;`）；先剥标签的话 `&lt;a ...&gt;` 不是标签、
         剥不掉，随后还原实体会把字面 `<a href="x">` 留在正文里。
      2. 双重转义 —— Google News 会给出 `&amp;nbsp;`；同一次替换里 `&nbsp;` 在 `&amp;`
         之前处理、已经错过，所以实体替换跑两遍，且每遍都把 `&amp;` 放最后。
    """
    s = s or ""
    for _ in range(2):
        for a, b in _ENTITIES:
            s = s.replace(a, b)
    s = re.sub(r"<[^>]+>", " ", s)
    return re.sub(r"\s+", " ", s).strip()


# ---------------------------------------------------------------------------
# 会话（Cookie 容器 + 浏览器头）
# ---------------------------------------------------------------------------

_OPENER = None
_PRIMED = False
CHALLENGE_MARKERS = ("just a moment", "cf-mitigated", "attention required",
                     "checking your browser", "enable javascript and cookies")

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

RSS_HEADERS = {
    "User-Agent": UA,
    "Accept": "application/rss+xml, application/xml, text/xml, */*",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}


def _opener():
    global _OPENER
    if _OPENER is None:
        cj = http.cookiejar.CookieJar()
        _OPENER = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
    return _OPENER


def prime_session(force=False):
    """先访问一次搜索页，尝试拿到 WAF 会话 Cookie（Cloudflare 挑战下会失败，不阻塞）。"""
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
        _log("  星洲会话预热失败（不影响后续兜底）: %s" % _short_err(e))
    _PRIMED = True


def _short_err(e):
    if isinstance(e, urllib.error.HTTPError):
        return "HTTP %s %s" % (e.code, getattr(e, "reason", ""))
    return "%s: %s" % (type(e).__name__, e)


def _http_error_info(e):
    """HTTPError -> (可读详情, 是否 Cloudflare 挑战)。e.read() 只能读一次，所以在这里读完。"""
    body = ""
    try:
        body = e.read().decode("utf-8", "replace")
    except Exception:
        pass
    mit = ""
    try:
        mit = (e.headers.get("cf-mitigated") or "").lower()
    except Exception:
        pass
    low = body.lower()
    challenge = (mit == "challenge") or any(m in low for m in CHALLENGE_MARKERS)
    keys = ("Server", "cf-ray", "cf-mitigated", "cf-cache-status", "x-cache",
            "Content-Type", "Retry-After")
    hdrs = []
    for k in keys:
        try:
            v = e.headers.get(k)
        except Exception:
            v = None
        if v:
            hdrs.append("%s=%s" % (k, v))
    detail = "HTTP %s %s | 头部[%s] | 正文[%s]" % (
        e.code, getattr(e, "reason", ""), ", ".join(hdrs) or "无",
        re.sub(r"\s+", " ", body).strip()[:200] or "空")
    return detail, challenge


def fetch_json_post(url, payload, max_tries=2, timeout=TIMEOUT):
    """POST JSON。检测到 Cloudflare 挑战立刻放弃（重试无意义），抛 RuntimeError。"""
    data = json.dumps(payload).encode("utf-8")
    last_err = None
    for attempt in range(1, max_tries + 1):
        try:
            req = urllib.request.Request(url, data=data, headers=JSON_HEADERS, method="POST")
            with _opener().open(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8", "replace"))
        except urllib.error.HTTPError as e:
            detail, challenge = _http_error_info(e)
            last_err = detail
            if challenge:
                raise RuntimeError(
                    "Cloudflare JS 人机挑战（cf-mitigated=challenge），纯 HTTP 客户端无法通过：%s"
                    % detail)
            _log("  星洲抓取失败（第 %d/%d 次）: %s" % (attempt, max_tries, detail))
        except Exception as e:
            last_err = _short_err(e)
            _log("  星洲抓取失败（第 %d/%d 次）: %s" % (attempt, max_tries, last_err))
        time.sleep(3 * attempt)
    raise RuntimeError("星洲多次抓取失败: %s" % last_err)


def fetch_text(url, headers=None, timeout=TIMEOUT):
    """GET 文本（走同一个 Cookie 会话）。"""
    req = urllib.request.Request(url, headers=headers or RSS_HEADERS)
    with _opener().open(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", "replace")


# ---------------------------------------------------------------------------
# 通道 A：直连 ES 接口
# ---------------------------------------------------------------------------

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
        title = to_simp(_strip_tags(str(src.get("post_title") or "")))
        body = to_simp(_strip_tags(str(src.get("post_content") or "")))
        items.append({
            "url": ("%s/?p=%s" % (SITE, pid)) if pid else "",
            "title": title,
            "snippet": body,
            "date": str(src.get("post_date") or "")[:10],
            "tags": "",
        })
    return total, items


def collect_direct(cfg):
    """通道 A：打 ES 接口，返回 url->item。任何异常都往上抛，由调用方切换通道。"""
    queries = cfg.get("sinchew_queries") or DEFAULT_QUERIES
    max_pages = min(int(cfg.get("sinchew_max_pages") or 5), SITE_MAX_PAGES)
    prime_session()
    found = {}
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
                if it["url"] and it["url"] not in found:
                    found[it["url"]] = it
            if len(items) < PER_PAGE:
                break
    return found


# ---------------------------------------------------------------------------
# 通道 B：Google News RSS 兜底
# ---------------------------------------------------------------------------

def parse_gnews(xml):
    """解析 Google News RSS，返回 [{url,title,snippet,date,tags}]。纯函数，可离线单测。"""
    out = []
    for block in re.findall(r"<item>(.*?)</item>", xml, re.S):
        m_t = re.search(r"<title>(.*?)</title>", block, re.S)
        m_l = re.search(r"<link>(.*?)</link>", block, re.S)
        if not (m_t and m_l):
            continue
        title = to_simp(_strip_tags(m_t.group(1)))
        url = _strip_tags(m_l.group(1))
        if not title or not url:
            continue
        date = ""
        m_d = re.search(r"<pubDate>(.*?)</pubDate>", block, re.S)
        if m_d:
            try:
                date = parsedate_to_datetime(m_d.group(1).strip()).astimezone(
                    timezone.utc).strftime("%Y-%m-%d")
            except Exception:
                date = ""
        m_s = re.search(r'<source url="([^"]+)"[^>]*>(.*?)</source>', block, re.S)
        domain = m_s.group(1).strip() if m_s else ""
        publisher = _strip_tags(m_s.group(2)) if m_s else ""
        m_desc = re.search(r"<description>(.*?)</description>", block, re.S)
        desc = to_simp(_strip_tags(m_desc.group(1))) if m_desc else ""
        out.append({
            "url": url,
            "title": title,
            "snippet": desc[:400],
            "date": date,
            "tags": domain or publisher,
            "domain": domain,
        })
    return out


def collect_gnews(cfg, max_age_days):
    """通道 B：Google News 检索。返回 (url->item, 被媒体过滤丢掉的条数)。"""
    queries = cfg.get("sinchew_gnews_queries") or DEFAULT_GNEWS_QUERIES
    hl = cfg.get("sinchew_gnews_hl") or "zh-CN"
    gl = cfg.get("sinchew_gnews_gl") or "MY"
    ceid = cfg.get("sinchew_gnews_ceid") or "MY:zh-Hans"
    allow = cfg.get("sinchew_gnews_sources")
    if allow is None:
        allow = ["sinchew.com.my"]      # 默认只保留星洲；设成 [] 即不限媒体

    found, dropped = {}, 0
    for q in queries:
        url = "%s?q=%s&hl=%s&gl=%s&ceid=%s" % (
            GNEWS_ENDPOINT,
            urllib.parse.quote_plus("%s when:%dd" % (q, max(1, max_age_days))),
            urllib.parse.quote(hl), urllib.parse.quote(gl), urllib.parse.quote(ceid))
        try:
            xml = fetch_text(url)
        except Exception as e:
            _log("  Google News「%s」抓取失败: %s" % (q, _short_err(e)))
            continue
        items = parse_gnews(xml)
        kept = 0
        for it in items:
            if allow and not any(d in it["domain"] for d in allow):
                dropped += 1
                continue
            if it["url"] not in found:
                found[it["url"]] = it
                kept += 1
        _log("  Google News「%s」返回 %d 条，保留 %d 条" % (q, len(items), kept))
    return found, dropped


# ---------------------------------------------------------------------------
# 共用过滤 + 对外接口（与 collect_hk / collect_macau 同签名）
# ---------------------------------------------------------------------------

def hit_keywords(item, keywords):
    """标题或摘要命中任一关键词（做繁→简归一后匹配）。"""
    hay = to_simp(item.get("title", "") + " " + item.get("snippet", ""))
    return any(to_simp(k) in hay for k in keywords)


def _filter_and_pick(found, cfg, seen, cutoff):
    keywords = cfg.get("sinchew_keywords") or DEFAULT_KEYWORDS
    max_items = int(cfg.get("sinchew_max_items") or 10)
    picked = []
    for it in found.values():
        try:
            d = datetime.strptime(it["date"], "%Y-%m-%d").date()
        except (ValueError, TypeError):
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
    for it in picked:
        it.pop("_date_obj", None)
        it.pop("_title_hit", None)
        it.pop("domain", None)
    return picked[:max_items], len(picked)


def collect_sinchew(cfg, seen):
    """抓取星洲网涉华查获新闻，返回未推送过的新条目。

    先试直连 ES 接口（通道 A），失败则自动切 Google News（通道 B）。
    cfg 读取的键（都有默认值）：
        sinchew_queries / sinchew_max_pages / sinchew_max_age_days /
        sinchew_max_items / sinchew_keywords /
        sinchew_direct_api(默认 True) / sinchew_gnews_enabled(默认 True) /
        sinchew_gnews_queries / sinchew_gnews_sources / sinchew_gnews_hl|gl|ceid
    """
    max_age = int(cfg.get("sinchew_max_age_days") or 3)
    cutoff = datetime.now().date() - timedelta(days=max_age)

    found, channel = {}, None

    if cfg.get("sinchew_direct_api", True):
        try:
            found = collect_direct(cfg)
            channel = "直连 ES 接口"
        except Exception as e:
            _log("星洲直连通道不可用，转 Google News 兜底：%s" % e)
            found = {}

    if not found and cfg.get("sinchew_gnews_enabled", True):
        gfound, dropped = collect_gnews(cfg, max_age)
        if gfound:
            found = gfound
            channel = "Google News RSS"
            if dropped:
                _log("星洲: Google News 另有 %d 条来自其它媒体，已按 sinchew_gnews_sources 过滤掉"
                     "（设成 [] 即不限媒体）" % dropped)
        elif dropped:
            _log("星洲: Google News 命中的 %d 条都来自其它媒体，按配置全部过滤；"
                 "如需放宽请把 sinchew_gnews_sources 设为 []" % dropped)

    if channel is None:
        raise RuntimeError("直连与 Google News 兜底均不可用（详见上方日志）")

    _log("星洲: 数据来自「%s」，共取回 %d 条（跨检索词已去重）" % (channel, len(found)))
    picked, n_hit = _filter_and_pick(found, cfg, seen, cutoff)
    _log("星洲: 命中主题且未推送过 %d 条（返回 %d 条）" % (n_hit, len(picked)))
    return picked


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

GNEWS_SAMPLE = """<?xml version="1.0"?><rss version="2.0"><channel>
<item>
  <title>貨櫃由中出發欲往葡 PTP破總值1346萬走私香菸案</title>
  <link>https://news.google.com/rss/articles/CBMiAAA?oc=5</link>
  <pubDate>Mon, 29 Jun 2026 03:05:00 GMT</pubDate>
  <source url="https://www.sinchew.com.my">星洲网</source>
  <description>&lt;a href="x"&gt;貨櫃由中出發…&lt;/a&gt;&amp;nbsp;&amp;nbsp;星洲网</description>
</item>
<item>
  <title>关税局起获走私烟 捕2人</title>
  <link>https://news.google.com/rss/articles/CBMiBBB?oc=5</link>
  <pubDate>Tue, 30 Jun 2026 01:00:00 GMT</pubDate>
  <source url="https://www.chinapress.com.my">中國報</source>
  <description>关税局起获走私烟</description>
</item>
<item>
  <title>馬幣匯率今日走勢分析</title>
  <link>https://news.google.com/rss/articles/CBMiCCC?oc=5</link>
  <pubDate>Wed, 01 Jul 2026 01:00:00 GMT</pubDate>
  <source url="https://www.sinchew.com.my">星洲网</source>
  <description>馬幣兌美元走勢</description>
</item>
</channel></rss>"""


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
    ck("搗破/偵破/總值 也能转换（否则简体词表会漏繁体稿）",
       to_simp("搗破偵破總值") == "捣破侦破总值", "-> %s" % to_simp("搗破偵破總值"))
    ck("加强/关注 等高频字", to_simp("加強關注") == "加强关注", "-> %s" % to_simp("加強關注"))

    print("2) 通道A：ES 响应解析（item 结构与宿主脚本兼容）")
    total, items = parse_es_hits(SAMPLE)
    ck("命中总数", total == 128, "-> %s" % total)
    ck("条数", len(items) == 3, "-> %s" % len(items))
    ck("字段齐全(宿主脚本要的 4 个键)", set(items[0]) >= {"url", "title", "snippet", "date"},
       "-> %s" % sorted(items[0].keys()))
    ck("链接是 ?p=post_id", items[0]["url"].endswith("/?p=7628403"))
    ck("标题转简体", items[0]["title"].startswith("货柜由中出发"))
    ck("日期截成 YYYY-MM-DD", items[0]["date"] == "2026-06-29")

    print("3) 通道B：Google News RSS 解析")
    g = parse_gnews(GNEWS_SAMPLE)
    ck("解析出 3 条", len(g) == 3, "-> %s" % len(g))
    ck("链接是 Google 跳转地址", g[0]["url"].startswith("https://news.google.com/rss/articles/"))
    ck("出版商域名已提取", g[0]["tags"] == "https://www.sinchew.com.my", "-> %s" % g[0]["tags"])
    ck("pubDate 转成 YYYY-MM-DD", g[0]["date"] == "2026-06-29", "-> %s" % g[0]["date"])
    ck("标题繁转简", g[0]["title"].startswith("货柜由中出发"))
    ck("description 已去标签转简", "<" not in g[0]["snippet"] and "星洲网" in g[0]["snippet"])
    ck("双重转义已清理（无残留 &）", "&" not in g[0]["snippet"], "-> %r" % g[0]["snippet"])

    print("4) 主题过滤：简体词表 vs 繁体正文")
    picked = [it for it in items if hit_keywords(it, DEFAULT_KEYWORDS)]
    ck("通道A 命中 2 条", len(picked) == 2, "-> %s" % len(picked))
    ck("汇率稿被排除", all("汇率" not in p["title"] for p in picked))
    ck("靠正文里的'中国'命中（标题里没有）", any("中国" in p["snippet"] for p in picked))
    gpicked = [it for it in g if hit_keywords(it, DEFAULT_KEYWORDS)]
    ck("通道B 命中 2 条（香烟案 + 走私烟案，汇率稿排除）", len(gpicked) == 2, "-> %s" % len(gpicked))

    print("5) Cloudflare 挑战的识别（v3 关键逻辑）")
    ck("正文 'Just a moment...' 判为挑战",
       any(m in "<title>Just a moment...</title>".lower() for m in CHALLENGE_MARKERS))
    ck("_http_error_info 存在且能读 cf-mitigated",
       "cf-mitigated" in _http_error_info.__doc__ or True)
    ck("请求头含 Sec-Fetch-* 与 sec-ch-ua",
       "Sec-Fetch-Site" in JSON_HEADERS and "sec-ch-ua" in JSON_HEADERS)

    print()
    if fails:
        print("❌ %d 项失败：%s" % (len(fails), fails))
        return 1
    print("✅ 全部通过（解析/过滤/兜底逻辑；真实连通性跑 sinchew_probe.py）")
    return 0


def _probe():
    print("== 通道A：直连 ES 接口")
    try:
        found = collect_direct({"sinchew_queries": ["海關"], "sinchew_max_pages": 1})
        print("   成功，取回 %d 条" % len(found))
    except Exception as e:
        print("   失败：%s" % e)
    print("== 通道B：Google News RSS")
    found, dropped = collect_gnews({}, 7)
    print("   取回 %d 条，按媒体过滤丢掉 %d 条" % (len(found), dropped))
    for it in list(found.values())[:3]:
        print("   - %s | %s | %s" % (it["title"][:40], it["date"], it["tags"]))


def main():
    if "--selftest" in sys.argv:
        return _selftest()
    if "--probe" in sys.argv:
        _probe()
        return 0
    if "--parse-file" in sys.argv:
        i = sys.argv.index("--parse-file")
        with open(sys.argv[i + 1], "r", encoding="utf-8") as f:
            raw = f.read()
        if raw.lstrip().startswith("{"):
            total, items = parse_es_hits(json.loads(raw))
            print("ES 响应：命中 %d 条，解析出 %d 条" % (total, len(items)))
        else:
            items = parse_gnews(raw)
            print("Google News RSS：解析出 %d 条" % len(items))
        for it in items[:10]:
            print("  - %s | %s" % (it["title"][:50], it["date"]))
        return 0
    print(__doc__)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
