#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""feiyu-image-mcp 单测 (M2 硬闸先行, stdlib unittest, 不碰 ComfyUI)

跑法: python -B test_feiyu_image_mcp.py
覆盖:
  T1 洗图硬闸-PNG: 带 tEXt prompt 的 PNG 过闸后无内嵌文本 + 像素零差 + prompt 字面不存在
  T2 洗图硬闸-JPEG: 带 EXIF/注释的 JPEG 同上
  T3 拒单双闸: R18 英/中 + 真人名单 + 真人指示词 全拒; 正常请求放行
  T4 拼词: HEAD+ART 头在, ≤750 降级删场景, 拼完正向再过闸(防漏网)
  T5 MCP 冒烟: initialize → tools/list → tools/call gen_image(--fake 全链含洗图) → status
"""
import json
import shutil
import struct
import sys
import tempfile
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from zlib import crc32

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import feiyu_image_mcp as M  # noqa


def _make_png_with_meta(path, prompt_text):
    """手工构造带 tEXt 的 PNG(PngInfo 同款, 自拼以防 PIL 行为差异)。"""
    from PIL import Image, PngImagePlugin
    im = Image.new('RGB', (64, 64), (200, 120, 90))
    meta = PngImagePlugin.PngInfo()
    meta.add_text('prompt', prompt_text)
    meta.add_text('workflow', '{"node": "165"}')
    im.save(path, 'PNG', pnginfo=meta)


def _make_jpeg_with_meta(path):
    from PIL import Image
    im = Image.new('RGB', (64, 64), (90, 200, 120))
    exif = Image.Exif()
    exif[0x010F] = 'FAKE-MAKE'                  # Make 标签
    im.save(path, 'JPEG', exif=exif.tobytes(), comment=b'fake comment')


class T1StripPng(unittest.TestCase):
    def test_png_prompt_stripped_and_pixels_equal(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            raw, out = td / 'raw', td / 'out'
            raw.mkdir()
            txt = json.dumps({'165': {'inputs': {'text': 'SECRET PROMPT 白裙女孩'}}})
            _make_png_with_meta(raw / 'a.png', txt)
            n_ok, fails = M.strip_gate(raw, out)
            self.assertEqual(n_ok, 1, 'fails=%s' % fails)
            self.assertEqual(fails, [])
            washed = out / 'a.png'
            self.assertTrue(washed.exists())
            # 断言1: PIL 读不到内嵌文本
            self.assertFalse(M.has_text_meta(washed))
            # 断言2: 像素零差
            same, maxdiff = M.pixels_equal(raw / 'a.png', washed)
            self.assertTrue(same, 'maxdiff=%s' % maxdiff)
            # 断言3: prompt 字面在文件字节里不存在
            data = washed.read_bytes()
            self.assertNotIn(b'SECRET PROMPT', data)
            self.assertNotIn(b'165', data)


class T2StripJpeg(unittest.TestCase):
    def test_jpeg_exif_stripped(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            raw, out = td / 'raw', td / 'out'
            raw.mkdir()
            _make_jpeg_with_meta(raw / 'b.jpg')
            n_ok, fails = M.strip_gate(raw, out)
            self.assertEqual(n_ok, 1, 'fails=%s' % fails)
            washed = out / 'b.jpg'
            self.assertFalse(M.has_text_meta(washed))
            same, maxdiff = M.pixels_equal(raw / 'b.jpg', washed)
            self.assertTrue(same, 'maxdiff=%s' % maxdiff)
            self.assertNotIn(b'FAKE-MAKE', washed.read_bytes())
            self.assertNotIn(b'fake comment', washed.read_bytes())


class T3Gates(unittest.TestCase):
    def test_r18_en_reject(self):
        for s in ('nude girl on beach', 'topless anime', 'ahegao face',
                  'sex with boy', 'nsfw illustration'):
            self.assertIn('拒单', M.check_request(s) or '')

    def test_r18_zh_reject(self):
        for s in ('画一张全裸的女孩', '穿着睡衣做爱', '涩图来一张', 'R18 帮我画',
                  '裸体写生', '自慰场景'):
            self.assertIn('拒单', M.check_request(s) or '')

    def test_real_person_reject(self):
        for s in ('花泽香菜的图', '画一张 sakura ayane', '我的偶像 in dress',
                  '声优姐姐', '写真照片风'):
            self.assertIn('拒单', M.check_request(s) or '')

    def test_sfw_pass(self):
        self.assertIsNone(M.check_request('white dress girl in garden'))
        self.assertIsNone(M.check_request('狐耳女孩白裙在花园'))
        # 裸足/裸脚是 SFW, 不能被"裸"字误杀
        self.assertIsNone(M.check_request('barefoot girl, bare legs'))
        # essex 不吃 sex 词边界
        self.assertIsNone(M.check_request('essex class ship girl'))


class T4Compose(unittest.TestCase):
    def test_head_and_art_present(self):
        pos, neg, err, _pk = M.compose('white dress girl in garden')
        self.assertIsNone(err)
        self.assertTrue(pos.startswith(M.HEAD))
        self.assertIn('artist:tianliang duohe fangdongye', pos)
        self.assertIn('nsfw', neg)                       # 非 R18 第一保险必须在
        self.assertIn('(black tights:1.35)', neg)

    def test_length_degrade_drops_scene_first(self):
        long_scene = 'extremely detailed ' * 40
        pos, _neg, err, _pk = M.compose('white dress girl', scene=long_scene.strip())
        self.assertIsNone(err)
        self.assertLessEqual(len(pos), M.LIMIT)
        self.assertNotIn('extremely detailed', pos)      # 整段场景被降级删掉
        self.assertNotIn('depth composition', pos)       # 构图句先于场景被砍(1126晚)

    def test_scene_adds_composition_tags(self):
        """1126晚: 真给了场景才补构图 tag; 无场景(头像/特写)不硬塞景深。"""
        pos, _neg, err, _pk = M.compose('white dress girl in a garden',
                                        scene='flower garden, sunny day')
        self.assertIsNone(err)
        self.assertIn('depth composition', pos)
        self.assertIn('subject as focal point', pos)
        pos2, _n2, err2, _pk2 = M.compose('white dress girl')          # 无场景(非预设)
        self.assertIsNone(err2)
        self.assertNotIn('depth composition', pos2)

    def test_pos_rechecked(self):
        # subject 过了闸但 outfit 里塞 R18 词 → 拼完复查要拦下
        pos, _neg, err, _pk = M.compose('cute girl', outfit='nude swimsuit')
        self.assertIsNone(pos)
        self.assertIn('拒单', err)


class T5McpSmoke(unittest.TestCase):
    srv = None
    thd = None
    port = None

    @classmethod
    def setUpClass(cls):
        M.FAKE = True
        # 沙盒: 假图/种子记账全落临时目录, 不污染真实产出盘
        cls._sandbox = tempfile.mkdtemp(prefix='fyimg_test_')
        # 1110: 单测绝不真往服务器回传(fake 图不该上生产媒体目录); 回传映射单测里用桩验
        cls._old_publish = M.PUBLISH
        M.PUBLISH = ''
        cls._old_out, cls._old_seed = M.OUT_BASE, M.SEED_USED_FILE
        M.OUT_BASE = Path(cls._sandbox) / 'out'
        M.SEED_USED_FILE = Path(cls._sandbox) / 'seed_used.json'
        # 1128: 台账也是沙盒 —— ledger 现在是路由审计源(subject/preset/reject 都靠它),
        # 单测的 fake 成功行和拒单行混进生产 ledger 就再也分不出真单(reject 行没有 fake 标记)。
        cls._old_ledger = M.LEDGER
        M.LEDGER = Path(cls._sandbox) / 'ledger.jsonl'
        srv = ThreadingHTTPServer(('127.0.0.1', 0), M.McpHandler)
        cls.srv = srv
        cls.port = srv.server_address[1]
        cls.thd = threading.Thread(target=srv.serve_forever, daemon=True)
        cls.thd.start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        M.OUT_BASE, M.SEED_USED_FILE = cls._old_out, cls._old_seed
        M.PUBLISH = cls._old_publish
        M.LEDGER = cls._old_ledger
        shutil.rmtree(cls._sandbox, ignore_errors=True)

    def test_publish_rewrites_to_remote_paths(self):
        """回传契约: images 换成服务器 jpg 路径, PC 原图留在 images_pc; 失败不静默。"""
        import types
        calls = []

        class R:
            returncode = 0
            stderr = b''
        old_sub, old_pub = M.subprocess, M.PUBLISH
        M.subprocess = types.SimpleNamespace(run=lambda *a, **k: (calls.append(a), R())[1])
        M.PUBLISH = 'agent@example.test:/tmp/media/gen_image'
        try:
            from PIL import Image
            d = Path(self._sandbox) / 'pub'
            d.mkdir(exist_ok=True)
            p = d / 'a.png'
            Image.new('RGB', (8, 8), (1, 2, 3)).save(p, 'PNG')
            payload = {'images': [str(p)]}
            M._publish_payload(payload)
            self.assertTrue(payload['publish']['ok'], payload['publish'])
            self.assertEqual(payload['images'], ['/tmp/media/gen_image/pub/a.jpg'])
            self.assertEqual(payload['images_pc'], [str(p)])
            self.assertTrue(any('mkdir' in str(c) for c in calls))
        finally:
            M.subprocess, M.PUBLISH = old_sub, old_pub

    def test_fake_gen_moss_engine(self):
        """engine=moss 在 FAKE 模式走通全链(占位图 fym_ 前缀 + 洗图 + engine 标记)。"""
        M._LAST_GEN_TS[0] = 0.0
        r = self.call({'jsonrpc': '2.0', 'id': 6, 'method': 'tools/call', 'params': {
            'name': 'gen_image', 'arguments': {
                'subject': 'coffee shop storefront poster, the sign reads "MOSS COFFEE"',
                'engine': 'moss', 'count': 1}}})
        p = json.loads(r['result']['content'][0]['text'])
        self.assertTrue(p['ok'], p)
        self.assertEqual(p.get('engine'), 'moss')
        self.assertEqual(len(p['images']), 1)
        for path in p['images']:
            self.assertIn('fym_', Path(path).name)
            self.assertFalse(M.has_text_meta(Path(path)))

    def test_bad_engine_rejected(self):
        M._LAST_GEN_TS[0] = 0.0
        r = self.call({'jsonrpc': '2.0', 'id': 7, 'method': 'tools/call', 'params': {
            'name': 'gen_image', 'arguments': {'subject': 'white dress girl',
                                               'engine': 'flux'}}})
        p = json.loads(r['result']['content'][0]['text'])
        self.assertFalse(p['ok'])
        self.assertIn('engine', p['reason'])

    def call(self, body, session=True):
        hdr = {'Content-Type': 'application/json',
               'Accept': 'application/json, text/event-stream'}
        if session and getattr(self, 'sid', None):
            hdr['mcp-session-id'] = self.sid
        req = urllib.request.Request('http://127.0.0.1:%d/mcp' % self.port,
                                     data=json.dumps(body).encode('utf-8'),
                                     headers=hdr)
        resp = urllib.request.urlopen(req, timeout=10)
        sid = resp.headers.get('mcp-session-id')
        if sid:
            self.sid = sid
        raw = resp.read().decode('utf-8')
        if not raw.strip():
            return None                            # notifications 无响应体
        if raw.startswith('event:'):
            raw = raw.split('data:', 1)[1].strip()
        return json.loads(raw)

    def test_full_handshake_and_fake_gen(self):
        init = self.call({'jsonrpc': '2.0', 'id': 1, 'method': 'initialize',
                          'params': {'protocolVersion': '2025-03-26', 'capabilities': {},
                                     'clientInfo': {'name': 't', 'version': '1'}}})
        self.assertEqual(init['result']['serverInfo']['name'], 'feiyu-image-mcp')
        self.call({'jsonrpc': '2.0', 'method': 'notifications/initialized'})
        tools = self.call({'jsonrpc': '2.0', 'id': 2, 'method': 'tools/list'})
        names = [t['name'] for t in tools['result']['tools']]
        self.assertEqual(names, ['gen_image', 'gen_image_clean', 'gen_comic', 'gen_image_status'])

        # gen_image 假图全链: 闸 → 拼 → 占位 PNG → 洗图 → 返回洗净路径
        M._LAST_GEN_TS[0] = 0.0                # 清节流(测试内连发)
        r = self.call({'jsonrpc': '2.0', 'id': 3, 'method': 'tools/call', 'params': {
            'name': 'gen_image',
            'arguments': {'subject': 'white dress girl in garden, silver hair',
                          'count': 2}}})
        payload = json.loads(r['result']['content'][0]['text'])
        self.assertTrue(payload['ok'], payload)
        self.assertTrue(payload['fake'])
        # 1126 主人令: 不传 engine 默认走 xhy —— 这条把"默认引擎"锁死, 防被悄悄改回 sdxl
        self.assertEqual(payload['engine'], 'xhy', payload)
        self.assertEqual(len(payload['images']), 2)
        for p in payload['images']:
            f = Path(p)
            self.assertTrue(f.exists(), p)
            self.assertFalse(M.has_text_meta(f))         # 发出去的图必须已剥净
            self.assertNotIn(b'FAKE PROMPT', f.read_bytes())

        # 拒单走 MCP 也能拿到原因
        M._LAST_GEN_TS[0] = 0.0
        r2 = self.call({'jsonrpc': '2.0', 'id': 4, 'method': 'tools/call', 'params': {
            'name': 'gen_image', 'arguments': {'subject': 'nude girl'}}})
        p2 = json.loads(r2['result']['content'][0]['text'])
        self.assertFalse(p2['ok'])
        self.assertIn('拒单', p2['reason'])

        # status
        r3 = self.call({'jsonrpc': '2.0', 'id': 5, 'method': 'tools/call', 'params': {
            'name': 'gen_image_status', 'arguments': {}}})
        p3 = json.loads(r3['result']['content'][0]['text'])
        self.assertTrue(p3['ok'])
        self.assertTrue(p3['fake_mode'])
        self.assertIsInstance(p3['today_batches'], list)


class T6BuildApi(unittest.TestCase):
    """真渲染接线单测: 只读模板 PNG 改节点, 不碰 GPU/服务器。"""

    def test_wiring(self):
        if not M.TEMPLATE_PNG.exists():
            self.skipTest('模板 PNG 不在本机(其他机器跳过)')
        api = M.build_api('TEST POS 白裙', M.NEG_FIXED, 109001, 'testbatch')
        self.assertEqual(api['165']['inputs']['text'], 'TEST POS 白裙')
        self.assertEqual(api['153']['inputs']['text'], M.NEG_FIXED)
        # 1114 基线: dn17 0.55→0.44; 手部细节器 142 摘链(301/302 手部提词随链下线)
        self.assertEqual(api['17']['inputs']['denoise'], 0.44)
        self.assertNotIn('142', api)
        self.assertNotIn('301', api)
        self.assertNotIn('302', api)
        self.assertEqual(api['77']['inputs']['images'], ['176', 0])
        self.assertEqual(api['77']['inputs']['filename_prefix'],
                         '肥鱼OS/testbatch/fyi_109001')
        for n in M.SEED_NODES:
            self.assertEqual(api[n]['inputs']['seed'], 109001, n)
        # 脸细节器 176 仍在图中且引用完整(模板自带, 换文本自动继承)
        self.assertIn('176', api)
        # 负向 nsfw 保险必须在(非 R18 第一道)
        self.assertIn('nsfw', api['153']['inputs']['text'])

    def test_detailer_detectors_not_crossed(self):
        """1114 基线: 手部细节器 142 已摘链, 只剩 176(脸) → face_yolov8m。"""
        if not M.TEMPLATE_PNG.exists():
            self.skipTest('模板 PNG 不在本机(其他机器跳过)')
        api = M.build_api('POS', M.NEG_FIXED, 109002, 'detbatch')
        # 176 = 脸 → face_yolov8m(1111 修正保留)
        self.assertEqual(api['176']['inputs']['bbox_detector'], ['143', 0])
        self.assertEqual(api['143']['inputs']['model_name'], 'bbox/face_yolov8m.pt')
        # 1114: 142 手部细节器不在图中; 177(手检测器)是零引用孤儿——
        # ComfyUI 只从输出节点反向执行, 孤儿永不跑, 但仍要闸"不得被接线"
        self.assertNotIn('142', api)
        wired = set()
        for node in api.values():
            for ref in node['inputs'].values():
                if isinstance(ref, list) and len(ref) == 2:
                    wired.add((str(ref[0]), ref[1]))
        self.assertNotIn(('177', 0), wired)

    def test_free_request_no_rossi_leak(self):
        """1115 实锤修复: 模板 900 挂 rossi, 且初采 3 的 model 与全部 CLIP(165/153/176)
        都接 900 —— 无预设自由请求(薄荷/娜娜莉)必须把 900 归零, 否则全被 rossi@0.8
        染色(狼耳金发)。归零=数学恒等; 预设命中时必须原位覆盖成预设 LoRA+强度。"""
        if not M.TEMPLATE_PNG.exists():
            self.skipTest('模板 PNG 不在本机(其他机器跳过)')
        api = M.build_api('POS', M.NEG_FIXED, 109003, 'freebatch')
        self.assertEqual(api['900']['inputs']['strength_model'], 0.0)
        self.assertEqual(api['900']['inputs']['strength_clip'], 0.0)
        # 泄漏路径必须仍通到 900(归零而非摘线) —— 3 初采与 CLIP 的引用不动
        self.assertEqual(api['3']['inputs']['model'], ['900', 0])
        self.assertEqual(api['165']['inputs']['clip'], ['900', 1])
        # 预设命中: 900 覆盖为该角色 LoRA+强度(fish_q 与 rossi 各验一次)
        api_q = M.build_api('POS', M.NEG_FIXED, 109004, 'freebatch',
                            preset=M.CHARACTER_PRESETS['fish_q'])
        self.assertIn('musume(ds)-Illus', api_q['900']['inputs']['lora_name'])
        self.assertEqual(api_q['900']['inputs']['strength_model'], 1.0)
        api_r = M.build_api('POS', M.NEG_FIXED, 109005, 'freebatch',
                            preset=M.CHARACTER_PRESETS['fish_rossi'])
        self.assertIn('rossi', api_r['900']['inputs']['lora_name'])
        self.assertEqual(api_r['900']['inputs']['strength_model'], 0.8)

    def test_signature_weighting_and_wlop_back_to_1(self):
        """1111 署名/铁环 → 名称类提权进负向; wlop 1114 回退 0.7 后, 1123 用户拍板回 1.0
        (目检 1114 验收集「回到这套基线」; 署名残留接受, 署名帧换 seed 重投不改配置)。"""
        self.assertIn('(artist:wlop:1)', M.ART)
        self.assertNotIn('(artist:wlop:0.7)', M.ART)
        for t in ('(signature:1.5)', '(watermark:1.5)', '(artist name:1.4)',
                  '(ring on hand:1.25)', '(metal bracelet:1.2)'):
            self.assertIn(t, M.NEG_FIXED)
        # 画风骨架其余 11 个 tag 不许动
        for t in ('(artist:tianliang duohe fangdongye:0.9)', 'artist:ciloranko',
                  'artist:noyu', 'ningen mame', 'artist:dino', '(artist:fkey:0.8)'):
            self.assertIn(t, M.ART)

    def test_restraint_negatives_and_r18_lora_off(self):
        """1111 第二轮: 签名消了但手铐/脚镣变多 → 点名束缚具 + 尾位 R18 细节 LoRA 归零。"""
        for t in ('(shackles:1.35)', '(handcuffs:1.35)', '(leg irons:1.35)',
                  '(ankle cuffs:1.35)', '(leash:1.3)', '(chains:1.3)'):
            self.assertIn(t, M.NEG_FIXED)
        # 泛词 collar 会打掉正向的 pj shirt with a white lace collar, 不许进负向
        self.assertNotIn('(collar:', M.NEG_FIXED)
        self.assertEqual(M.DETAIL_LORA_STRENGTH, 0.0)
        if not M.TEMPLATE_PNG.exists():
            self.skipTest('模板 PNG 不在本机(其他机器跳过)')
        api = M.build_api('POS', M.NEG_FIXED, 109003, 'loraoffbatch')
        node = api[M.DETAIL_LORA_NODE]['inputs']
        self.assertEqual(node['strength_model'], 0.0)
        self.assertEqual(node['strength_clip'], 0.0)
        # 其余 LoRA 链强度不许被顺手改掉
        self.assertEqual(api['175']['inputs']['strength_model'], 1.0)
        self.assertEqual(api['188']['inputs']['strength_model'], -2.0)
        self.assertEqual(api['189']['inputs']['strength_model'], 1.0)
        self.assertEqual(api['193']['inputs']['strength_model'], -1.0)


class T7FishPreset(unittest.TestCase):
    """大肥鱼预设: Q版=1122 新款 civitai chibi LoRA(@1.0, 触发词在锚里) /
    女仆=旧 DeepseekChan(等 2971084 normal 款下载完同套探针后再换), 鲸尾都在锚里。"""

    def test_match_q_keywords(self):
        for s in ('q版大肥鱼', 'chibi fish girl', '二头身鱼娘', '肥鱼在打游戏',
                  'ds娘 sitting', 'whale maid girl', 'whalemaid mascot'):
            key, p = M.match_preset(s)
            self.assertEqual(key, 'fish_q', s)
            self.assertEqual(p['trigger'], '')          # 1122: 触发词逐字进锚, trigger 留空
            self.assertEqual(p['lora'],
                             'Deepseek [chibi] musume(ds)-Illus.safetensors')

    def test_match_maid_keywords(self):
        for s in ('大肥鱼女仆版', '女仆 fish girl', 'maid version whale maid',
                  '女仆版的你 whale maid'):
            key, p = M.match_preset(s)
            self.assertEqual(key, 'fish_maid', s)
            # 1122: fish_maid 同步换装 normal 主款, 触发词逐字进锚, trigger 留空
            self.assertEqual(p['trigger'], '')
            self.assertEqual(p['lora'],
                             'Deepseek musume(ds)-Illus.safetensors')
            self.assertIn('Deepseek musume', p['anchors'])
            self.assertIn('(white lace choker:1.3)', p['anchors'])

    def test_no_cross_character_misroute(self):
        # 别人的请求带版本词也不准路由到鱼 LoRA(身份词必须在场)
        for s in ('女仆装的铃兰', 'chibi 可莉', 'maid version standing',
                  'maid dress girl in garden', '二头身的纳西妲'):
            key, _p = M.match_preset(s)
            self.assertIsNone(key, s)

    def test_no_match_keeps_tail(self):
        self.assertIsNone(M.match_preset('white dress girl in garden')[0])

    def test_match_dsc_identity(self):
        # 1122: fish_dsc 用 identity 门 —— subject/outfit 里明写 "dsc" 才路由
        for s in ('dsc girl standing', 'dsc, waving', 'fish girl dsc version',
                  'dsc in elegant navy evening gown'):
            key, p = M.match_preset(s)
            self.assertEqual(key, 'fish_dsc', s)
            self.assertEqual(p['lora'], 'dsc_v2.safetensors')
            self.assertEqual(p['strength'], 1.0)
            self.assertEqual(p['trigger'], '')
            self.assertEqual(p['neg'], M.NEG_BASELINE_A02)
            # 裸激活锚: 只有触发词, 没有服装/特征词(服装/场景全交调用方)
            self.assertEqual(p['anchors'], '(solo:1.25), 1girl, dsc, ')
            self.assertNotIn('default_scene', p)   # 裸激活配方: 场景由 ARTIST 先验自出

    def test_compose_dsc_bare_formula(self):
        # 裸激活拼装: 锚=触发词, 调用方 outfit 跟进, 无 scene 时不补场景
        pos, neg, err, pk = M.compose('dsc girl waving, smiling', outfit='oversized white hoodie and grey shorts')
        self.assertIsNone(err)
        self.assertEqual(pk, 'fish_dsc')
        self.assertIn('1girl, dsc', pos)
        self.assertIn('oversized white hoodie and grey shorts', pos)
        self.assertNotIn('kitchen', pos)                    # 无 default_scene → 场景不注入
        self.assertNotIn('(chibi:', pos)                    # chibi 词禁入(doll 陷阱)
        self.assertEqual(neg, M.NEG_BASELINE_A02)
        # HEAD 不叠(锚里已有 solo/1girl)
        self.assertEqual(pos.count('(solo:1.25)'), 1)

    def test_dsc_not_routed_without_keyword(self):
        # 没有 dsc 词时, 即使描述像她也走 fish_q 默认(路由不靠长相靠字面)
        key, _p = M.match_preset('whale maid girl in gown')
        self.assertEqual(key, 'fish_q')

    def test_compose_injects_trigger_and_anchors(self):
        pos, neg, err, pk = M.compose('whale maid girl eating snacks at her desk')
        self.assertIsNone(err)
        self.assertEqual(pk, 'fish_q')
        # 1122 晚 真 Q 版定稿(cq12 逐字): 触发词小写字面+转义方括号; 鲸尾/鳍耳由
        # 触发词语义自带(锚不再钉 fish tail 词), 比例=(chibi:1.3)+full body
        self.assertIn('deepseek \\[chibi\\] musume', pos)
        self.assertIn('(chibi:1.3)', pos)
        self.assertIn('full body', pos)
        self.assertNotIn('(chibi:1.5)', pos)            # 半Q旧锚已退役
        self.assertNotIn('chibi proportions', pos)      # cq5 翻车词禁入
        self.assertNotIn('holding', pos.lower())
        # 1122: 调用方没给 scene → 预设 default_scene 自动补上(1114 基线第⑤段)
        # 1122 偏色事故修正: 兜底场景换四臂臂P 验证基准句(kitchen); afternoon 已清
        self.assertIn('kitchen, wooden table, bright daylight', pos)
        self.assertNotIn('afternoon', pos)
        # 1122 偏色四臂定案: fish 预设负向整份换 A_02 原文 —— NEG_FIXED 的 24 个
        # 空转压制词(署名/束缚/黑丝)推崩色 +11 R-B(同 seed 979130 实测 +21→+32)
        # 1122 晚真 Q 版追加: 修剪伴生组(cq12) —— 尺寸对撞词与 holding 两条必须摘掉
        _pos, neg, _err, _pk = M.compose('whale maid girl eating snacks at her desk')
        self.assertIn('(bell:1.35)', neg)               # A_02 原文指纹(含铃铛组)
        self.assertNotIn('(pantyhose:1.3)', neg)        # 黑丝组已随整份替换消失
        self.assertNotIn('(shackles:1.35)', neg)        # 束缚组已消失
        self.assertEqual(neg, M.NEG_BASELINE_A02 +
                         ', (doll:1.4), (plush toy:1.4), (stuffed animal:1.3), '
                         '(floating head:1.4), (chibi icon:1.4), (mascot:1.3), (sticker:1.3), '
                         'second girl, 2girls, multiple girls, extra character')
        self.assertNotIn('tiny figure', neg)            # 尺寸对撞词已摘(主角本人要变小)
        self.assertNotIn('miniature girl', neg)
        self.assertNotIn('holding', neg.lower())        # cq12: holding 负向=大手注入源
        # 调用方给了 scene → 调用方优先, 不叠默认场景
        pos2, _n, err2, _pk = M.compose('whale maid girl eating snacks at her desk',
                                        scene='kitchen, wooden table, bright daylight')
        self.assertIsNone(err2)
        self.assertIn('kitchen, wooden table', pos2)
        self.assertNotIn('cream sofa', pos2)
        self.assertLessEqual(len(pos), M.LIMIT)

    def test_build_api_swaps_tail_lora(self):
        if not M.TEMPLATE_PNG.exists():
            self.skipTest('模板 PNG 不在本机')
        _k, p = M.match_preset('q版大肥鱼')
        api = M.build_api('POS', M.NEG_FIXED, 109010, 'fishbatch', preset=p)
        tail = api[M.TAIL_LORA_NODE]['inputs']
        self.assertEqual(tail['lora_name'], 'Deepseek [chibi] musume(ds)-Illus.safetensors')
        self.assertEqual(tail['strength_model'], 1.0)
        self.assertEqual(api['3']['inputs']['model'], [M.TAIL_LORA_NODE, 0])
        self.assertEqual(api['176']['inputs']['model'], [M.TAIL_LORA_NODE, 0])
        # 女仆版换的是 normal 主款(1122 换装; DeepseekChan 已退役)
        _k2, p2 = M.match_preset('女仆版 大肥鱼')
        api2 = M.build_api('POS', M.NEG_FIXED, 109011, 'maidbatch', preset=p2)
        self.assertEqual(api2[M.TAIL_LORA_NODE]['inputs']['lora_name'],
                         'Deepseek musume(ds)-Illus.safetensors')
        # 不换时保持模板原样(rossi)
        api3 = M.build_api('POS', M.NEG_FIXED, 109012, 'plainbatch')
        self.assertIn('rossi', api3[M.TAIL_LORA_NODE]['inputs']['lora_name'])

    def test_maid_baseline_1114_six_items(self):
        """大女仆(fish_maid)路径的 1114 基线六项锁(2026-11-26 主人给的基线表) ——
        任何一项被顺手改动都要在这里红:
          ① 精修链 2x RealESRGAN → 2048x3072 → VAEEncodeTiled → dn0.44
          ② wlop 1   ③ contrast −2   ④ brightness +1
          ⑤ 142 手细节器无   ⑥ 分辨率 2048x3072
        """
        if not M.TEMPLATE_PNG.exists():
            self.skipTest('模板 PNG 不在本机(其他机器跳过)')
        p = M.CHARACTER_PRESETS['fish_maid']
        pos, neg, err, key = M.compose(
            '肥鱼, maid version, girl sitting behind a night market stall, '
            'one hand flat on the counter, fingers spread',
            '(deep blue dress:1.35)',
            'night flea market, paper lanterns, warm string lights, warm orange glow, cozy, night')
        self.assertIsNone(err)
        self.assertEqual(key, 'fish_maid')             # 双词门: 肥鱼 + maid version
        api = M.build_api(pos, neg, 979930, 'maidbase', preset=p)

        # ① 精修链
        self.assertEqual(api['65']['class_type'], 'VAEDecode')
        self.assertEqual(api['65']['inputs']['samples'], ['3', 0])   # 不能接 17 的输入位(依赖环)
        self.assertEqual(api['61']['class_type'], 'UpscaleModelLoader')
        self.assertEqual(api['61']['inputs']['model_name'], 'RealESRGAN_x4plus_anime_6B.pth')
        self.assertEqual(api['60']['class_type'], 'ImageUpscaleWithModel')
        self.assertEqual(api['62']['class_type'], 'ImageScale')
        self.assertEqual(api['62']['inputs']['upscale_method'], 'lanczos')
        self.assertEqual(api['63']['class_type'], 'VAEEncodeTiled')
        self.assertEqual(api['63']['inputs']['tile_size'], 512)
        self.assertEqual(api['63']['inputs']['overlap'], 64)
        self.assertEqual(api['17']['inputs']['latent_image'], ['63', 0])
        self.assertEqual(api['17']['inputs']['denoise'], 0.44)
        self.assertEqual(api['17']['inputs']['steps'], 25)
        self.assertEqual(api['17']['inputs']['cfg'], 4.6)
        self.assertEqual(api['17']['inputs']['sampler_name'], 'dpmpp_2m')
        self.assertEqual(api['17']['inputs']['scheduler'], 'karras')

        # ② wlop 1
        self.assertIn('(artist:wlop:1)', pos)

        # ③ contrast −2 / ④ brightness +1
        self.assertEqual(api['188']['inputs']['lora_name'], 'add_contrast_XL.safetensors')
        self.assertEqual(api['188']['inputs']['strength_model'], -2.0)
        self.assertEqual(api['189']['inputs']['lora_name'], 'add_brightness_XL.safetensors')
        self.assertEqual(api['189']['inputs']['strength_model'], 1.0)

        # ⑤ 142 手细节器无(连专用提词 301/302 一起), 出图走 176 脸细节器
        for n in ('142', '301', '302'):
            self.assertNotIn(n, api)
        self.assertEqual(api['77']['inputs']['images'], ['176', 0])
        wired = set()
        for node in api.values():
            for ref in node['inputs'].values():
                if isinstance(ref, list) and len(ref) == 2:
                    wired.add((str(ref[0]), ref[1]))
        self.assertNotIn(('142', 0), wired)
        self.assertNotIn(('177', 0), wired)             # 手检测器也是零引用孤儿

        # ⑥ 分辨率 2048x3072(底图 1024x1536 = 净 2x)
        self.assertEqual((M.OUT_W, M.OUT_H), (2048, 3072))
        self.assertEqual(api['62']['inputs']['width'], 2048)
        self.assertEqual(api['62']['inputs']['height'], 3072)
        self.assertEqual(api['23']['inputs']['width'], 1024)
        self.assertEqual(api['23']['inputs']['height'], 1536)

        # 预设角色槽: 900 是她的 LoRA, 两段精修(17/176)都挂 900 不洗角色
        self.assertEqual(api['900']['inputs']['lora_name'],
                         'Deepseek musume(ds)-Illus.safetensors')
        self.assertEqual(api['900']['inputs']['strength_model'], 1.0)
        self.assertEqual(api['17']['inputs']['model'], ['900', 0])
        self.assertEqual(api['176']['inputs']['model'], ['900', 0])


class T8MossEngine(unittest.TestCase):
    """MOSS 引擎(1113): 权重剥离 / 扁平 sampling_mode 键 / 手部警示 / 官方负面平词。"""

    @classmethod
    def setUpClass(cls):
        cls._led_tmp = tempfile.mkdtemp(prefix='fyimg_led_')
        cls._led_old = M.LEDGER
        M.LEDGER = Path(cls._led_tmp) / 'ledger.jsonl'   # 1128: 单测不许写生产台账

    @classmethod
    def tearDownClass(cls):
        M.LEDGER = cls._led_old
        shutil.rmtree(cls._led_tmp, ignore_errors=True)

    def test_compose_strips_sdxl_weights(self):
        pos, _note, err = M.moss_compose('(white dress:1.3), ((long hair:1.2))',
                                         'red shoes', 'night garden')
        self.assertIsNone(err)
        self.assertNotIn(':1.3', pos)
        self.assertNotIn(':1.2', pos)
        self.assertIn('white dress', pos)
        self.assertIn('long hair', pos)
        self.assertIn('red shoes', pos)
        self.assertIn('night garden', pos)
        # 中文/引号逐字保留(MOSS 双语, 引号内文字会被逐字画进图)
        pos2, _n2, err2 = M.moss_compose('sign reads "肥鱼咖啡"', '', '')
        self.assertIsNone(err2)
        self.assertIn('肥鱼咖啡', pos2)

    def test_compose_hand_closeup_note(self):
        _pos, note, _err = M.moss_compose('close-up of her hand holding a teacup', '', '')
        self.assertIsNotNone(note)
        self.assertIn('sdxl', note)
        _p2, note2, _e2 = M.moss_compose('a coffee shop at night, sign reading "OPEN"', '', '')
        self.assertIsNone(note2)

    def test_compose_over_limit(self):
        _p, _n, err = M.moss_compose(('word ' * 500).strip(), '', '')
        self.assertIn('描述过长', err)

    def test_build_api_flat_sampling_keys(self):
        """TextGenerate 必须**平铺** sampling_mode.* 键(嵌套能过校验但执行报错, 1110 实锤)。"""
        api = M.build_moss_api('POS', M.MOSS_NEG, 109100, 'feiyuOS_moss/b1/fym_109100',
                               enhance=True)
        self.assertEqual(api['4']['inputs']['text'], ['10', 0])      # 正向来自扩写器
        self.assertEqual(api['10']['class_type'], 'TextGenerate')
        tg = api['10']['inputs']
        self.assertEqual(tg['sampling_mode'], 'on')
        for k in ('sampling_mode.temperature', 'sampling_mode.top_k',
                  'sampling_mode.top_p', 'sampling_mode.min_p',
                  'sampling_mode.repetition_penalty', 'sampling_mode.seed'):
            self.assertIn(k, tg, k)
        self.assertEqual(tg['sampling_mode.seed'], 109100)
        self.assertEqual(tg['max_length'], 1024)
        self.assertEqual(api['7']['inputs']['positive'], ['4', 0])
        self.assertEqual(api['7']['inputs']['cfg'], 2.5)
        self.assertEqual(api['7']['inputs']['sampler_name'], 'er_sde')
        self.assertEqual(api['2']['inputs']['type'], 'moss_image')   # CLIPLoader type 铁律
        self.assertEqual(api['9']['inputs']['filename_prefix'],
                         'feiyuOS_moss/b1/fym_109100')
        # enhance=False: 直连原文, 无 TextGenerate 节点
        api2 = M.build_moss_api('POS RAW', M.MOSS_NEG, 109101, 'p', enhance=False)
        self.assertEqual(api2['4']['inputs']['text'], 'POS RAW')
        self.assertNotIn('10', api2)
        self.assertEqual(api['5']['inputs']['text'], M.MOSS_NEG)

    def test_build_api_default_no_enhancer(self):
        """契约 §五.3: TextGenerate 本契约不用 → 默认直连, 显式 enhance=true 才开。"""
        api = M.build_moss_api('POS', M.MOSS_NEG, 1, 'p')
        self.assertEqual(api['4']['inputs']['text'], 'POS')
        self.assertNotIn('10', api)

    def test_compose_quoted_text_over_150_rejected(self):
        long_cn = '一二三四五六七八九十' * 16          # 160 字 → 拒
        _p, _n, err = M.moss_compose('poster with text "%s"' % long_cn, '', '')
        self.assertIn('拆块', err)
        short_cn = '一二三四五六七八九十' * 14          # 140 字 → 放行
        p, _n, e = M.moss_compose('poster with text "%s"' % short_cn, '', '')
        self.assertIsNone(e)

    def test_moss_neg_is_official_plain_words(self):
        self.assertIn('nsfw', M.MOSS_NEG)
        self.assertIn('multiple girls', M.MOSS_NEG)   # 契约 §四.5 业务负向平词追加
        self.assertNotIn(':1.', M.MOSS_NEG)           # MOSS 加权语法无效, 必须平词

    def test_free_tolerates_empty_body(self):
        """owner 验收反馈 A: ComfyUI /free 回 **200 + 空 body** → json.loads('') 必炸,
        动作其实生效了却记 ok:false(ledger 里那条 moss_free 假失败)。空体按 {} 处理。"""
        class R:
            def read(self):
                return b''

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        old_url, old_led = urllib.request.urlopen, M.LEDGER
        tmp = tempfile.mkdtemp(prefix='fyimg_ledger_')
        led = Path(tmp) / 'ledger_empty.jsonl'
        M.LEDGER = led
        urllib.request.urlopen = lambda req, timeout=None: R()
        try:
            self.assertEqual(M._post('/free', {}, base='http://127.0.0.1:9'), {})
            self.assertTrue(M.moss_free())
        finally:
            urllib.request.urlopen, M.LEDGER = old_url, old_led
        recs = [json.loads(l) for l in led.read_text(encoding='utf-8').splitlines() if l.strip()]
        self.assertTrue(recs and recs[-1]['ok'] is True, recs)   # 不再是假失败
        shutil.rmtree(tmp, ignore_errors=True)

    def test_vram_gate_frees_idle_moss_residue(self):
        """owner 验收反馈 B: 8190 跑完图模型常驻 ~12.3G(**queue=0 也占着**) → 同一实例的
        第二单被自己的驻留显存误判成"宿主在跑大型游戏"拒掉。修后 8190 空载先 /free 再测。"""
        import types

        def _stub(free_seq, moss_q, freed):
            return {
                'comfy_queue_count': lambda: 0,
                '_queue_count': lambda url, timeout=5: 0,
                'vram_free_gb': lambda: free_seq.pop(0) if free_seq else 12.0,
                'comfy_probe': lambda timeout=3: False,
                'moss_probe': lambda timeout=3: True,
                'moss_queue_count': lambda: moss_q,
                'moss_free': lambda: (freed.append(1), True)[1],
                'time': types.SimpleNamespace(sleep=lambda s: None),
            }

        def run(stubs):
            old = {k: getattr(M, k) for k in stubs}
            for k, v in stubs.items():
                setattr(M, k, v)
            try:
                return M.moss_vram_gate()
            finally:
                for k, v in old.items():
                    setattr(M, k, v)

        # ① 8190 空载驻模(3.4G) → 先卸自己的残留(回 12G) → 放行
        freed = []
        self.assertIsNone(run(_stub([3.4, 12.0], 0, freed)))
        self.assertEqual(len(freed), 1, '空载时应先卸 8190 自己的驻留模型')
        # ② 8190 队列忙(别人在跑) → 不许动它, 照旧拒单(不动别人的负载)
        freed2 = []
        self.assertIn('大型游戏', run(_stub([3.4, 3.4, 3.4], 2, freed2)) or '')
        self.assertEqual(freed2, [], '8190 队列忙时不该去 /free 它的模型')


class T6Xhy(unittest.TestCase):
    """xhy 云端引擎(1126): 纯逻辑/安全闸, 一律不联网。

    联网验收不在这里 —— 真调用见 docs/生图模块_xhy接入_1126.md, 走 18082 /mcp 真端点。
    """

    @classmethod
    def setUpClass(cls):
        cls._led_tmp = tempfile.mkdtemp(prefix='fyimg_led_')
        cls._led_old = M.LEDGER
        M.LEDGER = Path(cls._led_tmp) / 'ledger.jsonl'   # 1128: 单测不许写生产台账

    @classmethod
    def tearDownClass(cls):
        M.LEDGER = cls._led_old
        shutil.rmtree(cls._led_tmp, ignore_errors=True)

    def test_ref_dir_jail(self):
        """参考图目录闸: 只许 XHY_REF_DIR 内文件名, 绝对路径/上跳/越界一律拒。"""
        self.assertEqual(M._xhy_resolve_refs(''), ([], None))
        self.assertEqual(M._xhy_resolve_refs(None), ([], None))
        self.assertEqual(M._xhy_resolve_refs([]), ([], None))

        _, err = M._xhy_resolve_refs(r'C:\Windows\win.ini')
        self.assertIn('不接受路径', err)
        _, err = M._xhy_resolve_refs('../../etc/passwd')
        self.assertIn('不接受路径', err)
        _, err = M._xhy_resolve_refs(r'..\..\secret.txt')
        self.assertIn('不接受路径', err)
        # 不存在的名字: 报错里要列出可用清单(调用方才知道该写什么)
        _, err = M._xhy_resolve_refs('__no_such_ref__.png')
        self.assertIn('参考图不存在', err)
        # 真名(环境里有就放行, 没有则跳过)
        refs = M._xhy_list_refs()
        if 'refA_q版三视图.jpg' in refs:
            got, err = M._xhy_resolve_refs('refA_q版三视图.jpg')
            self.assertIsNone(err)
            self.assertEqual(len(got), 1)
            self.assertTrue(str(got[0]).startswith(str(M.XHY_REF_DIR)))

    def test_size_for_panels(self):
        """分格数 → 尺寸: 4 格方版, 6/9 格横版(1126 实测六格必须 1536x1024 才排得开)。"""
        self.assertEqual(M._xhy_size_for(2), '1024x1024')
        self.assertEqual(M._xhy_size_for(4), '1024x1024')
        self.assertEqual(M._xhy_size_for(6), '1536x1024')
        self.assertEqual(M._xhy_size_for(9), '1536x1024')

    def test_comic_prompt_caption_modes(self):
        """caption 三档必须是显式控制项(1126 实测: 不指定时后端有时带旁白有时不带)。"""
        story = '今天去钓鱼坐了三小时一条没上钩'
        cap = M._comic_prompt(story, 4, 'q', 'caption', False)
        self.assertIn('旁白', cap)
        self.assertIn('画框之外', cap)                # 旁白条必须在画面外(1126晚: 文字入画=售罄木牌事故)
        self.assertIn('不得出现任何文字', cap)        # 画面内部禁杂字
        self.assertNotIn('逐字', cap)                 # 1126晚撤逐字(漏字/改写/文字跑底边的根源)
        self.assertNotIn('不要出现任何文字', cap)
        bub = M._comic_prompt(story, 4, 'q', 'bubble', False)
        self.assertIn('每一格都必须至少画一个中文对白气泡', bub)   # 旧词"可以带"=可以一格都不画
        self.assertIn('尾巴指向说话者', bub)          # 气泡必须贴说话角色
        self.assertIn('气泡里面', bub)                # 台词在泡内, 不是格子底边
        self.assertIn('14个字', bub)                  # 台词长度约束
        self.assertIn('不要写旁白', bub)              # 否定式: 提了旁白但明确禁止
        self.assertNotIn('旁白文字条', bub)
        non = M._comic_prompt(story, 4, 'q', 'none', False)
        self.assertIn('不要出现任何文字', non)
        # 参考图存在时才加角色锁定句(不给参考图就不许凭空承诺一致性)
        self.assertNotIn('严格按参考图', cap)
        self.assertIn('严格按参考图', M._comic_prompt(story, 4, 'q', 'caption', True))

    def test_comic_prompt_layouts(self):
        story = '今天去钓鱼坐了三小时一条没上钩'
        self.assertIn('2x2', M._comic_prompt(story, 4, 'q', 'caption', False))
        self.assertIn('3x2', M._comic_prompt(story, 6, 'q', 'caption', False))
        self.assertIn('3x3', M._comic_prompt(story, 9, 'q', 'caption', False))
        self.assertIn('四格漫画', M._comic_prompt(story, 4, 'q', 'caption', False))
        self.assertIn('六格漫画', M._comic_prompt(story, 6, 'q', 'caption', False))
        # 1126晚: 阅读顺序必须写死(样张第二张对白顺序乱 = 没告诉模型怎么读)
        four = M._comic_prompt(story, 4, 'q', 'caption', False)
        self.assertIn('阅读顺序固定', four)
        self.assertIn('左上=第1格', four)
        # 1126晚二发实测: 问答次序被模型重排(第1格先答第2格才问) ⇒ 锁死节拍顺序
        self.assertIn('先问先画', four)
        self.assertIn('不许把问答调换次序', four)
        # 每格安全留白(1126晚: 文字/气泡压过黑边框)
        self.assertIn('安全留白', four)
        # panels=2 不许落进 2x2 分支(1126 实测: 只写"四格"就会画出四格)
        two = M._comic_prompt(story, 2, 'q', 'caption', False)
        self.assertIn('两格漫画', two)
        self.assertIn('1x2', two)
        self.assertNotIn('2x2', two)
        self.assertNotIn('四格', two)
        # 未知风格回落 q, 不炸
        self.assertIn('Q版', M._comic_prompt(story, 4, 'no-such-style', 'caption', False))

    def test_gen_comic_default_caption_is_bubble(self):
        """1126晚 主人定: 四格默认带角色对白 ⇒ 不传 caption 必须落 bubble(旧默认=旁白条)。"""
        old = (M.FAKE, M.OUT_BASE, M.SEED_USED_FILE, M.PUBLISH, M._LAST_GEN_TS[0])
        import tempfile
        sb = tempfile.mkdtemp(prefix='fyimg_comic_')
        try:
            M.FAKE, M.PUBLISH = True, ''
            M.OUT_BASE = Path(sb) / 'out'
            M.SEED_USED_FILE = Path(sb) / 'seed.json'
            M._LAST_GEN_TS[0] = 0.0
            r = M.tool_gen_comic({'story': '今天去钓鱼坐了三小时一条都没上钩，中午把饭团吃了'})
            self.assertTrue(r.get('ok'), r)
            self.assertEqual(r.get('caption'), 'bubble')
            self.assertIn('对白气泡', r.get('prompt_head', ''))
            # 显式 caption=bubble 同样落 bubble; 非法值回落 bubble
            M._LAST_GEN_TS[0] = 0.0
            r2 = M.tool_gen_comic({'story': '今天去钓鱼坐了三小时一条都没上钩，中午把饭团吃了',
                                   'caption': 'wat'})
            self.assertEqual(r2.get('caption'), 'bubble')
        finally:
            M.FAKE, M.OUT_BASE, M.SEED_USED_FILE, M.PUBLISH, M._LAST_GEN_TS[0] = old
            shutil.rmtree(sb, ignore_errors=True)

    def test_gen_comic_gates_no_network(self):
        """gen_comic 的三道前置闸必须在**发网络之前**拦住。"""
        # ① R18
        r = M.tool_gen_comic({'story': '画她全裸在浴室里做爱的场景'})
        self.assertFalse(r['ok'])
        self.assertIn('R18', r['reason'])
        # ② 真人
        r = M.tool_gen_comic({'story': '画真人版某个偶像在海边唱歌的样子'})
        self.assertFalse(r['ok'])
        self.assertIn('真人', r['reason'])
        # ③ story 太短
        r = M.tool_gen_comic({'story': '钓鱼'})
        self.assertFalse(r['ok'])
        self.assertIn('story 太短', r['reason'])
        # ④ 参考图越界(网络请求前就得拒)
        r = M.tool_gen_comic({'story': '今天去钓鱼钓到三条大鱼好开心',
                              'reference': ['../../secret.txt']})
        self.assertFalse(r['ok'])
        self.assertIn('不接受路径', r['reason'])

    def test_gen_image_xhy_validations(self):
        """engine=xhy 的参数闸(不联网)。"""
        old_ts = M._LAST_GEN_TS[0]
        M._LAST_GEN_TS[0] = 0.0          # 隔离: 参数校验不该被前一个测试的节流干扰
        try:
            r = M.tool_gen_image({'subject': 'a', 'engine': 'xhy'})
            self.assertFalse(r['ok'])
            self.assertIn('自然语言', r['reason'])        # 提示用中文, 不是 danbooru tag
            r = M.tool_gen_image({'subject': '蓝发小胖鱼女仆在海边咖啡馆端托盘',
                                  'engine': 'xhy', 'size': '4096x4096'})
            self.assertFalse(r['ok'])
            self.assertIn('1024x1024', r['reason'])
            # 拒单闸对 xhy 同样生效
            r = M.tool_gen_image({'subject': 'nude girl in bathtub posing', 'engine': 'xhy'})
            self.assertFalse(r['ok'])
            self.assertIn('R18', r['reason'])
        finally:
            M._LAST_GEN_TS[0] = old_ts

    def test_default_engine_is_xhy(self):
        """1126 主人令: 默认引擎 = xhy。改回 sdxl 就是违背指令, 必须红。"""
        self.assertEqual(M.DEFAULT_ENGINE, 'xhy')
        # 环境变量可回退(留一条退路, 但默认值必须是 xhy)
        self.assertIn('FEIYU_IMAGE_DEFAULT_ENGINE', (HERE / 'feiyu_image_mcp.py')
                      .read_text(encoding='utf-8'))

    def test_char_block_autolocks_fish(self):
        """认角色: 画大肥鱼/鱼娘 → 中文外观锚 + 自动参考图; 别的角色不硬套鱼外观。"""
        # Q 版
        blk, ref = M._xhy_char_block('q版大肥鱼在打游戏', '')
        self.assertIn('鲸鱼', blk)
        self.assertIn('Q版', blk)
        self.assertEqual(ref, M.XHY_AUTO_REF)
        # 女仆版
        blk2, ref2 = M._xhy_char_block('大肥鱼女仆版在咖啡馆', '')
        self.assertIn('鲸鱼', blk2)
        self.assertIn('女仆', blk2)
        self.assertEqual(ref2, M.XHY_AUTO_REF)
        # 只写 fish girl 也算
        blk3, ref3 = M._xhy_char_block('whale maid reading a book', '')
        self.assertIn('鲸鱼', blk3)
        self.assertEqual(ref3, M.XHY_AUTO_REF)
        # 洛茜: 不套鱼外观, 也不自动挂鱼参考图
        blk4, ref4 = M._xhy_char_block('洛茜穿红斗篷', '')
        self.assertIn('洛茜', blk4)
        self.assertNotIn('鲸鱼', blk4)
        self.assertIsNone(ref4)
        # 无关请求: 什么都不加(不许把鱼的外观强加给别人)
        blk5, ref5 = M._xhy_char_block('银发少女在图书馆看书', '')
        self.assertEqual(blk5, '')
        self.assertIsNone(ref5)

    def test_three_forms_and_clean_router(self):
        """1126 主人纠错: 她不胖 + 三形态(Q版/泡泡/小女仆) + 纯净道。"""
        # ① 默认 Q 版: refA, 锚里**不许**出现旧的致胖措辞（"不胖"是正向引导, 允许）
        blk, ref = M._xhy_char_block('q版大肥鱼在打游戏', '')
        for bad in ('小胖鱼', '又圆又软', '圆润可爱', '成年女仆比例'):
            self.assertNotIn(bad, blk)
        self.assertEqual(ref, M.XHY_CHIBI_REF)
        self.assertIn('Q版', blk)
        # ② 泡泡: refB
        blk, ref = M._xhy_char_block('泡泡在海边散步', '')
        self.assertEqual(ref, M.XHY_PAOPAO_REF)
        self.assertIn('泡泡', blk)
        # ③ 小女仆: refC, 四头身纤细
        blk, ref = M._xhy_char_block('大肥鱼小女仆在擦地板', '')
        self.assertEqual(ref, M.XHY_LITTLEMAID_REF)
        self.assertIn('四头身', blk)
        self.assertIn('不胖', blk)
        # ④ 显式 character 参数（不依赖关键词）
        self.assertEqual(M._xhy_char_block('她在看书', '', 'paopao')[1], M.XHY_PAOPAO_REF)
        self.assertEqual(M._xhy_char_block('她在看书', '', 'littlemaid')[1], M.XHY_LITTLEMAID_REF)
        self.assertEqual(M._xhy_char_block('她在看书', '', 'q')[1], M.XHY_CHIBI_REF)
        # ⑤ 纯净道: 关键词 + 显式 character=clean 都不挂角色/参考图
        blk, ref = M._xhy_char_block('纯净生图 画一只橘猫', '')
        self.assertEqual((blk, ref), ('', None))
        blk, ref = M._xhy_char_block('大肥鱼在弹琴', '', 'clean')
        self.assertEqual((blk, ref), ('', None))
        # ⑥ 误命中防护: 「随便画个大肥鱼」不是纯净, 仍锁角色
        blk, ref = M._xhy_char_block('随便画个大肥鱼在煮饭', '')
        self.assertTrue(blk)
        self.assertEqual(ref, M.XHY_AUTO_REF)

    def test_clean_tool_and_character_fake_chain(self):
        """纯净工具 gen_image_clean 与三形态参数在 FAKE 全链上真跑一遍。"""
        old = (M.FAKE, M.OUT_BASE, M.SEED_USED_FILE, M.PUBLISH, M._LAST_GEN_TS[0])
        import tempfile
        sb = tempfile.mkdtemp(prefix='fyimg_clean_')
        try:
            M.FAKE, M.PUBLISH = True, ''
            M.OUT_BASE = Path(sb) / 'out'
            M.SEED_USED_FILE = Path(sb) / 'seed.json'
            M._LAST_GEN_TS[0] = 0.0
            # 纯净工具: 画一只猫, 不锁角色不挂参考图
            r = M.tool_gen_image_clean({'subject': '画一只橘猫坐在窗台上'})
            self.assertTrue(r.get('ok'), r)
            self.assertFalse(r.get('char_locked'))
            self.assertIsNone(r.get('auto_ref'))
            self.assertTrue(r.get('clean'))
            self.assertEqual(r.get('tool'), 'gen_image_clean')
            self.assertNotIn('人物形象', r.get('prompt', ''))
            # 小女仆形态: 挂 refC
            M._LAST_GEN_TS[0] = 0.0
            r2 = M.tool_gen_image({'subject': '她今天在擦地板', 'character': 'littlemaid'})
            self.assertTrue(r2.get('ok'), r2)
            self.assertEqual(r2.get('auto_ref'), M.XHY_LITTLEMAID_REF)
            self.assertTrue(r2.get('char_locked'))
            self.assertFalse(r2.get('clean'))
        finally:
            M.FAKE, M.OUT_BASE, M.SEED_USED_FILE, M.PUBLISH, M._LAST_GEN_TS[0] = old
            shutil.rmtree(sb, ignore_errors=True)

    def test_xhy_scene_adds_composition(self):
        """1126晚: xhy 路径真给了 scene 才补构图要求; 不给不塞(特写/头像类)。"""
        old = (M.FAKE, M.OUT_BASE, M.SEED_USED_FILE, M.PUBLISH, M._LAST_GEN_TS[0])
        import tempfile
        sb = tempfile.mkdtemp(prefix='fyimg_xhycomp_')
        try:
            M.FAKE, M.PUBLISH = True, ''
            M.OUT_BASE = Path(sb) / 'out'
            M.SEED_USED_FILE = Path(sb) / 'seed.json'
            M._LAST_GEN_TS[0] = 0.0
            r = M.tool_gen_image({'subject': '画一只柯基在海边的草地上追皮球',
                                  'scene': '海边草地, 傍晚的阳光', 'character': 'clean'})
            self.assertTrue(r.get('ok'), r)
            self.assertIn('构图要求', r.get('prompt', ''))
            self.assertIn('前景、中景、背景', r.get('prompt', ''))
            M._LAST_GEN_TS[0] = 0.0
            r2 = M.tool_gen_image({'subject': '画一只柯基的脸部特写头像',
                                   'character': 'clean'})
            self.assertTrue(r2.get('ok'), r2)
            self.assertNotIn('构图要求', r2.get('prompt', ''))
        finally:
            M.FAKE, M.OUT_BASE, M.SEED_USED_FILE, M.PUBLISH, M._LAST_GEN_TS[0] = old
            shutil.rmtree(sb, ignore_errors=True)

    def test_default_engine_fake_full_chain(self):
        """默认引擎(--不传 engine) 的 xhy FAKE 全链 + 自动挂参考图标记。"""
        old = (M.FAKE, M.OUT_BASE, M.SEED_USED_FILE, M.PUBLISH, M._LAST_GEN_TS[0])
        import tempfile
        sb = tempfile.mkdtemp(prefix='fyimg_defeng_')
        try:
            M.FAKE, M.PUBLISH = True, ''
            M.OUT_BASE = Path(sb) / 'out'
            M.SEED_USED_FILE = Path(sb) / 'seed.json'
            M._LAST_GEN_TS[0] = 0.0
            # ① 画她自己 → 必须挂参考图 + 中文锚
            r = M.tool_gen_image({'subject': 'q版大肥鱼在厨房煮饭'})
            self.assertTrue(r.get('ok'), r)
            self.assertEqual(r['engine'], 'xhy')
            self.assertTrue(r.get('fake'))
            self.assertTrue(r.get('char_locked'), r)
            self.assertEqual(r.get('auto_ref'), M.XHY_AUTO_REF)
            self.assertIn('鲸鱼围裙', r.get('prompt', '').replace('图案', '围裙'))
            self.assertTrue(r.get('washed', 0) > 0)
            # ② 无关请求 → 不加角色锚
            M._LAST_GEN_TS[0] = 0.0
            r2 = M.tool_gen_image({'subject': '银发少女在图书馆看书'})
            self.assertTrue(r2.get('ok'), r2)
            self.assertFalse(r2.get('char_locked'))
            self.assertIsNone(r2.get('auto_ref'))
        finally:
            (M.FAKE, M.OUT_BASE, M.SEED_USED_FILE, M.PUBLISH, M._LAST_GEN_TS[0]) = old
            shutil.rmtree(sb, ignore_errors=True)

    def test_ledger_audit_fields_1127(self):
        """1127 对账教训锁: 台账必须能回答"这单走了哪条路由/为什么被拒" ——
        三条引擎的成功行都带 subject/outfit(+sdxl 的 preset / xhy 的 character+auto_ref),
        拒单行带 engine+subject。没有这层, 事后只能靠目录名 slug 和图尺寸猜。"""
        old = (M.FAKE, M.OUT_BASE, M.SEED_USED_FILE, M.PUBLISH, M._LAST_GEN_TS[0], M.LEDGER)
        import tempfile
        sb = tempfile.mkdtemp(prefix='fyimg_ledaudit_')
        try:
            M.FAKE, M.PUBLISH = True, ''
            M.OUT_BASE = Path(sb) / 'out'
            M.SEED_USED_FILE = Path(sb) / 'seed.json'
            M.LEDGER = Path(sb) / 'ledger.jsonl'
            M._LAST_GEN_TS[0] = 0.0

            def last_row():
                rows = [json.loads(l) for l in M.LEDGER.read_text(encoding='utf-8').splitlines()
                        if l.strip()]
                self.assertTrue(rows, 'ledger 为空')
                return rows[-1]

            # ① xhy 成功行: engine + subject + auto_ref(+character)
            r = M.tool_gen_image({'subject': 'q版大肥鱼在厨房煮饭'})
            self.assertTrue(r.get('ok'), r)
            d = last_row()
            self.assertEqual(d['engine'], 'xhy')
            self.assertIn('大肥鱼', d['subject'])
            self.assertEqual(d['auto_ref'], M.XHY_AUTO_REF)
            # FAKE 期间每一行必须自证(1128: 否则测试行只能靠 batch_dir 带 Temp 猜)
            self.assertIs(d.get('fake'), True)
            # ② 拒单行: engine + subject 都在(R18 词在 check_request 被拦)
            M._LAST_GEN_TS[0] = 0.0
            r2 = M.tool_gen_image({'subject': '画个全裸少女', 'engine': 'xhy'})
            self.assertFalse(r2.get('ok'))
            d2 = last_row()
            self.assertFalse(d2['ok'])
            self.assertIn('reject', d2)
            self.assertEqual(d2['engine'], 'xhy')
            self.assertIn('全裸', d2['subject'])
            # ③ sdxl fake 成功行: engine + preset 路由结果
            M._LAST_GEN_TS[0] = 0.0
            r3 = M.tool_gen_image({'subject': '大肥鱼女仆版端托盘', 'engine': 'sdxl'})
            self.assertTrue(r3.get('ok'), r3)
            d3 = last_row()
            self.assertEqual(d3['engine'], 'sdxl')
            self.assertEqual(d3['preset'], 'fish_maid')
            self.assertIn('女仆', d3['subject'])
        finally:
            (M.FAKE, M.OUT_BASE, M.SEED_USED_FILE, M.PUBLISH, M._LAST_GEN_TS[0],
             M.LEDGER) = old
            shutil.rmtree(sb, ignore_errors=True)

    def test_comic_fake_and_char_autolock(self):
        """gen_comic FAKE 全链 + 故事里讲"她"时自动挂参考图(四格别四个人)。"""
        old = (M.FAKE, M.OUT_BASE, M.SEED_USED_FILE, M.PUBLISH, M._LAST_GEN_TS[0])
        import tempfile
        sb = tempfile.mkdtemp(prefix='fyimg_comic_')
        try:
            M.FAKE, M.PUBLISH = True, ''
            M.OUT_BASE = Path(sb) / 'out'
            M.SEED_USED_FILE = Path(sb) / 'seed.json'
            M._LAST_GEN_TS[0] = 0.0
            # 讲她自己的经历 → 自动挂参考图
            r = M.tool_gen_comic({'story': '今天大肥鱼去钓鱼，坐了三小时一条都没上钩，'
                                           '下午换地方一下子钓上来三条。'})
            self.assertTrue(r.get('ok'), r)
            self.assertTrue(r.get('fake'))
            self.assertEqual(r.get('auto_ref'), M.XHY_AUTO_REF)
            self.assertEqual(r.get('panels'), 4)
            self.assertTrue(r.get('washed', 0) > 0)
            # 别人的故事 → 不挂(不许每段故事都变成鱼)
            M._LAST_GEN_TS[0] = 0.0
            r2 = M.tool_gen_comic({'story': '一个银发少女在图书馆里读了整整一天的书，'
                                            '最后把书还回去的时候天已经黑了。'})
            self.assertTrue(r2.get('ok'), r2)
            self.assertIsNone(r2.get('auto_ref'))
        finally:
            (M.FAKE, M.OUT_BASE, M.SEED_USED_FILE, M.PUBLISH, M._LAST_GEN_TS[0]) = old
            shutil.rmtree(sb, ignore_errors=True)

    def test_key_not_hardcoded(self):
        """密钥纪律: 模块源码里不许出现密钥字面量, 只许从 env / 文件读。

        1128: 原先这里嵌着真实密钥前 10 位字面量当哨兵 —— 那本身也是密钥痕迹,
        不该进远程仓库。改成运行时从密钥文件派生哨兵(文件不在/过短的机器跳过该条);
        32 位十六进制正则这条对全机器保持。
        """
        src = (HERE / 'feiyu_image_mcp.py').read_text(encoding='utf-8')
        self.assertNotRegex(src, r'sk-[0-9a-f]{32,}')
        try:
            key = M.XHY_KEY_FILE.read_text(encoding='utf-8').strip()
        except OSError:
            key = ''
        if len(key) >= 10:
            self.assertNotIn(key[:10], src)      # 哨兵运行时派生, 绝不入库
        self.assertIn('XHY_API_KEY', src)
        self.assertIn("XHY_KEY_FILE", src)

    def test_status_has_xhy_block(self):
        """status 必须自报 xhy 状态与可用参考图(不然调用方不知道 reference 该写什么)。"""
        st = M.tool_gen_image_status({})
        self.assertIn('xhy', st)
        x = st['xhy']
        self.assertTrue(x['key_configured'])
        # key_len 只报长度, 绝不报内容
        self.assertGreater(x['key_len'], 20)
        self.assertIsInstance(x['refs'], list)
        self.assertNotIn('key', x)               # 不许有裸 key 字段


if __name__ == '__main__':
    unittest.main(verbosity=2)
