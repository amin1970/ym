# -*- coding: utf-8 -*-
# 星光影库 (xkykmovie.com) — TVBox / FongMi python spider
# catalog : /explore/ page (data-* attrs)  detail : /movie/<uuid>/
# playback: uc / quark anonymous url -> local proxy (parallel ranges, ~20x)

import json
import re
import time
import threading
import urllib.parse
from concurrent.futures import ThreadPoolExecutor, wait
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import requests
from base.spider import Spider

BASE = 'https://xkykmovie.com'
IMG_BASE = 'https://images.tmdb.org'

UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
      '(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36')
UA_UC = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) '
         'uc-cloud-drive/2.5.20 Chrome/100.0.4896.160 Electron/18.3.5.4-b478491100 Safari/537.36 '
         'Channel/pckk_other_ch')
UA_QK = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) '
         'quark-cloud-drive/2.5.20 Chrome/100.0.4896.160 Electron/18.3.5.4-b478491100 Safari/537.36 '
         'Channel/pckk_other_ch')

UC_API = 'https://pc-api.uc.cn/1/clouddrive'
QK_API = 'https://drive-pc.quark.cn/1/clouddrive'

PAGE = 24
TIMEOUT = 15
EXPAND_BUDGET = 9
LIST_TTL = 20 * 60
PLAY_TTL = 240

VIDEO_RE = re.compile(r'\.(mp4|mkv|ts|mov|flv|avi|wmv|m4v|webm|rmvb|mpg|mpeg|m2ts|iso|tp|f4v)$', re.I)
SHARE_RE = re.compile(
    r'https?://(?:drive\.uc\.cn/s/[0-9a-zA-Z]+|pan\.quark\.cn/s/[0-9a-zA-Z]+)(?:\?[^"\'<>\s]*)?')
UC_RE = re.compile(r'drive\.uc\.cn/s/([0-9a-zA-Z]+)')
QK_RE = re.compile(r'pan\.quark\.cn/s/([0-9a-zA-Z]+)')
PWD_RE = re.compile(r'[?&](?:pwd|password)=([0-9a-zA-Z]{4})')

CATS = [
    ('movie', '🎬 电影', '电影'),
    ('tv', '📺 剧集', '电视剧'),
    ('anime', '🌸 动漫', '动漫'),
    ('show', '🎤 综艺', '综艺'),
    ('doc', '🌍 纪录片', '纪录片'),
]

GENRES = ['动作', '喜剧', '爱情', '科幻', '悬疑', '惊悚', '犯罪', '剧情', '动画', '奇幻',
          '冒险', '战争', '恐怖', '家庭', '历史', '音乐', '纪录片', '真人秀', '古装', '武侠']

AREAS = ['大陆', '香港', '台湾', '美国', '日本', '韩国', '英国', '法国',
         '德国', '意大利', '西班牙', '印度', '泰国', '俄罗斯', '加拿大', '澳大利亚']

AREA_MAP = {
    'CN': '大陆', '中国大陆': '大陆', 'China': '大陆', '中国': '大陆', '华语': '大陆',
    '内地': '大陆', '大陆': '大陆', 'HK': '香港', '香港': '香港', 'TW': '台湾', '台湾': '台湾',
    'US': '美国', '美国': '美国', 'JP': '日本', '日本': '日本', 'KR': '韩国', '韩国': '韩国',
    'GB': '英国', '英国': '英国', 'FR': '法国', '法国': '法国', 'DE': '德国', '德国': '德国',
    'IT': '意大利', '意大利': '意大利', 'ES': '西班牙', '西班牙': '西班牙',
    'IN': '印度', '印度': '印度', 'TH': '泰国', '泰国': '泰国',
    'RU': '俄罗斯', 'SU': '俄罗斯', '俄罗斯': '俄罗斯',
    'CA': '加拿大', '加拿大': '加拿大', 'AU': '澳大利亚', '澳大利亚': '澳大利亚',
}


def _t(value):
    return '' if value is None else str(value).strip()


def _attr(chunk, name):
    m = re.search(r'\s' + name + r'="([^"]*)"', chunk)
    return _unescape(m.group(1)) if m else ''


def _unescape(value):
    s = _t(value)
    if '&' not in s:
        return s
    s = re.sub(r'&#(\d+);', lambda m: chr(int(m.group(1))), s)
    s = re.sub(r'&#x([0-9a-fA-F]+);', lambda m: chr(int(m.group(1), 16)), s)
    for a, b in (('&quot;', '"'), ('&#39;', "'"), ('&apos;', "'"), ('&nbsp;', ' '),
                 ('&lt;', '<'), ('&gt;', '>'), ('&amp;', '&')):
        s = s.replace(a, b)
    return s


def _plain(value):
    s = re.sub(r'<[^>]*>', ' ', _t(value))
    return re.sub(r'\s+', ' ', _unescape(s)).strip()


def _year(value):
    m = re.search(r'(\d{4})', _t(value))
    return int(m.group(1)) if m else 0


def _img(url, size='w342'):
    url = _t(url)
    if not url:
        return ''
    if url.startswith('//'):
        url = 'https:' + url
    if 'image.tmdb.org' in url or 'images.tmdb.org' in url:
        url = re.sub(r'^https?://[^/]+', IMG_BASE, url)
        url = re.sub(r'/t/p/w\d+', '/t/p/' + size, url)
    return url


def _size(value):
    try:
        n = float(value or 0)
    except Exception:
        return ''
    if n <= 0:
        return ''
    if n >= 1024.0 ** 3:
        return '%.1fG' % (n / 1024.0 ** 3)
    if n >= 1024.0 ** 2:
        return '%.0fM' % (n / 1024.0 ** 2)
    return '%.0fK' % (n / 1024.0)


def _ep_label(ep):
    name = re.sub(r'\s+', ' ', re.sub(r'[$#|]', ' ', _t((ep or {}).get('name')))).strip() or '视频'
    size = _size((ep or {}).get('size'))
    if size and not re.search(r'\[\s*[\d.]+\s*[KMG]\s*\]', name, re.I):
        name = '%s [%s]' % (name, size)
    return name


def _area(value):
    value = _t(value)
    if not value:
        return ''
    return AREA_MAP.get(value, '其他')


def _remark(item):
    bits = []
    if item.get('year'):
        bits.append(str(item['year']))
    if item.get('score'):
        bits.append('★%.1f' % item['score'])
    bits.append('网盘' if item.get('savable') else '待补')
    return ' · '.join(bits)


def _parse_catalog(page):
    out = []
    seen = set()
    for chunk in re.findall(r'<article[^>]*class="[^"]*movie-card[^"]*"[\s\S]*?</article>', page):
        rid = _attr(chunk, 'data-resource-id') or _attr(chunk, 'data-id')
        title = _attr(chunk, 'data-title') or _attr(chunk, 'data-resource-title')
        if not rid or not title or rid in seen:
            continue
        seen.add(rid)
        try:
            tags = json.loads(_attr(chunk, 'data-tags') or '[]')
        except Exception:
            tags = []
        if not isinstance(tags, list):
            tags = []
        m = re.search(r'<img[^>]+src="([^"]+)"', chunk)
        try:
            score = float(_attr(chunk, 'data-score') or 0)
        except ValueError:
            score = 0.0
        stamp = _attr(chunk, 'data-created-at')
        created = 0
        try:
            created = int(time.mktime(time.strptime(stamp[:19], '%Y-%m-%dT%H:%M:%S'))) if stamp else 0
        except Exception:
            created = 0
        out.append({
            'id': rid,
            'name': title,
            'cat': _attr(chunk, 'data-category'),
            'area': _area(_attr(chunk, 'data-country')),
            'tags': [x for x in tags if isinstance(x, str) and x],
            'year': _year(_attr(chunk, 'data-year')),
            'score': score,
            'created': created,
            'pic': _unescape(m.group(1)) if m else '',
            'savable': _attr(chunk, 'data-savable') == 'true',
        })
    return out


def _sort(items, by):
    rows = list(items)
    if by == 'score':
        rows.sort(key=lambda x: (-x['score'], -x['year']))
    elif by == 'created':
        rows.sort(key=lambda x: (-x['created'], -x['year']))
    else:
        rows.sort(key=lambda x: (0 if x['savable'] else 1, -x['year'], -x['created'], -x['score']))
    return rows


def _vods(rows):
    return [{
        'vod_id': x['id'],
        'vod_name': x['name'],
        'vod_pic': _img(x['pic']),
        'vod_remarks': _remark(x),
    } for x in rows]


# --------------------------------------------------------------- local proxy
# uc / quark anonymous links are throttled to ~100KB/s per connection. the
# proxy pulls BLOCK sized ranges over PARALLEL sockets and writes them back
# in order, so a single player stream gets roughly 10x the bandwidth.

USE_PROXY = True
BLOCK = 256 << 10
HEAD_BLOCK = 64 << 10
PARALLEL = 24
PROXY_PORT = 18923

_MIME = {'video/x-matroska': 'mkv', 'video/mp4': 'mp4', 'video/mp2t': 'ts',
         'video/quicktime': 'mov', 'video/webm': 'webm', 'video/x-msvideo': 'avi',
         'video/x-flv': 'flv', 'video/x-ms-wmv': 'wmv', 'video/mpeg': 'mpg'}
_EXT_MIME = {'mkv': 'video/x-matroska', 'mp4': 'video/mp4', 'm4v': 'video/mp4',
             'ts': 'video/mp2t', 'mov': 'video/quicktime', 'webm': 'video/webm',
             'avi': 'video/x-msvideo', 'flv': 'video/x-flv', 'wmv': 'video/x-ms-wmv',
             'mpg': 'video/mpeg', 'mpeg': 'video/mpeg', 'rmvb': 'video/mp4'}

_POOL = ThreadPoolExecutor(max_workers=PARALLEL * 2)
_LOCAL = threading.local()
_TOKENS = {}
_TOKEN_SEQ = [0]
_SERVER = None
_SERVER_LOCK = threading.Lock()


def _sess():
    s = getattr(_LOCAL, 'sess', None)
    if s is None:
        s = requests.Session()
        s.trust_env = False
        _LOCAL.sess = s
    return s


def _probe(url, headers):
    h = dict(headers)
    h['Range'] = 'bytes=0-0'
    try:
        r = _sess().get(url, headers=h, timeout=(8, 20), stream=True)
        try:
            total = 0
            m = re.search(r'/(\d+)', r.headers.get('content-range') or '')
            if m:
                total = int(m.group(1))
            elif r.status_code == 200:
                total = int(r.headers.get('content-length') or 0)
            ctype = (r.headers.get('content-type') or '').split(';')[0].strip().lower()
            return total, ctype
        finally:
            r.close()
    except Exception:
        return 0, ''


def _block(url, headers, a, b):
    h = dict(headers)
    h['Range'] = 'bytes=%d-%d' % (a, b)
    r = _sess().get(url, headers=h, timeout=(10, 45), stream=True)
    try:
        if r.status_code not in (200, 206):
            raise IOError(r.status_code)
        buf = bytearray()
        for c in r.iter_content(1 << 17):
            buf.extend(c)
        return bytes(buf)
    finally:
        r.close()


def _block_retry(item, a, b):
    try:
        return _block(item['url'], item['headers'], a, b)
    except Exception:
        fix = item.get('fix')
        if not fix:
            raise
        url, headers = fix() or ('', {})
        if not url:
            raise
        item['url'], item['headers'] = url, headers
        return _block(url, headers, a, b)


class _Proxy(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.0'

    def log_message(self, *args):
        pass

    def do_HEAD(self):
        self._serve(True)

    def do_GET(self):
        self._serve(False)

    def _serve(self, head_only):
        name = (self.path.split('?')[0] or '/').rstrip('/').rsplit('/', 1)[-1]
        item = _TOKENS.get(name.split('.')[0])
        if not item:
            self.send_error(404)
            return
        try:
            self._send(item, name.split('.')[-1], head_only)
        except Exception:
            pass

    def _send(self, item, ext, head_only):
        total = int(item.get('total') or 0)
        ctype = item.get('ctype') or ''
        if not total:
            total, ctype = _probe(item['url'], item['headers'])
            item['total'] = total
            item['ctype'] = ctype or item.get('ctype') or ''
        if not total:
            self.send_error(502)
            return
        start, end, partial = 0, total - 1, False
        m = re.match(r'bytes=(\d*)-(\d*)', self.headers.get('Range') or '')
        if m:
            a, b = m.group(1), m.group(2)
            if a:
                start = int(a)
                end = int(b) if b else total - 1
            elif b:
                start = max(0, total - int(b))
                end = total - 1
            partial = True
            if start >= total:
                self.send_response(416)
                self.send_header('Content-Range', 'bytes */%d' % total)
                self.send_header('Content-Length', '0')
                self.end_headers()
                return
        end = min(end, total - 1)
        self.send_response(206 if partial else 200)
        self.send_header('Content-Type', ctype or _EXT_MIME.get(ext.lower(), 'video/mp4'))
        self.send_header('Accept-Ranges', 'bytes')
        if partial:
            self.send_header('Content-Range', 'bytes %d-%d/%d' % (start, end, total))
        self.send_header('Content-Length', str(end - start + 1))
        self.end_headers()
        if head_only:
            return
        head_end = min(start + HEAD_BLOCK - 1, end)
        try:
            head = self._open(item, start, head_end)
        except Exception:
            fix = item.get('fix')
            url, headers = (fix() if fix else ('', {})) or ('', {})
            if not url:
                raise
            item['url'], item['headers'] = url, headers
            head = self._open(item, start, head_end)
        pos, fut = head_end + 1, {}
        while pos <= end and len(fut) < PARALLEL:
            fut[pos] = _POOL.submit(_block_retry, item, pos, min(pos + BLOCK - 1, end))
            pos += BLOCK
        try:
            for c in head.iter_content(4096):
                self.wfile.write(c)
        finally:
            head.close()
        cur = head_end + 1
        while cur <= end:
            self.wfile.write(fut.pop(cur).result())
            if pos <= end:
                fut[pos] = _POOL.submit(_block_retry, item, pos, min(pos + BLOCK - 1, end))
                pos += BLOCK
            cur += BLOCK

    def _open(self, item, a, b):
        h = dict(item['headers'])
        h['Range'] = 'bytes=%d-%d' % (a, b)
        r = _sess().get(item['url'], headers=h, timeout=(10, 45), stream=True)
        if r.status_code not in (200, 206):
            r.close()
            raise IOError(r.status_code)
        return r


def start_proxy():
    global _SERVER
    with _SERVER_LOCK:
        if _SERVER is not None:
            return 'http://127.0.0.1:%d' % _SERVER.server_address[1]
        for port in range(PROXY_PORT, PROXY_PORT + 16):
            try:
                srv = ThreadingHTTPServer(('127.0.0.1', port), _Proxy)
            except OSError:
                continue
            srv.daemon_threads = True
            threading.Thread(target=srv.serve_forever, kwargs={'poll_interval': 0.3},
                             daemon=True).start()
            _SERVER = srv
            return 'http://127.0.0.1:%d' % port
    return ''


def stop_proxy():
    global _SERVER
    with _SERVER_LOCK:
        if _SERVER is not None:
            try:
                _SERVER.shutdown()
                _SERVER.server_close()
            except Exception:
                pass
            _SERVER = None


def proxy_url(item):
    base = start_proxy()
    if not base:
        return ''
    with _SERVER_LOCK:
        _TOKEN_SEQ[0] += 1
        key = '%x' % ((_TOKEN_SEQ[0] * 2654435761) & 0xffffffff)
        _TOKENS[key] = item
        while len(_TOKENS) > 60:
            _TOKENS.pop(next(iter(_TOKENS)), None)
    return '%s/v/%s.%s' % (base, key, item.get('ext') or 'mp4')


class Spider(Spider):
    def __init__(self):
        self.session = None
        self.uc = None
        self.qk = None
        self._rows = None
        self._rows_at = 0.0
        self._pulling = False
        self._lock = threading.Lock()
        self._home = None
        self._home_at = 0.0
        self._play = {}
        self._tokens = {}

    def init(self, extend=''):
        self.session = self._sess(UA)
        self.uc = self._sess(UA_UC)
        self.qk = self._sess(UA_QK)
        try:
            super().init(extend)
        except Exception:
            pass

    # ---------------------------------------------------------------- http

    @staticmethod
    def _sess(ua):
        s = requests.Session()
        try:
            s.trust_env = False
        except Exception:
            pass
        s.headers.update({'User-Agent': ua, 'Accept-Encoding': 'gzip, deflate'})
        return s

    def _get(self, url, headers=None, timeout=TIMEOUT, sess=None, referer=None):
        h = {'User-Agent': UA, 'Accept-Language': 'zh-CN,zh;q=0.9'}
        if referer:
            h['Referer'] = referer
        if headers:
            h.update(headers)
        s = sess if sess is not None else self.session
        if s is None:
            s = self.session = self._sess(UA)
        try:
            rsp = s.get(url, headers=h, timeout=timeout)
            if rsp is not None and rsp.status_code == 200:
                rsp.encoding = rsp.encoding or 'utf-8'
                return rsp.text or ''
        except Exception:
            pass
        try:
            rsp = requests.get(url, headers=h, timeout=timeout)
            if rsp.status_code == 200:
                return rsp.text or ''
        except Exception:
            pass
        return ''

    def _post_json(self, url, body, headers=None, sess=None):
        h = {'Accept': 'application/json, text/plain, */*',
             'Content-Type': 'application/json;charset=UTF-8'}
        if headers:
            h.update(headers)
        s = sess if sess is not None else self.uc
        try:
            rsp = s.post(url, data=json.dumps(body), headers=h, timeout=TIMEOUT)
            return rsp.json() if rsp is not None else {}
        except Exception:
            return {}

    # ------------------------------------------------------------ catalog

    def _catalog(self):
        now = time.time()
        if self._rows and now - self._rows_at < LIST_TTL:
            return self._rows
        with self._lock:
            if self._pulling:
                return self._rows or []
            self._pulling = True
        try:
            page = self._get(BASE + '/explore/', referer=BASE + '/')
            rows = _parse_catalog(page) if page else []
            if rows:
                self._rows = rows
                self._rows_at = time.time()
        finally:
            self._pulling = False
        return self._rows or []

    @staticmethod
    def _cat_name(tid):
        for key, _name, cat in CATS:
            if key == tid:
                return cat
        return ''

    # -------------------------------------------------------------- share

    def _shares(self, page):
        found, seen = [], set()
        for link in SHARE_RE.findall(page):
            link = _unescape(link).rstrip('\\/')
            if link in seen:
                continue
            seen.add(link)
            kind = 'uc' if UC_RE.search(link) else 'quark'
            found.append((kind, link))
        uc = [x for x in found if x[0] == 'uc'][:3]
        qk = [x for x in found if x[0] == 'quark'][:3]
        return uc + qk

    def _token(self, kind, pwd, passcode):
        key = '%s:%s:%s' % (kind, pwd, passcode)
        hit = self._tokens.get(key)
        if hit and hit[0] > time.time():
            return hit[1]
        api, sess = (UC_API, self.uc) if kind == 'uc' else (QK_API, self.qk)
        ua = UA_UC if kind == 'uc' else UA_QK
        referer = 'https://drive.uc.cn' if kind == 'uc' else 'https://pan.quark.cn'
        data = self._post_json(api + '/share/sharepage/token?__t=%d' % int(time.time() * 1000),
                               {'pwd_id': pwd, 'passcode': passcode},
                               {'User-Agent': ua, 'Referer': referer}, sess)
        stoken = _t((data.get('data') or {}).get('stoken'))
        if stoken:
            self._tokens[key] = (time.time() + 900, stoken)
        return stoken

    def _walk(self, kind, pwd, stoken, fid='0', depth=0, limit=200, seen=None):
        seen = seen if seen is not None else set()
        out = []
        if depth > 2 or fid in seen or len(out) >= limit:
            return out
        seen.add(fid)
        api, sess = (UC_API, self.uc) if kind == 'uc' else (QK_API, self.qk)
        ua = UA_UC if kind == 'uc' else UA_QK
        referer = 'https://drive.uc.cn' if kind == 'uc' else 'https://pan.quark.cn'
        pr = 'UCBrowser' if kind == 'uc' else 'ucpro'
        page = 1
        while len(out) < limit:
            url = ('%s/share/sharepage/detail?pr=%s&fr=pc&pwd_id=%s&stoken=%s&pdir_fid=%s'
                   '&force=0&_page=%d&_size=50&_sort=file_type:asc,file_name:asc'
                   % (api, pr, urllib.parse.quote(pwd), urllib.parse.quote(stoken), fid, page))
            body = self._get(url, {'User-Agent': ua, 'Referer': referer}, sess=sess)
            try:
                items = (json.loads(body).get('data') or {}).get('list') or []
            except Exception:
                items = []
            if not items:
                break
            for it in items:
                if not isinstance(it, dict):
                    continue
                if it.get('dir'):
                    out.extend(self._walk(kind, pwd, stoken, _t(it.get('fid')), depth + 1,
                                          limit - len(out), seen))
                    if len(out) >= limit:
                        return out
                elif it.get('file') and VIDEO_RE.search(_t(it.get('file_name'))):
                    out.append({
                        'name': _t(it.get('file_name')) or '未命名',
                        'fid': _t(it.get('fid')),
                        'token': _t(it.get('share_fid_token')),
                        'size': it.get('size') or 0,
                    })
            if len(items) < 50:
                break
            page += 1
        return out

    def _download(self, kind, pwd, fid, ftoken, stoken=''):
        api, sess = (UC_API, self.uc) if kind == 'uc' else (QK_API, self.qk)
        if kind == 'uc':
            ua, referer = UA_UC, 'https://drive.uc.cn'
            url = UC_API + '/file/download?pr=UCBrowser&fr=pc'
            payload = {'fids': [fid], 'fids_token': [ftoken], 'pwd_id': pwd,
                       'stoken': stoken, 'speedup_session': ''}
        else:
            ua, referer = UA_QK, 'https://pan.quark.cn'
            url = QK_API + '/file/download?pr=pc&fr=pc'
            payload = {'fids': [fid], 'fids_token': [ftoken], 'pwd_id': pwd,
                       'stoken': stoken}
        data = self._post_json(url, payload, {'User-Agent': ua, 'Referer': referer,
                                              'Accept-Encoding': 'identity'}, sess)
        rows = data.get('data') or []
        if isinstance(rows, list) and rows:
            link = _t((rows[0] or {}).get('download_url'))
            if link:
                headers = {'User-Agent': ua, 'Accept-Encoding': 'identity',
                           'Referer': referer + '/'}
                # quark cdn rejects anonymous hits with 412, the session cookies are required
                jar = self.uc if kind == 'uc' else self.qk
                try:
                    ck = '; '.join('%s=%s' % (c.name, c.value) for c in jar.cookies)
                except Exception:
                    ck = ''
                if ck:
                    headers['Cookie'] = ck
                return link, headers
        return '', {}

    # ------------------------------------------------------------ spider

    def getName(self):
        return '✨ 星光影库'

    def isVideoFormat(self, url):
        return bool(VIDEO_RE.search(_t(url)))

    def manualVideoCheck(self):
        return False

    def homeContent(self, filter):
        now = time.time()
        if self._home and now - self._home_at < LIST_TTL:
            return self._home
        classes = [{'type_id': k, 'type_name': n} for k, n, _c in CATS]
        filters = {}
        years = [{'n': str(y), 'v': str(y)} for y in range(time.localtime().tm_year + 1,
                                                           time.localtime().tm_year - 11, -1)]
        for key, _name, _c in CATS:
            filters[key] = [
                {'key': 'class', 'name': '类型', 'init': '',
                 'value': [{'n': '全部', 'v': ''}] + [{'n': g, 'v': g} for g in GENRES]},
                {'key': 'area', 'name': '地区', 'init': '',
                 'value': [{'n': '全部', 'v': ''}] + [{'n': a, 'v': a} for a in AREAS]},
                {'key': 'year', 'name': '年份', 'init': '',
                 'value': [{'n': '全部', 'v': ''}] + years},
                {'key': 'by', 'name': '排序', 'init': '',
                 'value': [{'n': '默认', 'v': ''}, {'n': '最近入库', 'v': 'created'},
                           {'n': '评分', 'v': 'score'}]},
            ]
        result = {'class': classes, 'filters': filters}
        self._home, self._home_at = result, now
        return result

    def homeVideoContent(self):
        rows = self._catalog()
        rows = [x for x in rows if x['cat'] == '电影']
        return {'list': _vods(_sort(rows, '')[:60])}

    def categoryContent(self, tid, pg, filter, extend):
        page = max(1, int(re.sub(r'\D', '', _t(pg)) or 1))
        tid = _t(tid)
        extend = extend if isinstance(extend, dict) else {}
        rows = self._catalog()
        cat = self._cat_name(tid)
        if cat:
            rows = [x for x in rows if x['cat'] == cat]
        genre = _t(extend.get('class'))
        if genre:
            rows = [x for x in rows if genre in x['tags']]
        area = _t(extend.get('area'))
        if area:
            rows = [x for x in rows if x['area'] == area]
        year = _t(extend.get('year'))
        if year:
            rows = [x for x in rows if str(x['year']) == year]
        rows = _sort(rows, _t(extend.get('by')))
        total = len(rows)
        pages = max(1, (total + PAGE - 1) // PAGE)
        page = min(page, pages)
        part = rows[(page - 1) * PAGE: page * PAGE]
        return {'page': page, 'pagecount': pages, 'limit': PAGE,
                'total': total, 'list': _vods(part)}

    def searchContent(self, key, quick, pg='1'):
        page = max(1, int(re.sub(r'\D', '', _t(pg)) or 1))
        word = _t(key).lower()
        if not word:
            return {'page': page, 'pagecount': 1, 'limit': 0, 'total': 0, 'list': []}
        hit, loose = [], []
        for x in self._catalog():
            name = x['name'].lower()
            if word in name:
                hit.append(x)
            elif any(word in t.lower() for t in x['tags']):
                loose.append(x)
        rows = _sort(hit, '') + _sort(loose, '')
        total = len(rows)
        pages = max(1, (total + PAGE - 1) // PAGE)
        page = min(page, pages)
        part = rows[(page - 1) * PAGE: page * PAGE]
        return {'page': page, 'pagecount': pages, 'limit': PAGE,
                'total': total, 'list': _vods(part)}

    def detailContent(self, ids):
        if not isinstance(ids, (list, tuple)):
            ids = [ids]
        out = []
        for vid in ids:
            vid = _t(vid)
            if not vid:
                continue
            out.append(self._detail(vid))
        return {'list': out}

    def _detail(self, vid):
        page = self._get(BASE + '/movie/%s/' % urllib.parse.quote(vid), referer=BASE + '/')
        if not page or vid not in page:
            return {'vod_id': vid, 'vod_name': vid, 'vod_pic': '',
                    'vod_content': '详情页打不开或已下架',
                    'vod_play_from': '提示',
                    'vod_play_url': '没找到这部片，返回换一个结果$none'}
        name = ''
        m = re.search(r'<h1[^>]*>([\s\S]{0,200}?)</h1>', page)
        if m:
            name = _plain(m.group(1))
        if not name:
            m = re.search(r'<title>《?([^》<(]{1,60})》?\s*\((\d{4})\)', page)
            name = _t(m.group(1)) if m else vid
        pic = ''
        m = (re.search(r'property="og:image"\s+content="([^"]+)"', page)
             or re.search(r'content="([^"]+)"\s+property="og:image"', page))
        if m:
            pic = _unescape(m.group(1))
        desc = ''
        m = re.search(r'剧情简介[\s\S]{0,160}?<p[^>]*>([\s\S]{0,1200}?)</p>', page)
        if m:
            desc = _plain(m.group(1))
        if not desc:
            m = re.search(r'<meta name="description" content="([^"]*)"', page)
            if m:
                desc = _unescape(m.group(1))
        m = re.search(r'演职阵容[:：]</strong>([\s\S]{0,400}?)</p>', page)
        if m:
            actors = _plain(m.group(1))
            if actors:
                desc = (desc + '\n' if desc else '') + '主演：' + actors
        if len(desc) > 420:
            desc = desc[:418] + '…'

        vod = {'vod_id': vid, 'vod_name': name, 'vod_pic': _img(pic, 'w500'),
               'vod_content': desc, 'vod_play_from': '提示', 'vod_play_url': ''}
        shares = self._shares(page)
        if not shares:
            vod['vod_play_url'] = '本站标记「待补资源」，还没补上网盘，换一部试试$none'
            return vod

        lines = self._lines(shares)
        if not lines:
            vod['vod_play_url'] = '这条分享里没有可播的视频（多半已失效），返回换一个结果$none'
            return vod
        vod['vod_play_from'] = '$$$'.join(x[0] for x in lines)
        vod['vod_play_url'] = '$$$'.join(x[1] for x in lines)
        return vod

    def _lines(self, shares):
        jobs = {}
        pool = ThreadPoolExecutor(max_workers=max(1, min(4, len(shares))))
        for kind, link in shares:
            m = (UC_RE if kind == 'uc' else QK_RE).search(link)
            if not m:
                continue
            pwd = m.group(1)
            hit = PWD_RE.search(link)
            code = hit.group(1) if hit else ''
            jobs[pool.submit(self._episodes, kind, pwd, code)] = (kind, pwd, link, code)
        done = set()
        try:
            done, _ = wait(list(jobs.keys()), timeout=EXPAND_BUDGET)
        except Exception:
            done = set()
        finally:
            pool.shutdown(wait=False)

        ready = []
        for job, meta in jobs.items():
            eps = []
            if job in done:
                try:
                    eps = job.result() or []
                except Exception:
                    eps = []
            ready.append((meta, eps))

        lines = []
        for index, (meta, eps) in enumerate(sorted(ready, key=lambda x: -len(x[1]))):
            kind, pwd, link, code = meta
            label = 'UC免登' if kind == 'uc' else '夸克免登'
            if not eps:
                lines.append(('%s(待解析)' % label,
                              '打开分享$%s|%s|||%s' % (kind, pwd, code)))
                continue
            cells = []
            for ep in eps[:300]:
                cells.append('%s$%s|%s|%s|%s|%s'
                             % (_ep_label(ep), kind, pwd, ep['fid'], ep['token'], code))
            lines.append(('%s%d集#%d' % (label, len(cells), index + 1), '#'.join(cells)))
        return lines

    def _episodes(self, kind, pwd, passcode):
        stoken = self._token(kind, pwd, passcode)
        if not stoken:
            return []
        return self._walk(kind, pwd, stoken)

    def playerContent(self, flag, id, vipFlags):
        pid = _t(id)
        if pid.count('$') > 0:
            pid = pid.split('$')[-1]
        if pid in ('', 'none'):
            return {'parse': 0, 'url': '', 'header': {'User-Agent': UA}}
        parts = pid.split('|')
        kind = (parts[0] if len(parts) > 0 else '').strip() or 'uc'
        pwd = parts[1] if len(parts) > 1 else ''
        fid = parts[2] if len(parts) > 2 else ''
        ftoken = parts[3] if len(parts) > 3 else ''
        code = parts[4] if len(parts) > 4 else ''
        if not pwd:
            return {'parse': 0, 'url': '', 'header': {'User-Agent': UA}}

        cache_key = '%s|%s|%s|%s' % (kind, pwd, fid, code)
        hit = self._play.get(cache_key)
        if hit and hit[0] > time.time():
            link, headers, total, ctype = hit[1], hit[2], hit[3], hit[4]
        else:
            stoken = self._token(kind, pwd, code)
            if fid:
                link, headers = self._download(kind, pwd, fid, ftoken, stoken)
            else:
                # lazy: not expanded at detail time
                eps = self._walk(kind, pwd, stoken) if stoken else []
                if not eps:
                    return {'parse': 0, 'url': '', 'header': {'User-Agent': UA}}
                link, headers = self._download(kind, pwd, eps[0]['fid'], eps[0]['token'], stoken)
            if not link:
                return {'parse': 0, 'url': '', 'header': {'User-Agent': UA}}
            total, ctype = _probe(link, headers)
            self._play[cache_key] = (time.time() + PLAY_TTL, link, headers, total, ctype)
            if len(self._play) > 120:
                for k in list(self._play.keys())[:60]:
                    self._play.pop(k, None)

        item = {'url': link, 'headers': headers, 'total': total, 'ctype': ctype,
                'ext': _MIME.get(ctype) or 'mp4',
                'fix': lambda: self._relink(kind, pwd, fid, ftoken, code)}
        local = proxy_url(item) if USE_PROXY else ''
        if local:
            return {'parse': 0, 'url': local, 'header': {}}
        return {'parse': 0, 'url': link, 'header': headers}

    def _relink(self, kind, pwd, fid, ftoken, code):
        stoken = self._token(kind, pwd, code)
        if not stoken:
            return '', {}
        if not fid:
            eps = self._walk(kind, pwd, stoken)
            if not eps:
                return '', {}
            fid, ftoken = eps[0]['fid'], eps[0]['token']
        return self._download(kind, pwd, fid, ftoken, stoken)

    def localProxy(self, param):
        return None

    def destroy(self):
        stop_proxy()
        for s in (self.session, self.uc, self.qk):
            try:
                if s is not None:
                    s.close()
            except Exception:
                pass
        self.session = self.uc = self.qk = None
        self._play = {}
        self._tokens = {}
