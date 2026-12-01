# -*- coding: utf-8 -*-
"""
新新影院 py源 —— 由 dr3(JS) 版转换，适用于 OK影视 / TVBox 系壳子的 Python 源接口
站点：https://www.xinxiangov.com（MacCMS mojia 模板变体，所有页面必须走 /index.php 前缀）
转换要点与原 JS 版保持一致：
- 分类/筛选/详情/播放/搜索 URL 规则不变（播放页下划线分隔 {id}_{sid}_{nid}）
- 播放页 data-play = 3 位随机前缀 + base64(直链)，去前 3 字符解码即得 m3u8
- 详情页并发预取每条线路首集直链（上限 6 条），首集秒播
"""

import base64
import re
import sys
from concurrent.futures import ThreadPoolExecutor

import requests

sys.path.append('..')
from base.spider import Spider

HOST = 'https://www.xinxiangov.com'
BASE = HOST + '/index.php'
UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
      '(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36')
HEADERS = {
    'User-Agent': UA,
    'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8',
    'Accept-Language': 'zh-CN,zh;q=0.9,en;q=0.8',
    'Referer': BASE + '/',
}
PLAY_HEADERS = {'User-Agent': UA, 'Referer': BASE + '/'}
TIMEOUT = 15
PLAY_TIMEOUT = 10
PREFETCH_TIMEOUT = 6

PREFETCH_FIRST = True   # 详情页并发预取各线路首集直链
MAX_PREFETCH = 6        # 并发预取上限

MEDIA_RE = re.compile(r'\.(m3u8|mp4|mkv|flv|ts|webm)(\?|#|$)', re.I)
BARE_MEDIA_RE = re.compile(r'(?:https?:)?//[^\s"\'<>]+?\.(?:m3u8|mp4|flv)(?:\?[^\s"\'<>]*)?', re.I)
NETDISK_RE = re.compile(r'pan\.quark\.cn|pan\.baidu\.com|alipan\.com|aliyundrive\.com|cloud\.189\.cn', re.I)
CF_SIGNS = ['just a moment', 'checking your browser', 'attention required! | cloudflare']

CLASSES = [
    {'type_id': 'dianying', 'type_name': '电影'},
    {'type_id': 'dianshiju', 'type_name': '电视剧'},
    {'type_id': 'zongyi', 'type_name': '综艺'},
    {'type_id': 'dongmna', 'type_name': '动漫'},
    {'type_id': 'jilupian', 'type_name': '纪录片'},
]

AREAS = ['中国', '大陆', '内地', '香港', '台湾', '日本', '韩国', '俄罗斯', '澳大利亚',
         '泰国', '新加坡', '马来西亚', '越南', '印度', '巴基斯坦', '伊朗', '菲律宾', '美国',
         '英国', '德国', '丹麦', '巴西', '西班牙', '加拿大', '法国', '意大利']
YEARS = [str(y) for y in range(2026, 1999, -1)]


def _to_val(arr):
    return [{'n': '全部', 'v': ''}] + [{'n': v, 'v': v} for v in arr]


FILTERS = {
    c['type_id']: [
        {'key': 'area', 'name': '地区', 'value': _to_val(AREAS)},
        {'key': 'year', 'name': '年份', 'value': _to_val(YEARS)},
    ] for c in CLASSES
}


def fix_url(url):
    """站内相对路径统一补 index.php 前缀"""
    if not url:
        return ''
    v = str(url).strip().replace('\\/', '/')
    if re.match(r'^(https?:)?//', v, re.I):
        return 'https:' + v if v.startswith('//') else v
    if v.startswith('/'):
        if v.startswith('/index.php'):
            return HOST + v
        return BASE + v
    return BASE + '/' + v


def strip_tags(s):
    s = re.sub(r'<[^>]+>', ' ', str(s or ''))
    s = s.replace('&nbsp;', ' ').replace('&amp;', '&')
    return re.sub(r'\s+', ' ', s).strip()


def is_media_url(url):
    return bool(MEDIA_RE.search(str(url or '')))


class Spider(Spider):
    def getName(self):
        return '新新影院'

    def init(self, extend=''):
        self.session = requests.Session()
        self.session.headers.update(HEADERS)

    # ═══ 请求 ═══
    def get(self, url, referer=None, timeout=TIMEOUT):
        for _ in range(2):
            try:
                headers = {}
                if referer:
                    headers['Referer'] = referer
                res = self.session.get(url, headers=headers, timeout=timeout)
                if res and res.content:
                    text = res.text
                    if not self._is_cf(text):
                        return text
                    return ''
            except Exception:
                pass
        return ''

    @staticmethod
    def _is_cf(text):
        lower = str(text or '').lower()
        return any(s in lower for s in CF_SIGNS)

    # ═══ 卡片解析（首页/分类/搜索通用） ═══
    def parse_cards(self, html):
        list_ = []
        if not html:
            return list_
        seen = set()
        re_card = re.compile(
            r'<a[^>]*class="[^"]*mo-situ-pics[^"]*"[^>]*href="/xxtv/(\d+)\.html"[^>]*data-original="([^"]+)"[\s\S]*?</a>([\s\S]{0,400}?)(?=<li|<a[^>]*class="[^"]*mo-situ-pics|</ul>)',
            re.I)
        for m in re_card.finditer(html):
            vid = m.group(1)
            if vid in seen:
                continue
            tail = m.group(3) or ''
            name_m = re.search(r'class="[^"]*mo-situ-name[^"]*"[^>]*>([\s\S]*?)</a>', tail, re.I)
            name = strip_tags(name_m.group(1)) if name_m else ''
            if not name:
                continue
            seen.add(vid)
            card = {'vod_id': vid, 'vod_name': name, 'vod_pic': fix_url(m.group(2))}
            rm = re.search(r'class="[^"]*mo-situ-rema[^"]*"[^>]*>([^<]*)', m.group(0), re.I)
            if rm and rm.group(1).strip():
                card['vod_remarks'] = rm.group(1).strip()
            desc = re.search(r'class="[^"]*mo-situ-desc[^"]*"[^>]*>([\s\S]*?)</span>', tail, re.I)
            if desc and desc.group(1).strip():
                card['vod_actor'] = strip_tags(desc.group(1))
            card['style'] = {'type': 'rect', 'ratio': 'vertical'}
            list_.append(card)
        if not list_:
            re2 = re.compile(r'<a[^>]*href="/xxtv/(\d+)\.html"[^>]*data-original="([^"]+)"[^>]*title="([^"]*)"', re.I)
            for m in re2.finditer(html):
                if m.group(1) in seen:
                    continue
                seen.add(m.group(1))
                list_.append({'vod_id': m.group(1), 'vod_name': strip_tags(m.group(3)),
                              'vod_pic': fix_url(m.group(2)),
                              'style': {'type': 'rect', 'ratio': 'vertical'}})
        return list_

    # ═══ URL 构造与分页 ═══
    @staticmethod
    def build_list_url(tid, page, ex):
        alias = str(tid or 'dianying')
        ex = ex or {}
        if ex.get('area'):
            url = BASE + '/xxys/' + alias + '/area/' + requests.utils.quote(str(ex['area'])) + '.html'
        elif ex.get('year'):
            url = BASE + '/xxys/' + alias + '/year/' + requests.utils.quote(str(ex['year'])) + '.html'
        else:
            url = BASE + '/xxyy/' + alias + '.html'
        return url + ('?page=' + str(page) if page > 1 else '')

    @staticmethod
    def build_search_url(kw, page):
        url = BASE + '/xxso.html?wd=' + requests.utils.quote(str(kw))
        return url + ('&page=' + str(page) if page > 1 else '')

    @staticmethod
    def parse_pagecount(html, page):
        if not html:
            return page
        maxp = page
        for m in re.finditer(r'[?&]page=(\d+)', html, re.I):
            maxp = max(maxp, int(m.group(1)))
        t = re.search(r'共\s*(\d+)\s*页', html)
        if t:
            maxp = max(maxp, int(t.group(1)))
        return maxp

    # ═══ 首页 ═══
    def homeContent(self, filter):
        result = {'class': CLASSES, 'filters': FILTERS}
        html = self.get(BASE)
        result['list'] = self.parse_cards(html)[:60]
        return result

    def homeVideoContent(self):
        html = self.get(BASE)
        return {'list': self.parse_cards(html)[:60]}

    # ═══ 分类 ═══
    def categoryContent(self, tid, pg, filter, extend):
        page = max(1, int(pg or 1))
        ex = extend or {}
        cid = str(tid or 'dianying')
        html = self.get(self.build_list_url(cid, page, ex))
        if not html:
            html = self.get(BASE + '/xxyy/' + cid + '.html')
        if not html:
            return {'page': page, 'pagecount': 1, 'limit': 36, 'total': 0, 'list': []}
        list_ = self.parse_cards(html)
        pagecount = self.parse_pagecount(html, page)
        return {'page': page, 'pagecount': pagecount, 'limit': len(list_) or 36,
                'total': len(list_) * pagecount, 'list': list_}

    # ═══ 搜索 ═══
    def searchContent(self, key, quick, pg='1'):
        page = max(1, int(pg or 1))
        kw = str(key or '').strip()
        if not kw:
            return {'page': page, 'pagecount': 1, 'limit': 0, 'total': 0, 'list': []}
        html = self.get(self.build_search_url(kw, page))
        list_ = self.parse_cards(html)
        pagecount = self.parse_pagecount(html, page)
        return {'page': page, 'pagecount': pagecount, 'limit': len(list_) or 10,
                'total': len(list_) * pagecount, 'list': list_}

    # ═══ 详情 ═══
    @staticmethod
    def field_of(box, label):
        m = re.search(r'<span class="mo-text-muted[^"]*">' + label +
                      r'[：:]&nbsp;?</span>([\s\S]*?)(?=<li|$)', box, re.I)
        return strip_tags(m.group(1)).strip() if m else ''

    def parse_play_sources(self, html):
        names = []
        for nm in re.finditer(r'<a[^>]*class="[^"]*mo-movs-btns[^"]*"[^>]*>[\s\S]*?</i>([^<]+)</a>', html, re.I):
            n = strip_tags(nm.group(1))
            if n:
                names.append(n)
        groups = [m.group(1) for m in re.finditer(
            r'<ul class="[^"]*mo-movs-item[^"]*"[^>]*>([\s\S]*?)</ul>', html, re.I)]
        blocks = []
        for i, seg in enumerate(groups):
            eps = []
            for em in re.finditer(r'<a[^>]*href="/play/(\d+)_(\d+)_(\d+)\.html"[^>]*>([\s\S]*?)</a>', seg, re.I):
                pid, sid, nid = em.group(1), em.group(2), int(em.group(3))
                eps.append({'sid': sid, 'nid': nid,
                            'title': strip_tags(em.group(4)) or ('第' + em.group(3) + '集'),
                            'url': BASE + '/play/' + pid + '_' + sid + '_' + em.group(3) + '.html'})
            if not eps:
                continue
            eps.sort(key=lambda e: e['nid'])
            blocks.append({'name': names[i] if i < len(names) else ('线路' + str(i + 1)), 'eps': eps})
        return blocks

    def extract_play_url(self, html):
        """播放页 data-play = 3 位前缀 + base64(直链)，去前 3 字符解码"""
        h = str(html or '')
        url = ''
        m = re.search(r'data-play="([^"]+)"', h, re.I)
        if m:
            raw = m.group(1)
            for cand in (raw[3:], re.sub(r'^[A-Za-z0-9]{3}', '', raw)):
                try:
                    pad = '=' * (-len(cand) % 4)
                    url = base64.b64decode(cand + pad).decode('utf-8', 'ignore')
                    if url:
                        break
                except Exception:
                    url = ''
        if not url:
            bare = BARE_MEDIA_RE.search(h)
            if bare:
                url = bare.group(0)
        return url

    def _prefetch_one(self, args):
        idx, ep_url = args
        try:
            html = self.get(ep_url, BASE + '/', PREFETCH_TIMEOUT)
            if not html:
                return None
            u = self.extract_play_url(html)
            if u and is_media_url(u):
                return (idx, u)
        except Exception:
            pass
        return None

    def detailContent(self, ids):
        raw = str(ids[0] if isinstance(ids, (list, tuple)) else ids or '').strip()
        m = re.search(r'/xxtv/(\d+)(?:\.html)?', raw) or re.match(r'^(\d+)(?:\.html)?$', raw)
        if not m:
            return {'list': []}
        vid = m.group(1)
        source = self.get(BASE + '/xxtv/' + vid + '.html')
        if not source:
            return {'list': []}
        vod = {'vod_id': vid}

        h1 = re.search(r'<h1[^>]*>([\s\S]*?)</h1>', source, re.I)
        if h1:
            a = re.search(r'<a[^>]*>([\s\S]*?)</a>', h1.group(1), re.I)
            vod['vod_name'] = re.sub(r'\s*\d+\.\d+\s*$', '', strip_tags(a.group(1) if a else h1.group(1))).strip()

        pic = (re.search(r'data-original="([^"]+)"', source, re.I)
               or re.search(r'property="og:image"[^>]*content="([^"]+)"', source, re.I)
               or re.search(r'<meta[^>]*itemprop="image"[^>]*content="([^"]+)"', source, re.I))
        if pic:
            vod['vod_pic'] = fix_url(pic.group(1).replace("'", '').replace('"', ''))

        box = re.search(r'<dd class="[^"]*mo-cols-info[^"]*"[\s\S]*?</dd>', source, re.I)
        info = box.group(0) if box else source[:6000]
        actor = self.field_of(info, '主演')
        if actor:
            vod['vod_actor'] = actor
        director = self.field_of(info, '导演')
        if director:
            vod['vod_director'] = director
        area = self.field_of(info, '地区')
        if area:
            vod['vod_area'] = area
        year = self.field_of(info, '年份')
        if year:
            vod['vod_year'] = re.sub(r'\D', '', year)[:4]
        cls = self.field_of(info, '类型') or self.field_of(info, '分类')
        if cls:
            vod['vod_class'] = cls

        md = re.search(r'<meta name="description" content="([^"]*)"', source, re.I)
        if md:
            content = strip_tags(md.group(1))
            content = re.sub(r'^新新影院[^,，]*[,，]?', '', content)
            content = re.sub(r'(免费在线观看|高清在线播放|全集).*$', '', content).strip()
            vod['vod_content'] = content

        blocks = self.parse_play_sources(source)

        # 并发预取各线路首集直链
        prefetched = {}
        if PREFETCH_FIRST and blocks:
            tasks = [(i, b['eps'][0]['url']) for i, b in enumerate(blocks[:MAX_PREFETCH]) if b['eps']]
            if tasks:
                with ThreadPoolExecutor(max_workers=MAX_PREFETCH) as pool:
                    for r in pool.map(self._prefetch_one, tasks):
                        if r:
                            prefetched[r[0]] = r[1]

        from_list, url_list = [], []
        for i, b in enumerate(blocks):
            parts = []
            for j, ep in enumerate(b['eps']):
                u = prefetched.get(i) if j == 0 else None
                parts.append(ep['title'] + '$' + (u or ep['url']))
            if not parts:
                continue
            from_list.append(b['name'])
            url_list.append('#'.join(parts))
        if not from_list:
            from_list = ['默认线路']
            url_list = ['播放$' + BASE + '/xxtv/' + vid + '.html']

        vod['vod_play_from'] = '$$$'.join(from_list)
        vod['vod_play_url'] = '$$$'.join(url_list)
        return {'list': [vod]}

    # ═══ 播放 ═══
    def playerContent(self, flag, id, vipFlags):
        raw = str(id or '').strip()
        if not raw:
            return {'parse': 0, 'jx': 0, 'url': ''}
        play_url = raw[raw.rfind('$') + 1:] if '$' in raw else raw
        play_url = fix_url(play_url)

        if is_media_url(play_url):
            return {'parse': 0, 'jx': 0, 'url': play_url, 'header': PLAY_HEADERS}
        if NETDISK_RE.search(play_url):
            return {'parse': 1, 'jx': 0, 'url': play_url, 'header': PLAY_HEADERS}

        html = self.get(play_url, BASE + '/', PLAY_TIMEOUT)
        if not html:
            return {'parse': 1, 'jx': 0, 'url': play_url, 'header': PLAY_HEADERS}
        u = self.extract_play_url(html)
        if u:
            u = fix_url(u)
            if is_media_url(u):
                return {'parse': 0, 'jx': 0, 'url': u, 'header': PLAY_HEADERS}
            return {'parse': 1, 'jx': 0, 'url': u, 'header': PLAY_HEADERS}
        return {'parse': 1, 'jx': 0, 'url': play_url, 'header': PLAY_HEADERS}

    def isVideoFormat(self, url):
        return is_media_url(url)

    def manualVideoCheck(self):
        return False

    def localProxy(self, param):
        return [200, 'video/MP2T', None, '']
