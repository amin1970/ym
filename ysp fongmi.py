# coding=utf-8
"""
ysp-fongmi.py — 央视频(CCTV/卫视)直播 · FongMi(影视TV) Python 插件
================================================================
JCE 时移协议取流，bkliveinfo 兜底，滑动窗口清单刷新，全部在插件内完成。
纯 Python 标准库实现，不依赖电脑、不依赖任何外部二进制。

两种用法(同一个文件，可只用一种)：

1) 直播(推荐, 最像看电视)
   live 配置里：
   {
     "name": "央视频直播",
     "api": "./ysp-fongmi.py",
     "url": "ysp://all",
     "ua": "<UA 见文件里的 UA 常量>"
   }
   -> App 调 liveContent(url)，本插件吐出 M3U，每个频道指到插件内嵌的本地 HLS 代理。

2) 点播站点(分类/搜索/播放)
   sites 里：
   { "key": "ysp", "name": "央视频", "type": 3, "api": "./ysp-fongmi.py",
     "searchable": 1, "quickSearch": 1, "ext": {"port": 8899} }

ext 可选参数(都可不填)：
   port           本地代理端口, 默认 8899(被占用自动往后顺延 12 个)
   live           直播列表格式, "m3u"(默认) 或 "txt"
   logo           台标模式: "local"(默认, 走插件多镜像兜底+缓存) /
                  "remote"(播放器直连台标库) / "off"(不要台标)
   logo_prefetch  开机后台预取台标, 默认 true; false 则滑到哪路拉到哪路
   live_mode      分片交付方式: "proxy"(默认) 播放列表给本地代理地址，分片走
                  插件代理(缓存+预取+失败重试+签名自愈)；
                  "redirect" 播放列表直接给央视 CDN 绝对地址
   ts_cache_mb    分片 LRU 缓存上限(MB), 默认 200; 0 = 关闭缓存
   holdback       播放列表尾部保留几片不播, 默认 1
   wait           打开频道时等首帧就绪的秒数, 默认 12
   epg_xml        直播 M3U 的节目单地址, 默认 https://epg.112114.xyz/pp.xml,
                  留空则不写 tvg-url
   epg_ids        覆盖 tvg-id 映射, 如 {"cctv1": "CCTV1"}
   direct         true = 所有请求走 urllib，不借容器的 self.fetch()，排错时用

排错：浏览器打开 http://127.0.0.1:<port>/diag 看每路频道的状态。
"""

import base64
import gzip
import json
import os
import random
import re
import socket
import ssl
import struct
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections import deque

# ===== GLOBAL-IPV4-FIX (来自 ysp-live v9.5 限频修复版) =====
# 现象: 换台/起播时部分频道一直缓冲或报 503/403, 播放器点不动就跳下一个台。
# 根因: 央视 CDN 域名同时有 A/AAAA 记录, urllib/http.client 默认优先 IPv6 出口,
#       而 tlivecloud / hlsliveali / bkhlsliveali 等节点对 IPv6 返回 403;
#       IPv4 直连同 URL 实测 200 且秒开。全局强制 getaddrinfo 只解析 IPv4。
import socket as _sock_ipv4
_orig_getaddrinfo = _sock_ipv4.getaddrinfo


def _ipv4_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
    if family == _sock_ipv4.AF_UNSPEC:
        family = _sock_ipv4.AF_INET
    return _orig_getaddrinfo(host, port, family, type, proto, flags)


_sock_ipv4.getaddrinfo = _ipv4_getaddrinfo

try:
    from base.spider import Spider as _BaseSpider
except Exception:
    _BaseSpider = object


def _log(msg):
    try:
        print('[ysp] %s' % msg, flush=True)
    except Exception:
        pass


# ================================================================ JCE 协议

class W:
    def __init__(self):
        self.b = bytearray()

    def head(self, typ, tag):
        if tag < 15:
            self.b.append(((tag & 0xf) << 4) | (typ & 0xf))
        else:
            self.b.append(0xf0 | (typ & 0xf))
            self.b.append(tag)

    def byte(self, v, tag):
        v = int(v)
        if v == 0:
            self.head(12, tag)
        else:
            self.head(0, tag)
            self.b += struct.pack('>b', v)

    def short(self, v, tag):
        v = int(v)
        if -128 <= v <= 127:
            self.byte(v, tag)
        else:
            self.head(1, tag)
            self.b += struct.pack('>h', v)

    def int(self, v, tag):
        v = int(v)
        if -32768 <= v <= 32767:
            self.short(v, tag)
        else:
            self.head(2, tag)
            self.b += struct.pack('>i', v)

    def long(self, v, tag):
        v = int(v)
        if -2147483648 <= v <= 2147483647:
            self.int(v, tag)
        else:
            self.head(3, tag)
            self.b += struct.pack('>q', v)

    def float(self, v, tag):
        self.head(4, tag)
        self.b += struct.pack('>f', float(v))

    def double(self, v, tag):
        self.head(5, tag)
        self.b += struct.pack('>d', float(v))

    def string(self, s, tag):
        if s is None:
            return
        data = str(s).encode('utf-8')
        if len(data) > 255:
            self.head(7, tag)
            self.b += struct.pack('>i', len(data))
            self.b += data
        else:
            self.head(6, tag)
            self.b.append(len(data))
            self.b += data

    def bytes(self, data, tag):
        data = bytes(data)
        self.head(13, tag)
        self.head(0, 0)
        self.int(len(data), 0)
        self.b += data

    def struct(self, fn, tag):
        self.head(10, tag)
        fn(self)
        self.head(11, 0)

    def list(self, items, tag, wf=None):
        # 头部 + 数量 + 逐成员(wf 为 None 时只写空列表)。
        self.head(9, tag)
        self.int(len(items), 0)
        if wf is not None:
            for it in items:
                wf(self, it)

    def out(self):
        return bytes(self.b)


class R:
    def __init__(self, data):
        self.d = memoryview(data)
        self.p = 0

    def rem(self):
        return len(self.d) - self.p

    def get(self, n):
        if self.p + n > len(self.d):
            raise EOFError
        b = self.d[self.p:self.p + n].tobytes()
        self.p += n
        return b

    def u8(self):
        return self.get(1)[0]

    def head(self):
        b = self.u8()
        typ = b & 0xf
        tag = (b & 0xf0) >> 4
        if tag == 15:
            tag = self.u8()
        return typ, tag

    def value(self, typ):
        if typ == 0:
            return struct.unpack('>b', self.get(1))[0]
        if typ == 1:
            return struct.unpack('>h', self.get(2))[0]
        if typ == 2:
            return struct.unpack('>i', self.get(4))[0]
        if typ == 3:
            return struct.unpack('>q', self.get(8))[0]
        if typ == 4:
            return struct.unpack('>f', self.get(4))[0]
        if typ == 5:
            return struct.unpack('>d', self.get(8))[0]
        if typ == 6:
            n = self.u8()
            return self.get(n).decode('utf-8', 'replace')
        if typ == 7:
            n = struct.unpack('>i', self.get(4))[0]
            return self.get(n).decode('utf-8', 'replace')
        if typ == 8:
            n = self._int()
            return {self._fv(): self._fv() for _ in range(n)}
        if typ == 9:
            n = self._int()
            return [self._fv() for _ in range(n)]
        if typ == 10:
            return self.struct()
        if typ == 11:
            return None
        if typ == 12:
            return 0
        if typ == 13:
            self.head()
            n = self._int()
            return self.get(n)
        raise ValueError('type %d' % typ)

    def _fv(self):
        t, _ = self.head()
        return self.value(t)

    def _int(self):
        t, _ = self.head()
        return int(self.value(t))

    def struct(self):
        m = {}
        while self.rem() > 0:
            t, tag = self.head()
            if t == 11:
                break
            m[tag] = self.value(t)
        return m


# JCE 身份/版本口径对齐 ysp-live-v11.4：旧 3.2.7/10070 已被服务端拒绝，
# 表现为 jce_timeshift_url 返回 "bad response"，插件又只在 DeadHostError 时
# 才切 bkliveinfo，导致整路卡死。下面常量与 v11.4 逐项一致。
VER_NAME, VER_CODE = '3.5.8.23890', '23890'
QMF_CLIENT_VER = 302070
APP_ID, QMF_APP_ID, QMF_PLATFORM, BIZ_ID = '1200013', 10012, 1, 0
CHAN_ID = '50001'
JCE_COOLDOWN_SEC = 10.25
JCE_LIVE_PAST_SEC = 120
JCE_LIVE_FUTURE_SEC = 900
_JCE_STATE_PATH = os.path.join(tempfile.gettempdir(), 'ysp_fongmi_jce_state.json')


def _jce_identity():
    """与 v11.4 同格式的 guid/tag20/tag29，并尽量持久化，避免重启就换身份。"""
    uuid4_re = re.compile(
        r'^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$', re.I)

    def hex_ok(v, n):
        return isinstance(v, str) and len(v) == n and all(c in '0123456789abcdef' for c in v.lower())

    want = {}
    try:
        with open(_JCE_STATE_PATH, 'r', encoding='utf-8') as fp:
            want = json.load(fp)
    except Exception:
        want = {}
    if not (hex_ok(want.get('guid'), 32)
            and isinstance(want.get('tag20'), str) and uuid4_re.match(want['tag20'])
            and hex_ok(want.get('tag29'), 36)):
        want = {
            'guid': uuid.uuid4().hex.lower(),
            'tag20': str(uuid.uuid4()).upper(),
            'tag29': uuid.uuid4().hex.lower() + ''.join(random.choice('0123456789abcdef') for _ in range(4)),
        }
        try:
            tmp = _JCE_STATE_PATH + '.tmp'
            with open(tmp, 'w', encoding='utf-8') as fp:
                json.dump(want, fp, sort_keys=True)
            os.replace(tmp, _JCE_STATE_PATH)
        except Exception:
            pass
    return want


_JCE_ID = _jce_identity()
GUID = _JCE_ID['guid']

UA = 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36'


def _qua(w):
    # 与 ysp-live-v11.4 的 _qua 逐字段一致（旧 Pixel 6 / 12 / 1080 口径已被拒绝）
    w.string(VER_NAME, 0)
    w.string(VER_CODE, 1)
    w.int(1125, 2)
    w.int(2436, 3)
    w.int(5, 4)
    w.string('sysver=ios27.2&device=iPhone&modify_time=&lang=zh_CN', 5)
    w.int(1, 6)
    w.int(0, 7)
    w.int(0, 8)
    w.string(CHAN_ID, 9)
    for i in range(10, 15):
        w.string('', i)
    w.struct(lambda ww: (ww.int(0, 0), ww.byte(0, 1), ww.string('', 2)), 15)
    w.string(_JCE_ID['tag20'], 16)
    w.string('', 17)
    w.string('', 18)
    w.string(_JCE_ID['tag20'], 20)
    w.string('Unknown iPhone', 21)
    w.int(1, 22)
    w.int(0, 23)
    w.int(1, 24)
    w.int(0, 25)
    w.int(0, 26)
    w.string('', 27)
    w.string('', 28)
    w.string(_JCE_ID['tag29'], 29)


def _head(w, cmd, reqid):
    w.int(reqid, 0)
    w.int(cmd, 1)
    w.struct(lambda ww: _qua(ww), 2)
    w.string(APP_ID, 3)
    w.string(_JCE_ID['guid'], 4)
    w.int(0, 8)
    w.int(0, 9)
    w.int(0, 10)
    w.struct(lambda ww: ww.int(1, 0), 12)


def _wrap(cmd, body, reqid):
    w = W()
    w.struct(lambda ww: _head(ww, cmd, reqid), 0)
    w.bytes(body, 1)
    w.struct(lambda ww: ww.int(0, 0), 2)
    reqcmd = w.out()
    inner = bytearray([38]) + struct.pack('<i', len(reqcmd) + 17) + bytes([1]) + b'\x00' * 10 + reqcmd + bytes([40])
    comp = gzip.compress(bytes(inner))
    out = bytearray([19]) + struct.pack('>i', 0) + struct.pack('>H', 2) + struct.pack('>H', 65281)
    out += struct.pack('>H', cmd) + struct.pack('>H', 0) + struct.pack('>q', reqid)
    out += struct.pack('>i', 531) + struct.pack('>i', QMF_APP_ID) + struct.pack('>q', BIZ_ID)
    g = _JCE_ID['guid'].encode('ascii')[:32]
    out += g + b'\x00' * (32 - len(g))
    out += struct.pack('>b', QMF_PLATFORM) + struct.pack('>i', QMF_CLIENT_VER) + b'\x00' * 6
    out += bytes([0]) + struct.pack('>H', 0) + struct.pack('>H', 0)
    out += struct.pack('>i', len(inner)) + comp + bytes([3])
    struct.pack_into('>i', out, 1, len(out))
    return bytes(out)


def _unwrap(data):
    """解 JCE 响应。全路径 try/except：协议格式变更或数据畸形时返回 None，
    不把异常抛到刷新线程外面。对齐 v11.4 的长度/尾字节校验。"""
    try:
        if data[:1] != b'\x13' or data[-1:] != b'\x03' or len(data) < 90:
            return None
        if struct.unpack('>i', data[1:5])[0] != len(data):
            return None
        flags = struct.unpack('>i', data[21:25])[0]
        payload = data[89:-1]
        if flags & 2:
            payload = gzip.decompress(payload)
        if payload[:1] != b'&' or payload[-1:] != b'(':
            return None
        rc = R(payload[16:-1]).struct()
        return rc.get(1) or b''
    except Exception:
        return None


# v11.4 用 10.25s 冷却 + 0.75s 最小间隔保护 JCE 签名通道；插件每 2s 刷一次，
# 不加坡会被服务端 35005 限流，表现就是整路不出片。
_JCE_GATE = threading.Condition()
_jce_busy = False
_jce_last_req = 0.0
_jce_last_ok = 0.0


def _jce_acquire():
    global _jce_busy, _jce_last_req
    with _JCE_GATE:
        while True:
            now = time.monotonic()
            wait = max(0.0, JCE_COOLDOWN_SEC - (now - _jce_last_ok),
                       0.75 - (now - _jce_last_req))
            if not _jce_busy and wait <= 0.0:
                _jce_busy = True
                return
            _JCE_GATE.wait(min(0.2, wait) if wait > 0 else 0.2)


def _jce_release(ok=True):
    global _jce_busy, _jce_last_req, _jce_last_ok
    with _JCE_GATE:
        now = time.monotonic()
        _jce_busy = False
        _jce_last_req = now
        if ok:
            _jce_last_ok = now
        _JCE_GATE.notify_all()


def _jce_playlist_headers():
    return {
        'User-Agent': 'qqlive',
        'UID': _JCE_ID['guid'],
        'Accept': 'application/vnd.apple.mpegurl,application/x-mpegURL,*/*',
    }


# v11.4: tlivecloud 主域名限速，但 bktlivecloud 同签名镜像可用；先原地址再镜像。
_JCE_PRIMARY_CDN_RE = re.compile(
    r'^(https?://)tlivecloud-playback-cdn(\.ysp\.cctv\.cn(?=[/?#]|$))', re.I)


def _jce_playback_candidates(url):
    if not url:
        return []
    if not _JCE_PRIMARY_CDN_RE.match(url):
        return [url]
    bk = _JCE_PRIMARY_CDN_RE.sub(r'\1bktlivecloud-playback-cdn\2', url, count=1)
    return [url, bk]


class DeadHostError(RuntimeError):
    pass


def is_rate_limit_error(message):
    """央视云接口频控识别 (来自 ysp-live v9.5 限频修复版)。
    '您的操作过于频繁' / HTTP 429 / iretcode 限流等属暂时性错误, 不是设备故障,
    应短退避快速重试 + 走备用通道, 不要用递增长冷却把频道锁死。"""
    s = str(message)
    low = s.lower()
    needles = ('操作过于频繁', '操作频繁', '请求过于频繁', '请求频繁', '访问过于频繁',
               'too many requests', 'rate limit', 'rate limited', 'too frequent',
               'http 429', 'status=429', 'iretcode=429', '35005', '限流', '频率限制')
    return any(n.lower() in low for n in needles)


def jce_timeshift_url(pid, sid, start, end, stream='fhd'):
    w = W()
    w.string(pid, 0)
    w.string(sid, 1)
    w.long(start, 2)
    w.long(end, 3)
    w.string(stream, 4)
    body = w.out()
    CMD = 25312
    reqid = int(time.time() * 1000) & 0x7fffffff
    packet = _wrap(CMD, body, reqid)
    # v11.4: 35005 是暂时性频控，冷却后原包重发一次，失败再交给 bkliveinfo。
    for attempt in range(2):
        _jce_acquire()
        ok = False
        rate_limited = False
        try:
            st, raw, _ = _http('POST', 'https://jacc.ysp.cctv.cn',
                               {'Content-Type': 'application/octet-stream'}, packet, JCE_TIMEOUT)
            if st < 200 or st >= 300:
                raise RuntimeError('jce HTTP %d' % st)
            resp_body = _unwrap(raw)
            if not resp_body:
                raise RuntimeError('bad response')
            m = R(resp_body).struct()
            err = m.get(0, 0)
            if err == 35005 and attempt == 0:
                rate_limited = True
            else:
                if err != 0:
                    raise RuntimeError(m.get(1, 'errCode=%s' % err))
                url = m.get(2, '')
                if not url:
                    raise RuntimeError('empty m3u8')
                ok = True
                if 'liverecord.video.cloud.cctv.com' in url:
                    raise DeadHostError('dead/throttled cdn host')
                # tlivecloud 不再直接判死：v11.4 会先试 bktlivecloud 镜像。
                return url
        finally:
            _jce_release(ok)
        if rate_limited:
            time.sleep(JCE_COOLDOWN_SEC)
            continue
        break
    raise RuntimeError('JCE 35005 频控，交给 bkliveinfo 兜底')


# ================================================================ cKey + bkliveinfo

_CK_PLATFORM = 4330403
_CK_APPVER = 'V8.22.1035.3031'
_CK_TEA = bytes.fromhex('59b2f7cf725ef43c34fdd7c123411ed3')
_CK_GTEA = bytes.fromhex('110DBEC10C23E7D2E56A1CAD6914EF1B')
_CK_XOR = bytes([0x84, 0x2e, 0xed, 0x08, 0xf0, 0x66, 0xe6, 0xea, 0x48, 0xb4, 0xca, 0xa9, 0x91, 0xed, 0x6f, 0xf3])
_CK_GXOR = bytes([0xb3, 0xc9, 0x53, 0xa0, 0x69, 0x13, 0xad, 0x4d])


def _u32(v):
    return v & 0xFFFFFFFF


def _tea_blk(blk, key):
    y, z = struct.unpack('>2I', blk)
    k = struct.unpack('>4I', key)
    s = 0
    for _ in range(16):
        s = _u32(s + 0x9e3779b9)
        y = _u32(y + _u32(_u32(_u32(z << 4) + k[0]) ^ _u32(z + s) ^ _u32((z >> 5) + k[1])))
        z = _u32(z + _u32(_u32(_u32(y << 4) + k[2]) ^ _u32(y + s) ^ _u32((y >> 5) + k[3])))
    return struct.pack('>2I', y, z)


def _cksum(buf):
    v = 0
    for b in buf:
        v = (0x83 * v + b) & 0x7fffffff
    return v


def _tea_pkt(data, key):
    pad = (8 - ((len(data) + 10) % 8)) % 8
    plain = bytes([(os.urandom(1)[0] & 0xf8) | pad]) + os.urandom(pad) + os.urandom(2) + data + bytes(7)
    out, pp, pc = b'', bytes(8), bytes(8)
    for off in range(0, len(plain), 8):
        mixed = bytes(a ^ b for a, b in zip(plain[off:off + 8], pc))
        enc = _tea_blk(mixed, key)
        cipher = bytes(a ^ b for a, b in zip(enc, pp))
        out += cipher
        pp, pc = mixed, cipher
    return out


def _lp(s):
    d = s.encode() if isinstance(s, str) else s
    return struct.pack('>H', len(d)) + d


def _ck_guard(ts, guid):
    def tail(v):
        t = str(v)
        return t[-5:] if len(t) >= 5 else ''

    body = struct.pack('>I', ts) + _lp(tail(guid)) + _lp(tail('null')) + _lp(tail('null')) + _lp('-1')
    plain = _lp(body)
    enc = _tea_pkt(plain, _CK_GTEA) + struct.pack('>I', _cksum(plain))
    enc = bytes(a ^ _CK_GXOR[i & 7] for i, a in enumerate(enc))
    return enc.hex().upper()


def _ckey(channel_id):
    ts = int(time.time())
    guid = os.urandom(16).hex()
    guard = _ck_guard(ts, guid)
    uid = os.urandom(4).hex().upper()
    body = (bytes.fromhex('0000004200000004000004d2') + struct.pack('>I', _CK_PLATFORM)
            + struct.pack('>I', 0) + struct.pack('>I', ts) + _lp('dcgh')
            + _lp('_zj1A5Gh6QYcxWjIUGos2w==') + _lp(_CK_APPVER) + _lp(str(channel_id))
            + _lp(guid) + struct.pack('>I', 1) + struct.pack('>I', 1) + _lp(uid) + _lp('nil')
            + _lp('57eab0c4-2c58-44c6-8ae9-dd2757525dc5') + _lp('nil') + _lp('v0.1.000')
            + _lp('com.cctv.yangshipin.app.iphone') + _lp(str(_CK_PLATFORM))
            + _lp('ex_json_bus') + _lp('ex_json_vs') + _lp(guard))
    pkt = bytearray(struct.pack('>H', len(body)) + body)
    pkt[18:22] = struct.pack('>I', _cksum(bytes(pkt)))
    pkt = bytes(pkt)
    enc = _tea_pkt(pkt, _CK_TEA) + struct.pack('>I', _cksum(pkt))
    enc = bytes(a ^ _CK_XOR[i & 15] for i, a in enumerate(enc))
    b64 = _b64url(enc)
    return {'cKey': '--01' + b64, 'guid': guid, 'ts': ts,
            'flowId': '%s_%d' % (uuid.uuid4().hex.upper(), _CK_PLATFORM)}


def _b64url(raw):
    return base64.b64encode(raw).decode().replace('+', '_').replace('/', '-').rstrip('=')


_BK_H264 = _b64url(b'H(30:1080,60:1080|30:1080,60:1080)')


def bk_playurls(channel_id, live_pid, defn='fhd'):
    t = _ckey(channel_id)
    q = urllib.parse.urlencode({
        'atime': '120', 'livepid': live_pid, 'cnlid': channel_id,
        'appVer': _CK_APPVER, 'app_version': '300090', 'caplv': '1', 'cmd': '2',
        'defn': defn, 'device': 'iPhone', 'encryptVer': '4.2', 'getpreviewinfo': '0',
        'hevclv': '0', 'lang': 'zh-Hans_CN', 'livequeue': '0', 'logintype': '1',
        'nettype': '1', 'newnettype': '1', 'newplatform': str(_CK_PLATFORM),
        'platform': str(_CK_PLATFORM), 'sdtfrom': 'v3021', 'spacode': '23',
        'spaudio': '1', 'spdemuxer': '6', 'spdrm': '2', 'spdynamicrange': '1',
        'spflv': '1', 'spflvaudio': '1', 'sphdrfps': '60', 'sphttps': '1',
        'spvcode': _BK_H264, 'spvideo': '4', 'stream': '1', 'system': '1',
        'sysver': 'ios18.2.1', 'uhd_flag': '0', 'cKey': t['cKey'], 'guid': t['guid'],
        'fntick': str(t['ts']), 'flowid': t['flowId'], 'playbacktime': '0',
    })
    st, body, _ = _http('GET', 'https://bkliveinfo.ysp.cctv.cn/?' + q,
                        {'User-Agent': 'qqlive', 'Accept': 'application/json'}, None, BK_HTTP_TIMEOUT)
    if st < 200 or st >= 300:
        raise RuntimeError('bk HTTP %d' % st)
    p = json.loads(body.decode('utf-8', 'replace'))
    if int(p.get('iretcode', -1)) != 0:
        raise RuntimeError('iretcode=%s %s' % (p.get('iretcode'), p.get('errinfo', '')))
    urls = []
    if p.get('playurl'):
        urls.append(p['playurl'])
    bu = p.get('backurl_list') or p.get('backurlList') or p.get('backurl')
    if isinstance(bu, list):
        for it in bu:
            urls.append(it if isinstance(it, str) else (it.get('url') or it.get('playurl') or ''))
    elif isinstance(bu, str):
        urls += [x for x in re.split(r'[;,]', bu) if x.strip()]
    urls = [u for u in dict.fromkeys(urls) if u and '.cctv.' in u]
    if not urls:
        raise RuntimeError('no playurl')
    urls.sort(key=lambda u: (0 if 'bklive-' in u else 1, u))
    return urls


# ================================================================ 频道表

CHANNELS = [
    ('cctv1', 'CCTV-1', '2024078201', '600001859', 'fhd'),
    ('cctv2', 'CCTV-2', '2024075401', '600001800', 'fhd'),
    ('cctv3', 'CCTV-3', '2024068501', '600001801', 'fhd'),
    ('cctv4', 'CCTV-4', '2029797101', '600001814', 'fhd'),
    ('cctv5', 'CCTV-5', '2024078401', '600001818', 'fhd'),
    ('cctv5p', 'CCTV-5+', '2024078001', '600001817', 'fhd'),
    ('cctv6', 'CCTV-6', '2013693901', '600108442', 'fhd'),
    ('cctv7', 'CCTV-7', '2024072001', '600004092', 'fhd'),
    ('cctv8', 'CCTV-8', '2029793001', '600001803', 'fhd'),
    ('cctv9', 'CCTV-9', '2024078601', '600004078', 'fhd'),
    ('cctv10', 'CCTV-10', '2024078701', '600001805', 'fhd'),
    ('cctv11', 'CCTV-11', '2027248701', '600001806', 'fhd'),
    ('cctv12', 'CCTV-12', '2027248801', '600001807', 'fhd'),
    ('cctv13', 'CCTV-13', '2029797201', '600001811', 'fhd'),
    ('cctv14', 'CCTV-14', '2027248901', '600001809', 'fhd'),
    ('cctv15', 'CCTV-15', '2027249001', '600001815', 'fhd'),
    ('cctv16', 'CCTV-16', '2027249101', '600098637', 'fhd'),
    ('cctv164k', 'CCTV-16 4K', '2027249301', '600099502', 'fhd'),
    ('cctv17', 'CCTV-17', '2027249401', '600001810', 'fhd'),
    ('cctv4k', 'CCTV-4K', '2029810301', '600002264', 'fhd'),
    ('cctv8k', 'CCTV-8K', '2026774101', '600156816', 'fhd'),
    ('cgtn', 'CGTN', '2024181701', '600014550', 'fhd'),
    ('cgtnfr', 'CGTN法语', '2024181801', '600084704', 'fhd'),
    ('cgtnru', 'CGTN俄语', '2024181901', '600084758', 'fhd'),
    ('cgtnar', 'CGTN阿拉伯语', '2024182001', '600084782', 'fhd'),
    ('cgtnes', 'CGTN西班牙语', '2024182101', '600084744', 'fhd'),
    ('cgtndoc', 'CGTN 纪录', '2024182301', '600084781', 'fhd'),
    ('cctvfyjc', 'CCTV 风云剧场', '2025637103', '600099658', 'shd'),
    ('cctvdyjc', 'CCTV 第一剧场', '2026874203', '600099655', 'shd'),
    ('cctvhjjc', 'CCTV 怀旧剧场', '2026874303', '600099620', 'shd'),
    ('bjws', '北京卫视', '2024052703', '600002309', 'fhd'),
    ('jsws', '江苏卫视', '2024171103', '600002521', 'fhd'),
    ('dfws', '东方卫视', '2024054503', '600002483', 'fhd'),
    ('zjws', '浙江卫视', '2024054703', '600002520', 'fhd'),
    ('hnws', '湖南卫视', '2024054803', '600002475', 'fhd'),
    ('hbws', '湖北卫视', '2024171203', '600002508', 'fhd'),
    ('gdws', '广东卫视', '2024060903', '600002485', 'fhd'),
    ('gxws', '广西卫视', '2024060703', '600002509', 'fhd'),
    ('hljws', '黑龙江卫视', '2029797003', '600002498', 'fhd'),
    ('hainanws', '海南卫视', '2024055603', '600002506', 'fhd'),
    ('cqws', '重庆卫视', '2024061103', '600002531', 'fhd'),
    ('szws', '深圳卫视', '2024061303', '600002481', 'fhd'),
    ('scws', '四川卫视', '2024061403', '600002516', 'fhd'),
    ('henanws', '河南卫视', '2029797303', '600002525', 'fhd'),
    ('dnws', '东南卫视', '2024061503', '600002484', 'fhd'),
    ('gzws', '贵州卫视', '2024061603', '600002490', 'fhd'),
    ('jxws', '江西卫视', '2024061703', '600002503', 'fhd'),
    ('lnws', '辽宁卫视', '2024171303', '600002505', 'fhd'),
    ('ahws', '安徽卫视', '2024171403', '600002532', 'fhd'),
    ('hebws', '河北卫视', '2024171503', '600002493', 'fhd'),
    ('sdws', '山东卫视', '2029787903', '600002513', 'fhd'),
    ('tjws', '天津卫视', '2019927003', '600152137', 'fhd'),
    ('jlws', '吉林卫视', '2025561503', '600190405', 'fhd'),
    ('saxws', '陕西卫视', '2029795103', '600190400', 'fhd'),
    ('nxws', '宁夏卫视', '2025608503', '600190737', 'fhd'),
    ('nmgws', '内蒙古卫视', '2025561203', '600190401', 'fhd'),
    ('ynws', '云南卫视', '2025561303', '600190402', 'fhd'),
    ('shanxiws', '山西卫视', '2025560803', '600190407', 'fhd'),
    ('qhws', '青海卫视', '2025559103', '600190406', 'fhd'),
    ('xizangws', '西藏卫视', '2025558003', '600190403', 'fhd'),
    ('xjws', '新疆卫视', '2019927403', '600152138', 'fhd'),
    ('cetv1', 'CETV-1', '2022823801', '600171827', 'fhd'),
    ('guoxue', '国学频道', '2029360403', '600213139', 'fhd'),
]

# ---------------------------------------------------------------- 运行参数
DEFAULT_PORT = 8899       # 本地代理默认端口(占用则顺延)
REFRESH_INTERVAL = 2      # 清单刷新间隔(秒): 贴住直播沿
FAIL_COOLDOWN = 5         # 刷新失败后的冷却(秒)
IDLE_TIMEOUT = 300        # 没人看就停刷(秒): 换台回来不用重抓首包
WINDOW = 300              # 每次向时移接口要的窗口(秒)
MAX_SEGS = 60             # 内存里最多保留多少分片(约 5-6 分钟)
PLAYLIST_WINDOW = 16      # 下发给播放器的分片数(约 80s，覆盖一次刷新停摆)
HOLDBACK = 1              # 播放列表尾部保留几片不播(防刚抓到的切片没落地)
BK_URL_TTL = 300          # bkliveinfo 地址缓存时长(秒)
JCE_TIMEOUT = 12          # JCE 协议超时(秒)
BK_HTTP_TIMEOUT = 6       # bkliveinfo 取址超时(秒)
HTTP_TIMEOUT = 12         # 播放列表拉取超时(秒)
BK_PLAYLIST_TIMEOUT = 5   # bk 播放列表超时(秒，小文件，阻塞会让签名成批过期)
BK_DEADLINE = 15.0        # bk 单次刷新总预算(秒)
BK_HOST_COOLDOWN = 90.0   # 黑洞/断流主机冷却(秒): 竞速失败后不再优先打扰它
BK_RACE_TIMEOUT = 5.0     # 单轮竞速软超时(秒): 健康节点 <0.2s 就回, 5s 已是
                          # 数十倍余量; 挂起的丢后台, 不占刷新线程
SEG_TIMEOUT = 8           # 分片回源超时(秒)
SEG_RETRIES = 4           # 分片回源重试次数(退避 0.5/1/2s)
TS_CACHE_MB = 200         # 分片 LRU 缓存(MB); 4K/8K 高码段下可覆盖 2-3 分钟窗口
WAIT_FIRST = 12           # 打开频道时等首帧就绪的秒数
LIVE_MODE = 'proxy'       # proxy=分片走本地代理(默认) / redirect=直接给 CDN 地址
LOGO_MODE = 'local'       # local / remote / off
LOGO_PREFETCH = True      # 开机后台把台标抓到缓存里
LOGO_TIMEOUT = 4          # 单个镜像超时(秒)
EPG_XML = 'https://epg.112114.xyz/pp.xml'
DIRECT = False            # true=不借容器 fetch，全部走 urllib
_LIVE_FMT = 'm3u'         # live 列表格式 m3u / txt

# 时移接口对这几个频道返回坏域名, 直接走 bkliveinfo
FORCE_BK = {'cctv11', 'cctv12', 'cctv14', 'cctv15', 'cctv16', 'cctv164k',
            'cctv17', 'cctv4k', 'cctvfyjc', 'cctvdyjc', 'cctvhjjc'}

GROUP_DEFS = [('all', '全部频道'), ('cctv', '央视频道'), ('satellite', '卫视频道'),
              ('cgtn', 'CGTN'), ('4k', '4K超清'), ('premium', '付费剧场'), ('other', '其他')]
GROUP_NAMES = dict(GROUP_DEFS)
TRUE_4K_CHANNELS = {'cctv4k', 'cctv8k', 'cctv164k'}


def _classify(slug):
    cats = []
    if (re.match(r'^cctv\d+$', slug) or slug == 'cctv5p') and slug not in TRUE_4K_CHANNELS:
        cats.append('cctv')
    if slug in TRUE_4K_CHANNELS:
        cats.append('4k')
    if slug in ('cctvfyjc', 'cctvdyjc', 'cctvhjjc'):
        cats.append('premium')
    if slug.endswith('ws') or slug == 'cetv1':
        cats.append('satellite')
    if slug.startswith('cgtn'):
        cats.append('cgtn')
    if slug == 'guoxue':
        cats.append('other')
    return cats


def _group_name(slug):
    cats = _classify(slug)
    return GROUP_NAMES.get(cats[0], '其他') if cats else '其他'


# tvg-id 默认按主流 XMLTV 源(fanmingming / 112114)的习惯命名
EPG_IDS = {
    'cctv5p': 'CCTV5+', 'cctv4k': 'CCTV4K', 'cctv8k': 'CCTV8K',
    'cctv164k': 'CCTV16',
    'cgtn': 'CGTN',
    'cgtnfr': 'CGTN法语', 'cgtnru': 'CGTN俄语',
    'cgtnar': 'CGTN阿语', 'cgtnes': 'CGTN西语', 'cgtndoc': 'CGTN纪录',
    'cctvfyjc': '风云剧场', 'cctvdyjc': '第一剧场', 'cctvhjjc': '怀旧剧场',
    'cetv1': 'CETV1', 'guoxue': '国学',
}


def _epg_id(slug, name=''):
    if slug in EPG_IDS:
        return EPG_IDS[slug]
    matched = re.match(r'^cctv(\d+)$', slug)
    if matched:
        return 'CCTV%s' % matched.group(1)
    return name or slug


def _safe(value):
    """M3U 属性里不能出现双引号。"""
    return str(value).replace('"', "'")


# ================================================================ 台标

# 公开台标库里对应的文件名。63 路逐条核过, 名字对不上就是 404, 所以是一一写死的。
LOGO_REMOTE = {
    'cctv1': 'CCTV1', 'cctv2': 'CCTV2', 'cctv3': 'CCTV3', 'cctv4': 'CCTV4',
    'cctv5': 'CCTV5', 'cctv5p': 'CCTV5+', 'cctv6': 'CCTV6', 'cctv7': 'CCTV7',
    'cctv8': 'CCTV8', 'cctv9': 'CCTV9', 'cctv10': 'CCTV10', 'cctv11': 'CCTV11',
    'cctv12': 'CCTV12', 'cctv13': 'CCTV13', 'cctv14': 'CCTV14', 'cctv15': 'CCTV15',
    'cctv16': 'CCTV16', 'cctv164k': 'CCTV16', 'cctv17': 'CCTV17', 'cctv4k': 'CCTV4K',
    'cgtn': 'CGTN', 'cgtnfr': 'CGTN法语', 'cgtnru': 'CGTN俄语', 'cgtnar': 'CGTN阿语',
    'cgtnes': 'CGTN西语', 'cgtndoc': 'CGTN纪录',
    'bjws': '北京卫视', 'jsws': '江苏卫视', 'dfws': '东方卫视', 'zjws': '浙江卫视',
    'hnws': '湖南卫视', 'hbws': '湖北卫视', 'gdws': '广东卫视', 'gxws': '广西卫视',
    'hljws': '黑龙江卫视', 'hainanws': '海南卫视', 'cqws': '重庆卫视', 'szws': '深圳卫视',
    'scws': '四川卫视', 'henanws': '河南卫视', 'dnws': '东南卫视', 'gzws': '贵州卫视',
    'jxws': '江西卫视', 'lnws': '辽宁卫视', 'ahws': '安徽卫视', 'hebws': '河北卫视',
    'sdws': '山东卫视', 'tjws': '天津卫视', 'jlws': '吉林卫视', 'saxws': '陕西卫视',
    'nxws': '宁夏卫视', 'nmgws': '内蒙古卫视', 'ynws': '云南卫视', 'shanxiws': '山西卫视',
    'qhws': '青海卫视', 'xizangws': '西藏卫视', 'xjws': '新疆卫视', 'cetv1': '中国教育1台',
}

# 库里没有的 5 路: 央视三个付费剧场 + 8K + 国学频道, 自绘内嵌, 零联网
LOGO_LOCAL = {
    'cctv8k': 'iVBORw0KGgoAAAANSUhEUgAAAUAAAAC0CAMAAADSOgUjAAAAwFBMVEUbOokTK2oXMnkPI1oeQJYgQ5z+0FwhRqIAAAD/0Vz+/v4NH1DzyV1pbHPVtGIwRXt1g6kkO3iQhm2olmpLV3aMl7fFqmV1dHLo6vBpeKCbpsHFy9tEV4m8w9W6ombR1uLjvmCkrcYiPYRWZ5VaYnZjcpyDfW6vt82BjrHL0N7pwmDd4OlfcJyekG2apMBgb5qWob4AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAkKnyDAAAAQHRSTlP//v7///7//wCqyP/////96Pz////i///N6t/V9tf/0v/d/+//7P/a5dT/0O7/4O3hAAAAAAAAAAAAAAAAAAAACQuN1gAAB+pJREFUeNrt2ut2mzgQAOAxa2I25WIwBqdxHMe5NE3b3X3/p1vAGAQSFwvQSFjzI8dVzCn5jkYjDYDFim+s+EuWWCAFkwq03jBD6KGn8VoMoYtP67UTQquf1usUhEY/jddLENh8Wq8vITD8tN4VglDz03hXCgLpp/WuFywBtd4AwG8aj1cwA9R6/IIgi99CxZAFcKFqnAG13hBBZMCF4oELuFA+jBRQ4/HqpYEDOBM8JMAZ6WWAGo9fLw3QegP0BALOEk8U4GK2eiIAZ603OeDM8aYFXNyA3nSAN6I3EeDN4E0CeFN6YwMubk1vVMAbxBsR8Eb1xgFc3K7eCIC3rTcUcLQ/4eFpd797XPuMgf19Nfz0xz7/3kPy+Qce3iDAEafA+y7H2b3nLsRAHdD4kfz4zK98ST4/IOpxA46aQluC59/6wDsFmM66x/zSFNpH1OMDHHkJWmcuT9vvz/f3Pw1qwH9I4ykZeck+LbIcNrJLTcISA48DcPwl3Es9nr0slX/6tYHny/T6noyt88+PyefXwn6NqXcl4CQ1MF3GfhltA3XAz+TzNvuULocmpt41gFNtIrKFjvwT6wMUYJq4z5drnzHx+gNOtwl7TWtt6wAFuPiVl459MRWx9HoBTruLXdfrwJpZGCqA/+Wbly2xI8TR6wac/BiQIry0DtCAr/lXkmqyMzDxugBFnKN4ABfnLDe6jyHG9AHIZ1yeFM6rbzoRf+PqNQEKPMnzFJHsCLzO5qqPiscGFNsKyc4Vr20DDEA/S97koPKErEcBIjSTnojNnFcMGMQADZh+Z+ezjyGG4ADs1l7WLHj0z9n7T3XgdzbAAEwXyi3jGGKID0BvjL7kvYPtz7xPRQ3QgOa5M/OMjHcBRG4IPxHNqi1rgAZM17/KMcRAC5Cgp172/9YNAxTg+Rt7dL0kZHgq4W0f0w7+p1cb2DYVkfNCuUPFy/QkAUTtyQ/SUxlQBjxlAQ1Z9JQElElPPUC58BQDNOTTUwhQTj1VAGXFUwNQZj3pAQ3J9eQGlB9PZkA19CQFNJTRkxFQJTz5AFXTkwrQUFBPHkBF9SQBVBZPBkBDaT1sQOX1UAFngIcIOBM9HEBjPnoIgLPCEw44Oz2RgMYc9YQBdvyFYRC5tm27URDSv3Tu8nBrF9nFL3wkPEGAHXr+RyGRhB37/QD9Y3FJiKY3PWB3fjkkXxrHsBfgobjAwdObGLDP+hTcUWE7PQA/iq9vEPWmBOy3vjP86jnJBCQWQES8yQB718fwjhm23wHoFX62h6k3CeA1Gwy3MIs2wab8V9ABGBXffEPVGx/wug1aaRNWCwo5BRmAAUMakAJ1q3yo52GRmm9tgG+F3wFZb0RAriOCTW1EYjqHKcByATx6yHpjAXIesbwLhE+ZHloAI6JaA3pgHnIvNdimy4rbDFgugDGA6oDDDvkhYyu36QJ0yh00KA44uEviMWZgDhg1AXpEC0FpwFH6TBeMkNrhNRYRt9xBg7KAozXqLhrlfPPt9m3Mn7KFAIoCjtnpjKn9sEOviiUgQLkABqAk4MitYr9Y0A5eZU7GbMByA',
    'cctvfyjc': 'iVBORw0KGgoAAAANSUhEUgAAAUAAAAC0CAMAAADSOgUjAAAAwFBMVEUTK2kbOokXMnn+/v4PI1oeQJYhQ5shRqIAAAD////+/v4NH1CrttDQ1uZCWZTl6fGKl7s6U5F1hbHDy91meKne4u1QZJmXpMZTaaahrcyLm8O7w9oiPYUkO3lccqro6vCbpsHFzeHFy9u8w9UtQ3zR1uKkrcZCXaFjcpyBjrKvt81+kL7L0N7d4Ok6VqBfcJy/yOBgb5p/kcCWob4AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAABxxX2WAAAAQHRSTlP+//7////+/wCqyP////7/+P/3//r//P3///////z/zd//1df50t3/7Ona/9TQ/+7/7f/hAAAAAAAAAAAAAAAAPzhYMAAADA5JREFUeNrt3OmCojoWAGDAMeX0BVlEQFHr1tbVfavvMjPv/27DErIRIGFLUM6PbjstKh8nK1Fjx4vfePEvXcJQFFwqY9UbZmgI6K14LYZGF9+q105otPqtep2CRqPfiickaPD5Vj1RQoPjt+pJCBqM34onKWiQfquevCAGXPUGAP624vUVLP5c9foLGrr4GUsMXQCNpUYJuOoNEVQMaCw81AIaiw8rB1zx+urloQbwTvAUAd6RXgG44vXXy8NY9QbozQh4l3hzARp3qzcH4F3rTQ5453jTAhoPoDcd4IPoTQT4MHiTAD6U3tiAxqPpjQr4gHgjAj6o3jiAxuPqjQD42HpDAUc7hfDt+dvza3DlFOy/0XHN/9jD54XZ4z/U4Q0CHDEFfjxDnOcf0IUoYAGtP7I/fsIjv2ePQ4V6vQFHrUIewfMftuBHDTDPuld4aA59VajXD3DkJigoXN683z++fftl1QquYR5vWcn34pFR1GGrOBQQlirwegCO34S/5x4f70VV/nVlCj6q9Po9Kwvg49fscYTsA5V6koCT9IF5M/an1VbAAv7MHnvFo7w5BCr1ZACnGkQUDR15imxBDTCvuB/VsR8q8cQBpxuERXlf21pQAzT+hF3HHqWiKj0hwGlHsQHbDwTcjoEC/B8cvHjEiFCNXjfg5NOAHOF7a0EdMIJPyXqTZ0slXhfgHPOoPoBGWcut7mmINX0Yiue4faow7H3zRPxbrV4T4Iwz+T6dSDEFDopcvSrF4wPOuxRSzCuitgIO4LWovNlE5U2xXg1QwWLSGzGYe0cFFlFQB8yf83zlT0OsmcNQvbRXLBa8XsvaG9MFfxcFHMC8ofQ40xBr/jCUL4x+h2sH3i+4TlUrqAOCcmXmQzFeBah4QfiNWKzyeAV1wLz9o6YhlrLQYU0dr/8FDQU1wPIZe9V6pmlqcVfi3XvNV/B/vjMFXlMnUjaUz0rxcj1dAJWuyQ/RWzSgBnjLBbQ00VsmoEZ6CwTUCm9pgJZ2eksC1FJvMYCa4i0EUGM9/QEtvfU0B9QeT2vARejpCmgtRU9LwAXhaQi4MD29AK3l6WkEuEw9XQCXiqcFoLVkPeWAS9dTCziZjb+PoihJqDLbLcIfFU8e0K/Fvimu6nLvuCmCKnspy/YdemE4LeBGPKIx8YDXGkAcsDxrp/lzxzoDnmzRCGiSqP29/BEBNy9AX0Dxo211gBs30hMwOwtVgJhMBBA9SyfA8kSmBLyAImqAJkUmBOjploHIYUrAU/nwQgHi85QADPVoA3k7p+YFpM5THDCZoRc+tDwFEIDsaGQooMu+oNMTkAkfg7q+qQsgZzinKWDkovd1gKkzYO+QAMzOSRIwwNctvZjKAKPrMgEvp/6zkDEBM7dDALJmb0rADTuHcwcDEs3fJjDnBbTeif/xyhQJEKA/BWBjL2yaTYBwfAidouIfxOIBMQHZm/MCRo5LCMIPGKoBNJsB45aRHrCJ5g+YswLuD/nf1SZ/a7+pBq8LAkxw77s5z7MeWAFWly6uxsrwY54WBEimn5uY8wKiEwrhGcJrGWFAoAY',
    'cctvdyjc': 'iVBORw0KGgoAAAANSUhEUgAAAUAAAAC0CAMAAADSOgUjAAAAwFBMVEUTK2kbOokXMnj+/v4PI1oeQJYhQ5shRqIAAAD////+/v4NH1CJl7rn6vHP1eVCWZYkO3p0hbCtt9O6wtfe4u06U5VQZJlmeKihrcyLm8OXpMdSaaYiPoXEy93o6vCbpsFcc6zGzeHFy9u8w9XR1uItQ3xicpykrcZCXaGvt82BjrHL0N5ecJ2VoL46VqB+kL6+x+Dd4Ol+kcBgb5oAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAADrdQNfAAAAQHRSTlP+//7////+/wCqyP/4///9/vb//////Pf///3////N3///1dfS+fHd/9rl1Pb3////0P/tAAAAAAAAAAAAAAAAa3WxwgAACwVJREFUeNrt3Gmbo6gWAGCiN1Ruj7vRVDSpqdTSXdP7zPz//zYuoKiogBAx8XzoJ0U2fcNyQGywo8UftPifLgFmCioVWPWmGQIGvRVvwBCM8a16w4Rg0G/VGxUEvX4rHpMgoPOteqyEgOK36nEIgpbfiscpCEi/VY9fsAZc9SYA/rHiiQoW/6564oJAFz+wxNAFECw1SsBVb4rgzIBg4TEvIFh8GDngiieql8c8gDeCNxPgDekVgCueuF4eYNWboHdFwJvEuxYguFm9awDetJ5ywBvHUwsI7kBPHeCd6CkCvBs8JYB3pScbENybnlTAO8STCHinenIAwf3qSQC8b72pgNJO4fD69OnpxfcoBe6nZnj5Py563SF7/Nd8eJMAJVaBz08I5+kzciEK2oDGX9k/X9E7v2SPDzPqCQNKbUIWwfNvu+BzBzCvdS/orTm0N6OeGKDkLsgvXF6tP98+ffpmdAq8Qx6vWcmX4hEo2rBRvBUSlnPgCQDK78Lfc4+396Ipf/NaBW+4ev2Zlfno8Uv2OK7s/Tn1OAGVjIF5N/a3MVTQBvyaPbaKR3l3COfU4wFUlUQUHR15iu2CDmDecN/we9/mxGMHVJeExflYO1jQAQR/o6HDrariXHpMgGqzWL89DvjUgaEB+AMlLxaREc6jNw6ofBqQI3wZLOgCxugl2WjyZMyJNwZ4jXmUCCAoW7kxPg0x1AeYeY4r0oTR6JtXxO/z6vUBXnEmLzKIFFNgv6ir3qx4dMDrLoUU84p4qIAC6BWNN5uovM6s1wGcYTHplUjm3qsCgyjoAuavefLo0xDjygHmXtorFgtevLL1Js2C70UBBTDvKC3KNMS4foDZF0a/oLUD6xtap+oUdAFhuTLzNjMeBpx5QfiVWKyyaAVdwLz/a0xDjNlChzX1ev3P7ynoAJavcOfW22w2WlyVeLde8hX8r++tAqtvECk7yqdZ8XI9XQBnXZOfordoQA3wlgtoaKK3TECN9BYIqBXe0gAN7fSWBKil3mIANcVbCKDGevoDGnrraQ6oPZ7WgIvQ0xXQWIqeloALwtMQcGF6egEay9PTCHCZeroALhVPC0BjyXoyAY171OMH9O3g4NGegObZco27abjCgLaZhWN1tzVa+RNm6Bsa6EVuHMdp2igL7CIiuXrcgJ/NMjobaw27fMLRoerty2NplF3KMneE43BQC+ggwE4r9tETBzV60BoMyAuIz4MSiUpAXAGT9hMeqoC2oabuxeZgRBIBzQtUBojbqemEZGRoP9ATdtgOV0rDnQhYkzEAmnasCtCif6EHBs4vltLtTQDcNMhYAMd7SkFA2PN1Hm7AfYDThwUGwBMsoglYnycPoKWmBhp93+qFAwcTSxlXGQAfy4enGrBxnhyAB0V9YNL7g5k3BZgqGoU/m0IhFdBulzuCgK2IalA7UpTGRPgbfrjoAbpFw62+2iOyGcnBAZidEy9gXPfhDlSUSMMqgzFASE464sZwccDKSwL06/YSQkVTucrPdOs6FzdG5nJ2F9ITC40BT4/isxB2QKvBdC4fB0UNRLRno0hXMGi',
    'cctvhjjc': 'iVBORw0KGgoAAAANSUhEUgAAAUAAAAC0CAMAAADSOgUjAAAAwFBMVEUTK2kbOokXMnn+/v4PI1oeQJYhQ5shRqIAAAD////+/v51hbDo6vINH1CKmLvQ1uVoeqirttGhrctCWZbe4u0jOniLm8KXpMY6U5VRZZlTaqa6w9rHzuEiPobFzN3o6vBccqybpsHFy9u8w9UtQ3zR1uKkrcZCXaFjcpyvt82BjrHL0N46VqB+kL6+x+Dd4OlfcJx+kcBgb5qWob4AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAADohAqpAAAAQHRSTlP+//7////+/wCqyPv///r/+////f/9//3/+///////zf/f1df50t3/7Nrl1P///9Du/+3hAAAAAAAAAAAAAAAAxOH1OwAACxpJREFUeNrt3GmDmygYAGAlGyZbXY25TMwx6Rydbq+9/v9/26ggh6iIqJjwfmgzVhN5huMFSZ2FKP4QxW+mhDNSCKkcq9fN0JHQs3g1hk4Tn9WrJ3Rq+axeo6BT6WfxpAQdMZ/VkyV0BH5Wr4Wgw/lZvJaCDu1n9doLEkCr1wHwD4unKpj9afXUBR1T/JwphimAzlQjB7R6XQRHBnQmHuMCOpMPkAJaPFW9NMYBvBO8kQDvSC8DtHjqemk4Vq+D3oCAd4k3FKBzt3pDAN61Xu+Ad47XL6DzAHr9AT6IXk+AD4PXC+BD6ekGdB5NTyvgA+JpBHxQPT2AzuPqaQB8bL2ugNqKsHx9/vT84m0FB9af2Nimf6zRecvb6z/Hw+sEqLEKfH1GOM9fkQt1gAcEf97++Iau/HJ7vRxRTxlQaxMKKJ5/+QNfS4BprXtBl6bQ2xH11AA1d0Fe5vIafH7/9Ok7KB3YLtN4vR35kr1ysjYMskshZTkGngKg/i78LfV4f8ua8vctd+AdV6/Pt2Meev1ye30o7L0x9VoC9jIGpt3YX6DuAA/47fY6yF6l3SEcU68NYF9JRNbR0UXkD5QA04b7jq99HxNPHrC/JOyQjrW1B0qAzl9o6FgXVXEsPSnAfrNYjx8HPOHAwAD+h5KXgMoIx9FrBux9GpAifKk9UAY8oFNuo8kzGBOvCXCIeZQKoJO3ctA8DQH9hzPyHFelCaPRN62If4+rVwU44ExeZRDJpsBeVle3o+KJAYddCsnmFYe6AwLAbdZ4bxOV15H1SoAjLCa9UsncW3EAUAfKgOk5z1vxNAQMHM7YS3vZYsHLNm+9MXvg7+yAADDtKAPBNAQMH87oC6Nf0NpB8B2tU5UOlAFhvjLzPjIeBhx5QfiVWqwKRAfKgGn/x0xDwGhhwpo6Wf/zKg6UAPMz1mPrua5rxFOJt+AlXcH/9sYdCKoGkbyjfB4VL9UzBXDUNfkuepMGNABvuoDAEL1pAhqkN0FAo/CmBgiM05sSoJF6kwE0FG8igAbrmQ8IzNYzHNB4PKMBJ6FnKiCYip6RgBPCMxBwYnpmAYLp6RkEOE09UwCnimcEIJiy3uiAU9drDxjnsX70hqsKCGZ5eEbr7deHwyFJmGORn8Ver96AgOsgj8MAVW+T3yRz7JQfWzdwLJcDAm5lAj+5X6IrAyUSGNQGbAsYziojHgxwPZOJZQWg33ypR4p/qD9zrxFwdoIWkAckZBKAM/9gICAYDdBlyGQAm3vKoQHTcvQOeIZZsICknG0AA6NqICLoHXCVvzwTQKacLQCXrgXsApgMNQofhgf0+fQmVATkYk9A/f0waczWC312c2ZB4glT5QrASJD0rToB3srUFvBAfpsh7C2RfgMUYEhnKHl4s4pCGg/okUp/hP1N5WazzTFe0k0sFFbAYGKA55X6LKQNYF73LkwndRBUwBnsEXDGz+F8DOi6ioBU9zf+lxMgHl5GcBIUAEj0Cdg1SjsVgOi/BA5HbIfqMUDagKy7nU1Ji8CLhu6xeJ7LqCogGvTAOOaTA9Gnbq/VoA5QIAZ0F/',
    'guoxue': 'iVBORw0KGgoAAAANSUhEUgAAAUAAAAC0CAMAAADSOgUjAAAAwFBMVEUTK2kbOokXMnj+/v4PI1oeQJYhQ5ohRqIAAAD+/v7///91h7XV2udUZ5kNH1Dl6PGrttGFk7hmeas5UpGYpMVSaaTe4u1DWpaNnMIiPoUlPHicpsGvt81bcKfR1uIsQny7xNrn6vChrcu7wtTCyd3L0N7EzOGkrcbDytrd4OpCXaFjdJ48WKGWob1ecJ19kMCbpb9/kLoAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAACINlmxAAAAQHRSTlP+//7////+/wDIqv3/+/////b7/f7///v///ve2v/S+v/N/9j/1P/d1dD/7P/g8//f/wAAAAAAAAAAAAAAAAAAUTNXNAAAC5BJREFUeNrt3At7orgaAOAIx1QXWO6iVq1a13ZmOrPn/P8/d0gIIYFwlUuo+Z5ndxStkre5fAmhYCWKv0XxH1kCTBRCKqD0HjMEDfQUXoUhqONTetWEoNJP6dUKglI/hddIEIj5lF5TQiDwU3otBEHOT+G1FASsn9JrL5gBKr0HAP9WeF0F8f+VXndBIIsfmGPIAgjmGgmg0ntEcGJAMPOYFhDMPjQEqPC66qGYBvCb4E0E+I30MKDC666HAii9B/RGBPyWeGMBgm+rNwbgt9YbHPCb4w0LCJ5AbzjAJ9EbCPBp8AYBfCq9vgHBs+n1Cvj4yRuGoXGFiUrf+iYFXo+AvZz/er3eZ0+he1kb6EH0DxPJG4z1uyWDXj+AvRUhBfStvfV6WaNw46fWmglc9dCRkyaBXg+APZXgv4zRq5c++uG+JVxu8q5LAvgLvQZl0HsUsL8qIAD8dEkXGAOeDjiSGuiiVy0Z8B4C7LcH+vXxvv7n4+PjR2zlxYCnKGuhfBOGn735aX0EkCRf2a/Xh/if03rtgxjwnXmJa8IQ9Y2XSBK9boDDJGAxHWY8AQHg5YQD18DL+vNNErwOgMNlsL9R/2asUeZSBGRH4QjlNv5eCr2WgANOAF4PJzxSnNaHg5sDxHHg+j0/bvCRBHptAIedQV2YSnbymCdwv+YD9ZT+pUseow0SQI5JbitAq8M4rA0VQJ4VAjoT4QA1lw+rQx6oDRhAnvUVCmjgevYap9QkxWECvOE88JcUeHWAI+K9vr+/I5nP+F8jB+gzFfKHdmpT/7ThA8ixtHdikH7HbTQoAwRxHniCsuiVAY6/jskBHvDUgwX8SNv4j/ipG8/y9gdLAjwx4FRrwW9oJDaIpsUDHnD/BzEgjiB+6E+vVwCccjH9M8lSNDyYwNImjCMqXxDURg4gyxUNN80CIUrzQCUgXlHwJdBjAKe+mPMrAYpl3j+S6UaWxhh/9slUDnqJ6GVNF2gmxUsBJbgYhnLn3/F/0eUCSZpHASOUvSDAuJJ6qfWrFHoIUIpArfYTTdreIiuGW2sMIMr8/uAaiHo+/+1AukoZ9BaLhSSXY1/Xp72GV6uQ5QfIALX32BaAd9SEDdzGUfvVpsdDevIAgtc9SAB/p5feCCA8rS/J5BiiyojrnyeLnkSAZC6MrxkZALBN2I1wioNaLYRxWz7A6RvuQkrAj48PtJhgkH4RrbyQiAwvzVo0S5KqJx+gLOsrLfRmCCgV3twANen05gQopd5sACXFmwmgxHryA2py60kOKD2e1ICz0JMVUJuLnpSAM8KTEHBmepItJsxPTyLAeerJAjhXPCkAtTnrTQ44d71pAVExouCaL9mstyGgyLoBQ8akLPYGpH0gHvDfKN6b4ap6/ofvnCWfjZgedkdHYXdlgwWq5531nWTpYjQJ5uB58sLCN34FG+8hW7zVe6cFMPqE3AR6F6u4brJl18ZCnI++v+GAbT0DsHd0AGvyUGXFIs81bn2GKU/avYHCFFFd3aLQnWLw6NHYPrFC1kB6SeQ2pWesR4xhb3l3lQHWHVapNZZdgLDN01SB',
}

# 四个镜像轮着试, 第一个通的就用; 国内网络对这几个的连通性随时会变, 多备几个
LOGO_MIRRORS = [
    'https://live.fanmingming.cn/tv/%s.png',
    'https://cdn.jsdelivr.net/gh/fanmingming/live@main/tv/%s.png',
    'https://live.fanmingming.com/tv/%s.png',
    'https://raw.githubusercontent.com/fanmingming/live/main/tv/%s.png',
]

_LOGO_MEM = {}
_LOGO_FAIL = {}
_LOGO_LOCK = threading.Lock()
_LOGO_DIR = None
_LOGO_PREFETCHED = False
_BLANK_PNG = base64.b64decode(
    'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg==')


def _logo_cache_dir():
    """找一个能写的目录放台标缓存; 找不到就只用内存缓存。"""
    global _LOGO_DIR
    if _LOGO_DIR is not None:
        return _LOGO_DIR or None
    cands = [os.path.join(tempfile.gettempdir(), 'ysp_logo'),
             os.path.join(os.path.expanduser('~'), '.ysp_logo'),
             '/data/local/tmp/ysp_logo']
    for d in cands:
        try:
            if not os.path.isdir(d):
                os.makedirs(d)
            probe = os.path.join(d, '.probe')
            with open(probe, 'wb') as fp:
                fp.write(b'1')
            os.remove(probe)
            _LOGO_DIR = d
            return d
        except Exception:
            continue
    _LOGO_DIR = ''
    return None


def _logo_disk_get(slug):
    d = _logo_cache_dir()
    if not d:
        return None
    try:
        p = os.path.join(d, slug + '.png')
        if os.path.isfile(p) and os.path.getsize(p) > 400:
            with open(p, 'rb') as fp:
                return fp.read()
    except Exception:
        pass
    return None


def _logo_disk_put(slug, data):
    d = _logo_cache_dir()
    if not d:
        return
    try:
        p = os.path.join(d, slug + '.png')
        with open(p, 'wb') as fp:
            fp.write(data)
    except Exception:
        pass


def _logo_fetch(slug):
    """从镜像列表里逐个试, 拿到 PNG 就返回。"""
    fn = LOGO_REMOTE.get(slug)
    if not fn:
        return None
    q = urllib.parse.quote(fn)
    for tpl in LOGO_MIRRORS:
        try:
            req = urllib.request.Request(tpl % q, headers={
                'User-Agent': UA, 'Accept': 'image/png,image/*;q=0.8,*/*;q=0.5',
                'Referer': 'https://live.fanmingming.cn/'})
            r = urllib.request.urlopen(req, timeout=LOGO_TIMEOUT)
            data = r.read(600 * 1024)
            try:
                r.close()
            except Exception:
                pass
            if len(data) > 400 and data[:4] == b'\x89PNG':
                return data
        except Exception:
            continue
    return None


def _logo_bytes(slug):
    """返回该频道台标的 PNG 字节; 拿不到返回 None。"""
    b64 = LOGO_LOCAL.get(slug)
    if b64:
        try:
            return base64.b64decode(b64)
        except Exception:
            return None
    now = time.time()
    with _LOGO_LOCK:
        if slug in _LOGO_MEM:
            return _LOGO_MEM[slug]
        if now - _LOGO_FAIL.get(slug, 0) < 60:   # 刚失败过, 一分钟内不再硬试
            return None
    data = _logo_disk_get(slug)
    if data is None:
        data = _logo_fetch(slug)
        if data:
            _logo_disk_put(slug, data)
    if data:
        with _LOGO_LOCK:
            _LOGO_MEM[slug] = data
        return data
    with _LOGO_LOCK:
        _LOGO_FAIL[slug] = time.time()
    return None


def _logo_url(slug, port=None):
    """按当前模式给出图标地址; off 返回 None。"""
    if LOGO_MODE == 'off':
        return None
    fn = LOGO_REMOTE.get(slug)
    if LOGO_MODE == 'remote' and fn:
        return LOGO_MIRRORS[0] % urllib.parse.quote(fn)
    if not port:
        if _SERVER is not None and _SERVER.alive:
            port = _SERVER_PORT
        else:
            port = _ensure_server()
    if not port:
        return None
    return 'http://127.0.0.1:%d/logo/%s.png' % (port, slug)


def _logo_prefetch_start():
    """后台把 63 路台标抓进缓存, 用户滑列表时就是秒开。"""
    global _LOGO_PREFETCHED
    if not LOGO_PREFETCH:
        return
    with _LOGO_LOCK:
        if _LOGO_PREFETCHED:
            return
        _LOGO_PREFETCHED = True
    t = threading.Thread(target=_logo_prefetch_run)
    t.daemon = True
    t.start()


def _logo_prefetch_run():
    ok = 0
    for slug, _n, _s, _p, _d in CHANNELS:
        try:
            if _logo_bytes(slug):
                ok += 1
        except Exception:
            pass
        time.sleep(0.05)
    _log('台标就绪 %d/%d' % (ok, len(CHANNELS)))


# ================================================================ 统一网络层
# GET 文本优先借容器的 self.fetch()，POST 和一切失败情形回落到 urllib；
# 内置 Python 常缺 CA 证书，SSL 校验失败时自动降级重试一次；
# 任何异常都不向上抛，统一折算成 (status, bytes, headers)，599=网络层失败。
# 分片/密钥等二进制请求不走容器 fetch(容器可能按文本解码，损坏二进制)。

class _Resp(object):
    __slots__ = ('status', 'content', 'headers')

    def __init__(self, status, content, headers):
        self.status = status
        self.content = content
        self.headers = headers


class _Net(object):
    def __init__(self):
        self.spider = None
        self.fetch_broken = False

    def bind(self, spider):
        self.spider = spider

    def _via_fetch(self, url, headers, timeout):
        if self.spider is None or self.fetch_broken or DIRECT:
            return None
        fn = getattr(self.spider, 'fetch', None)
        if not callable(fn):
            return None
        try:
            response = fn(url, headers=headers, timeout=timeout)
        except TypeError:
            try:
                response = fn(url, headers=headers)
            except Exception:
                return None
        except Exception:
            return None
        if response is None:
            return None
        try:
            if isinstance(response, str):
                return _Resp(200, response.encode('utf-8'), {})
            if isinstance(response, dict):
                body = response.get('content')
                if body is None:
                    body = response.get('body')
                if body is None:
                    body = response.get('text') or ''
                if isinstance(body, str):
                    body = body.encode('utf-8')
                return _Resp(int(response.get('code') or response.get('status') or 200),
                             bytes(body or b''), response.get('headers') or {})
            status = getattr(response, 'status_code', None)
            if status is None:
                status = getattr(response, 'status', None)
            if status is None:
                self.fetch_broken = True
                return None
            content = getattr(response, 'content', None)
            if content is None:
                content = (getattr(response, 'text', '') or '').encode('utf-8')
            raw = getattr(response, 'headers', None) or {}
            try:
                raw = dict(raw)
            except Exception:
                raw = {}
            return _Resp(int(status), bytes(content), raw)
        except Exception:
            return None

    def _via_urllib(self, method, url, headers, body, timeout, unverified):
        request = urllib.request.Request(url, data=body, headers=headers or {}, method=method)
        request.timeout = timeout
        opener = _OPENER_INSECURE if unverified else _OPENER
        response = opener.open(request)
        try:
            return _Resp(response.status, response.read(), self._resp_headers(response, url))
        finally:
            try:
                response.close()
            except Exception:
                pass

    @staticmethod
    def _resp_headers(response, url):
        raw = {}
        try:
            raw = dict(response.headers)
        except Exception:
            raw = {}
        try:
            raw['X-Final-Url'] = response.geturl()
        except Exception:
            raw['X-Final-Url'] = url
        return raw

    @staticmethod
    def _http_error(error):
        body = b''
        try:
            body = error.read()
        except Exception:
            pass
        headers = {}
        try:
            headers = dict(error.headers or {})
        except Exception:
            headers = {}
        return error.code, _gunzip(body, headers), headers

    def request(self, method, url, headers=None, body=None, timeout=15, binary=False):
        headers = dict(headers or {})
        headers.setdefault('User-Agent', UA)
        if 'Accept-Encoding' not in headers:
            headers['Accept-Encoding'] = 'identity'
        if method == 'GET' and body is None and not binary:
            try:
                response = self._via_fetch(url, headers, timeout)
            except Exception:
                response = None
            if response is not None:
                return response.status, _gunzip(response.content, response.headers), response.headers
        try:
            response = self._via_urllib(method, url, headers, body, timeout, False)
            return response.status, _gunzip(response.content, response.headers), response.headers
        except urllib.error.HTTPError as error:
            return self._http_error(error)
        except ssl.SSLError:
            # Android 内置 Python 常缺 CA 证书, 降级成不校验再试一次
            try:
                response = self._via_urllib(method, url, headers, body, timeout, True)
                return response.status, _gunzip(response.content, response.headers), response.headers
            except urllib.error.HTTPError as error:
                return self._http_error(error)
            except Exception as error:
                return 599, ('%s(SSL降级): %s' % (type(error).__name__, error)).encode('utf-8'), {}
        except Exception as error:
            return 599, ('%s: %s' % (type(error).__name__, error)).encode('utf-8'), {}


def _gunzip(content, headers):
    if not content:
        return content
    encoding = ''
    for key, value in (headers or {}).items():
        if str(key).lower() == 'content-encoding':
            encoding = str(value).lower()
    if content[:2] == b'\x1f\x8b' or 'gzip' in encoding:
        try:
            return gzip.decompress(content)
        except Exception:
            return content
    return content


# 显式禁用代理: 避免设备上残留的 HTTP_PROXY 环境变量把签名 URL 送到代理那里
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _insecure_context():
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


_OPENER_INSECURE = urllib.request.build_opener(urllib.request.ProxyHandler({}),
                                               urllib.request.HTTPSHandler(context=_insecure_context()))

_NET = _Net()


def _http(method, url, headers=None, body=None, timeout=15, binary=False):
    """统一 HTTP 出口，返回 (status, bytes, headers)。binary=True 不走容器 fetch。"""
    return _NET.request(method, url, headers, body, timeout, binary)


def _final_url(headers, fallback):
    try:
        return (headers or {}).get('X-Final-Url') or fallback
    except Exception:
        return fallback


# ================================================================ 分片缓存

class _TsCache(object):
    """切片 LRU 缓存: 代理被反复拖同一个 ts 时省一次回源;
    配合后台预取, 把网络抖动消化在代理侧, 不传导成播放器断流。"""

    def __init__(self, max_mb=0):
        self.max_bytes = int(max(0.0, float(max_mb)) * 1024 * 1024)
        self.data = {}
        self.order = deque()
        self.size = 0
        self.hits = 0
        self.miss = 0
        self.lock = threading.Lock()

    def configure(self, max_mb):
        with self.lock:
            self.max_bytes = int(max(0.0, float(max_mb)) * 1024 * 1024)
            while self.size > self.max_bytes and self.order:
                k = self.order.popleft()
                b = self.data.pop(k, None)
                if b is not None:
                    self.size -= len(b)

    def enabled(self):
        return self.max_bytes > 0

    def get(self, key):
        if not self.max_bytes:
            return None
        with self.lock:
            b = self.data.get(key)
            if b is not None:
                self.hits += 1
            else:
                self.miss += 1
            return b

    def put(self, key, body):
        if not self.max_bytes or not body:
            return
        with self.lock:
            if key in self.data or len(body) > self.max_bytes:
                return
            self.data[key] = body
            self.order.append(key)
            self.size += len(body)
            while self.size > self.max_bytes and self.order:
                k = self.order.popleft()
                b = self.data.pop(k, None)
                if b is not None:
                    self.size -= len(b)

    def stats(self):
        with self.lock:
            return 'ts_cache=%dMB used=%dMB segs=%d hit=%d miss=%d' % (
                self.max_bytes // 1048576, self.size // 1048576,
                len(self.data), self.hits, self.miss)


TS_CACHE = _TsCache(TS_CACHE_MB)


# ================================================================ 活流状态

class Channel(object):
    def __init__(self, slug, name, sid, pid, defn):
        self.slug, self.name, self.sid, self.pid, self.defn = slug, name, sid, pid, defn
        self.lock = threading.Lock()
        self.segments = {}          # key -> [seq, dur, pdt, url]
        self.order = deque()        # key 列表, 队头最旧
        self.seq = 0
        self.headers = {'User-Agent': UA}
        self.last_access = 0.0
        self.thread = None
        self.last_error = ''
        self.last_ok = 0.0
        self.mode = 'bk' if slug in FORCE_BK else 'jce'
        self.jce_dead = slug in FORCE_BK   # JCE 确认死链后置 True, 不再白试
        self.bk_urls = []
        self.bk_urls_time = 0.0
        self.bad_hosts = {}          # 主机 -> 冷却到期时间(黑洞/断流节点)
        self.tag_lines = []         # 上游清单里的非分片标签(EXT-X-KEY 等)
        self.key_urls = {}          # 标签里的原始 URI -> 绝对地址
        self.version = 3
        self._starting = False
        self._prefetching = set()
        self._prefetch_running = False


CHANNEL_MAP = dict((c[0], Channel(*c)) for c in CHANNELS)
CHANNEL_ORDER = [c[0] for c in CHANNELS]


def _seg_key(url, pdt):
    if pdt:
        return 'pdt:' + pdt
    p = urllib.parse.urlsplit(url)
    return p.scheme + '://' + p.netloc + p.path


def _host_of(url):
    """URL 主机名(不含端口), 用于黑洞节点冷却。"""
    try:
        return urllib.parse.urlsplit(url).netloc.split(':')[0].lower()
    except Exception:
        return str(url)[:64]


# 播放列表头部标签: render_playlist 会自己产一份(版本/时长/序列/START),
# 上游清单里的这些必须丢弃——同一标签在最终 m3u8 里出现两次时,
# 按后值解析的播放器会把媒体序列重置成上游的 0, 直接卡顿断流。
_HEADER_TAGS = (
    '#EXT-X-TARGETDURATION:',
    '#EXT-X-MEDIA-SEQUENCE:',
    '#EXT-X-DISCONTINUITY-SEQUENCE:',
    '#EXT-X-START:',
    '#EXT-X-VERSION:',
    '#EXT-X-PLAYLIST-TYPE:',
    '#EXT-X-INDEPENDENT-SEGMENTS',
    '#EXT-X-SERVER-CONTROL:',
    '#EXT-X-SKIP:',
    '#EXT-X-PART-INF:',
    '#EXT-X-PART:',
    '#EXT-X-PREFETCH:',
    '#EXT-X-RENDITION-REPORT:',
)


def parse_m3u8(text, base_url):
    """解析 m3u8 -> (分片, 标签行, 密钥URI, 版本)。

    分片 = [(dur, pdt, abs_url)]; 标签行 = 除 EXTM3U/EXTINF/PDT 及所有
    头部级标签(见 _HEADER_TAGS)之外的原样注释行(EXT-X-KEY/EXT-X-MAP 等);
    密钥URI = [(标签里的原始 URI, 绝对地址)]。
    """
    segs, dur, pdt = [], 6.0, ''
    tags, keys, version = [], [], None
    for line in text.splitlines():
        line = line.strip()
        if line.startswith('#EXTINF:'):
            try:
                dur = float(line[len('#EXTINF:'):].split(',')[0])
            except ValueError:
                dur = 6.0
        elif line.startswith('#EXT-X-PROGRAM-DATE-TIME:'):
            pdt = line[len('#EXT-X-PROGRAM-DATE-TIME:'):]
        elif line.startswith('#EXT-X-VERSION:'):
            try:
                version = int(line[len('#EXT-X-VERSION:'):])
            except ValueError:
                pass
        elif line == '#EXTM3U' or line.startswith('#EXT-X-ENDLIST') \
                or line.startswith(_HEADER_TAGS):
            continue
        elif line.startswith('#'):
            tags.append(line)
            m = re.search(r'URI="([^"]+)"', line)
            if m:
                keys.append((m.group(1), urllib.parse.urljoin(base_url, m.group(1))))
        elif line:
            segs.append((dur, pdt, urllib.parse.urljoin(base_url, line)))
            pdt = ''
    return segs, tags, keys, version


def append_segments(ch, segs, tags=None, keys=None, version=None):
    """把新分片并进窗口。同一个 key 已存在时只原地换新 URL(签名自愈的关键:
    刷新线程每拍给同一条分片换新签名，播放器重试立刻拿到新地址)。"""
    added = 0
    with ch.lock:
        for dur, pdt, url in segs:
            key = _seg_key(url, pdt)
            if key in ch.segments:
                ch.segments[key][3] = url
                continue
            ch.seq += 1
            ch.segments[key] = [ch.seq, dur, pdt, url]
            ch.order.append(key)
            added += 1
        while len(ch.order) > MAX_SEGS:
            ch.segments.pop(ch.order.popleft(), None)
        if tags is not None:
            ch.tag_lines = tags
        if keys is not None:
            ch.key_urls = dict(keys)
        if version:
            ch.version = version
        ch.last_error = ''
    if added:
        _log('%s +%d 片' % (ch.slug, added))
    return True


def fetch_media_playlist(url, timeout, headers=None):
    """拉播放列表; 是主表(EXT-X-STREAM-INF)就展开第一条子流再拉一次。
    返回 (最终地址, 文本)。JCE 链路按 v11.4 带 UID/qqlive 头。"""
    h = headers or {
        'User-Agent': UA, 'Referer': 'https://live.cctv.cn/',
        'Accept': 'application/vnd.apple.mpegurl,application/json,*/*'}
    st, body, hdrs = _http('GET', url, h, None, timeout)
    if st < 200 or st >= 300:
        raise RuntimeError('playlist HTTP %d' % st)
    final = _final_url(hdrs, url)
    text = body.decode('utf-8', 'replace')
    if '#EXT-X-STREAM-INF' in text:
        lines = text.splitlines()
        for i, ln in enumerate(lines):
            if ln.strip().startswith('#EXT-X-STREAM-INF'):
                for j in range(i + 1, len(lines)):
                    s = lines[j].strip()
                    if s and not s.startswith('#'):
                        sub = urllib.parse.urljoin(final, s)
                        st2, body2, hdrs2 = _http('GET', sub, h, None, timeout)
                        if st2 < 200 or st2 >= 300:
                            raise RuntimeError('variant HTTP %d' % st2)
                        return _final_url(hdrs2, sub), body2.decode('utf-8', 'replace')
                break
    return final, text


def _bounded_fetch(fn, timeout):
    """有界执行: 在工作线程里跑 fn, 主线程只等 timeout 秒。

    http.client 的 read() 在"响应头正常、响应体断流/挂起"时不受 socket 超时
    约束(最坏可阻塞 30s)。单地址场景(JCE)无法竞速, 就用有界等待把挂起的
    请求丢在后台——刷新线程按时失败回到循环里, 停摆只影响窗口推进,
    不影响窗口内分片可播(stale-while-refresh)。fn 抛的异常原样带出
    (DeadHostError 等上游信号不丢)。"""
    box = {}

    def work():
        try:
            box['ok'] = fn()
        except Exception as e:
            box['err'] = e

    t = threading.Thread(target=work)
    t.daemon = True
    t.start()
    t.join(timeout)
    if 'ok' in box:
        return box['ok']
    raise box.get('err') or RuntimeError('fetch timeout')


def jce_refresh(ch):
    # v11.4: JCE 播放列表必须带 UID=qqlive guid；时间窗也对齐 v11.4。
    ch.headers = _jce_playlist_headers()
    now = int(time.time())

    def _job():
        url = jce_timeshift_url(ch.pid, ch.sid,
                                now - JCE_LIVE_PAST_SEC, now + JCE_LIVE_FUTURE_SEC, ch.defn)
        last = None
        for cand in _jce_playback_candidates(url):
            try:
                return fetch_media_playlist(cand, HTTP_TIMEOUT, ch.headers)
            except Exception as e:
                last = e
        raise last or RuntimeError('jce playlist failed')

    final, text = _bounded_fetch(_job, JCE_TIMEOUT + HTTP_TIMEOUT + 3)
    segs, tags, keys, version = parse_m3u8(text, final)
    if not segs:
        raise RuntimeError('empty playlist')
    return append_segments(ch, segs, tags, keys, version)


def bk_refresh(ch):
    """bkliveinfo 兜底。签名 URL 短时效，过期/风控会回 403。
    切到 bk 时必须清掉 JCE 的 UID 头，否则分片请求会带错头被 403。

    多地址并行竞速。部分 CDN 节点会"响应头正常、响应体断流或挂起"，
    http.client 的 read() 不遵守 socket 超时，单次可阻塞 30s；串行试地址时
    一个坏节点就卡住整个刷新。竞速下好节点先回来就用它，挂起的请求丢后台；
    失败主机按类型进冷却(403 是签名问题不冷却主机，599/断读/超时才冷却)。
    两轮之间重取 bk_playurls 换新签名。总预算 BK_DEADLINE 秒。"""
    ch.headers = {
        'User-Agent': UA, 'Referer': 'https://live.cctv.cn/',
        'Accept': 'application/vnd.apple.mpegurl,application/json,*/*'}
    now = time.time()
    if now - ch.bk_urls_time > BK_URL_TTL or not ch.bk_urls:
        ch.bk_urls = bk_playurls(ch.sid, ch.pid, ch.defn)
        ch.bk_urls_time = now
        _log('%s bkliveinfo 拿到 %d 个地址' % (ch.slug, len(ch.bk_urls)))
    last_err = ''
    deadline = time.time() + BK_DEADLINE
    for round_no in range(2):
        if time.time() >= deadline:
            break
        try:
            if round_no == 0:
                urls = ch.bk_urls
            else:
                urls = bk_playurls(ch.sid, ch.pid, ch.defn)
                ch.bk_urls = urls
                ch.bk_urls_time = time.time()
        except Exception as e:
            last_err = str(e)
            ch.bk_urls = []
            continue
        if not urls:
            continue
        # 冷却中的主机排到最后(不永久拉黑, 给翻身机会)
        bad = dict((h, t) for h, t in ch.bad_hosts.items() if t > now)
        ch.bad_hosts = bad
        urls = sorted(urls, key=lambda u: 1 if _host_of(u) in bad else 0)
        got, err = _race_playlists(urls, BK_PLAYLIST_TIMEOUT, deadline, ch)
        if got:
            segs, tags, keys, version = got
            return append_segments(ch, segs, tags, keys, version)
        if err:
            last_err = err
    raise RuntimeError(last_err[:120] or 'bk playlist failed')


def _race_playlists(urls, timeout, deadline, ch):
    """并行拉多个播放列表, 返回 (首个成功结果, 汇总错误)。

    成功结果 = (segs, tags, keys, version)。黑洞节点挂多久都不影响:
    只要有一个节点先回来就用它。网络级失败(599/断读/超时)给主机记冷却。
    """
    box = {}
    done = threading.Event()
    lock = threading.Lock()

    def work(u):
        try:
            final, text = fetch_media_playlist(u, timeout)
            segs, tags, keys, version = parse_m3u8(text, final)
            if not segs:
                raise RuntimeError('empty playlist')
            with lock:
                if not done.is_set():
                    box['ok'] = (segs, tags, keys, version)
                    done.set()
        except Exception as e:
            msg = str(e)
            low = msg.lower()
            if '599' in msg or 'incompleteread' in low or 'timeout' in low \
                    or 'timed out' in low or 'reset' in low:
                with lock:
                    ch.bad_hosts[_host_of(u)] = time.time() + BK_HOST_COOLDOWN
            with lock:
                if 'err' not in box:
                    box['err'] = msg[:100]
        finally:
            with lock:
                box['active'] = box.get('active', 1) - 1

    box['active'] = len(urls)
    threads = []
    for u in urls:
        t = threading.Thread(target=work, args=(u,))
        t.daemon = True
        t.start()
        threads.append(t)
    # 三个出口: 有节点成功 / 所有节点都有结果(成败都算) / 软超时或 deadline。
    # 三个出口缺一不可: 少后两个, 一个节点挂起就会把刷新线程拖满预算。
    end = min(deadline, time.time() + BK_RACE_TIMEOUT)
    while time.time() < end and not done.is_set():
        with lock:
            if box['active'] <= 0:
                break
        time.sleep(0.05)
    if 'ok' in box:
        return box['ok'], ''
    if not box.get('err'):
        # 全部节点都还在挂(没来得及抛): 补一个合成错误, 让上层/diag 有东西可看
        box['err'] = 'bk all stalled'
    return None, box.get('err', '')


def refresh_native(ch):
    if ch.mode == 'bk':
        try:
            return bk_refresh(ch)
        except Exception as e:
            # FORCE_BK 频道的 jce CDN 已确认是死链，再 fallback 只会白等
            if ch.jce_dead:
                raise
            _log('%s bk failed (%s), fallback jce' % (ch.slug, e))
            ch.mode = 'jce'
            return jce_refresh(ch)
    try:
        return jce_refresh(ch)
    except DeadHostError:
        ch.jce_dead = True
        ch.mode = 'bk'
        _log('%s JCE 坏域名, 切 bkliveinfo' % ch.slug)
        return bk_refresh(ch)
    except Exception as e:
        # v11.4 身份/签名口径变更后，旧插件的 JCE 会直接 bad response；
        # 任何 JCE 失败都应走 bkliveinfo，而不是让整路没有切片。
        _log('%s JCE 失败(%s), 切 bkliveinfo' % (ch.slug, str(e)[:80]))
        ch.mode = 'bk'
        return bk_refresh(ch)


def refresh_once(ch):
    t0 = time.time()
    try:
        ok = refresh_native(ch)
        if ok:
            ch.last_ok = time.time()
        _log('refresh %s: ok=%s %.2fs segs=%d' % (ch.slug, ok, time.time() - t0, len(ch.order)))
        return ok
    except Exception as e:
        ch.last_error = ('%s: %s' % (type(e).__name__, e))[:120]
        _log('refresh %s: FAIL %.2fs %s' % (ch.slug, time.time() - t0, ch.last_error))
        return False
    finally:
        # stale-while-refresh: 无论刷新成败都预取已在窗口中的段。
        # 刷新停摆(上游403/DNS 超时)期间，播放器请求直接命中本地缓存，
        # 不回源、不 403，停摆只影响"窗口不再推进"，不影响"已有段可播"
        if TS_CACHE.enabled():
            try:
                prefetch_segments(ch)
            except Exception:
                pass


def refresh_loop(ch):
    fails = 0
    while time.time() - ch.last_access < IDLE_TIMEOUT:
        ok = refresh_once(ch)
        fails = 0 if ok else fails + 1
        # 频控是暂时性的: 用短退避快速重试, 不要用 FAIL_COOLDOWN 把频道锁死
        # (那会让用户点台时长时间打不开)。来自 ysp-live v9.5 限频修复版。
        if not ok and is_rate_limit_error(ch.last_error):
            time.sleep(3.0)
        else:
            time.sleep(REFRESH_INTERVAL if fails < 3 else FAIL_COOLDOWN)
    _log('%s 无人观看, 停刷' % ch.slug)


def ensure_channel(ch):
    ch.last_access = time.time()
    with ch.lock:
        if ch._starting:
            return
        need_fetch = not ch.order
        need_thread = ch.thread is None or not ch.thread.is_alive()
        if need_fetch or need_thread:
            ch._starting = True
        else:
            return
    try:
        if need_fetch:
            refresh_once(ch)
        if need_thread:
            ch.thread = threading.Thread(target=refresh_loop, args=(ch,))
            ch.thread.daemon = True
            ch.thread.start()
    finally:
        with ch.lock:
            ch._starting = False


def _start_channel(ch):
    """后台起刷新线程，立刻返回，不阻塞当前请求。"""
    ch.last_access = time.time()
    thread = threading.Thread(target=ensure_channel, args=(ch,))
    thread.daemon = True
    thread.start()
    return thread


# ---------------------------------------------------------------- 预取
_PREFETCH_COUNT = 28        # 预取上限: 覆盖播放窗口(16) + 余量
_PREFETCH_MARGIN = 8        # 窗口外多备几片(防播放器定位偏移)
_PREFETCH_DELAY = 0.12      # 预取间隔，避免瞬间打爆 CDN 触发风控


def prefetch_segments(ch):
    """后台预下载切片: 按播放窗口(最旧在前, 播放器从 MEDIA-SEQUENCE 开始消费)
    补齐缓存，网络抖动不再传导成 503 断流。"""
    with ch.lock:
        keys = [k for k in ch.order if k in ch.segments]
        scope = keys[-(PLAYLIST_WINDOW + HOLDBACK + _PREFETCH_MARGIN):]
        # 尾部 holdback 片可能还没落地，不预取
        if HOLDBACK and len(scope) > HOLDBACK + 1:
            scope = scope[:-HOLDBACK]
        todo = []
        for k in scope:
            if len(todo) >= _PREFETCH_COUNT:
                break
            url = ch.segments[k][3]
            if TS_CACHE.get(url) is not None or k in ch._prefetching:
                continue
            ch._prefetching.add(k)
            todo.append((k, url, dict(ch.headers or {'User-Agent': UA})))
    if not todo:
        return
    # 每频道同时只跑一轮派发，慢网下也不会叠出几十个下载线程
    with ch.lock:
        if ch._prefetch_running:
            return
        ch._prefetch_running = True

    def pull(k, url, headers):
        try:
            st, body, _ = _http('GET', url, headers, None, SEG_TIMEOUT, binary=True)
            if 200 <= st < 300 and body:
                TS_CACHE.put(url, body)
        except Exception:
            pass
        finally:
            with ch.lock:
                ch._prefetching.discard(k)

    def dispatch():
        try:
            # 3 线程并行: 串行 12 片约 7s，慢于 2s 刷新间隔会漏预取最新段
            for i in range(0, len(todo), 3):
                batch = todo[i:i + 3]
                threads = [threading.Thread(target=pull, args=item, daemon=True) for item in batch]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join(timeout=SEG_TIMEOUT + 5)
                time.sleep(_PREFETCH_DELAY)
        finally:
            with ch.lock:
                ch._prefetch_running = False

    threading.Thread(target=dispatch, daemon=True).start()


# ================================================================ 播放列表

def _rewrite_key_uri(line, key_urls, slug, port):
    """把 EXT-X-KEY 等标签里的 URI= 改写成本地 /key 地址——
    否则播放器会以 127.0.0.1 代理为基准解析相对路径，请求不存在的路由。"""
    if 'URI="' not in line:
        return line

    def repl(m):
        orig = m.group(2)
        absu = key_urls.get(orig)
        if not absu:
            return m.group(0)
        return m.group(1) + 'http://127.0.0.1:%d/key/%s?u=%s' % (
            port, slug, urllib.parse.quote(absu, safe='')) + m.group(3)

    return re.sub(r'(URI=")([^"]+)(")', repl, line)


def render_playlist(ch, mode, holdback, port):
    """滚动播放列表: 取窗口末尾 PLAYLIST_WINDOW 片(贴直播沿)，尾部 holdback
    片不播。proxy 模式分片地址给本地代理；redirect 模式直接给 CDN 地址。"""
    with ch.lock:
        keys = [k for k in ch.order if k in ch.segments]
        segs = [ch.segments[k] for k in keys]
        tag_lines = list(ch.tag_lines)
        key_urls = dict(ch.key_urls)
        version = ch.version or 3
    if not segs:
        return None
    if holdback and len(segs) > holdback + 1:
        window = segs[-(PLAYLIST_WINDOW + holdback):-holdback]
    else:
        window = segs[-PLAYLIST_WINDOW:]
    if not window:
        return None
    target = max(6, int(max(seg[1] for seg in window) + 0.5))
    out = ['#EXTM3U',
           '#EXT-X-VERSION:%d' % max(3, version),
           '#EXT-X-TARGETDURATION:%d' % target,
           '#EXT-X-MEDIA-SEQUENCE:%d' % window[0][0],
           '#EXT-X-DISCONTINUITY-SEQUENCE:0',
           '#EXT-X-START:TIME-OFFSET=-15.0']
    for tl in tag_lines:
        out.append(_rewrite_key_uri(tl, key_urls, ch.slug, port) if mode == 'proxy' else tl)
    for seq, dur, pdt, url in window:
        if pdt:
            out.append('#EXT-X-PROGRAM-DATE-TIME:' + pdt)
        out.append('#EXTINF:%.3f,' % dur)
        if mode == 'proxy':
            out.append('http://127.0.0.1:%d/seg/%s/%d' % (port, ch.slug, seq))
        else:
            out.append(url)
    return '\n'.join(out) + '\n'


def _upstream_url(ch):
    """拿到官方可直接播放的 m3u8 地址(不改分片、不经过代理)。
    按频道当前模式先试，失败再试另一种；都失败返回空。"""
    now = int(time.time())
    order = ['bk', 'jce'] if ch.mode == 'bk' else ['jce', 'bk']
    for mode in order:
        if mode == 'jce' and ch.jce_dead:
            continue
        try:
            if mode == 'bk':
                for u in bk_playurls(ch.sid, ch.pid, ch.defn):
                    if u:
                        return u
            else:
                return jce_timeshift_url(ch.pid, ch.sid, now - WINDOW, now, ch.defn)
        except Exception as error:
            _log('%s upstream %s failed: %s' % (ch.slug, mode, error))
    return ''


# ================================================================ 本地极简 HTTP 服务
# 只发清单和分片代理, 不启动额外进程; 用裸 socket 实现, 避免额外依赖。

_SERVER = None
_SERVER_PORT = DEFAULT_PORT
_SERVER_LOCK = threading.Lock()

_REASONS = {200: 'OK', 302: 'Found', 400: 'Bad Request', 404: 'Not Found',
            500: 'Internal Server Error', 503: 'Service Unavailable'}


def _index_html():
    rows = ''.join('<li style="margin:6px 0"><img src="/logo/%s.png" width="30" height="30" '
                   'style="vertical-align:middle;margin-right:8px;border-radius:5px">'
                   '<a href="/%s.m3u8">%s</a> <span>/%s.m3u8</span></li>'
                   % (c[0], c[0], c[1], c[0]) for c in CHANNELS)
    return ('<!DOCTYPE html><html><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            '<title>央视频直播</title></head><body>'
            '<h3>央视频直播 · %d 路</h3><p>本页由插件内嵌代理提供，/diag 看状态。</p><ul>%s</ul>'
            '</body></html>' % (len(CHANNELS), rows))


def _diag():
    now = time.time()
    d = _logo_cache_dir()
    with _LOGO_LOCK:
        cached, failed = len(_LOGO_MEM), len(_LOGO_FAIL)
    lines = ['ysp-fongmi port=%d mode=%s wait=%ds' % (_SERVER_PORT, LIVE_MODE, WAIT_FIRST),
             'logo mode=%s total=%d builtin=%d cached=%d failed=%d dir=%s' % (
                 LOGO_MODE, len(CHANNEL_ORDER), len(LOGO_LOCAL), cached, failed, d or '-'),
             TS_CACHE.stats(), '']
    for slug in CHANNEL_ORDER:
        ch = CHANNEL_MAP[slug]
        age = ('%ds' % int(now - ch.last_ok)) if ch.last_ok else 'never'
        lines.append('%-12s mode=%-4s segs=%-3d last_ok=%-6s err=%s'
                     % (slug, ch.mode, len(ch.order), age, ch.last_error))
    return '\n'.join(lines) + '\n'


def _extinf(slug, name, port=None):
    logo = _logo_url(slug, port)
    tvg = _safe(_epg_id(slug, name))
    return ('#EXTINF:-1 tvg-id="%s" tvg-name="%s" group-title="%s"%s,%s'
            % (tvg, tvg, _safe(_group_name(slug)),
               (' tvg-logo="%s"' % logo) if logo else '', _safe(name)))


def _m3u_all():
    base = 'http://127.0.0.1:%d' % _SERVER_PORT
    out = ['#EXTM3U']
    for slug, name, _s, _p, _d in CHANNELS:
        out.append(_extinf(slug, name, _SERVER_PORT))
        out.append('%s/%s.m3u8' % (base, slug))
    return '\n'.join(out) + '\n'


# ---------------------------------------------------------------- 路由

def _seg_route(slug, seq_raw):
    """分片代理: 缓存命中直接回; 未命中带指数退避重试，且每次重试重读
    刷新线程换好的新 URL(签名自愈)。403 不踢分片等自愈; 404/410 确认死链
    才踢，否则重试时 seq 已消失，播放器退避耗尽直接断流。"""
    ch = CHANNEL_MAP.get(slug)
    if ch is None:
        return 404, 'text/plain; charset=utf-8', ('未知频道 ' + slug).encode('utf-8')
    try:
        seq = int(seq_raw)
    except (TypeError, ValueError):
        return 400, 'text/plain; charset=utf-8', b'ysp: bad seq'
    ch.last_access = time.time()
    key = None
    url = None
    with ch.lock:
        for k in ch.order:
            seg = ch.segments.get(k)
            if seg and seg[0] == seq:
                key, url = k, seg[3]
                break
    if not url:
        _log('chunk miss slug=%s seq=%s' % (slug, seq))
        return 503, 'text/plain; charset=utf-8', b'ysp: seg expired'
    cached = TS_CACHE.get(url)
    if cached is not None:
        return 200, 'video/mp2t', cached, {'Cache-Control': 'no-cache, no-store'}
    headers = dict(ch.headers or {'User-Agent': UA})
    # 候选地址: 原地址 + 同路径换已知 bk 主机。bk 分片路径不含签名
    # (主机/稳定名.ts), 403 多为节点不匹配、599 多为节点黑洞, 换节点即可自愈;
    # JCE 频道没有备用主机表, 保持单地址重试。
    candidates = [url]
    if ch.bk_urls:
        try:
            p = urllib.parse.urlsplit(url)
            name = p.path.rstrip('/').split('/')[-1]
            if name and p.scheme and p.netloc:
                seen = {p.netloc.lower()}
                for bu in ch.bk_urls:
                    h = _host_of(bu)
                    if h and h not in seen:
                        seen.add(h)
                        candidates.append(urllib.parse.urlunsplit(
                            (p.scheme, h, '/' + name, '', '')))
        except Exception:
            pass
    status, body = 599, b''
    for attempt in range(max(SEG_RETRIES, len(candidates) + 1)):
        if attempt:
            time.sleep(min(0.5 * (2 ** (attempt - 1)), 2.5))
            with ch.lock:
                fresh = ch.segments.get(key)
                if fresh:
                    url = fresh[3]
                    candidates[0] = url   # 重读刷新线程换好的新 URL
        try:
            u = candidates[attempt % len(candidates)]
            status, body, _ = _http('GET', u, headers, None, SEG_TIMEOUT, binary=True)
        except Exception as error:
            status, body = 599, ('%s: %s' % (type(error).__name__, error)).encode('utf-8', 'ignore')
        if 200 <= status < 300 and body:
            break
        if status in (404, 410) and attempt == 0:
            break   # 原地址确认死链才停止; 换主机后的 404 不踢片
    if status == 599 or status >= 500 or status in (408, 425, 429):
        _log('chunk temp slug=%s seq=%s HTTP %d' % (slug, seq, status))
        return 503, 'text/plain; charset=utf-8', \
            ('ysp: seg temp HTTP %d' % status).encode('utf-8')
    if status == 403:
        _log('chunk 403 slug=%s seq=%s' % (slug, seq))
        return 503, 'text/plain; charset=utf-8', b'ysp: seg 403'
    if status < 200 or status >= 300:
        with ch.lock:
            if key in ch.segments:
                try:
                    ch.order.remove(key)
                except ValueError:
                    pass
                ch.segments.pop(key, None)
        return 503, 'text/plain; charset=utf-8', \
            ('ysp: seg HTTP %d' % status).encode('utf-8')
    if not body:
        return 503, 'text/plain; charset=utf-8', b'ysp: seg empty'
    TS_CACHE.put(url, body)
    mime = 'video/mp2t' if body[:1] == b'\x47' else 'application/octet-stream'
    return 200, mime, body, {'Cache-Control': 'no-cache, no-store'}


def _key_route(slug, url):
    ch = CHANNEL_MAP.get(slug)
    if ch is None:
        return 404, 'text/plain; charset=utf-8', ('未知频道 ' + slug).encode('utf-8')
    if not url or not url.startswith('http'):
        return 400, 'text/plain; charset=utf-8', b'ysp: bad key url'
    ch.last_access = time.time()
    cached = TS_CACHE.get(url)
    if cached is not None:
        return 200, 'application/octet-stream', cached, {'Cache-Control': 'no-cache, no-store'}
    st, body, _ = _http('GET', url, dict(ch.headers or {'User-Agent': UA}),
                        None, SEG_TIMEOUT, binary=True)
    if 200 <= st < 300 and body:
        TS_CACHE.put(url, body)
        return 200, 'application/octet-stream', body, {'Cache-Control': 'no-cache, no-store'}
    return 503, 'text/plain; charset=utf-8', ('ysp: key HTTP %d' % st).encode('utf-8')


def _playlist_route(slug):
    """直播播放列表: 后台起刷新，最多等 WAIT_FIRST 秒拿到首帧就吐滚动窗口；
    取不到就回 503 让播放器退避重试(直播列表播放器会反复拉)。"""
    ch = CHANNEL_MAP.get(slug)
    if ch is None:
        return 404, 'text/plain; charset=utf-8', ('未知频道 ' + slug).encode('utf-8')
    ch.last_access = time.time()
    with ch.lock:
        ready = bool(ch.order)
    if not ready:
        _start_channel(ch)
    deadline = time.time() + WAIT_FIRST
    while time.time() < deadline:
        with ch.lock:
            if ch.order:
                break
        time.sleep(0.15)
    pl = render_playlist(ch, LIVE_MODE, HOLDBACK, _SERVER_PORT)
    if not pl:
        detail = ch.last_error or '抓取中'
        return 503, 'text/plain; charset=utf-8', \
            ('ysp: 暂无数据 %s | %s' % (slug, detail)).encode('utf-8')
    return 200, 'application/vnd.apple.mpegurl', pl.encode('utf-8'), \
        {'Cache-Control': 'no-cache, no-store'}


def _route(method, path, query):
    if path in ('/', '/index.html'):
        return 200, 'text/html; charset=utf-8', _index_html().encode('utf-8')
    if path == '/health':
        return 200, 'text/plain; charset=utf-8', b'ok'
    if path == '/diag':
        return 200, 'text/plain; charset=utf-8', _diag().encode('utf-8')
    if path in ('/all.m3u', '/all.m3u8'):
        return 200, 'application/vnd.apple.mpegurl', _m3u_all().encode('utf-8')
    m = re.match(r'^/logo/([A-Za-z0-9_]+)\.png$', path)
    if m:
        data = _logo_bytes(m.group(1))
        if not data:
            return 200, 'image/png', _BLANK_PNG, {'cache': 'no-cache'}
        return 200, 'image/png', data, {'cache': 'max-age=86400'}
    m = re.match(r'^/seg/([A-Za-z0-9_]+)/([0-9]{1,9})$', path)
    if m:
        return _seg_route(m.group(1), m.group(2))
    m = re.match(r'^/key/([A-Za-z0-9_]+)$', path)
    if m:
        u = (query.get('u') or [''])[0]
        return _key_route(m.group(1), urllib.parse.unquote(u))
    m = re.match(r'^/([A-Za-z0-9_]+)\.m3u8$', path)
    if m:
        return _playlist_route(m.group(1))
    return 404, 'text/plain; charset=utf-8', b'not found'


class _MiniServer(threading.Thread):
    daemon = True

    def __init__(self, host, port):
        threading.Thread.__init__(self)
        self.alive = False
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind((host, port))
        self.sock.listen(64)
        self.alive = True

    def run(self):
        while self.alive:
            try:
                cs, _addr = self.sock.accept()
            except Exception:
                break
            t = threading.Thread(target=self._serve, args=(cs,))
            t.daemon = True
            t.start()

    def _serve(self, cs):
        try:
            cs.settimeout(20)
            data = b''
            while b'\r\n\r\n' not in data and len(data) < 8192:
                chunk = cs.recv(2048)
                if not chunk:
                    break
                data += chunk
            if not data:
                return
            first = data.split(b'\r\n', 1)[0].decode('latin-1', 'replace')
            parts = first.split(' ')
            if len(parts) < 2:
                return
            uri = parts[1]
            pu = urllib.parse.urlparse(uri)
            query = urllib.parse.parse_qs(pu.query)
            r = _route(parts[0].upper(), pu.path, query)
            extra = {}
            if len(r) == 4:
                code, ctype, body, extra = r
            else:
                code, ctype, body = r
            head = ('HTTP/1.1 %d %s\r\nContent-Type: %s\r\nContent-Length: %d\r\n'
                    'Access-Control-Allow-Origin: *\r\nCache-Control: %s\r\n'
                    'Connection: close\r\n\r\n'
                    % (code, _REASONS.get(code, 'OK'), ctype, len(body),
                       extra.get('cache', 'no-cache')))
            cs.sendall(head.encode('latin-1') + body)
        except Exception:
            pass
        finally:
            try:
                cs.close()
            except Exception:
                pass

    def stop(self):
        self.alive = False
        try:
            self.sock.close()
        except Exception:
            pass


def _ensure_server(prefer=None):
    """返回可用端口; 起不来返回 None。"""
    global _SERVER, _SERVER_PORT
    with _SERVER_LOCK:
        if _SERVER is not None and _SERVER.alive:
            return _SERVER_PORT
        start = int(prefer or DEFAULT_PORT)
        for p in range(start, start + 12):
            try:
                srv = _MiniServer('127.0.0.1', p)
            except Exception:
                continue
            srv.start()
            _SERVER = srv
            _SERVER_PORT = p
            _log('本地 HLS 代理: http://127.0.0.1:%d/' % p)
            return p
        _log('本地 HLS 代理启动失败')
        return None


# ================================================================ Spider

def _slug_of(v):
    s = str(v or '').strip()
    if '://' in s:
        s = s.split('://', 1)[1]
    s = s.split('?', 1)[0]
    if '/' in s:
        s = s.split('/', 1)[0]
    if '.' in s:
        s = s.split('.', 1)[0]
    return s


def _ext_json(extend):
    if isinstance(extend, dict):
        return extend
    try:
        d = json.loads(extend or '{}')
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _vod(ch):
    item = {'vod_id': ch.slug, 'vod_name': ch.name, 'vod_remarks': '直播',
            'type_name': _group_name(ch.slug)}
    logo = _logo_url(ch.slug)
    if logo:
        item['vod_pic'] = logo
    return item


class Spider(_BaseSpider):

    def __init__(self):
        self._port = DEFAULT_PORT
        self._live_fmt = _LIVE_FMT

    def init(self, extend=''):
        global LOGO_MODE, LOGO_PREFETCH, LIVE_MODE, EPG_XML, HOLDBACK, WAIT_FIRST
        global DIRECT, _LIVE_FMT
        ext = _ext_json(extend)
        if ext.get('port'):
            try:
                self._port = int(ext['port'])
            except Exception:
                self._port = DEFAULT_PORT
        if str(ext.get('live', '')).lower() in ('txt', 'm3u'):
            self._live_fmt = str(ext['live']).lower()
        _LIVE_FMT = self._live_fmt
        mode = str(ext.get('logo', '')).lower()
        if mode in ('local', 'remote', 'off'):
            LOGO_MODE = mode
        if ext.get('logo_prefetch') is not None:
            LOGO_PREFETCH = bool(ext.get('logo_prefetch'))
        lm = str(ext.get('live_mode', '')).lower()
        if lm in ('proxy', 'redirect'):
            LIVE_MODE = lm
        epg = str(ext.get('epg_xml', EPG_XML) or '')
        EPG_XML = epg
        try:
            HOLDBACK = max(0, int(ext.get('holdback', HOLDBACK)))
        except (TypeError, ValueError):
            HOLDBACK = 1
        try:
            WAIT_FIRST = max(3.0, float(ext.get('wait') or WAIT_FIRST))
        except (TypeError, ValueError):
            WAIT_FIRST = 12.0
        try:
            TS_CACHE.configure(float(ext.get('ts_cache_mb', TS_CACHE_MB)))
        except (TypeError, ValueError):
            TS_CACHE.configure(TS_CACHE_MB)
        DIRECT = bool(ext.get('direct', False))
        _NET.bind(self)
        _ensure_server(self._port)
        _logo_prefetch_start()
        return None

    def getName(self):
        return '央视频直播'

    def getDependence(self):
        # 只用标准库(urllib / struct / gzip)，不依赖 pycryptodome、cryptography
        return []

    def isVideoFormat(self, url):
        return True

    def manualVideoCheck(self):
        return False

    def action(self, action):
        # 部分壳(TVBox/fongmi/OK影视)初始化时会调用 action，返回 dict 即可
        return {}

    def homeContent(self, filter):
        classes = [{'type_id': tid, 'type_name': name} for tid, name in GROUP_DEFS]
        lst = [_vod(CHANNEL_MAP[s]) for s in CHANNEL_ORDER]
        return {'class': classes, 'list': lst}

    def homeVideoContent(self):
        return {'list': [_vod(CHANNEL_MAP[s]) for s in CHANNEL_ORDER]}

    def categoryContent(self, tid, pg, filter, extend):
        tid = str(tid or 'all')
        lst = [_vod(CHANNEL_MAP[s]) for s in CHANNEL_ORDER
               if tid in ('', 'all') or tid in _classify(s)]
        return {'list': lst, 'page': 1, 'pagecount': 1, 'limit': len(lst), 'total': len(lst)}

    def detailContent(self, ids):
        slug = _slug_of(ids[0] if isinstance(ids, (list, tuple)) and ids else ids)
        ch = CHANNEL_MAP.get(slug)
        if ch is None:
            return {'list': []}
        item = _vod(ch)
        item['vod_content'] = '%s · 央视频直播（插件内嵌代理，播放器经本地代理取央视分片）' % ch.name
        item['vod_play_from'] = '央视频'
        item['vod_play_url'] = '直播$ysp://%s' % slug
        return {'list': [item]}

    def searchContent(self, key, quick, pg='1'):
        key = str(key or '').strip()
        lst = [_vod(CHANNEL_MAP[s]) for s in CHANNEL_ORDER
               if key and (key in CHANNEL_MAP[s].name or key.lower() in s)]
        return {'list': lst, 'page': 1, 'pagecount': 1}

    def playerContent(self, flag, id, vipFlags=None):
        slug = _slug_of(id)
        ch = CHANNEL_MAP.get(slug)
        port = _ensure_server(self._port)
        if ch is None:
            return {'parse': 0, 'jx': 0, 'url': slug}
        ensure_channel(ch)
        if port:
            return {'parse': 0, 'jx': 0,
                    'url': 'http://127.0.0.1:%d/%s.m3u8' % (port, slug),
                    'format': 'application/x-mpegURL',
                    'header': {'User-Agent': UA, 'Referer': 'https://live.cctv.cn/'}}
        # 兜底1: 本地服务起不来, 直接给官方地址(能播, 但窗口走完会断)
        u = _upstream_url(ch)
        if u:
            return {'parse': 0, 'jx': 0, 'url': u,
                    'format': 'application/x-mpegURL',
                    'header': {'User-Agent': UA, 'Referer': 'https://live.cctv.cn/'}}
        # 兜底2: 时移地址开 3 小时窗口(仅 JCE 存活频道)
        try:
            if not ch.jce_dead:
                now = int(time.time())
                return {'parse': 0, 'jx': 0,
                        'url': jce_timeshift_url(ch.pid, ch.sid, now - WINDOW, now + 3600 * 3, ch.defn),
                        'format': 'application/x-mpegURL',
                        'header': {'User-Agent': UA}}
        except Exception as e:
            return {'parse': 0, 'jx': 0, 'url': slug, 'desc': str(e)[:60]}
        return {'parse': 0, 'jx': 0, 'url': slug, 'desc': 'no upstream'}

    def liveContent(self, url):
        """直播配置: groups 为空 + api 指向本文件时, App 会调这里取列表文字。"""
        port = _ensure_server(self._port) or self._port
        if self._live_fmt == 'txt':
            out = []
            last = None
            for slug, name, _s, _p, _d in CHANNELS:
                g = _group_name(slug)
                if g != last:
                    out.append('%s,#genre#' % g)
                    last = g
                out.append('%s,http://127.0.0.1:%d/%s.m3u8' % (name, port, slug))
            return '\n'.join(out) + '\n'
        head = '#EXTM3U'
        if EPG_XML:
            head = '#EXTM3U tvg-url="%s" x-tvg-url="%s"' % (EPG_XML, EPG_XML)
        out = [head]
        for slug, name, _s, _p, _d in CHANNELS:
            out.append(_extinf(slug, name, port))
            out.append('http://127.0.0.1:%d/%s.m3u8' % (port, slug))
        return '\n'.join(out) + '\n'

    def destroy(self):
        # 不主动关本地服务, 下次 init 复用同一个端口; 停掉所有刷新线程
        for ch in CHANNEL_MAP.values():
            ch.last_access = 0.0
        return None

