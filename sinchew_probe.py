# -*- coding: utf-8 -*-
"""
星洲网取数通道诊断探针（在 GitHub Actions runner 上跑，用来定位 403）
=====================================================================

背景：hk_customs_monitor.py 里新增的星洲源在本地/runner 上拿到 HTTP 403。
403 说明网络是通的、请求被站点或 WAF 拒了。本脚本把**所有可能的取数通道**
逐条实测，打印状态码、关键响应头、正文片段，最后给结论，避免反复猜。

六条通道：
  1. GET 搜索页           —— 看能否建立会话、拿到哪些 Cookie
  2. POST 搜索接口（无 Cookie）—— 复现 403，看是谁拦的（Server/cf-ray）
  3. POST 搜索接口（先预热会话）—— 验证「带 Cookie 是否能过」
  4. WordPress REST API   —— 站点是 WP，若开放则可绕开 WAF 直接取文章
  5. Google News RSS      —— 兜底通道：同样能拿到星洲的文章（含标题与时间）
  6. 栏目列表页            —— 看是否服务端渲染（是的话可改抓 HTML）

输出全部是日志，不写文件、不推送、不修改任何状态。

用法：
    python sinchew_probe.py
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

import sinchew_source as S

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
    except Exception:
        pass

CTX = ssl.create_default_context()
RESULTS = []


def show(label, ok, detail):
    mark = "✅" if ok else "❌"
    print("%s %s\n     %s\n" % (mark, label, detail))
    RESULTS.append((label, ok, detail))


def headers_brief(h):
    keys = ("Server", "cf-ray", "cf-mitigated", "cf-cache-status", "x-cache",
            "Content-Type", "Content-Length", "Location")
    out = []
    for k in keys:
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
    return "状态=%s %s | 头[%s] | 正文[%s]" % (
        e.code, getattr(e, "reason", ""), headers_brief(e.headers),
        re.sub(r"\s+", " ", body).strip()[:260] or "空")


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
        el = time.time() - t0
        html = body.decode("utf-8", "replace")
        cookies = ["%s=%s" % (c.name, c.value[:12] + "…") for c in cj]
        empty = '<div id="post-list" >' in html and "horizontal-post-frame" not in html
        show("通道1 GET 搜索页", True,
             "状态=%s  耗时=%.1fs  体积=%dB\n     Cookie=%s\n     #post-list 为空(前端渲染)=%s  头[%s]"
             % (r.status, el, len(body), cookies or "无", empty, headers_brief(r.headers)))
    except urllib.error.HTTPError as e:
        show("通道1 GET 搜索页", False, http_error_detail(e))
    except Exception as e:
        show("通道1 GET 搜索页", False, "%s: %s" % (type(e).__name__, e))


def channel2_api_no_cookie():
    print("── 通道 2：POST 搜索接口（干净会话，复现 403）")
    opener, _ = fresh_opener()
    payload = {"id": "a1", "params": {"query_string": "海關", "query_from": 0}}
    data = json.dumps(payload).encode("utf-8")
    t0 = time.time()
    try:
        req = urllib.request.Request(S.SEARCH_API, data=data,
                                     headers=S.JSON_HEADERS, method="POST")
        with opener.open(req, timeout=30) as r:
            raw = r.read().decode("utf-8", "replace")
        el = time.time() - t0
        n = raw.count('"_source"')
        show("通道2 POST 接口(无 Cookie)", r.status == 200,
             "状态=%s 耗时=%.1fs 体积=%dB 条目≈%d\n     正文前 200 字[%s]"
             % (r.status, el, len(raw), n, re.sub(r"\s+", " ", raw)[:200]))
    except urllib.error.HTTPError as e:
        show("通道2 POST 接口(无 Cookie)", False, http_error_detail(e))
    except Exception as e:
        show("通道2 POST 接口(无 Cookie)", False, "%s: %s" % (type(e).__name__, e))


def channel3_api_with_session():
    print("── 通道 3：POST 搜索接口（先预热会话拿 Cookie）")
    t0 = time.time()
    try:
        S.prime_session(force=True)
        data = S.fetch_json_post(S.SEARCH_API,
                                 {"id": "a1", "params": {"query_string": "海關", "query_from": 0}})
        total, items = S.parse_es_hits(data)
        el = time.time() - t0
        first = items[0]["title"][:46] if items else "(无)"
        show("通道3 POST 接口(带会话 Cookie)", True,
             "命中 %d 条  耗时=%.1fs\n     首条：%s" % (total, el, first))
    except Exception as e:
        show("通道3 POST 接口(带会话 Cookie)", False, "%s" % e)


def channel4_wp_rest():
    print("── 通道 4：WordPress REST API（站点是 WP）")
    url = S.SITE + "/wp-json/wp/v2/posts?search=" + urllib.parse.quote("海關") + "&per_page=3"
    try:
        req = urllib.request.Request(url, headers=S.HTML_HEADERS)
        with urllib.request.urlopen(req, timeout=30, context=CTX) as r:
            raw = r.read().decode("utf-8", "replace")
        try:
            arr = json.loads(raw)
            n = len(arr) if isinstance(arr, list) else 0
            title = arr[0].get("title", {}).get("rendered", "") if n else ""
            show("通道4 WP REST", n > 0,
                 "状态=%s 条目=%d\n     首条：%s" % (r.status, n, re.sub(r"<[^>]+>", "", title)[:60]))
        except json.JSONDecodeError:
            show("通道4 WP REST", False,
                 "状态=%s 但不是 JSON，正文前 200 字[%s]"
                 % (r.status, re.sub(r"\s+", " ", raw)[:200]))
    except urllib.error.HTTPError as e:
        show("通道4 WP REST", False, http_error_detail(e))
    except Exception as e:
        show("通道4 WP REST", False, "%s: %s" % (type(e).__name__, e))


def channel5_google_news():
    print("── 通道 5：Google News RSS（兜底：同样能拿到星洲文章）")
    q = urllib.parse.quote_plus("起获 中国 when:7d")
    url = ("https://news.google.com/rss/search?q=%s&hl=zh-CN&gl=MY&ceid=MY:zh-Hans" % q)
    try:
        req = urllib.request.Request(url, headers={
            "User-Agent": S.UA, "Accept": "application/rss+xml, application/xml, text/xml, */*"})
        with urllib.request.urlopen(req, timeout=30, context=CTX) as r:
            raw = r.read().decode("utf-8", "replace")
        items = re.findall(r"<item>(.*?)</item>", raw, re.S)
        first_t = re.search(r"<title>(.*?)</title>", items[0], re.S) if items else None
        src_hosts = sorted(set(re.findall(r'<source url="([^"]+)"', raw)))
        sinchew_hits = len(re.findall(r"sinchew\.com\.my", raw))
        show("通道5 Google News RSS", len(items) > 0,
             "状态=%s 条目=%d 提到 sinchew 的次数=%d\n     首条：%s\n     来源域名(前5)：%s"
             % (r.status, len(items), sinchew_hits,
                re.sub(r"<[^>]+>", "", first_t.group(1))[:70] if first_t else "(无)",
                src_hosts[:5]))
    except urllib.error.HTTPError as e:
        show("通道5 Google News RSS", False, http_error_detail(e))
    except Exception as e:
        show("通道5 Google News RSS", False, "%s: %s" % (type(e).__name__, e))


def channel6_category_page():
    print("── 通道 6：栏目列表页（看是否服务端渲染，是则可改抓 HTML）")
    url = S.SITE + "/category/" + urllib.parse.quote("全国") + "/" + urllib.parse.quote("即时国内")
    try:
        req = urllib.request.Request(url, headers=S.HTML_HEADERS)
        with urllib.request.urlopen(req, timeout=30, context=CTX) as r:
            html = r.read().decode("utf-8", "replace")
        arts = re.findall(r"/(?:news)/(\d{8})/([A-Za-z0-9_\-]+)/(\d+)", html)
        ajax = "searchapi.sinchew.com.my" in html
        show("通道6 栏目列表页", len(arts) > 0,
             "状态=%s 体积=%dB\n     HTML 里的文章链接=%d 条（>0 即服务端渲染）\n"
             "     页面内是否仍调 ES 接口=%s"
             % (r.status, len(html), len(arts), ajax))
    except urllib.error.HTTPError as e:
        show("通道6 栏目列表页", False, http_error_detail(e))
    except Exception as e:
        show("通道6 栏目列表页", False, "%s: %s" % (type(e).__name__, e))


def main():
    print("=" * 68)
    print("星洲网取数通道诊断  —— 出口 IP 与时间见下")
    print("=" * 68)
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
        except Exception as e:      # 兜底：任何通道炸了都不影响其余通道
            show(fn.__name__, False, "未预期异常：%s: %s" % (type(e).__name__, e))

    print("=" * 68)
    print("结论")
    print("=" * 68)
    for label, ok, detail in RESULTS:
        print("  %s %s" % ("可用 " if ok else "不可用", label))
    usable = [l for l, ok, _ in RESULTS if ok]
    print()
    if any("通道3" in l for l in usable):
        print(">>> 通道3 可用：带会话 Cookie 能过，主脚本 v2 已内置预热，直接重跑主流程即可。")
    elif any("通道4" in l for l in usable):
        print(">>> 通道3 被拦但通道4（WP REST）可用：建议把星洲源改成走 WP REST。")
    elif any("通道5" in l for l in usable):
        print(">>> 只有通道5（Google News）可用：建议星洲源改走 Google News RSS 兜底。")
    elif any("通道6" in l for l in usable):
        print(">>> 只有通道6（栏目页）可用：建议星洲源改抓栏目页 HTML。")
    else:
        print(">>> 全部不可用：该站点对 GitHub runner 段做了整体封锁，需改用其它中文源。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
