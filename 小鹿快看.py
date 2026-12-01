# -*- coding: utf-8 -*-
"""
小鹿快看 (com.zach.gbzz.td) —— TVBox / 影视仓 纯 Python 爬虫源
================================================================
站点类型 : APP 私有 REST API (Spring Boot)  [L7 APP 协议]
后端     : https://jar.td866181.com:5010
说明     : App 的分类/影片/线路数据由后端明文 JSON 直接下发（无需签名），
           因此本源不依赖任何 native 解密，纯 HTTP 即可复现全部数据。

接口(全部实测可用, 无需签名):
  导航     GET /tb-home-tag-model/select
  分类列表 GET /tb-search-rank-model/select?type_id={nav_id}&page={p}&page_size={n}
  搜索     GET /vod/search?wd={关键词}
  详情+线路 GET /vod/play?id={vod_id}

播放链路 :
  1) 部分线路把 m3u8 明文放在 vod_play_url 里 -> parse:0 直连
  2) 其余线路是站点私有 token -> 用该线路配套解析器(play_from_parsers)换真链
     解析器 type=json  -> 取 JSON 字段(jsonPlayUrl, 默认 url)
     解析器 type=sniff -> 抓页面正则 m3u8

依赖 : requests
"""

import os
import re
import json
import time
from urllib.parse import quote, unquote, urljoin
try:
    import requests
    import urllib3
    urllib3.disable_warnings()
except Exception:
    requests = None

# ---------------------------------------------------------------------------
HOST = "https://jar.td866181.com:5010"
UA = "okhttp/4.12.0"
MOBILE_UA = ("Mozilla/5.0 (Linux; Android 12; SM-G991B) AppleWebKit/537.36 "
             "(KHTML, like Gecko) Chrome/120.0.0.0 Mobile Safari/537.36")
TIMEOUT = 15
PAGE_SIZE = 20

HEADERS = {
    "User-Agent": UA,
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "zh-CN,zh;q=0.9",
}

# 兜底导航(接口异常时用)
FALLBACK_NAV = [
    (1, "主页"), (11, "Netflix"), (2, "电视剧"),
    (3, "电影"), (4, "动漫"), (5, "综艺"),
]

M3U8_RE = re.compile(r'https?:\\?/\\?/[^\s"\'\\<>]+?\.m3u8[^\s"\'\\<>]*')

# ---------------------------------------------------------------------------
try:
    from base.spider import Spider as BaseSpider
except Exception:
    class BaseSpider(object):
        pass


class Spider(BaseSpider):

    searchable = 1
    quickSearch = 1
    filterable = 0

    def __init__(self):
        self.s = requests.Session()
        self.s.headers.update(HEADERS)
        self.s.verify = False
        self._nav_cache = None
        self._cache = {}          # vod_id -> 详情解析结果
        self._cache_ts = {}

    def getName(self):
        return "小鹿快看"

    def init(self, extend=""):
        self.extend = extend or ""
        return True

    # ------------------------------------------------------------- 网络层
    def _get(self, path, params=None, headers=None, retry=2):
        url = path if path.startswith("http") else (HOST + path)
        for i in range(retry):
            try:
                r = self.s.get(url, params=params, timeout=TIMEOUT,
                               headers=headers or {}, allow_redirects=True)
                if r.status_code == 200:
                    r.encoding = "utf-8"
                    return r
            except Exception:
                time.sleep(0.4 * (i + 1))
        return None

    def _json(self, path, params=None):
        r = self._get(path, params)
        if not r:
            return None
        try:
            return r.json()
        except Exception:
            return None

    # --------------------------------------------------------------- 导航
    def _nav(self):
        if self._nav_cache:
            return self._nav_cache
        d = self._json("/tb-home-tag-model/select")
        nav = []
        if d and isinstance(d.get("list"), list):
            for x in d["list"]:
                try:
                    if int(x.get("enabled", 1)) != 1:
                        continue
                except Exception:
                    pass
                tid = x.get("id")
                if tid is None:
                    continue
                nm = re.sub(r"[^\w\u4e00-\u9fa5]", "", str(x.get("type_name") or "")).strip()
                nav.append((tid, nm or ("频道%s" % tid)))
        self._nav_cache = nav or list(FALLBACK_NAV)
        return self._nav_cache

    # --------------------------------------------------------- 列表项转换
    @staticmethod
    def _to_vod(x):
        vid = x.get("vod_id")
        if vid is None:
            return None
        pic = (x.get("vod_pic") or x.get("vod_pic_thumb")
               or x.get("vod_pic_slide") or "")
        return {
            "vod_id": str(vid),
            "vod_name": str(x.get("vod_name") or ""),
            "vod_pic": pic,
            "vod_remarks": str(x.get("vod_remarks") or ""),
            "vod_year": str(x.get("vod_year") or ""),
            "vod_area": str(x.get("vod_area") or ""),
            "type_name": str(x.get("type_name") or ""),
        }

    # -------------------------------------------------------------- 六接口
    def homeContent(self, filter=False):
        cats = [{"type_id": str(t), "type_name": n} for t, n in self._nav()]
        return {"class": cats, "list": []}

    def homeVideoContent(self):
        d = self._json("/tb-search-rank-model/select",
                       {"type_id": 1, "page": 1, "page_size": 20})
        vods = []
        for x in (d or {}).get("data") or []:
            v = self._to_vod(x)
            if v:
                vods.append(v)
        return {"list": vods}

    def categoryContent(self, tid, pg, filter=False, extend=None):
        try:
            pg = int(str(pg).strip() or 1)
        except Exception:
            pg = 1
        if pg < 1:
            pg = 1
        tid = str(tid).strip() or "1"

        d = self._json("/tb-search-rank-model/select",
                       {"type_id": tid, "page": pg, "page_size": PAGE_SIZE})
        data = (d or {}).get("data") or []
        vods = []
        for x in data:
            v = self._to_vod(x)
            if v:
                vods.append(v)

        try:
            total = int((d or {}).get("total_count") or 0)
        except Exception:
            total = 0
        try:
            pagecount = int((d or {}).get("total_pages") or 0)
        except Exception:
            pagecount = 0
        if pagecount < 1:
            pagecount = (max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
                         if total else pg)
        if not total:
            total = pagecount * PAGE_SIZE
        return {"list": vods, "page": pg, "pagecount": pagecount,
                "limit": PAGE_SIZE, "total": total}

    def searchContent(self, key, quick=False, pg=1):
        kw = str(key or "").strip()
        vods = []
        if kw:
            d = self._json("/vod/search", {"wd": kw})
            for x in (d or {}).get("data") or []:
                v = self._to_vod(x)
                if v:
                    vods.append(v)
        return {"list": vods, "page": 1, "pagecount": 1,
                "limit": len(vods), "total": len(vods)}

    # ---------------------------------------------------------------- 详情
    def _detail(self, vod_id):
        """返回 {from, url, meta, names, urls, info}"""
        now = time.time()
        if vod_id in self._cache and now - self._cache_ts.get(vod_id, 0) < 600:
            return self._cache[vod_id]

        d = self._json("/vod/play", {"id": vod_id})
        lst = (d or {}).get("list") or []
        if not lst:
            return None
        v = lst[0]

        play_from_raw = str(v.get("vod_play_from") or "")
        play_url_raw = str(v.get("vod_play_url") or "")
        parsers_all = v.get("play_from_parsers") or []

        names = play_from_raw.split("$$$") if play_from_raw else []
        urls = play_url_raw.split("$$$") if play_url_raw else []

        froms, outs, meta = [], [], []
        for idx, name in enumerate(names):
            if idx >= len(urls):
                break
            eps = [e for e in urls[idx].split("#") if e]
            if not eps:
                continue
            parser = None
            try:
                pg = parsers_all[idx]
                if isinstance(pg, list) and pg:
                    parser = pg[0]
                elif isinstance(pg, dict):
                    parser = pg
            except Exception:
                parser = None

            items = []
            for j, e in enumerate(eps):
                if "$" in e:
                    ep_name, tok = e.split("$", 1)
                else:
                    ep_name, tok = ("第%d集" % (j + 1)), e
                ep_name = ep_name.strip() or ("第%d集" % (j + 1))
                # 播放 id 自解释: vod_id|线路序号|集序号
                pid = "%s|%d|%d" % (vod_id, idx, j)
                items.append("%s$%s" % (ep_name, pid))
            if items:
                froms.append(name.strip() or ("线路%d" % (idx + 1)))
                outs.append("#".join(items))
                meta.append(parser)

        res = {
            "from": "$$$".join(froms),
            "url": "$$$".join(outs),
            "meta": meta,
            "names": names,
            "urls": urls,
            "info": v,
        }
        self._cache[vod_id] = res
        self._cache_ts[vod_id] = now
        return res

    def detailContent(self, ids):
        if isinstance(ids, (list, tuple)):
            vod_id = str(ids[0]) if ids else ""
        else:
            vod_id = str(ids or "")
        vod_id = vod_id.strip()
        if not vod_id:
            return {"list": []}

        det = self._detail(vod_id)
        if not det:
            return {"list": []}
        v = det["info"]

        pic = v.get("vod_pic") or v.get("vod_pic_thumb") or ""
        return {"list": [{
            "vod_id": vod_id,
            "vod_name": str(v.get("vod_name") or ""),
            "vod_pic": pic,
            "vod_year": str(v.get("vod_year") or ""),
            "vod_area": str(v.get("vod_area") or ""),
            "vod_remarks": str(v.get("vod_remarks") or ""),
            "vod_content": str(v.get("vod_content") or v.get("vod_blurb") or ""),
            "vod_play_from": det["from"],
            "vod_play_url": det["url"],
        }]}

    # ---------------------------------------------------------------- 播放
    @staticmethod
    def _dig(d, path):
        """按 jsonPlayUrl 的路径取值, 支持 a.b / a/b"""
        cur = d
        for part in re.split(r"[./]", str(path or "url")):
            if not part:
                continue
            if isinstance(cur, dict) and part in cur:
                cur = cur[part]
            elif isinstance(cur, list) and part.isdigit() and int(part) < len(cur):
                cur = cur[int(part)]
            else:
                return None
        return cur

    def _resolve_jz(self, token, parser=None):
        """jzapp 解析器二跳（实测逆向 2026-11-17）：
        jzapi.php?url= 只返回端点名 videoUsableUrl，真实取流是
        把 token（path|source 格式）按橘汁族 v5 协议发到该端点。
        本机用已验证的橘汁源做二跳；壳内无橘汁源时退回解析器结果。"""
        # 先走原解析器
        url, direct = self._resolve_orig(parser, token)
        if direct and url:
            return url, direct
        if not url or 'videoUsableUrl' not in url:
            return url, direct
        # 橘汁族 v5 二跳
        try:
            import importlib.util as _iu
            jz_path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                   '橘汁视频.py')
            if not os.path.exists(jz_path):
                return url, False
            spec = _iu.spec_from_file_location('_jz_mod', jz_path)
            jz = _iu.module_from_spec(spec)
            spec.loader.exec_module(jz)
            js = jz.Spider()
            js.init('')
            parts = token.split('|')
            pf = parts[1] if len(parts) > 1 else 'juzi'
            pu = parts[0]
            r = js._req('/api/proto/v5/videoUsableUrl',
                        'vodPlayFrom=%s&playUrl=%s' % (pf, quote(pu, safe='')))
            top = jz._pb(r)
            code = [v for fn, wt, v in top if fn == 1 and wt == 0]
            if (code[0] if code else 0) != 200:
                return url, False
            data = [v for fn, wt, v in top if fn == 3 and wt == 2]
            if data:
                for f2, w2, v2 in jz._pb(data[0]):
                    if f2 == 1 and w2 == 2:
                        got = jz._s(v2)
                        if got.startswith('http'):
                            return got, True
        except Exception:
            pass
        return url, False

    def _resolve_orig(self, parser, token):
        """token -> (真实地址, 是否直链可直接播)"""
        if not token:
            return "", False
        # 本身就是直链(m3u8 或 mp4 等裸媒体)
        if self._is_direct_media(token):
            return token, True

        if not parser or not parser.get("url"):
            return token, False

        try:
            purl = str(parser["url"]).replace("{url}", token)
        except Exception:
            return token, False

        ptype = str(parser.get("type") or "json").lower()
        try:
            if ptype == "json":
                r = self.s.get(purl, timeout=TIMEOUT, headers={
                    "User-Agent": MOBILE_UA, "Accept": "application/json,*/*"},
                    verify=False)
                try:
                    j = r.json()
                except Exception:
                    j = None
                if isinstance(j, (dict, list)):
                    u = self._dig(j, parser.get("jsonPlayUrl") or "url")
                    if isinstance(u, str) and u.strip():
                        u = u.strip()
                        return u, self._is_direct_media(u)
                    # 兜底: 任意字段里找 m3u8
                    mm = M3U8_RE.search(json.dumps(j, ensure_ascii=False))
                    if mm:
                        return mm.group(0).replace("\\/", "/"), True
                else:
                    mm = M3U8_RE.search(r.text or "")
                    if mm:
                        return mm.group(0).replace("\\/", "/"), True
            else:  # sniff
                r = self.s.get(purl, timeout=TIMEOUT,
                               headers={"User-Agent": MOBILE_UA}, verify=False)
                mm = M3U8_RE.search(r.text or "")
                if mm:
                    return mm.group(0).replace("\\/", "/"), True
        except Exception:
            pass
        return token, False

    # 常见裸媒体直链后缀
    DIRECT_MEDIA_EXT = (".m3u8", ".mp4", ".flv", ".mkv", ".ts",
                        ".avi", ".mov", ".webm", ".mp3")
    # 裸媒体 Content-Type 关键字
    DIRECT_MEDIA_CT = ("video/", "application/vnd.apple.mpegurl",
                       "audio/mpegurl", "audio/", "application/octet-stream")
    # m3u8 内容魔数(有些服务器报 text/html 但 body 是合法 m3u8)
    M3U8_MAGIC = ("#extm3u", "#ext-x-")

    def _is_direct_media(self, url):
        """判断是否为可直接播放的裸媒体(m3u8/mp4/...)。
        1. URL 后缀;  2. HEAD Content-Type;  3. GET body 魔数嗅探。"""
        if not url or not url.startswith("http"):
            return False
        clean = url.split("?")[0].split("#")[0].lower()
        if clean.endswith(self.DIRECT_MEDIA_EXT):
            return True
        # 后缀认不出(动态链接), 用 HEAD 探 Content-Type
        try:
            r = self.s.head(url, timeout=8,
                            headers={"User-Agent": MOBILE_UA},
                            verify=False, allow_redirects=True)
            ct = (r.headers.get("Content-Type") or "").lower()
            if any(k in ct for k in self.DIRECT_MEDIA_CT):
                return True
            # HEAD 不确定, 用 GET 取前几个字节做内容嗅探
            r2 = self.s.get(url, timeout=8, stream=True,
                            headers={"User-Agent": MOBILE_UA},
                            verify=False, allow_redirects=True)
            ct2 = (r2.headers.get("Content-Type") or "").lower()
            if any(k in ct2 for k in self.DIRECT_MEDIA_CT):
                r2.close()
                return True
            # Content-Type 误报(如 text/html)但 body 是合法 m3u8 → 嗅探前 512 字节
            chunk = next(r2.iter_content(512), b"")
            r2.close()
            head = chunk[:512].decode("utf-8", errors="ignore").lstrip().lower()
            if any(head.startswith(m) for m in self.M3U8_MAGIC):
                return True
        except Exception:
            pass
        return False

    def playerContent(self, flag, pid, vipFlags=None):
        # 注意: 不要带 Referer。picovr 等 CDN 校验 Referer, 带 jar 后端 Referer 会被 403 拒绝。
        header = {"User-Agent": MOBILE_UA}
        out = {"parse": 1, "playUrl": "", "url": "", "header": header}
        pid = str(pid or "").strip()
        if not pid:
            return out

        # 壳子回传「集名$vod_id|li|ei」：无论 | 拆出几段，先剥集名前缀
        if "$" in pid:
            pid = pid.split("$")[-1].strip()
        parts = pid.split("|")
        if len(parts) != 3:
            return out

        vod_id, li, ei = parts[0], parts[1], parts[2]
        det = self._detail(vod_id)
        if not det:
            return out

        names = det["names"]
        urls = det["urls"]
        try:
            li = int(li)
            ei = int(ei)
        except Exception:
            return out

        # detailContent 跳过空线路, 这里按 names 顺序重新对齐真实线路下标
        real_idx = -1
        cnt = -1
        for idx in range(len(names)):
            if idx >= len(urls):
                break
            eps = [e for e in urls[idx].split("#") if e]
            if not eps:
                continue
            cnt += 1
            if cnt == li:
                real_idx = idx
                break
        if real_idx < 0:
            return out
        eps = [e for e in urls[real_idx].split("#") if e]
        if ei >= len(eps):
            return out

        e = eps[ei]
        token = e.split("$", 1)[1] if "$" in e else e

        parser = None
        try:
            pg = (det["info"].get("play_from_parsers") or [])[real_idx]
            if isinstance(pg, list) and pg:
                parser = pg[0]
            elif isinstance(pg, dict):
                parser = pg
        except Exception:
            parser = None

        url, direct = self._resolve_jz(token, parser)
        out["url"] = url
        out["parse"] = 0 if direct else 1
        return out

    def localProxy(self, param):
        try:
            if isinstance(param, dict):
                target = param.get("url") or param.get("u") or ""
            else:
                target = str(param or "")
            target = unquote(str(target))
            if not target.startswith("http"):
                return [404, "text/plain", b"bad url"]
            r = self.s.get(target, timeout=TIMEOUT,
                           headers={"User-Agent": MOBILE_UA}, verify=False)
            body = r.content
            ctype = r.headers.get("Content-Type", "")
            if "mpegurl" in ctype or target.split("?")[0].endswith(".m3u8"):
                text = body.decode("utf-8", "ignore")
                base = target.rsplit("/", 1)[0] + "/"
                lines = []
                for line in text.splitlines():
                    s2 = line.strip()
                    if not s2 or s2.startswith("#"):
                        lines.append(line)
                        continue
                    lines.append(urljoin(base, s2))
                body = ("\n".join(lines)).encode("utf-8")
                ctype = "application/vnd.apple.mpegurl"
            return [200, ctype or "application/octet-stream", body]
        except Exception:
            return [500, "text/plain", b"proxy error"]


# ---------------------------------------------------------------------------
# 模块级函数入口(部分壳子这样调用)
# ---------------------------------------------------------------------------



_spider = Spider()


def init(extend=""):
    return _spider.init(extend)


def getName():
    return _spider.getName()


def homeContent(filter=False):
    return _spider.homeContent(filter)


def homeVideoContent():
    return _spider.homeVideoContent()


def categoryContent(tid, pg, filter=False, extend=None):
    return _spider.categoryContent(tid, pg, filter, extend)


def detailContent(ids):
    return _spider.detailContent(ids)


def searchContent(key, quick=False, pg=1):
    return _spider.searchContent(key, quick, pg)


def playerContent(flag, id, vipFlags=None):
    return _spider.playerContent(flag, id, vipFlags)


def localProxy(param):
    return _spider.localProxy(param)


if __name__ == "__main__":
    # 自检: 跑一遍完整链路
    sp = Spider()
    sp.init("")
    print("[分类]", [c["type_name"] for c in sp.homeContent()["class"]])
    cc = sp.categoryContent(1, 1)
    print("[列表]", [(v["vod_id"], v["vod_name"], v["vod_remarks"])
                  for v in cc["list"][:5]])
    if cc["list"]:
        vid = cc["list"][0]["vod_id"]
        det = sp.detailContent([vid])
        v = det["list"][0]
        print("[详情]", v["vod_name"], "| 线路:", v["vod_play_from"][:60])
        first = v["vod_play_url"].split("#")[0]
        flag, ep = first.split("$", 1)
        pc = sp.playerContent(flag, ep)
        print("[播放]", str(pc.get("url", ""))[:160])
