# -*- coding: utf-8 -*-
"""
戏曲.py —— 戏曲大全（com.dnz.xiqu v1.0）采集源
=====================================================
逆向来源：com.dnz.xiqu 的 LyhApi.kt（jadx 反编译）
上游网关：http://wechat.daoran.tv/   （POST JSON，必须带 md5 头）
图片域名：http://ottphoto.daoran.tv/HD/

接口契约（全部实测可用）：
  1) 分类  API_ROP/recommand/local/sect   {"type":"opera"}
         -> data[{code,name,image,albumTotal}]
  2) 列表  API_ROP/search/album/list      {"sect":[code],"cur":页,"pageSize":n,"crsFlag":1,"free":0}
     搜索  API_ROP/search/album/list      {"keyword":词,"cur":页,"pageSize":n,"crsFlag":1,"free":0}
         -> pb{totalCount, dataList[{code,name,img,imgs,des,sect,totalNum,allTime,...}]}
  3) 剧集  API_ROP/album/res/list         {"albumCode":id,"userId":USER,"cur":1,"pageSize":300}
         -> album{...}, pb.dataList[{code,name,sort,allTime}]
  4) 播放  API_ROP/play/get/playurl       {"nodeCode":"001000","px":2,"resCode":剧集code,"userId":USER}
         -> playUrls{hd,fd,sd,sk}, playres.playurl

公共请求体固定字段：item="07"、project="lyhad"；成功码 code==10000000。

播放说明
--------
返回的是 bestv.com.cn 的 HLS（m3u8），地址内含 auth_key 签名，
**必须每次播放时实时请求**，缓存下来的会失效。实测 m3u8 直连 200、
无需 Referer/UA，故 playerContent 只返回 {"parse":0,"url":...}，
不带 header / format / playUrl，避免 FongMi 系壳误判。

兼容
----
宿主优先用 base.spider.Spider，其次 BaseSpider，都没有则独立可跑。
纯 urllib + json，无第三方依赖，Chaquopy CPython 3.11 / Skulpt 均可运行。
"""

import json
import sys

try:
    import urllib.request as _urlreq
    import urllib.parse as _urlparse
except Exception:  # pragma: no cover
    _urlreq = None
    _urlparse = None


# ------------------------------------------------------------------ 兼容基类
try:
    from base.spider import Spider as _Base          # FongMi / BieCuiLe / MarcoMovie
except Exception:
    try:
        from base.spider import BaseSpider as _Base  # 海阔 / 聚影
    except Exception:
        class _Base(object):
            pass


# ------------------------------------------------------------------ 常量
UP = "http://wechat.daoran.tv/"
MD5_HEADER = "GYWmhK2MfuQtDc9Cj8Fbw9hGoJwQ+f3Wbn0R6KhfUJmoy+8Nz7xP1A=="
USER_ID = "a9b7211d7738da8b7868F7669D39"
ITEM = "07"
PROJECT = "lyhad"
IMG_BASE = "http://ottphoto.daoran.tv/HD/"
OK_CODE = 10000000

PAGE_SIZE = 24          # 列表每页
DEFAULT_TID = "qinq"    # 兜底分类：秦腔
T_HTTP = 12.0           # 单次请求超时（秒）
HOME_TIDS = ["qinq", "jingju", "yuju"]   # 首页推荐取这三个分类

UA_APP = "okhttp/3.9.1"

# 备用网关（原 APK 里的 lyh_api.php，GET 方式，上游同源，仅作兜底）
BACKUP = "https://www.echo4k.net/app/tv/lyh_api.php"


def _s(v, d=""):
    """安全取值转字符串"""
    if v is None:
        return d
    try:
        return str(v)
    except Exception:
        return d


def _i(v, d=0):
    """安全取值转 int"""
    try:
        if v is None or v == "":
            return d
        return int(float(str(v)))
    except Exception:
        return d


def _fmt_dur(sec):
    """秒 -> mm:ss / hh:mm:ss"""
    sec = _i(sec, 0)
    if sec <= 0:
        return ""
    h, m, s = sec // 3600, (sec % 3600) // 60, sec % 60
    if h:
        return "%d:%02d:%02d" % (h, m, s)
    return "%02d:%02d" % (m, s)


def _quote_path(p):
    """图片相对路径逐段 URL 编码（+ 换 %20），保留 / 分隔"""
    if not _urlparse:
        return p
    out = []
    for seg in p.strip("/").split("/"):
        try:
            out.append(_urlparse.quote(seg, safe="").replace("+", "%20"))
        except Exception:
            out.append(seg)
    return "/".join(out)


def _pic(p):
    """图片地址归一化：空串 / 相对路径 / 绝对地址"""
    p = _s(p).strip()
    if not p:
        return ""
    if p.startswith("http://") or p.startswith("https://"):
        return p
    if p.startswith("//"):
        return "http:" + p
    return IMG_BASE + _quote_path(p)


class Spider(_Base):

    def __init__(self):
        self.name = "戏曲大全"
        self.sect_cache = None   # 分类缓存 [(code, name, total)]
        self.title = self.name

    # -------------------------------------------------------------- 元信息
    def getName(self):
        return self.name

    def init(self, extend=""):
        self.extend = _s(extend).strip()

    def isVideoFormat(self, url):
        low = _s(url).lower().split("?", 1)[0]
        return low.endswith((".m3u8", ".mp4", ".flv", ".mkv", ".ts", ".webm", ".mpd"))

    def manualVideoCheck(self):
        return False

    # -------------------------------------------------------------- 网络
    def _post(self, path, extra):
        """调用上游 POST 接口，返回 JsonObject 或 None"""
        if not _urlreq:
            return None
        body = {"item": ITEM, "project": PROJECT}
        try:
            body.update(extra or {})
        except Exception:
            pass
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        heads = {
            "Content-Type": "application/json; charset=utf-8",
            "md5": MD5_HEADER,
            "User-Agent": UA_APP,
        }
        for _ in range(2):
            try:
                req = _urlreq.Request(UP + path, data=data, headers=heads, method="POST")
                with _urlreq.urlopen(req, timeout=T_HTTP) as resp:
                    txt = resp.read().decode("utf-8", "replace")
                obj = json.loads(txt)
                if not isinstance(obj, dict):
                    continue
                if _i(obj.get("code"), -1) == OK_CODE:
                    return obj
            except Exception:
                continue
        return None

    def _get_json(self, url):
        """备用网关 GET，返回 dict 或 None"""
        if not _urlreq:
            return None
        try:
            req = _urlreq.Request(url, headers={"User-Agent": UA_APP})
            with _urlreq.urlopen(req, timeout=T_HTTP) as resp:
                obj = json.loads(resp.read().decode("utf-8", "replace"))
            return obj if isinstance(obj, dict) else None
        except Exception:
            return None

    # -------------------------------------------------------------- 字段映射
    def _album(self, o):
        """上游 album 对象 -> 通用 vod 结构"""
        if not isinstance(o, dict):
            return None
        code = _s(o.get("code")).strip()
        if not code:
            return None
        img = _s(o.get("img")).strip()
        if not img:
            imgs = o.get("imgs")
            if isinstance(imgs, dict):
                img = _s(imgs.get("wh169") or imgs.get("sd") or imgs.get("hd") or imgs.get("wh34")).strip()
        if not img:
            img = _s(o.get("imgsec")).strip()

        total_num = _i(o.get("totalNum"))
        remarks = _s(o.get("subTitle")).strip()
        if not remarks:
            remarks = ("%d集" % total_num) if total_num > 1 else "正片"

        content = _s(o.get("des")).strip()
        artist = _s(o.get("artistName")).strip()
        sect_name = self._sect_name(_s(o.get("sect")).strip())
        pub = _s(o.get("publishTime")).strip()
        extra_line = []
        if artist:
            extra_line.append("主演：%s" % artist)
        if sect_name:
            extra_line.append("剧种：%s" % sect_name)
        if pub:
            extra_line.append("发行：%s" % pub)
        clicks = _i(o.get("clickTimes"))
        if clicks > 0:
            extra_line.append("播放：%s" % clicks)
        if extra_line:
            content = (content + "\n" if content else "") + "\n".join(extra_line)

        return {
            "vod_id": code,
            "vod_name": _s(o.get("name")).strip() or code,
            "vod_pic": _pic(img),
            "vod_actor": artist,
            "vod_director": "",
            "vod_year": pub[:4] if pub else "",
            "vod_area": "",
            "vod_lang": "国语",
            "vod_remarks": remarks,
            "vod_content": content,
        }

    def _sect_name(self, code):
        for c, n, _t in (self.sect_cache or []):
            if c == code:
                return n
        return ""

    # -------------------------------------------------------------- 分类
    def _sects(self):
        """拉取剧种列表，带内存缓存"""
        if self.sect_cache:
            return self.sect_cache
        out = []
        r = self._post("API_ROP/recommand/local/sect", {"type": "opera"})
        data = (r or {}).get("data") or []
        for x in data:
            if not isinstance(x, dict):
                continue
            code = _s(x.get("code")).strip()
            if not code:
                continue
            out.append((code, _s(x.get("name")).strip() or code, _i(x.get("albumTotal"))))
        out.sort(key=lambda t: -t[2])
        self.sect_cache = out
        return out

    def _album_list(self, extra):
        """调列表接口，返回 (total, [vod...])"""
        payload = {"cur": 1, "pageSize": PAGE_SIZE, "crsFlag": 1, "free": 0}
        payload.update(extra)
        r = self._post("API_ROP/search/album/list", payload)
        if not r:
            return 0, []
        pb = r.get("pb") or {}
        total = _i(pb.get("totalCount"))
        rows = pb.get("dataList") or []
        out = []
        for x in rows:
            v = self._album(x)
            if v:
                out.append(v)
        return total, out

    # -------------------------------------------------------------- 首页
    def homeContent(self, filter=False):
        classes = []
        try:
            for code, name, _t in self._sects():
                classes.append({"type_id": code, "type_name": name})
        except Exception:
            classes = [{"type_id": DEFAULT_TID, "type_name": "秦腔"}]
        if not classes:
            classes = [{"type_id": DEFAULT_TID, "type_name": "秦腔"}]

        lst, seen = [], {}
        for tid in HOME_TIDS:
            try:
                _total, items = self._album_list({"sect": [tid]})
            except Exception:
                items = []
            for v in items[:12]:
                if v["vod_id"] not in seen:
                    seen[v["vod_id"]] = 1
                    lst.append(v)
        return {"class": classes, "filters": {}, "list": lst}

    def homeVideoContent(self):
        try:
            return {"list": self.homeContent(False).get("list", [])}
        except Exception:
            return {"list": []}

    # -------------------------------------------------------------- 分类列表
    def categoryContent(self, tid, pg=1, filter=False, extend=None):
        try:
            page = max(1, int(pg))
        except Exception:
            page = 1
        key = _s(tid).strip() or DEFAULT_TID
        total, items = self._album_list({"sect": [key], "cur": page})
        if not items and page > 1:
            # 越界回到第 1 页，避免壳子空页卡住
            page = 1
            total, items = self._album_list({"sect": [key], "cur": 1})
        pagecount = 1
        if total > 0:
            pagecount = (total + PAGE_SIZE - 1) // PAGE_SIZE
        return {
            "page": page,
            "pagecount": pagecount,
            "limit": len(items),
            "total": total or len(items),
            "list": items,
        }

    # -------------------------------------------------------------- 详情
    def detailContent(self, ids):
        raw = ids[0] if isinstance(ids, (list, tuple)) and ids else ids
        code = _s(raw).strip()
        if "$" in code:
            code = code.rsplit("$", 1)[-1].strip()
        if not code:
            return {"list": []}

        r = self._post("API_ROP/album/res/list",
                       {"albumCode": code, "userId": USER_ID, "cur": 1, "pageSize": 300})
        if not r:
            return {"list": []}

        vod = self._album(r.get("album") or {})
        if not vod:
            vod = {"vod_id": code, "vod_name": code, "vod_pic": ""}

        pb = r.get("pb") or {}
        rows = pb.get("dataList") or []
        eps = []
        for x in rows:
            if not isinstance(x, dict):
                continue
            rcode = _s(x.get("code")).strip()
            if not rcode:
                continue
            eps.append((_i(x.get("sort"), 9999), _s(x.get("name")).strip() or rcode,
                        rcode, _i(x.get("allTime"))))
        eps.sort(key=lambda t: t[0])

        if eps:
            parts = []
            for idx, (_so, name, rcode, dur) in enumerate(eps, 1):
                label = name
                # 集名去掉剧名前缀，避免壳子里一长串
                if vod.get("vod_name") and label.startswith(vod["vod_name"]):
                    label = label[len(vod["vod_name"]):].lstrip("-—_ ")
                if not label:
                    label = "第%d集" % idx
                if len(eps) == 1:
                    label = "正片"
                parts.append("%s$%s" % (label, rcode))
            vod["vod_play_from"] = "戏曲"
            vod["vod_play_url"] = "#".join(parts)
            total_sec = sum(t[3] for t in eps)
            # 详情页用集数+时长覆盖列表页的副标题，信息更实用
            vod["vod_remarks"] = ("%d集" % len(eps)) + (
                " / " + _fmt_dur(total_sec) if total_sec else "")
        else:
            # 没剧集也把 album code 交下去，playerContent 会再试一次
            vod["vod_play_from"] = "戏曲"
            vod["vod_play_url"] = "正片$" + code
        return {"list": [vod]}

    # -------------------------------------------------------------- 播放
    def _play_url(self, res_code):
        """剧集 code -> m3u8 直链（实时签名）"""
        r = self._post("API_ROP/play/get/playurl",
                       {"nodeCode": "001000", "px": 2, "resCode": res_code, "userId": USER_ID})
        url = ""
        if r:
            pu = r.get("playUrls")
            if isinstance(pu, dict):
                for k in ("hd", "fd", "sd", "sk"):
                    v = _s(pu.get(k)).strip()
                    if v.startswith("http"):
                        url = v
                        break
            if not url:
                pr = r.get("playres")
                if isinstance(pr, dict):
                    v = _s(pr.get("playurl")).strip()
                    if v.startswith("http"):
                        url = v
        if not url:
            # 兜底：走 APK 自带的 lyh_api.php 网关
            o = self._get_json(BACKUP + "?action=play&res=" + _urlparse.quote(res_code) if _urlparse else "")
            if isinstance(o, dict):
                v = _s(o.get("url")).strip()
                if v.startswith("http"):
                    url = v
        return url

    def playerContent(self, flag, id, vipFlags=None):
        raw = _s(id).strip()
        if "$" in raw:
            raw = raw.rsplit("$", 1)[-1].strip()
        if raw.startswith("//"):
            raw = "http:" + raw
        # 已经是媒体直链（个别老数据会给完整地址）
        if raw.startswith("http") and self.isVideoFormat(raw):
            return {"parse": 0, "url": raw}
        url = self._play_url(raw) if raw else ""
        if not url:
            return {"parse": 0, "url": raw}
        return {"parse": 0, "url": url}

    # -------------------------------------------------------------- 搜索
    def searchContent(self, key, quick=False, pg="1"):
        word = _s(key).strip()
        if not word:
            return {"page": 1, "pagecount": 1, "limit": 0, "total": 0, "list": []}
        try:
            page = max(1, int(pg))
        except Exception:
            page = 1
        payload = {"keyword": word, "cur": page, "pageSize": PAGE_SIZE, "crsFlag": 1, "free": 0}
        if page == 1:
            # 首屏多取一些，壳子只显示一页时也能翻到更多结果
            payload["pageSize"] = 40
        total, items = self._album_list(payload)
        # 上游搜索是模糊匹配，会把剧名不含关键词的杂项排前面；
        # 这里把「名称命中关键词」的结果提到前面，人工排序不动其它字段。
        if len(items) > 1:
            hit = [v for v in items if word in v.get("vod_name", "")]
            miss = [v for v in items if word not in v.get("vod_name", "")]
            items = hit + miss
        pagecount = 1
        if total > 0:
            pagecount = (total + PAGE_SIZE - 1) // PAGE_SIZE
        return {
            "page": page,
            "pagecount": pagecount,
            "limit": len(items),
            "total": total or len(items),
            "list": items,
        }
