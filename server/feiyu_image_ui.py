#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""feiyu 生图台 —— 主人人工用的本地网页生图界面（127.0.0.1:18084）

为什么不直接打 xhy：所有出图都走 18082 的 MCP `gen_image`，白拿那一侧的
  · 拒单闸（R18 / 真人指向词）
  · 洗图硬闸（剥 C2PA/元数据，像素零差）
  · 批次目录（同 subject 连出两单不覆盖）
  · 角色自动锁定（画大肥鱼自动挂 refA + 中文外观锚）
  · 回传服务器（写进「她」能发 QQ 的那条腿）
界面自己只干三件事：拼提示词、显示图、把本地路径喂回来。

安全边界
  · 只绑 127.0.0.1（不监听 0.0.0.0，外部摸不到）
  · GET /api/img 只吐 OUT_BASE 内的文件（resolve + relative_to，防目录穿越）
  · POST /api/upload 只写 XHY_REF_DIR/ui/ 且扩展名白名单 —— 等于给 18082 的
    参考图闸开一个「上传口」，闸本身一行没改
  · 这个进程不知道 API key 长什么样：key 只在 18082 进程里
"""
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

HERE = Path(__file__).resolve().parent
WORKSPACE = Path(os.environ.get('FEIYU_IMAGE_WORKSPACE') or r'G:\生图工作盘')
OUT_BASE = WORKSPACE / 'ComfyUI_output' / '肥鱼OS'
REF_DIR = WORKSPACE / '肥鱼角色参考'
UP_SUB = 'ui'                                     # 上传的参考图落 REF_DIR/ui/
UP_MAX_BYTES = 12 * 1024 * 1024
UP_EXTS = {'.png', '.jpg', '.jpeg', '.webp'}

UI_HOST = '127.0.0.1'
UI_PORT = int(os.environ.get('FEIYU_IMAGE_UI_PORT') or 18084)
MCP_URL = os.environ.get('FEIYU_IMAGE_MCP') or 'http://127.0.0.1:18082/mcp'
GEN_TIMEOUT = int(os.environ.get('FEIYU_IMAGE_UI_TIMEOUT') or 900)
MIN_GAP = 3.2                                     # 模块侧 MIN_SEND_INTERVAL=3.0(只对成功单生效)


# ══ MCP 客户端（18082）═════════════════════════════════════
class Mcp:
    def __init__(self):
        self.sid = None
        self.n = 0
        self.lock = threading.Lock()
        self.last_ok = 0.0

    def _post(self, payload, timeout):
        h = {'Content-Type': 'application/json', 'Accept': 'application/json'}
        if self.sid:
            h['Mcp-Session-Id'] = self.sid
        req = urllib.request.Request(MCP_URL, data=json.dumps(payload).encode('utf-8'),
                                     headers=h, method='POST')
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.status, r.headers, r.read().decode('utf-8', 'replace')
        except urllib.error.HTTPError as e:
            return e.code, e.headers, e.read().decode('utf-8', 'replace')
        except Exception as e:                    # noqa: BLE001
            return 0, {}, json.dumps({'transport_error': str(e)})

    def rpc(self, method, params, timeout=60):
        self.n += 1
        msg = {'jsonrpc': '2.0', 'id': self.n, 'method': method, 'params': params}
        st, hd, raw = self._post(msg, timeout)
        for k, v in hd.items():
            if k.lower() == 'mcp-session-id':
                self.sid = v
        try:
            return st, json.loads(raw)
        except Exception:                         # noqa: BLE001
            return st, {'_raw': raw[:500]}

    def _init(self):
        st, _j = self.rpc('initialize', {'protocolVersion': '2024-11-05',
                                         'capabilities': {},
                                         'clientInfo': {'name': 'feiyu-image-ui',
                                                        'version': '1.0'}})
        return st == 200 and bool(self.sid)

    def call(self, name, args, timeout=GEN_TIMEOUT):
        """→ (payload dict, seconds)。锁内串行：这个界面本来就不该并发压那两个闸。"""
        with self.lock:
            if not self.sid and not self._init():
                return {'ok': False, 'reason': '18082 连不上（%s）。服务没起？' % MCP_URL}, 0.0
            gap = time.time() - self.last_ok
            if self.last_ok and gap < MIN_GAP:
                time.sleep(MIN_GAP - gap)         # 替用户把 3 秒节流睡掉，不甩英文报错
            t0 = time.time()
            st, j = self.rpc('tools/call', {'name': name, 'arguments': args}, timeout)
            dt = time.time() - t0
            if st != 200 and '_raw' in (j or {}):
                self.sid = None                   # 服务重启过 → 下一单重新握手
            payload = _unwrap(j)
            if payload.get('ok'):
                self.last_ok = time.time()
            return payload, dt


def _unwrap(j):
    res = (j or {}).get('result') or {}
    sc = res.get('structuredContent')
    if sc is None:
        for it in res.get('content') or []:
            if it.get('type') == 'text':
                try:
                    sc = json.loads(it.get('text') or '')
                except Exception:                 # noqa: BLE001
                    sc = {'ok': False, 'reason': (it.get('text') or '')[:400]}
                break
    if sc is None:
        if (j or {}).get('error'):
            return {'ok': False, 'reason': 'MCP 错误: %s' % ((j or {}).get('error'),)}
        return {'ok': False, 'reason': '空响应: %s' % str(j)[:300]}
    return sc


MCP = Mcp()


# ══ 目录闸 ════════════════════════════════════════════════
def _under(path, root):
    try:
        Path(path).resolve().relative_to(Path(root).resolve())
        return True
    except (ValueError, OSError):
        return False


def _history(n=24):
    """最近的批次（新→旧）。只列洗好的图（批次根目录下的 png），不碰 raw/。"""
    if not OUT_BASE.is_dir():
        return []
    items = []
    for d in OUT_BASE.iterdir():
        if not d.is_dir():
            continue
        pngs = sorted(p for p in d.glob('*.png') if p.is_file())
        if not pngs:
            continue
        items.append({'batch': d.name,
                      'mtime': int(d.stat().st_mtime),
                      'n': len(pngs),
                      'cover': str(pngs[0]),
                      'files': [str(p) for p in pngs]})
    items.sort(key=lambda x: x['mtime'], reverse=True)
    return items[:n]


# ══ HTTP ══════════════════════════════════════════════════
class Srv(ThreadingHTTPServer):
    """⚠ 必须关掉 allow_reuse_address。

    Windows 上 SO_REUSEADDR 的语义是「两个进程可以同时 bind 同一个 addr:port」，
    而 HTTPServer 默认 allow_reuse_address=1 ⇒ 第二次启动**不会**报 10048，
    而是两个实例一起 LISTEN，请求随机落到其中一个。
    1126 实测踩到：1552 与 23432 同时 LISTEN 18084，我的「已在跑就退出」闸从未触发。
    (同族伤疤: 11-10 生图模块 18082 双实例 ⇒「时好时坏 / 空体 202 / 10054」)
    """
    allow_reuse_address = False
    daemon_threads = True


class H(BaseHTTPRequestHandler):
    server_version = 'feiyu-image-ui/1.0'

    def log_message(self, fmt, *a):               # 安静：别把每张图都刷进 stderr
        pass

    # ── 小工具 ──
    def _json(self, obj, code=200):
        b = json.dumps(obj, ensure_ascii=False).encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(b)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(b)

    def _file(self, p):
        p = Path(p)
        ctype = {'.png': 'image/png', '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg',
                 '.webp': 'image/webp', '.gif': 'image/gif'}.get(p.suffix.lower(),
                                                                 'application/octet-stream')
        try:
            data = p.read_bytes()
        except OSError as e:
            return self._json({'ok': False, 'reason': '读不到文件: %s' % e}, 404)
        self.send_response(200)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'max-age=120')
        self.end_headers()
        self.wfile.write(data)

    # ── GET ──
    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        if u.path in ('/', '/index.html'):
            b = PAGE.encode('utf-8')
            self.send_response(200)
            self.send_header('Content-Type', 'text/html; charset=utf-8')
            self.send_header('Content-Length', str(len(b)))
            self.end_headers()
            self.wfile.write(b)
            return
        if u.path == '/api/ping':
            # 身份探针：**必须极轻**。别拿 /api/health 当身份判据 —— 那个要等 18082
            # 探显存/ComfyUI，实测 5.2s，1126 就因为它超时，把"自己占着"误判成"别人占着"，
            # 结果服务已在跑时双击快捷方式只记一行 10048、浏览器不开。
            return self._json({'ok': True, 'app': 'feiyu-image-ui', 'port': UI_PORT})
        if u.path == '/api/health':
            payload, dt = MCP.call('gen_image_status', {}, timeout=25)
            return self._json({'ok': True, 'mcp_ok': bool(payload.get('ok')),
                               'status_ms': int(dt * 1000),
                               'engine': payload.get('default_engine') or 'xhy',
                               'xhy': payload.get('xhy'),
                               'out_base': str(OUT_BASE),
                               'ref_dir': str(REF_DIR),
                               'port': UI_PORT})
        if u.path == '/api/img':
            p = (q.get('p') or [''])[0]
            if not p or not _under(p, OUT_BASE):
                return self._json({'ok': False, 'reason': '只允许读输出目录里的图'}, 403)
            return self._file(p)
        if u.path == '/api/history':
            n = int((q.get('n') or ['24'])[0] or 24)
            return self._json({'ok': True, 'items': _history(max(1, min(200, n)))})
        return self._json({'ok': False, 'reason': 'no route %s' % u.path}, 404)

    # ── POST ──
    def do_POST(self):
        u = urlparse(self.path)
        n = int(self.headers.get('Content-Length') or 0)
        if n > UP_MAX_BYTES + 65536:
            return self._json({'ok': False, 'reason': '请求体太大'}, 413)
        raw = self.rfile.read(n) if n else b''

        if u.path == '/api/upload':
            name = urllib.request.unquote(self.headers.get('X-Filename') or '')
            name = os.path.basename(name.replace('\\', '/'))
            ext = Path(name).suffix.lower()
            if ext not in UP_EXTS:
                return self._json({'ok': False,
                                   'reason': '只收 %s' % ', '.join(sorted(UP_EXTS))}, 400)
            if len(raw) > UP_MAX_BYTES:
                return self._json({'ok': False, 'reason': '单张不能超过 12MB'}, 413)
            safe = re.sub(r'[^\w.\-]+', '_', Path(name).stem)[:40] or 'ref'
            dst_dir = REF_DIR / UP_SUB
            try:
                dst_dir.mkdir(parents=True, exist_ok=True)
                dst = dst_dir / ('%d_%s%s' % (int(time.time()), safe, ext))
                dst.write_bytes(raw)
            except OSError as e:
                return self._json({'ok': False, 'reason': '存不下: %s' % e}, 500)
            return self._json({'ok': True, 'name': '%s/%s' % (UP_SUB, dst.name),
                               'bytes': len(raw)})

        if u.path == '/api/generate':
            try:
                body = json.loads(raw.decode('utf-8') or '{}')
            except Exception:                     # noqa: BLE001
                return self._json({'ok': False, 'reason': 'bad json'}, 400)
            # 1126晚: 漫画页签改走 gen_comic 工具(提示词后端统一: 每格气泡/阅读顺序/安全留白),
            #   界面只传参; story 长度闸/尺寸自动选择都在 gen_comic 里。
            if str(body.get('mode') or '') == 'comic':
                cargs = {'story': str(body.get('story') or '').strip()}
                try:
                    cargs['panels'] = max(2, min(9, int(body.get('panels') or 4)))
                except (TypeError, ValueError):
                    cargs['panels'] = 4
                cap = str(body.get('caption') or 'bubble').strip().lower()
                if cap in ('caption', 'bubble', 'none'):
                    cargs['caption'] = cap
                if body.get('asMe'):
                    cargs['character'] = 'q'      # 画里的人是大肥鱼 → Q版自动锁+挂参考图
                _req_log('gen_comic', cargs)      # 先落入参, 后面挂了也查得到原文
                payload, dt = MCP.call('gen_comic', cargs)
                local = payload.get('images_pc') or []
                payload['images_local'] = [x for x in local if _under(x, OUT_BASE)]
                payload['seconds'] = round(dt, 1)
                payload['ok'] = bool(payload.get('ok')) and bool(payload['images_local'])
                return self._json(payload)
            subject = str(body.get('subject') or '').strip()
            if len(subject) < 2:
                return self._json({'ok': False, 'reason': '提示词太短，写清楚想画什么'}, 400)
            args = {'subject': subject, 'engine': 'xhy'}
            eng = str(body.get('engine') or 'xhy').strip().lower()
            if eng in ('xhy', 'sdxl', 'moss'):
                args['engine'] = eng
            for k in ('outfit', 'scene'):
                v = str(body.get(k) or '').strip()
                if v:
                    args[k] = v
            ch = str(body.get('character') or '').strip().lower()
            if ch in ('q', 'paopao', 'littlemaid', 'clean'):
                args['character'] = ch
            size = str(body.get('size') or '1024x1024')
            if size in ('1024x1024', '1024x1536', '1536x1024'):
                args['size'] = size
            try:
                args['count'] = max(1, min(4, int(body.get('count') or 1)))
            except (TypeError, ValueError):
                args['count'] = 1
            refs = [str(x) for x in (body.get('refs') or []) if str(x).strip()][:4]
            if refs:
                args['reference'] = refs
            _req_log('gen_image', args)           # 先落入参, 后面挂了也查得到原文
            payload, dt = MCP.call('gen_image', args)
            # images = 服务器路径(她那条腿) / images_pc = PC 上的洗净 PNG(本界面要显示这个)
            local = payload.get('images_pc') or []
            payload['images_local'] = [x for x in local if _under(x, OUT_BASE)]
            payload['seconds'] = round(dt, 1)
            payload['ok'] = bool(payload.get('ok')) and bool(payload['images_local'])
            return self._json(payload)

        return self._json({'ok': False, 'reason': 'no route %s' % u.path}, 404)


# ══ 页面 ═════════════════════════════════════════════════
PAGE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>肥鱼生图台</title>
<style>
:root{
  --bg:#0f1319; --panel:#161c25; --panel2:#1d2531; --line:#28323f;
  --txt:#dbe4ef; --dim:#8a97a8; --blue:#4c9ffe; --blue2:#2f6fb8;
  --ok:#3fbf7f; --warn:#e2b33c; --bad:#e0644f;
}
*{box-sizing:border-box}
html,body{margin:0;height:100%}
body{background:var(--bg);color:var(--txt);
  font:14px/1.6 "Microsoft YaHei UI","Segoe UI",system-ui,sans-serif;
  display:flex;flex-direction:column;overflow:hidden}
header{display:flex;align-items:center;gap:14px;padding:10px 16px;
  border-bottom:1px solid var(--line);background:var(--panel);flex:0 0 auto}
header h1{font-size:15px;margin:0;font-weight:600;letter-spacing:.5px}
.badge{font-size:12px;padding:2px 8px;border-radius:999px;
  border:1px solid var(--line);color:var(--dim)}
.badge.on{color:var(--ok);border-color:#26543c}
.badge.off{color:var(--bad);border-color:#5a2b25}
.spacer{flex:1}
main{flex:1;display:grid;grid-template-columns:400px 1fr;min-height:0}
aside{border-right:1px solid var(--line);background:var(--panel);overflow:auto;padding:14px}
section{overflow:auto;padding:14px;min-height:0}
.tabs{display:flex;gap:6px;margin-bottom:12px}
.tab{flex:1;text-align:center;padding:7px 0;border-radius:8px;cursor:pointer;
  background:var(--panel2);border:1px solid var(--line);color:var(--dim);font-size:13px;
  user-select:none}
.tab.on{background:var(--blue2);border-color:var(--blue);color:#fff}
label{display:block;font-size:12px;color:var(--dim);margin:10px 0 4px}
textarea,input,select{width:100%;background:var(--panel2);color:var(--txt);
  border:1px solid var(--line);border-radius:8px;padding:8px 10px;font:inherit;outline:none}
textarea:focus,input:focus,select:focus{border-color:var(--blue)}
textarea{resize:vertical}
#subject{min-height:104px}
#story{min-height:150px}
.row{display:flex;gap:8px}
.row>*{flex:1}
button{background:var(--blue2);color:#fff;border:1px solid var(--blue);
  border-radius:8px;padding:10px 14px;font:inherit;cursor:pointer;font-weight:600}
button:disabled{opacity:.5;cursor:not-allowed}
button.ghost{background:transparent;color:var(--dim);border-color:var(--line);font-weight:400}
#go{width:100%;margin-top:14px;padding:12px}
.hint{font-size:12px;color:var(--dim);margin-top:8px;line-height:1.7}
#drop{border:1px dashed var(--line);border-radius:8px;padding:10px;text-align:center;
  color:var(--dim);font-size:12px;cursor:pointer;margin-top:4px}
#drop.hot{border-color:var(--blue);color:var(--blue)}
.thumbs{display:flex;gap:6px;flex-wrap:wrap;margin-top:8px}
.thumb{position:relative;width:64px;height:64px;border-radius:6px;overflow:hidden;
  border:1px solid var(--line)}
.thumb img{width:100%;height:100%;object-fit:cover}
.thumb b{position:absolute;top:0;right:0;background:#000a;color:#fff;font-size:11px;
  width:16px;height:16px;line-height:16px;text-align:center;cursor:pointer}
.files{display:flex;gap:12px;flex-wrap:wrap}
.card{background:var(--panel);border:1px solid var(--line);border-radius:10px;
  padding:8px;width:210px}
.card img{width:100%;border-radius:6px;display:block;cursor:zoom-in;background:#000}
.card .p{font-size:11px;color:var(--dim);word-break:break-all;margin-top:6px}
.meta{display:flex;gap:8px;flex-wrap:wrap;margin-bottom:10px}
.meta .k{background:var(--panel);border:1px solid var(--line);border-radius:8px;
  padding:6px 10px;font-size:12px}
.meta .k span{color:var(--dim)}
.err{background:#2a1a18;border:1px solid #5a2b25;color:#f0a99b;border-radius:8px;
  padding:10px 12px;font-size:13px;margin-bottom:10px;white-space:pre-wrap}
#elapsed{font-variant-numeric:tabular-nums}
h3{font-size:13px;color:var(--dim);font-weight:500;margin:18px 0 8px;
  border-top:1px solid var(--line);padding-top:14px}
#viewer{position:fixed;inset:0;background:#000d;display:none;align-items:center;
  justify-content:center;z-index:9;cursor:zoom-out}
#viewer img{max-width:96vw;max-height:96vh;border-radius:8px}
.copy{cursor:pointer;border-bottom:1px dotted var(--line)}
</style>
</head>
<body>
<header>
  <h1>肥鱼生图台</h1>
  <span class="badge" id="bEngine">引擎 …</span>
  <span class="badge" id="bKey">key …</span>
  <span class="badge" id="bRefs">参考图 …</span>
  <span class="spacer"></span>
  <span class="badge" id="bPort"></span>
</header>
<main>
<aside>
  <div class="tabs">
    <div class="tab on" data-mode="free">纯净生图</div>
    <div class="tab" data-mode="fish">画大肥鱼</div>
    <div class="tab" data-mode="comic">四格漫画</div>
  </div>

  <div id="freeBox">
    <label>想画什么（纯净 GPT，完全不锁角色，任何图都行）</label>
    <textarea id="subject" placeholder="例：一只橘猫坐在窗台上晒太阳，午后光影，写实风格"></textarea>
    <div class="hint">这一页走纯净道：不挂大肥鱼的外观锚/参考图，想画什么画什么。
      写角色、风景、动物、场景都可以（非 R18，不画真人）。</div>
    <label>穿着（可选）</label>
    <input id="outfit" placeholder="例：黄色雨衣">
    <label>场景（可选）</label>
    <input id="scene" placeholder="例：湿漉漉的街道，下雨">
  </div>

  <div id="fishBox" style="display:none">
    <label>形态（三个都是她，只是画法不同）</label>
    <select id="fishForm">
      <option value="q">Q版 · 二头身（refA）</option>
      <option value="paopao">泡泡 · 水彩二头身（refB）</option>
      <option value="littlemaid">小女仆 · 四头身少女（refC）</option>
    </select>
    <label>她在做什么（会自动锁角色）</label>
    <textarea id="fishAct" placeholder="例：在厨房里煮了一锅白米饭，开心地端着碗"></textarea>
    <div class="hint">她叫「大肥鱼」，但本人**不胖** —— 三形态全按参考图走：头大身小、四肢纤细。
      服务端会自动挂对应三视图 + 外观锚，不用自己写「女仆装/鲸鱼尾/蓝发」。
      想画任何别的东西（风景、别的角色、不被她绑架的图），切到「纯净生图」页。</div>
  </div>

  <div id="comicBox" style="display:none">
    <label>一段经历（原样贴进来，不用自己拆格）</label>
    <textarea id="story" placeholder="例：今天早上去钓鱼，坐了三个小时一条都没上钩。中午饿得不行，把带的饭团吃了。下午换了个地方，一下子钓上来三条，还有一条是从来没钓到过的大鱼。回家路上一直笑。"></textarea>
    <label>格数 / 文字</label>
    <div class="row">
      <select id="panels">
        <option value="4">四格 2x2</option>
        <option value="2">两格 1x2</option>
        <option value="6">六格 3x2</option>
      </select>
      <select id="caption">
        <option value="bubble" selected>对白气泡（默认，每格必带）</option>
        <option value="caption">中文旁白条</option>
        <option value="none">不要一个字</option>
      </select>
    </div>
    <label><input type="checkbox" id="asMe" checked style="width:auto"> 画里的人是大肥鱼（我）</label>
    <div class="hint">不勾这个会画成别人 —— 实测同一条故事出来是个棕发男孩。默认每格画一条对白气泡，台词要短（一句≤14字）；选「旁白条」时文字只出现在画框外的白条里。</div>
  </div>

  <label>参考图（可选，最多 4 张；给了就不再自动挂角色图）</label>
  <div id="drop">点这里选图，或把图拖进来</div>
  <input type="file" id="file" accept="image/png,image/jpeg,image/webp" multiple style="display:none">
  <div class="thumbs" id="thumbs"></div>

  <div class="row" style="margin-top:12px">
    <div>
      <label>引擎</label>
      <select id="engine">
        <option value="xhy">云端 GPT（默认）</option>
        <option value="sdxl">本机 LoRA</option>
      </select>
    </div>
    <div>
      <label>尺寸</label>
      <select id="size">
        <option value="1024x1024">方形 1024</option>
        <option value="1024x1536">竖版 1024×1536</option>
        <option value="1536x1024">横版 1536×1024</option>
      </select>
    </div>
    <div>
      <label>张数</label>
      <select id="count"><option>1</option><option>2</option><option>3</option><option>4</option></select>
    </div>
  </div>
  <div class="hint" id="sdxlHint" style="display:none">本机 LoRA 要写英文 danbooru tag、
    单张 110~170 秒、吃显存；只在要「绝对稳定的角色立绘」或「同 seed 复现」时选。</div>

  <button id="go">生成</button>
  <div class="hint">一张 25~60 秒（云端）。<span id="elapsed"></span></div>
</aside>

<section>
  <div id="err"></div>
  <div id="meta" class="meta"></div>
  <div class="files" id="files"></div>
  <h3>最近出的图（本机输出目录）</h3>
  <div class="files" id="hist"></div>
</section>
</main>
<div id="viewer"><img id="vimg" alt=""></div>

<script>
const $ = s => document.querySelector(s);
let mode = 'free';
const refs = [];   // [{name, url}]

/* ── tabs ── */
document.querySelectorAll('.tab').forEach(t => t.onclick = () => {
  document.querySelectorAll('.tab').forEach(x => x.classList.toggle('on', x === t));
  mode = t.dataset.mode;
  $('#freeBox').style.display  = mode === 'free'  ? '' : 'none';
  $('#fishBox').style.display  = mode === 'fish'  ? '' : 'none';
  $('#comicBox').style.display = mode === 'comic' ? '' : 'none';
  // 漫画只有云端能做（模板是中文自然语言，本机那条吃 danbooru tag）
  const comic = mode === 'comic';
  $('#engine').disabled = comic;
  if (comic) $('#engine').value = 'xhy';
  $('#sdxlHint').style.display = $('#engine').value === 'sdxl' ? '' : 'none';
});
$('#engine').onchange = () => {
  $('#sdxlHint').style.display = $('#engine').value === 'sdxl' ? '' : 'none';
};
// 六格是 3x2 横排，画布跟着换横版；两/四格用方形
$('#panels').onchange = () => {
  $('#size').value = $('#panels').value === '6' ? '1536x1024' : '1024x1024';
};

/* ── health ── */
async function health() {
  try {
    const r = await fetch('/api/health').then(x => x.json());
    const x = r.xhy || {};
    $('#bEngine').textContent = '引擎 ' + (r.engine || '?');
    $('#bEngine').className = 'badge ' + (r.mcp_ok ? 'on' : 'off');
    $('#bKey').textContent = 'key ' + (x.key_configured ? ('已配 ' + x.key_len + '位') : '没配');
    $('#bKey').className = 'badge ' + (x.key_configured ? 'on' : 'off');
    $('#bRefs').textContent = '参考图 ' + ((x.refs || []).length);
    $('#bPort').textContent = '127.0.0.1:' + r.port;
  } catch (e) {
    $('#bEngine').textContent = '18082 不通';
    $('#bEngine').className = 'badge off';
  }
}

/* ── 参考图上传 ── */
$('#drop').onclick = () => $('#file').click();
$('#drop').ondragover = e => { e.preventDefault(); $('#drop').classList.add('hot'); };
$('#drop').ondragleave = () => $('#drop').classList.remove('hot');
$('#drop').ondrop = e => {
  e.preventDefault(); $('#drop').classList.remove('hot');
  upload([...e.dataTransfer.files]);
};
$('#file').onchange = e => upload([...e.target.files]);

async function upload(list) {
  for (const f of list) {
    if (refs.length >= 4) break;
    const r = await fetch('/api/upload', {
      method: 'POST',
      headers: { 'X-Filename': encodeURIComponent(f.name) },
      body: f
    }).then(x => x.json()).catch(e => ({ ok: false, reason: String(e) }));
    if (!r.ok) { showErr(r.reason || '上传失败'); continue; }
    refs.push({ name: r.name, url: URL.createObjectURL(f) });
    renderThumbs();
  }
  $('#file').value = '';
}
function renderThumbs() {
  $('#thumbs').innerHTML = '';
  refs.forEach((r, i) => {
    const d = document.createElement('div');
    d.className = 'thumb';
    d.innerHTML = '<img src="' + r.url + '"><b>×</b>';
    d.querySelector('b').onclick = () => { refs.splice(i, 1); renderThumbs(); };
    d.title = r.name;
    $('#thumbs').appendChild(d);
  });
}

/* ── 拼提示词 ── */
// 1126晚: 漫画页签改走 gen_comic 工具, 提示词在后端统一拼(每格对白气泡/阅读顺序/
//   安全留白/画面禁杂字) —— 界面只收 story, 不再本地拼长句(旧 STYLES/CAPS 已删)。
function buildPrompt() {
  if (mode === 'fish') {
    const a = $('#fishAct').value.trim();
    return a ? ('大肥鱼' + a) : '';
  }
  if (mode === 'comic') return $('#story').value.trim();
  return $('#subject').value.trim();
}

function showErr(m) { $('#err').innerHTML = m ? '<div class="err">' + esc(m) + '</div>' : ''; }
function esc(s) { return String(s).replace(/[&<>]/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;' }[c])); }

/* ── 生成 ── */
let timer = null;
$('#go').onclick = async () => {
  const subject = buildPrompt();
  if (subject.length < 2) { showErr('先把要画什么写清楚'); return; }
  showErr(''); $('#meta').innerHTML = ''; $('#files').innerHTML = '';
  $('#go').disabled = true; $('#go').textContent = '画中…';
  const t0 = Date.now();
  timer = setInterval(() => {
    $('#elapsed').textContent = '已等 ' + ((Date.now() - t0) / 1000).toFixed(0) + 's';
  }, 250);

  const body = { subject, size: $('#size').value, count: +$('#count').value,
                 engine: $('#engine').value, refs: refs.map(r => r.name) };
  if (mode === 'comic') {
    // 1126晚: 漫画走 gen_comic 工具, 提示词后端统一拼(每格气泡/阅读顺序/安全留白)。
    body.mode = 'comic';
    body.story = subject;
    body.panels = parseInt($('#panels').value, 10) || 4;
    body.caption = $('#caption').value;
    body.asMe = $('#asMe').checked;
    delete body.size;                    // gen_comic 按 panels 自动选尺寸
    delete body.refs;                    // 角色一致性走 asMe 自动锁; 通用上传图不兼容 gen_comic 白名单
  }
  if (mode === 'free') { body.outfit = $('#outfit').value; body.scene = $('#scene').value; }
  // 1126: 纯净道用 character=clean 关掉角色锁; 画她则传选中的三形态
  if (body.engine === 'xhy') {
    body.character = mode === 'free' ? 'clean'
                   : mode === 'fish' ? $('#fishForm').value : '';
  }

  try {
    const r = await fetch('/api/generate', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body)
    }).then(x => x.json());
    if (!r.ok) {
      showErr((r.reason || '失败') + (r.note ? '\n' + r.note : ''));
    } else {
      renderResult(r, subject);
    }
    if (r.note && r.ok) showErr('部分失败：' + r.note);
  } catch (e) {
    showErr('请求断了：' + e);
  } finally {
    clearInterval(timer); $('#elapsed').textContent = '';
    $('#go').disabled = false; $('#go').textContent = '生成';
    loadHistory();
  }
};

function renderResult(r, subject) {
  const m = [];
  const push = (k, v, tip) => { if (v !== undefined && v !== null && v !== '')
    m.push('<div class="k" ' + (tip ? 'title="' + esc(tip) + '"' : '') + '>' +
           '<span>' + k + '：</span>' + esc(v) + '</div>'); };
  push('耗时', r.seconds + 's');
  push('引擎', r.engine);
  push('角色锁定', r.char_locked ? '是' : '否');
  push('自动参考图', r.auto_ref || '—');
  push('尺寸', r.size);
  push('洗图', r.washed);
  $('#meta').innerHTML = m.join('');

  const box = $('#files');
  (r.images_local || []).forEach(p => {
    const c = document.createElement('div');
    c.className = 'card';
    const url = '/api/img?p=' + encodeURIComponent(p);
    c.innerHTML = '<img src="' + url + '">' +
      '<div class="p">' + esc(p.split('\\').slice(-1)[0]) + '</div>' +
      '<div class="p copy" title="点一下复制路径">' + esc(p) + '</div>';
    c.querySelector('img').onclick = () => { $('#vimg').src = url; $('#viewer').style.display = 'flex'; };
    c.querySelector('.copy').onclick = ev => {
      navigator.clipboard.writeText(p).then(() => {
        ev.target.textContent = '已复制 ✓';
        setTimeout(() => { ev.target.textContent = p; }, 1200);
      });
    };
    box.appendChild(c);
  });
}

$('#viewer').onclick = () => { $('#viewer').style.display = 'none'; $('#vimg').src = ''; };

/* ── 历史 ── */
async function loadHistory() {
  try {
    const r = await fetch('/api/history?n=24').then(x => x.json());
    const box = $('#hist'); box.innerHTML = '';
    (r.items || []).forEach(it => {
      const c = document.createElement('div');
      c.className = 'card';
      const url = '/api/img?p=' + encodeURIComponent(it.cover);
      c.innerHTML = '<img src="' + url + '" loading="lazy">' +
        '<div class="p">' + esc(it.batch) + ' · ' + it.n + '张</div>';
      c.querySelector('img').onclick = () => { $('#vimg').src = url; $('#viewer').style.display = 'flex'; };
      box.appendChild(c);
    });
    if (!(r.items || []).length) box.innerHTML = '<div class="hint">还没有图</div>';
  } catch (e) { /* 安静 */ }
}

health(); loadHistory();
setInterval(health, 30000);
</script>
</body>
</html>
"""


def _log(s):
    """pythonw 没有 stdout —— 只能落文件，否则出问题无从判断。"""
    line = '%s %s' % (time.strftime('%m-%d %H:%M:%S'), s)
    try:
        with open(str(HERE / '_ui_18084.log'), 'a', encoding='utf-8') as f:
            f.write(line + '\n')
    except OSError:
        pass
    print(line, flush=True)


REQ_LOG = HERE / '_ui_18084_req.log'


def _req_log(tool, args):
    """界面下单的**入参原文**，一行一条 JSON —— 只记请求，不记结果。

    口径分工(1128 与 relay 约定): 结果/批次/洗图全在 ledger(`server/ledger.jsonl`)，
    这里只补 ledger 缺的那半 —— 人手里填了什么。两边都带 `ts`(同秒)，按 ts 对账。

    起因: 141418296「大肥鱼少女爬山」那单是主人手填界面做的，界面当时不落请求体，
    `character='littlemaid'` 只能靠 prompt_len=56 反推才定案。此后每单先落这行。
    写失败绝不影响出图(和 _log 同纪律)。
    """
    rec = {'ts': time.strftime('%Y-%m-%d %H:%M:%S'), 'tool': tool}
    for k in ('engine', 'subject', 'outfit', 'scene', 'character', 'reference',
              'seed', 'size', 'count', 'story', 'panels', 'caption'):
        v = args.get(k)
        if v not in (None, '', []):
            rec[k] = v
    try:
        with open(str(REQ_LOG), 'a', encoding='utf-8') as f:
            f.write(json.dumps(rec, ensure_ascii=False) + '\n')
    except OSError:
        pass


def _open_browser(delay=0.5):
    """开默认浏览器。桌面快捷方式用 --open 调进来，所以这里只管开，不管关。

    单独线程 + 小延迟：等 serve_forever 真的接上再开，免得浏览器先到抢一个空连接。
    """
    url = 'http://%s:%d/' % (UI_HOST, UI_PORT)

    def _t():
        time.sleep(delay)
        try:
            import webbrowser
            ok = webbrowser.open(url)
            _log('开浏览器 webbrowser.open -> %s (%s)' % (ok, url))
            if ok:
                return
            raise RuntimeError('webbrowser 返回 False')
        except Exception as e:                     # noqa: BLE001
            _log('webbrowser 失败(%s), 改用 os.startfile' % e)
            try:
                os.startfile(url)                  # Windows 兜底
                _log('os.startfile 已发起 (%s)' % url)
            except Exception as e2:               # noqa: BLE001
                _log('os.startfile 也失败: %s' % e2)
    threading.Thread(target=_t, daemon=True).start()


def main():
    want_open = '--open' in sys.argv[1:]
    try:
        srv = Srv((UI_HOST, UI_PORT), H)
    except OSError as e:
        # 端口被占：占着的如果就是自己（自启任务重复拉起/快捷方式再点一次都是常态），
        # 算成功退出，别让计划任务记一次失败；占着的是别人，才报错。
        try:
            with urllib.request.urlopen('http://%s:%d/api/ping' % (UI_HOST, UI_PORT),
                                        timeout=5) as r:
                if json.loads(r.read().decode('utf-8')).get('port') == UI_PORT:
                    _log('已有实例在跑(%d 被占), 本次退出%s' % (UI_PORT, ' + 开浏览器' if want_open else ''))
                    if want_open:
                        _open_browser(0.1)
                        time.sleep(0.8)            # 给线程把浏览器叫起来的时间
                    return 0
        except Exception:                          # noqa: BLE001
            pass
        _log('bind %s:%d 失败: %s' % (UI_HOST, UI_PORT, e))
        return 1
    _log('feiyu 生图台 监听 http://%s:%d  (MCP→%s) open=%s'
         % (UI_HOST, UI_PORT, MCP_URL, want_open))
    if want_open:
        _open_browser(0.4)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
