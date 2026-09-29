# -*- coding: utf-8 -*-
"""
星洲网取数通道诊断探针（在 GitHub Actions runner 上跑）
========================================================

用途：定位主流程里星洲源的失败原因，并确认兜底通道是否可用。

已知结论（2026-09-29，runner 实测）：
    HTTP 403 | Server=cloudflare | cf-mitigated=challenge | cf-ray=…-IAD
    <title>Just a moment...</title>
→ 通道 2/3/4/6 都在同一个 Cloudflare 域下，会被同一套 JS 挑战拦掉。
本脚本重点看 **通道 5（Google News）** 到底能拿回多少星洲的稿。

输出全部是日志，不写文件、不推送、不修改任何状态。

用法：python sinchew_probe.py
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
from collections import Counter

import sinchew_source as S

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
    except Exception:
        pass

CTX = ssl.create_default_context()
RESULTS = []


def show(label, ok, detail):
    print("%s %s\n     %s\n" % ("✅" if ok else "❌", label, detail))
    RESULTS.append((label, ok, detail))


def headers_brief(h):
    out = []
    for k in ("Server", "cf-ray", "cf-mitigated", "cf-cache-status", "x-cache",
              "Content-Type", "Content-Length", "Location"):
        try:
            v = h.get(k)
        except Exception:
            v = None
        if v:
            out.append("%s=%s" % (k, v))
    return ", ".join(out) or "(无关键头)"


def http_error_detail(e):
    body = ""
    try:
        body = e.read().decode("utf-8", "replace")
    except Exception:
        pass
    low = body.lower()
    kind = "Cloudflare JS 挑战" if any(m in low for m in S.CHALLENGE_MARKERS) else "普通拒绝"
    return "判定=%s | 状态=%s %s | 头[%s] | 正文[%s]" % (
        kind, e.code, getattr(e, "reason", ""), headers_brief(e.headers),
        re.sub(r"\s+", " ", body).strip()[:200] or "空")


def fresh_opener():
    cj = http.cookiejar.CookieJar()
    return urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj)), cj


def channel1_session():
    print("── 通道 1：GET 搜索页（建立会话 / 看 Cookie）")
    opener, cj = fresh_opener()
    url = S.SITE + "/?s=" + urllib.parse.quote("海關")
    t0 = time.time()
    try:
        req = urllib.request.Request(url, headers=S.HTML_HEADERS)
        with opener.open(req, timeout=30) as r:
            body = r.read()
        html = body.decode("utf-8", "replace")
        cookies = ["%s" % c.name for c in cj]
        empty = '<div id="post-list" >' in html and "horizontal-post-frame" not in html
        show("通道1 GET 搜索页", True,
             "状态=%s 耗时=%.1fs 体积=%dB\n     Cookie=%s\n"
             "     #post-list 为空(前端渲染)=%s 头[%s]"
             % (r.status, time.time() - t0, len(body), cookies or "无",
                empty, headers_brief(r.headers)))
    except urllib.error.HTTPError as e:
        show("通道1 GET 搜索页", False, http_error_detail(e))
    except Exception as e:
        show("通道1 GET 搜索页", False, "%s: %s" % (type(e).__name__, e))


def channel2_api_no_cookie():
    print("── 通道 2：POST 搜索接口（干净会话）")
    opener, _ = fresh_opener()
    data = json.dumps({"id": "a1", "params": {"query_string": "海關", "query_from": 0}}
                      ).encode("utf-8")
    try:
        req = urllib.request.Request(S.SEARCH_API, data=data,
                                     headers=S.JSON_HEADERS, method="POST")
        with opener.open(req, timeout=30) as r:
            raw = r.read().decode("utf-8", "replace")
        show("通道2 POST 接口(无 Cookie)", r.status == 200,
             "状态=%s 条目≈%d 正文前 160 字[%s]"
             % (r.status, raw.count('"_source"'), re.sub(r"\s+", " ", raw)[:160]))
    except urllib.error.HTTPError as e:
        show("通道2 POST 接口(无 Cookie)", False, http_error_detail(e))
    except Exception as e:
        show("通道2 POST 接口(无 Cookie)", False, "%s: %s" % (type(e).__name__, e))


def channel3_api_with_session():
    print("── 通道 3：POST 搜索接口（先预热会话）")
    try:
        S.prime_session(force=True)
        found = S.collect_direct({"sinchew_queries": ["海關"], "sinchew_max_pages": 1})
        show("通道3 POST 接口(带会话 Cookie)", True, "成功，取回 %d 条" % len(found))
    except Exception as e:
        show("通道3 POST 接口(带会话 Cookie)", False, "%s" % e)


def channel4_wp_rest():
    print("── 通道 4：WordPress REST API")
    url = S.SITE + "/wp-json/wp/v2/posts?search=" + urllib.parse.quote("海關") + "&per_page=3"
    try:
        req = urllib.request.Request(url, headers=S.HTML_HEADERS)
        with urllib.request.urlopen(req, timeout=30, context=CTX) as r:
            raw = r.read().decode("utf-8", "replace")
        try:
            arr = json.loads(raw)
            n = len(arr) if isinstance(arr, list) else 0
            show("通道4 WP REST", n > 0, "状态=%s 条目=%d" % (r.status, n))
        except json.JSONDecodeError:
            show("通道4 WP REST", False,
                 "状态=%s 非 JSON，正文前 160 字[%s]" % (r.status, re.sub(r"\s+", " ", raw)[:160]))
    except urllib.error.HTTPError as e:
        show("通道4 WP REST", False, http_error_detail(e))
    except Exception as e:
        show("通道4 WP REST", False, "%s: %s" % (type(e).__name__, e))


def channel5_google_news():
    """重点通道：用主脚本同款配置跑一遍，看能拿回多少星洲的稿。"""
    print("── 通道 5：Google News RSS（兜底通道，重点看这条）")
    cfg = {}
    queries = cfg.get("sinchew_gnews_queries") or S.DEFAULT_GNEWS_QUERIES
    all_items = {}
    try:
        for q in queries:
            url = "%s?q=%s&hl=zh-CN&gl=MY&ceid=MY:zh-Hans" % (
                S.GNEWS_ENDPOINT, urllib.parse.quote_plus("%s when:7d" % q))
            try:
                xml = S.fetch_text(url)
            except urllib.error.HTTPError as e:
                show("通道5 Google News「%s」" % q, False, http_error_detail(e))
                continue
            items = S.parse_gnews(xml)
            print("     查询「%s」：返回 %d 条" % (q, len(items)))
            for it in items:
                all_items.setdefault(it["url"], it)

        if not all_items:
            show("通道5 Google News RSS", False, "所有查询都没返回条目")
            return

        pubs = Counter(it["tags"] for it in all_items.values())
        sx = [it for it in all_items.values()
              if "sinchew.com.my" in it.get("domain", "")]
        show("通道5 Google News RSS", True,
             "去重后共 %d 条；其中星洲(sinchew.com.my) %d 条\n     出版商分布(前6)：%s"
             % (len(all_items), len(sx),
                ", ".join("%s×%d" % (p.replace("https://www.", "").replace("https://", ""), n)
                          for p, n in pubs.most_common(6))))
        print("     ── 星洲条目示例 ──")
        for it in sx[:5]:
            print("       · %s | %s" % (it["title"][:46], it["date"]))
        if not sx:
            print("       （本次 7 天窗口内没有星洲的稿；下面任一条件可放宽）")
        picked = [it for it in sx if S.hit_keywords(it, S.DEFAULT_KEYWORDS)]
        print("     ── 星洲条目中命中涉华+查获词表的：%d 条 ──" % len(picked))
        for it in picked[:5]:
            print("       · %s | %s" % (it["title"][:46], it["date"]))
    except Exception as e:
        show("通道5 Google News RSS", False, "%s: %s" % (type(e).__name__, e))


def channel6_category_page():
    print("── 通道 6：栏目列表页（看是否服务端渲染）")
    url = S.SITE + "/category/" + urllib.parse.quote("全国") + "/" + urllib.parse.quote("即时国内")
    try:
        req = urllib.request.Request(url, headers=S.HTML_HEADERS)
        with urllib.request.urlopen(req, timeout=30, context=CTX) as r:
            html = r.read().decode("utf-8", "replace")
        arts = re.findall(r"/(?:news)/(\d{8})/([A-Za-z0-9_\-]+)/(\d+)", html)
        show("通道6 栏目列表页", len(arts) > 0,
             "状态=%s 体积=%dB HTML 里的文章链接=%d 条" % (r.status, len(html), len(arts)))
    except urllib.error.HTTPError as e:
        show("通道6 栏目列表页", False, http_error_detail(e))
    except Exception as e:
        show("通道6 栏目列表页", False, "%s: %s" % (type(e).__name__, e))


def main():
    print("=" * 70)
    print("星洲网取数通道诊断")
    print("=" * 70)
    try:
        req = urllib.request.Request("https://api.ipify.org?format=json",
                                     headers={"User-Agent": S.UA})
        with urllib.request.urlopen(req, timeout=15, context=CTX) as r:
            print("出口 IP：%s" % r.read().decode("utf-8", "replace"))
    except Exception as e:
        print("出口 IP：取不到（%s）" % e)
    print("时间(UTC)：%s\n" % time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime()))

    for fn in (channel1_session, channel2_api_no_cookie, channel3_api_with_session,
               channel4_wp_rest, channel5_google_news, channel6_category_page):
        try:
            fn()
        except Exception as e:
            show(fn.__name__, False, "未预期异常：%s: %s" % (type(e).__name__, e))

    print("=" * 70)
    print("结论")
    print("=" * 70)
    for label, ok, _ in RESULTS:
        print("  %s %s" % ("可用  " if ok else "不可用", label))
    usable = [l for l, ok, _ in RESULTS if ok]
    print()
    if any("通道5" in l for l in usable):
        print(">>> Google News 兜底可用：主脚本 v3 已内置自动切换，直接重跑 Customs Monitor 即可。")
        print("    若想把范围从「只星洲」放宽到马来西亚各家中文报，")
        print("    把 config.json 的 sinchew_gnews_sources 改成 [] 即可。")
    else:
        print(">>> Google News 也不可用：星洲/马来西亚直连这条路在 runner 上走不通，")
        print("    建议改由本机运行，或换其它中文源。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
