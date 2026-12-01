# -*- coding: utf-8 -*-
import base64
import json
import re
import sys
from html import unescape as html_unescape
from urllib.parse import urljoin, urlparse, quote, unquote

import requests
from pyquery import PyQuery as pq

sys.path.append('..')
from base.spider import Spider

# 有些殼子（實測 BieCuiLe）把 Python 的 JSON 輸出當 ISO-8859-1 解，中文就變成 ä¸œä°¬ 這種亂碼。
# JSON 的 \uXXXX 轉義是純 ASCII，解碼器怎麼解都還是同一串字元，所以把 dumps 固定成 ensure_ascii=True。
# 這個改動對所有 JSON 消費者都是合法的（轉義與原文等價），不會影響原本正常的殼子。
try:
    _origin_dumps = json.dumps

    def _ascii_safe_dumps(obj, *args, **kwargs):
        kwargs['ensure_ascii'] = True
        return _origin_dumps(obj, *args, **kwargs)

    _ascii_safe_dumps._today_ascii = True
    if not getattr(json.dumps, '_today_ascii', False):
        json.dumps = _ascii_safe_dumps
except Exception:
    pass

SITE = 'https://www.huixin898.com'
ITEM_RE = re.compile(r'/d/(\d+)\.html')
PLAYER_RE = re.compile(r'var\s+player_aaaa\s*=\s*(\{.*?\})\s*</script>', re.S)


class Spider(Spider):

    def init(self, extend=""):
        if isinstance(extend, dict):
            extend = dict(extend)
        elif isinstance(extend, str) and extend.strip():
            try:
                extend = json.loads(extend)
            except Exception:
                extend = {}
        else:
            extend = {}
        if not isinstance(extend, dict):
            extend = {}

        # 兼容 {"http": "http://ip:port"} 與 {"proxies": {...}, "direct_m3u8": true}
        if isinstance(extend.get('proxies'), dict):
            self.proxies = extend['proxies']
        elif any(k in extend for k in ('http', 'https', 'all', 'socks5', 'socks5h')):
            self.proxies = {k: v for k, v in extend.items()
                            if k in ('http', 'https', 'all', 'socks5', 'socks5h')}
        else:
            self.proxies = {}

        # 有的機器本機代理有問題，可 {"direct_m3u8": true} 讓播放器直連
        self.direct_m3u8 = str(extend.get('direct_m3u8', '')).lower() in ('1', 'true', 'yes', 'on')

        self.session = requests.Session()
        adapter = requests.adapters.HTTPAdapter(pool_connections=16, pool_maxsize=32, max_retries=0)
        self.session.mount('http://', adapter)
        self.session.mount('https://', adapter)

        self.host = SITE
        self.headers = {
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36',
            'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8',
            'Accept-Language': 'zh-CN,zh;q=0.9',
            'Referer': f'{self.host}/',
        }

    @staticmethod
    def getpq(html):
        """這台盒子的基類沒有 getpq，自己帶一份。"""
        try:
            return pq(html)
        except Exception:
            return pq(str(html or '').encode('utf-8', 'ignore'))

    def getName(self):
        return '韩剧TV(汇心898) v3'

    def isVideoFormat(self, url):
        path = urlparse(str(url or '')).path.lower()
        return any(path.endswith(ext) for ext in ['.m3u8', '.mp4', '.flv', '.mkv', '.ts'])

    def manualVideoCheck(self):
        return False

    def destroy(self):
        session = getattr(self, 'session', None)
        if session is not None:
            try:
                session.close()
            except Exception:
                pass
        self.session = None
        self.proxies = {}

    # ---------------- 基礎工具 ----------------

    def _get(self, url, **kwargs):
        kwargs.setdefault('headers', self.headers)
        kwargs.setdefault('proxies', self.proxies)
        session = getattr(self, 'session', None)
        if session is not None:
            return session.get(url, **kwargs)
        return requests.get(url, **kwargs)

    @staticmethod
    def e64(text):
        return base64.b64encode(str(text or '').encode('utf-8')).decode('ascii')

    @staticmethod
    def d64(text):
        text = str(text or '').strip().replace(' ', '+')
        if not text:
            return ''
        text += '=' * (-len(text) % 4)
        try:
            return base64.b64decode(text.encode('ascii')).decode('utf-8', 'ignore')
        except Exception:
            return ''

    def _decode_url(self, raw):
        """參數可能被 App 先解一次，也可能沒解，兩種都吃。"""
        raw = str(raw or '').strip()
        if raw.startswith(('http://', 'https://', '//')):
            return raw
        text = self.d64(raw)
        if text.startswith(('http://', 'https://', '//')):
            return text
        return unquote(raw)

    @staticmethod
    def _fix_mojibake(text):
        """站點或殼子把 UTF-8 當 ISO-8859-1 解過一次時，這裡再還原回來。"""
        s = str(text or '')
        if not s or not any(ch in s for ch in 'ÃÂäåæçéè'):
            return s
        try:
            fixed = s.encode('latin-1').decode('utf-8')
        except Exception:
            return s
        if any('\u4e00' <= ch <= '\u9fff' for ch in fixed):
            return fixed
        return s

    @classmethod
    def _clean(cls, text):
        return ' '.join(html_unescape(cls._fix_mojibake(text)).split())

    @staticmethod
    def _js_unescape(text):
        text = str(text or '')
        text = re.sub(r'%u([0-9a-fA-F]{4})', lambda m: chr(int(m.group(1), 16)), text)
        return unquote(text)

    @staticmethod
    def _text(res):
        """不要用 res.text：這臺殼子的 requests 沒有編碼偵測，會按 ISO-8859-1 解成亂碼。"""
        try:
            raw = res.content
        except Exception:
            return str(getattr(res, 'text', '') or '')
        if isinstance(raw, str):
            return raw
        for enc in ('utf-8', 'gb18030'):
            try:
                return raw.decode(enc)
            except Exception:
                continue
        return raw.decode('utf-8', 'ignore')

    @staticmethod
    def _blocked(text):
        """站點的 WAF 會對部分路徑（如 /c/ 篩選頁）回驗證頁。"""
        head = str(text or '')[:3000]
        return ('系统安全验证' in head) or ('System Error' in head) or ('<title>502' in head)

    def _fetch_html(self, url, tries=2):
        """取頁面文字，失敗重試；被 WAF 攔或非 200 回 None。"""
        if not url:
            return None
        for attempt in range(max(1, tries)):
            try:
                res = self._get(url, timeout=15)
            except Exception:
                continue
            if res.status_code != 200:
                continue
            text = self._text(res)
            if self._blocked(text):
                return None
            return text
        return None

    def _items_from_url(self, url, tries=2):
        text = self._fetch_html(url, tries)
        if not text:
            return []
        return self._items(self.getpq(text))

    def _abs(self, path):
        path = str(path or '').strip()
        if not path:
            return self.host
        if path.startswith(('http://', 'https://')):
            return path
        return urljoin(self.host + '/', path)

    # ---------------- 列表解析 ----------------

    def _items(self, doc):
        out = []
        seen = set()
        for li in doc('li').items():
            href = ''
            for a in li('a[href]').items():
                raw = (a.attr('href') or '').strip()
                if ITEM_RE.search(raw):
                    href = raw
                    break
            if not href:
                continue
            vid = ITEM_RE.search(href).group(1)
            if vid in seen:
                continue

            name = self._clean(li('h3 a').eq(0).text()) if len(li('h3 a')) else ''
            if not name:
                name = self._clean(li('a[title]').eq(0).attr('title')) if len(li('a[title]')) else ''
            if not name:
                name = self._clean(li('a[href]').eq(0).attr('title'))
            if not name:
                continue

            pic = ''
            for sel in ('img[data-original]', 'img[data-src]', '[data-background]', 'img[src]'):
                el = li(sel)
                if not len(el):
                    continue
                pic = (el.eq(0).attr('data-original') or el.eq(0).attr('data-src')
                       or el.eq(0).attr('data-background') or el.eq(0).attr('src') or '').strip()
                if pic and 'load.gif' not in pic and 'lazy' not in pic:
                    break
                pic = ''

            remarks = self._clean(li('.item-status').eq(0).text()) if len(li('.item-status')) else ''
            blur = self._clean(li('.item-blurb').eq(0).text()) if len(li('.item-blurb')) else ''

            seen.add(vid)
            out.append({
                'vod_id': f'/d/{vid}.html',
                'vod_name': name,
                'vod_pic': pic,
                'vod_remarks': remarks,
                'vod_content': blur,
            })
        return out

    # ---------------- 主流程 ----------------

    def homeContent(self, filter):
        text = self._fetch_html(self.host, tries=3)
        if not text:
            return {'class': [], 'list': [], 'msg': '首頁加載失敗'}
        doc = self.getpq(text)

        classes = []
        seen = set()
        for a in doc('a[href]').items():
            href = (a.attr('href') or '').strip()
            if not re.match(r'^/(?:ys|label)/[0-9a-zA-Z_]+\.html$', href):
                continue
            name = self._clean(a.attr('title') or a.text())
            if not name or href in seen:
                continue
            seen.add(href)
            classes.append({'type_id': href, 'type_name': name})

        return {'class': classes, 'list': self._items(doc)}

    @staticmethod
    def _pinyin(tid):
        """/ys/<拼音>.html → <拼音>（站點列表頁的正式路徑 /c/<拼音>-----------N.html）。"""
        tid = str(tid or '').strip()
        m = re.match(r'^/ys/([0-9a-zA-Z_]+)\.html$', tid)
        return m.group(1) if m else ''

    def _page_url(self, tid, page):
        tid = str(tid or '').strip() or '/'
        if not tid.startswith('/'):
            tid = '/' + tid
        page = int(page or 1)
        if page <= 1:
            return self._abs(tid)
        base = tid[:-5] if tid.endswith('.html') else tid.rstrip('/')
        return self._abs(f'{base}/page/{page}.html')

    def categoryContent(self, tid, pg, filter, extend):
        tid = str(tid or '').strip()
        page = int(pg or 1)
        pinyin = self._pinyin(tid)

        items = []
        if pinyin:
            # 站點自己的「更多」入口就是 /c/ 篩選頁，只有它真的會翻頁
            cat_url = (self._abs(f'/c/{pinyin}-----------.html') if page <= 1
                       else self._abs(f'/c/{pinyin}-----------{page}.html'))
            items = self._items_from_url(cat_url)
            if not items and page <= 1:
                # 被 WAF 擋時退回 /ys/ 總覽頁（不分頁）
                items = self._items_from_url(self._abs(tid))
                pagecount = 1
            else:
                pagecount = page + 1 if items else page
        else:
            items = self._items_from_url(self._abs(tid))
            pagecount = 1

        return {
            'list': items,
            'page': page,
            'pagecount': pagecount,
            'limit': len(items),
            'total': 999999,
        }

    def searchContent(self, key, quick, pg='1'):
        url = f'{self.host}/index.php/ajax/suggest?mid=1&wd={quote(str(key or ""))}'
        try:
            res = self._get(url, timeout=12)
            data = json.loads(self._text(res))
        except Exception:
            return {'list': [], 'page': 1, 'pagecount': 1}

        items = []
        for it in (data.get('list') or []):
            vid = it.get('id')
            name = self._clean(it.get('name'))
            if not vid or not name:
                continue
            items.append({
                'vod_id': f'/d/{vid}.html',
                'vod_name': name,
                'vod_pic': it.get('pic') or '',
                'vod_remarks': '',
            })
        return {'list': items, 'page': 1, 'pagecount': 1}

    def detailContent(self, ids):
        vod_id = ids[0] if isinstance(ids, (list, tuple)) and ids else ids
        url = self._abs(vod_id)

        res = None
        for attempt in range(2):
            try:
                res = self._get(url, timeout=15)
                break
            except Exception as exc:
                if attempt == 1:
                    return {'list': [], 'msg': f'詳情頁請求失敗: {type(exc).__name__}'}
        if res.status_code != 200:
            return {'list': [], 'msg': f'詳情頁加載失敗({res.status_code})'}

        doc = self.getpq(self._text(res))
        info = doc('.vod-info').eq(0)

        name = self._clean(info('.info h3 a').eq(0).text()) if len(info('.info h3 a')) else ''
        if not name:
            title = self._clean(doc('title').text())
            m = re.search(r'《(.+?)》', title)
            name = m.group(1) if m else title

        pic = ''
        for sel in ('img[data-original]', 'img[data-src]', 'img[src]'):
            el = info('.pic ' + sel) if len(info) else doc('.vod-info .pic ' + sel)
            if not len(el):
                continue
            pic = (el.eq(0).attr('data-original') or el.eq(0).attr('data-src')
                   or el.eq(0).attr('src') or '').strip()
            if pic and 'load.gif' not in pic:
                break
            pic = ''

        meta = {}
        for span in info('.info p.row span').items():
            text = self._clean(span.text())
            if '：' not in text:
                continue
            k, v = text.split('：', 1)
            k = k.strip()
            if k and k not in meta:
                meta[k] = v.strip()

        content = ''
        if len(info('.text')):
            content = self._clean(info('.text').eq(0).text())
            content = re.sub(r'^简介[：:]\s*', '', content)
        if not content and len(info('.info .text')):
            content = self._clean(info('.info .text').eq(0).text())

        # 播放列表：ul#ewave-playlist-N 對應 .ewave-tab[data-target="#ewave-playlist-N"]
        from_names, from_urls = [], []
        for ul in doc('ul[id^="ewave-playlist-"]').items():
            pid = ul.attr('id') or ''
            tab = doc(f'.ewave-tab[data-target="#{pid}"]')
            from_name = self._clean(tab.eq(0).text()) if len(tab) else ''
            from_name = re.sub(r'\s*正序\s*$', '', from_name).strip()

            eps = []
            for a in ul('li a[href]').items():
                href = (a.attr('href') or '').strip()
                if not re.search(r'/p/\d+-\d+-\d+\.html', href):
                    continue
                ep_name = self._clean(a.text()) or f'第{len(eps) + 1}集'
                eps.append(f'{ep_name}${href}')
            if not eps:
                continue
            from_names.append(from_name or f'線路{len(from_names) + 1}')
            from_urls.append('#'.join(eps))

        if not from_names:
            # 兜底：詳情頁上直接出現的播放位址
            eps = []
            for a in doc('a[href*="/p/"]').items():
                href = (a.attr('href') or '').strip()
                if not re.search(r'/p/\d+-\d+-\d+\.html', href):
                    continue
                label = self._clean(a.text()) or f'第{len(eps) + 1}集'
                item = f'{label}${href}'
                if item not in eps:
                    eps.append(item)
            if eps:
                from_names = ['默認線路']
                from_urls = ['#'.join(eps)]

        if not from_names:
            return {'list': [], 'msg': '未找到播放列表'}

        vod = {
            'vod_id': vod_id,
            'vod_name': name,
            'vod_pic': pic,
            'type_name': meta.get('分类', '').replace(' ', ''),
            'vod_year': meta.get('年份', ''),
            'vod_area': meta.get('地区', ''),
            'vod_remarks': meta.get('状态', ''),
            'vod_actor': meta.get('主演', ''),
            'vod_director': meta.get('导演', ''),
            'vod_content': content or name,
            'vod_play_from': '$$$'.join(from_names),
            'vod_play_url': '$$$'.join(from_urls),
        }
        return {'list': [vod]}

    def _player_data(self, html):
        m = PLAYER_RE.search(str(html or ''))
        if not m:
            return {}
        try:
            data = json.loads(m.group(1))
        except Exception:
            return {}
        if not isinstance(data, dict):
            return {}

        enc = str(data.get('encrypt') or '0')
        if enc == '1':
            data['url'] = self._js_unescape(data.get('url'))
        elif enc == '2':
            try:
                raw = base64.b64decode(str(data.get('url') or '')).decode('utf-8', 'ignore')
                data['url'] = self._js_unescape(raw)
            except Exception:
                pass
        return data

    def playerContent(self, flag, id, vipFlags):
        url = str(id or '').strip()
        if not url:
            return {'parse': 0, 'msg': '無效的播放網址'}

        if url.startswith('/p/'):
            page_url = self.host + url
        elif re.search(r'^https?://[^/]+/p/\d+-\d+-\d+\.html', url):
            page_url = url
        elif url.startswith(('http://', 'https://')):
            # 已經是影片位址
            return self._video_result(url, self.host + '/')
        else:
            page_url = self._abs(url)

        headers = dict(self.headers)
        headers['Referer'] = page_url
        try:
            res = self._get(page_url, headers=headers, timeout=15)
        except Exception:
            return {'parse': 1, 'url': page_url, 'header': headers}

        data = self._player_data(self._text(res))
        vurl = self._js_unescape(str(data.get('url') or '').strip())
        if not vurl:
            return {'parse': 1, 'url': page_url, 'header': headers}
        return self._video_result(vurl, page_url, headers)

    def _video_result(self, vurl, referer, headers=None):
        headers = dict(headers or self.headers)
        headers['Referer'] = referer or (self.host + '/')
        low = vurl.lower()
        if self.direct_m3u8:
            return {'parse': 0, 'url': vurl, 'header': headers}
        if '.m3u8' in low or '.m3u' in low:
            # 相對密鑰（URI="enc.key"）必須經本機改寫成絕對位址，否則播放器取不到 key
            return {'parse': 0, 'url': self.proxy(vurl), 'header': headers}
        return {'parse': 0, 'url': vurl, 'header': headers}

    # ---------------- 本機代理 ----------------

    def proxy(self, data, type='m3u8'):
        if not data:
            return data
        try:
            return f'{self.getProxyUrl()}&url={quote(self.e64(str(data)), safe="")}&type={type}'
        except Exception:
            return data

    def localProxy(self, param):
        if not isinstance(param, dict):
            return [404, 'text/plain', b'']
        req_type = str(param.get('type') or '')
        url = self._decode_url(param.get('url'))
        if not url:
            return [404, 'text/plain', b'']
        if req_type == 'm3u8':
            return self.m3Proxy(url)
        return self.tsProxy(url)

    def m3Proxy(self, url):
        url = self._decode_url(url)
        try:
            res = self._get(url, timeout=15)
        except Exception:
            return [502, 'application/vnd.apple.mpegurl', b'']
        if res.status_code != 200:
            return [502, 'application/vnd.apple.mpegurl', b'']

        text = res.content.decode('utf-8', errors='ignore')
        out = []
        for line in text.splitlines():
            s = line.strip()
            if not s:
                out.append(line)
                continue

            if s.startswith('#'):
                def _rewrite(match):
                    target = match.group(1).strip()
                    if not target:
                        return match.group(0)
                    # 已經是絕對位址就保持原樣（分片與密鑰直連 CDN，TV 端更快）
                    return 'URI="%s"' % urljoin(url, target)

                out.append(re.sub(r'URI="([^"]*)"', _rewrite, line))
                continue

            out.append(s if s.startswith(('http://', 'https://')) else urljoin(url, s))

        return [200, 'application/vnd.apple.mpegurl', '\n'.join(out).encode('utf-8')]

    def tsProxy(self, url):
        url = self._decode_url(url)
        try:
            res = self._get(url, timeout=20)
        except Exception:
            return [502, 'video/mp2t', b'']
        if res.status_code != 200:
            status = res.status_code if 400 <= res.status_code < 600 else 502
            return [status, 'video/mp2t', b'']
        return [200, res.headers.get('Content-Type') or 'video/mp2t', res.content]
