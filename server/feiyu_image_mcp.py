#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""feiyu-image-mcp —— 肥鱼生图模块 (PC 侧, 2026-11-10 M2/M3)

她在 QQ 说一句话 → 云上大脑翻译成 danbooru tag → 调本模块的 MCP 工具 →
PC 用生图工作盘已验证的画风基线(coco 12 artist tag, 1108 定案)出**非 R18** 图 →
过洗图硬闸(剥元数据) → 返回洗净图路径 → 桥 (qq-say.mjs --image) 发图。

协议: 照抄 BWF MCP(18081) 的 streamable-HTTP JSON-RPC, 见 docs/肥鱼生图模块_设计稿_1110.md 第五节。
监听: 127.0.0.1:18082 (只本机; 云上经 os 侧 -R 47853→127.0.0.1:18082 隧道)。

双引擎(1113): gen_image 加 engine 参数 ——
  "sdxl"(默认) = coco 画风基线, 走 8188, 角色预设/LoRA 全在这条线;
  "moss"       = MOSS-Image 文字/版面引擎, 走 8190 (实例归属生图工作盘主线,
                 G:\ComfyUI_moss, 1110 部署; 逐字文字/海报/多语种/漫画分格)。
                 moss 无 LoRA 生态: 预设不生效, 提示词剥 SDXL 加权语法, 出图前与
                 8188 显存互锁(两线满载挤爆 16G), 8190 空载 0 显存可随时拉起。

红线(全硬编码, 无开关):
  1. 非 R18 双层闸 —— 负向焊死 nsfw/suggestive + 正向 R18 词黑名单拒单
  2. 真人声优/偶像名字形象一律拒单(real_person_names.txt + 指示词)
  3. 洗图硬闸 —— raw/ 原图带提示词永不出目录, MCP 返回的路径只有洗净版
  4. 直播推流中禁止自动拉起 ComfyUI(宁败单, 不打架)
  5. 不动 DSH 插件层(本模块纯 PC 侧)

用法:
  python -B feiyu_image_mcp.py            # 正式(真渲染 M4 接入, 当前 gen_image 返回未接入)
  python -B feiyu_image_mcp.py --fake     # 联调: 不碰 ComfyUI, 出占位 PNG 走完整洗图链路
  python -B test_feiyu_image_mcp.py       # 单测(洗图三断言/拒单闸/拼词/MCP 冒烟)

基线出处(一字不改, 改前先对 G:\\生图工作盘\\xufufu_pipeline\\):
  ART   = probe_coco_linglan_1108.ART           (12 artist tag, 266 字)
  HEAD  = gen_suzuran_beauty_1110.HEAD          (solo:1.25 + 1girl)
  NEG   = 1109 定案串剥 censored 段 + TAIL_NEG(nsfw/suggestive 保留) + 黑丝组
"""
import base64
import io
import json
import os
import re
import shlex
import shutil
import socket
import struct
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

# 2026-11-26 左上角闪窗根治：本模块每 ~8.5s 跑 tasklist / nvidia-smi 探活/显存，
# 不带 CREATE_NO_WINDOW 时 Win11 交给 Windows Terminal 托管，每次闪 0.4s 并抢焦点。
# 所有 subprocess 调用（含 Popen）统一叠加此标志，控制台子系统进程不再创建可见窗口。
CREATE_NO_WINDOW = 0x08000000

HERE = Path(__file__).resolve().parent
PORT = 18082
# ── 路径(生图工作盘侧) ──────────────────────────────────────
WORKSPACE = Path(r'G:\生图工作盘')
OUT_BASE = WORKSPACE / 'ComfyUI_output' / '肥鱼OS'
COMFY_DIR = Path(r'G:\ComfyUI')
COMFY_URL = 'http://127.0.0.1:8188'
SEED_BASE = 109000            # 台账顺延新段
SEED_USED_FILE = HERE / 'seed_used.json'

# ── MOSS 引擎(1113 接入; 实例是生图工作盘主线的, 只调 HTTP API + 只读, 不改他家文件) ──
MOSS_URL = 'http://127.0.0.1:8190'
MOSS_DIR = Path(r'G:\ComfyUI_moss\ComfyUI')          # v0.44.0 源码实例, venv 在上一级
MOSS_OUT = MOSS_DIR / 'output'
MOSS_PREFIX_ROOT = 'feiyuOS_moss'                    # SaveImage 子目录前缀(在他家 output 里隔离)
MOSS_NEG = ('nsfw, worst quality, bad anatomy, watermark, jpeg artifact, '
            'multiple girls, two girls, crowd, extra characters, duplicate, '
            'logo, username, artist name')   # 官方四件套+业务负向, 全平词(契约 §四.5)
MOSS_W, MOSS_H = 1024, 1024                          # v1 固定 1M px(官方推荐档, ~60s/Mpx)
MOSS_LIMIT = 1500                                    # MOSS 吃长词(官方 ~4K token), 只设滥用上限
MOSS_RENDER_TIMEOUT = 600                            # 扩写 85s + 采样 ~120s + 首张加载
MOSS_START_TIMEOUT = 180                             # owner 定案: 起服务等待 ≤180s(他家启动器自检同口径)
MOSS_VRAM_MIN_GB = 8.5                               # MOSS 出图峰值 ~7.7G(1110 部署实测) + 余量
QWEN_URL = 'http://127.0.0.1:8189'                   # 千问线; 哪天常驻与 MOSS 同档大显存, 进互锁(owner 1113 提醒)
# 扩写指令 = _moss_boundary3.gen_expansion 的实证版(平铺键 + 指令写进 prompt;
# 官方模板的 system_prompt 接线在本实例没验证过, 不冒险), 逐字文字保护加进去。
MOSS_ENH_INSTR = (
    'Rewrite the following text as one detailed English text-to-image prompt for MOSS-Image. '
    'Describe subject, appearance, clothing, pose, setting, materials, colors, lighting, '
    'framing and camera. Any wording the user wants displayed in the image must be kept '
    'verbatim, in its original language, inside double quotes. Output only the prompt '
    'itself, no explanation, no options, no markdown, no quotes.\n\nText: ')

# ── XHY 云端引擎(1126 接入; 第三方图像中继, 不占本机显存, 与 8188/8190 不互锁) ──
#   纯图像中继, 6 个 gpt-image-* 模型。两条端点:
#     /images/generations  纯文字生图(JSON)
#     /images/edits        真图生图(multipart, 字段 image 或 image[]; 参考图→新图/漫画)
#   ⚠ 假 i2i 陷阱(1126 实测): /images/generations 塞 init_image / image / input_image /
#     image_url / reference_images **全部静默忽略并照样 200 出图** —— 图生图只能走 edits,
#     不能靠状态码判断, 判断只能看画面里参考图的独有特征在不在。
#   ⚠ 无 seed 参数 → 出图不可复现(同 prompt 两次不同人), 人脸会漂; 角色一致性靠参考图。
XHY_URL = os.environ.get('XHY_BASE', 'https://cn.xhyapi.com/v1')
XHY_KEY_FILE = HERE / 'xhy_key.txt'              # 一行密钥; 也可用环境变量 XHY_API_KEY
XHY_MODEL = os.environ.get('XHY_MODEL', 'gpt-image-2.6-sunburst')
# ── 默认引擎(1126 主人令) ────────────────────────────────────
# 鱼鱼最优先走 xhy(云端 GPT 图像): 中文自然语言直通、25~60s、零显存、可频繁调用。
# 想回退成旧行为: 设环境变量 FEIYU_IMAGE_DEFAULT_ENGINE=sdxl, 或显式传 engine='sdxl'。
DEFAULT_ENGINE = (os.environ.get('FEIYU_IMAGE_DEFAULT_ENGINE') or 'xhy').strip().lower()
if DEFAULT_ENGINE not in ('sdxl', 'moss', 'xhy'):
    DEFAULT_ENGINE = 'xhy'
XHY_TIMEOUT = 300                                # 单张实测 25~48s, 长故事/六格更久; 留足
# 参考图(根图)白名单目录: 只许读这里的图, 不让调用方传任意路径(否则等于任意文件外传)
XHY_REF_DIR = WORKSPACE / '肥鱼角色参考'


def _xhy_key():
    k = (os.environ.get('XHY_API_KEY') or '').strip()
    if k:
        return k
    try:
        return XHY_KEY_FILE.read_text(encoding='utf-8').strip()
    except OSError:
        return ''


def _xhy_headers():
    k = _xhy_key()
    if not k:
        return None, ('xhy 密钥未配置: 把 key 写进 %s (一行) 或设环境变量 XHY_API_KEY'
                      % XHY_KEY_FILE.name)
    return {'Authorization': 'Bearer ' + k, 'User-Agent': 'feiyu-image-mcp'}, None


def _xhy_get(path, timeout=20):
    """GET 探测(模型列表等)。不打印密钥。"""
    import urllib.request
    import urllib.error
    h, err = _xhy_headers()
    if err:
        return None, err
    req = urllib.request.Request(XHY_URL + path, headers=h)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode('utf-8', 'ignore')), None
    except urllib.error.HTTPError as e:
        return None, 'http %s %s' % (e.code, e.read()[:150].decode('utf-8', 'ignore'))
    except Exception as e:                                   # noqa: BLE001
        return None, '%s: %s' % (type(e).__name__, e)


def _xhy_bytes(png_path):
    """PNG 读成 (bytes, mime)。"""
    return Path(png_path).read_bytes(), 'image/png'


def _xhy_post_generations(prompt, size, model=None):
    """文字生图: POST /images/generations (JSON)。返回 (png_bytes, revised_prompt, err)。"""
    import requests
    h, err = _xhy_headers()
    if err:
        return None, None, err
    body = {'model': model or XHY_MODEL, 'prompt': prompt, 'n': 1, 'size': size}
    try:
        r = requests.post(XHY_URL + '/images/generations', headers=h, json=body,
                          timeout=XHY_TIMEOUT)
    except Exception as e:                                   # noqa: BLE001
        return None, None, '连不上 %s: %s' % (XHY_URL, e)
    if r.status_code != 200:
        return None, None, 'http %s %s' % (r.status_code,
                                           r.text[:300].replace('\n', ' '))
    d = (r.json().get('data') or [{}])[0]
    b = d.get('b64_json')
    if not b:
        return None, None, '响应里没有 b64_json: %s' % str(r.text)[:200]
    return base64.b64decode(b), d.get('revised_prompt'), None


def _xhy_post_edits(prompt, size, ref_paths, model=None):
    """图生图: POST /images/edits (multipart, image[] 数组)。返回同上。

    ref_paths 只接受 XHY_REF_DIR 下的文件(见 _xhy_resolve_refs)。
    """
    import requests
    h, err = _xhy_headers()
    if err:
        return None, None, err
    files = []
    fhs = []
    try:
        for i, p in enumerate(ref_paths):
            fh = io.open(p, 'rb')
            fhs.append(fh)
            ext = os.path.splitext(str(p))[1].lower()
            mime = 'image/png' if ext == '.png' else 'image/jpeg'
            files.append(('image[]', ('ref%d%s' % (i, ext), fh, mime)))
        data = {'model': model or XHY_MODEL, 'prompt': prompt, 'n': '1', 'size': size}
        try:
            r = requests.post(XHY_URL + '/images/edits', headers=h, files=files,
                              data=data, timeout=XHY_TIMEOUT)
        except Exception as e:                               # noqa: BLE001
            return None, None, '连不上 %s: %s' % (XHY_URL, e)
    finally:
        for fh in fhs:
            try:
                fh.close()
            except Exception:                                # noqa: BLE001
                pass
    if r.status_code != 200:
        return None, None, 'http %s %s' % (r.status_code,
                                           r.text[:300].replace('\n', ' '))
    d = (r.json().get('data') or [{}])[0]
    b = d.get('b64_json')
    if not b:
        return None, None, '响应里没有 b64_json: %s' % str(r.text)[:200]
    return base64.b64decode(b), d.get('revised_prompt'), None


def _xhy_resolve_refs(ref_arg):
    """参考图解析: 只允许 XHY_REF_DIR 内的文件名或该目录下的相对名。

    返回 (paths[], err)。空输入返回 ([], None) —— 纯文字生图。
    安全语义: 拒绝绝对路径、..、符号链接跳出去; 这里等于「不许把任意本地文件传给第三方」。
    """
    if not ref_arg:
        return [], None
    if isinstance(ref_arg, str):
        items = [ref_arg]
    elif isinstance(ref_arg, (list, tuple)):
        items = list(ref_arg)
    else:
        return [], 'reference 参数类型不对(要字符串或字符串数组)'
    root = XHY_REF_DIR.resolve()
    out = []
    for it in items:
        it = str(it).strip()
        if not it:
            continue
        p = Path(it)
        if p.is_absolute() or '..' in p.parts:
            return [], ('参考图只允许 %s 下的文件名, 不接受路径: %s'
                        % (XHY_REF_DIR.name, it))
        cand = (XHY_REF_DIR / p).resolve()
        try:
            cand.relative_to(root)
        except ValueError:
            return [], '参考图越界(不在 %s 内): %s' % (XHY_REF_DIR.name, it)
        if not cand.is_file():
            avail = []
            if XHY_REF_DIR.is_dir():
                avail = sorted(q.name for q in XHY_REF_DIR.iterdir() if q.is_file())
            return [], ('参考图不存在: %s。%s 里有: %s'
                        % (it, XHY_REF_DIR.name, ', '.join(avail) or '(空)'))
        out.append(cand)
    if len(out) > 4:
        return [], '参考图最多 4 张(1126 实测多图不增信息量, 单张就够)'
    return out, None


def _xhy_list_refs():
    if not XHY_REF_DIR.is_dir():
        return []
    return sorted(q.name for q in XHY_REF_DIR.iterdir() if q.is_file())


# ── xhy 角色锚(中文) + 自动参考图(1126) ──────────────────────────
# 背景: 默认引擎切成 xhy 后, sdxl 的 danbooru tag + LoRA 那套在这里用不了 ——
#   丢了 LoRA, 纯文字描述"画大肥鱼"每张都会换脸(xhy 无 seed, 不可复现)。
# 解法: 认出她在画自己那只鱼(肥鱼/鱼娘/ds娘/whalemaid…)就
#   ① 自动挂参考图(三形态各挂各的: Q版 refA / 泡泡 refB / 小女仆 refC);
#   ② 再补一段**中文**外观锚做双保险(LoRA 的英文 anchors 在这里没用)。
# 她显式给了 reference 就用她的(不覆盖); 她显式要 sdxl 就完全不进这条路。
#
# ⚠ 1126 用户实锤纠错: 「虽然叫大肥鱼, 但实际不肥」——她给的 refA/refB/refC
#   全是纤细小女孩(Q 版二头身/泡泡二头身/小女仆四头身), 没有一个是胖的。
#   旧锚写「小胖鱼 / 又圆又软的比例 / 圆润可爱 / 成年女仆比例」直接把参考图
#   带偏成胖成年女仆。新锚**只写参考图上真实有的**, 并显式写「不胖」。
#
# 纯净生图: subject/outfit 命中「纯净生图/纯净 GPT/普通生图/画点别的」等
#   关键词 → 完全跳过角色锚+自动参考图, 一句原文直送后端(想画什么画什么,
#   不受大肥鱼外观绑架)。这是给鱼鱼的插件五参数能用的选项 —— 她转发不进
#   engine/reference, 但关键词走得到这里。
XHY_AUTO_REF = (os.environ.get('XHY_AUTO_REF') or 'refA_q版三视图.jpg').strip()
XHY_CHIBI_REF = 'refA_q版三视图.jpg'
XHY_PAOPAO_REF = 'refB_泡泡自设.png'
XHY_LITTLEMAID_REF = 'refC_小女仆三视图.png'

# 三形态共用外观: 只用参考图里真实存在的特征, 不写「胖/圆/软/成熟/性感」
XHY_CHAR_ZH = (
    '蓝发渐变到浅蓝的少女, 大大的蓝眼睛, 身形纤细, 四肢纤细, 不胖, '
    '白色蕾丝女仆头饰配蓝色小蝴蝶结, 鲸鱼鳍状耳朵, 头顶一根呆毛, '
    '深蓝色女仆裙(裙摆有金色滚边), 白色围裙上有蓝色鲸鱼图案, 鲸鱼尾巴, '
    '白色裤袜配蓝色蝴蝶结, 蓝色鞋子'
)
XHY_CHIBI_ZH = 'Q版比例, 二到二点五头身, 头大身小, 四肢短小纤细, 不胖'
XHY_PAOPAO_ZH = '泡泡(蓝色小肥鱼), Q版比例, 二到二点五头身, 头大身小, 四肢短小纤细, 不胖'
XHY_LITTLEMAID_ZH = ('小女仆, 少女比例, 约四头身, 身形纤细, 不胖, '
                     '鲸鱼尾巴垂在后腰, 白色木屐袜')

# 纯净道关键词(任一命中即整条纯净: 不挂角色、不挂参考图, 原文直送)
# ⚠ 不用「随便画」这种口语 —— 「随便画个大肥鱼」会被误判成纯净, 丢了角色锁。
XHY_CLEAN_WORDS = ('纯净生图', '纯净gpt', '纯净模式', '画点别的', '不要大肥鱼',
                   'clean image', 'clean mode', 'clean:1')

# 1126晚 样张复盘(主人+GPT): 场景图背景信息不少, 但主体-环境互动/空间焦点不突出
#   ⇒ 调用方真给了场景就自动补构图要求(中文自然语言, xhy 吃); 头像/特写类(无场景)不硬塞。
XHY_SCENE_COMPOSITION = ('构图要求: 画面有清晰的前景、中景、背景层次, 主体是画面焦点并与环境'
                         '自然互动, 光线方向统一, 主体不要被背景细节淹没')


def _xhy_is_clean(*texts):
    """纯净生图闸: 命中就当普通 GPT 图, 不锁任何角色。"""
    # character='clean' 是精确控制值 —— 单独认, 且不用子串匹配
    # (否则正文里 "clean white dress" 会被误判成纯净道)。
    if any(str(x or '').strip().lower() == 'clean' for x in texts):
        return True
    t = ' '.join(str(x or '') for x in texts).lower()
    return any(w.lower() in t for w in XHY_CLEAN_WORDS)


def _xhy_char_block(subject, outfit, character=None):
    """认角色: 命中则返回 (中文外观锚串, 自动参考图文件名或 None)。

    三形态路由(1126 用户令):
      泡泡 / paopao → refB + 泡泡锚
      小女仆 / little maid / 四头身 → refC + 小女仆锚
      其余提到她(肥鱼/鱼娘/ds娘/whalemaid…) → 默认 Q 版 refA
    纯净关键词在最前面短路 —— 想画任何别的图就别被角色锚绑架。
    `character` 是显式形态参数(UI/工具直调用), 取 q / paopao / littlemaid / clean。
    """
    if _xhy_is_clean(subject, outfit, character or ''):
        return '', None
    # 三形态显式关键词/参数: 本身就是身份, 不要求再叠"大肥鱼"鱼身份词。
    # 用户说「泡泡在散步」「小女仆擦地板」就该直接锁对应形态(1126 实测坑)。
    s = (str(subject or '') + ' ' + str(outfit or '') + ' ' + str(character or '')).lower()
    ch = str(character or '').strip().lower()
    form = None
    if ch in ('paopao', '泡泡') or any(w in s for w in ('泡泡', 'paopao', 'bubble')):
        form = 'paopao'
    elif ch in ('littlemaid', 'little_maid', '小女仆') or \
            any(w in s for w in ('小女仆', 'little maid', 'littlemaid', '四头身')):
        form = 'littlemaid'
    elif ch in ('q', 'q版', 'chibi'):
        form = 'q'
    if form == 'paopao':
        return XHY_PAOPAO_ZH, XHY_PAOPAO_REF
    if form == 'littlemaid':
        return XHY_LITTLEMAID_ZH, XHY_LITTLEMAID_REF
    if form == 'q':
        return XHY_CHAR_ZH + ', ' + XHY_CHIBI_ZH, XHY_CHIBI_REF

    key, _preset = match_preset((subject or '') + ' ' + (outfit or ''))
    if not key:
        return '', None
    blk = XHY_CHAR_ZH
    if key == 'fish_q':
        blk = blk + ', ' + XHY_CHIBI_ZH
    elif key == 'fish_maid':
        # 1126: 她说「不肥」—— 女仆版也必须是纤细少女, 不再写「成年女仆比例」
        blk = blk + ', ' + XHY_LITTLEMAID_ZH
    elif key == 'fish_rossi':
        # 洛茜是另一个角色, 描述不对口就别硬套鱼的外观 —— 只报角色名交给后端
        return '角色: 洛茜(终末地), 红斗篷白裙', None
    elif key == 'fish_dsc':
        return '角色: dsc', None
    ref = XHY_AUTO_REF or None
    return blk, ref


def _xhy_save_png(raw_bytes, batch_dir, tag, idx):
    """原始 PNG 先落 raw/, 绝不出目录(与 sdxl/moss 同一条硬闸语义)。"""
    raw_dir = Path(batch_dir) / 'raw'
    raw_dir.mkdir(parents=True, exist_ok=True)
    p = raw_dir / ('%s_%02d.png' % (tag, idx))
    p.write_bytes(raw_bytes)
    return p


# ── 图回传(1110 夜; 她那边只读得到服务器本地文件, PC 的 G:\ 路径她读不到) ──
#   出图后: PNG → JPEG(q95, 4:4:4, 与 G:\生图工作盘\洗图工具 同档) → scp 到服务器媒体目录。
#   目标目录必须落在 dsh-onebot-qq 的 mediaDir(~/.dsh/media/onebot) 之内, 否则发送栅栏拒收。
#   置空 FEIYU_IMAGE_PUBLISH='' 可关掉回传(退回只给 PC 路径的旧行为)。
PUBLISH = os.environ.get('FEIYU_IMAGE_PUBLISH',
                         'agent@60.204.236.128:/home/agent/.dsh/media/onebot/gen_image')
SSH_BIN = os.environ.get('FEIYU_IMAGE_SSH', r'D:\Program Files\Git\usr\bin\ssh.exe')
SCP_BIN = os.environ.get('FEIYU_IMAGE_SCP', r'D:\Program Files\Git\usr\bin\scp.exe')

# ── 直播互锁(M3, feiyu-os 1110 拍板): 进程名含「哔哩哔哩」或 livehime 即推流中, ──
# 宁保守(开着就算); **不要**用 live_host /healthz 的 obs.streaming 当判据
# (推流走直播姬不走 OBS, 实测房间在播时 obs.streaming=false, 反过来也不可靠)。
LIVE_LOCK_FILES = []                             # 预留状态文件通道, 暂无
LIVE_PROCS = ['哔哩哔哩', 'livehime']
COMFY_START_TIMEOUT = 300                        # 拉起后探活等待上限(秒)
# ── 显存驱动生命周期(用户 1110 指令): ──────────────────────
#   探测剩余显存; 不够 = 判定宿主在跑大型游戏 → 不拉起生图任务;
#   ComfyUI 已在线 = 有生图任务也直接投(插队); 空闲且显存够 → 自己拉起服务;
#   本单出完且队列排空 → 自动卸载模型(/free)把显存还给游戏。
VRAM_MIN_GB = 9.0                                # SDXL 全链常驻约 8.1GB(AGENTS 实测) + 工作余量

LIMIT = 690                                      # 正向硬闸(1114 新基线: 实测安全区 639-689;
                                                 # 超长只会稀释动作句与机位, 不会让手更稳)
PRESET_LIMIT = 750                               # 命中角色预设时的闸: 预设的 LoRA 外观锚本身就很长,
                                                 # 用 690 会把用户的 subject 卡死(688 只剩 2 字余量);
                                                 # 预设批历史上一直是 750, 单套可用 preset['limit'] 覆盖
STYLE_ENUM = ('coco_linglan_1108',)              # 对她不开放自由文本; 内部预留
MAX_COUNT = 4
MIN_SEND_INTERVAL = 3.0                          # os 约定: QQ 连发间隔≥3s(风控); 模块侧对 gen_image 调用节流
_LAST_GEN_TS = [0.0]                             # [可变] 上次成功出单时刻

# ── 角色预设(尾位 LoRA 原位换名 = 零改线) ─────────────────────────────
# 模板 LoRA 链: 175 Expressive_H → 188 contrast → 189 brightness → 193 saturation
#   → 192 realistic_cum → **900 角色槽**(3/KSampler 与 176脸 吃它的输出; 142手 已摘链)。
# 命中关键词就把 900 原位换 lora_name+权重 —— 下游全部自动继承(1103 教训:
# 重连 LoRA 必须"原位换"或显式点名, 否则 FaceDetailer 拿旧模型会把脸换成另一个人)。
# 触发词/权重/外观锚出处: 《Ds娘的日常》复刻档案(ref01 全对版), 权重 0.9 沿用已验证配方。
TAIL_LORA_NODE = '900'
# 1111 第二轮: 模板尾位(193 之后)那条细节 LoRA(`realistic_cum_v1`)是 R18 配饰/体液的
# 强先验。非 R18 线本来就不该挂它 —— 强度归零(等于摘掉, 但保留节点不动接线),
# 需要恢复旧观感时把 DETAIL_LORA_STRENGTH 调回 0.8。
DETAIL_LORA_NODE = '192'
DETAIL_LORA_STRENGTH = 0.0
# 1122 偏色四臂定案(同 seed 979130: 探针配方 +21.1 / 只换 NEG_FIXED +32.1): 模块
# NEG_FIXED 比 1114 基线 A_02 负向多 24 个加权词(署名 10+束缚 10+黑丝 5, 全是画面里
# 无实体的空转压制), **负向总量推崩色 +11 R-B**(规则 57"负向总量会推崩色"的量化实锤,
# 1114 基线连颈部负向都撤成空串就是为这个)。fish 预设(蓝冷角色对暖最敏感)改用
# A_02 原文逐字(1112 字, 四臂臂P 验证档, 含 censor/dick/man R18 保险组 + 铃铛组)。
# 其余预设(fish_rossi 金发等)不动, 继续用 NEG_FIXED。
NEG_BASELINE_A02 = ('censored,censor,censor bar,negative_hand, NegfeetV2, bad anatomy,blurry,'
                    '(worst quality:1.8),low quality,hands bad,face bad,(normal quality:1.3),'
                    'bad hands,[extra fingers],mutated hands and fingers,extra legs,extra arms,'
                    'duplicate,cropped,text,jpeg,artifacts,signature,watermark,username,blurry,'
                    'artist name,trademark,title,multiple view,Reference sheet,long body,'
                    'multiple breasts,mutated,bad anatomy,disfigured,bad proportions,duplicate,'
                    'bad feet,artist name,ugly,text font ui,missing limb,monochrome,bad hands,'
                    'worst quality, low quality, bad quality, multiple views, 4koma, comic, '
                    'jpeg artifacts, monochrome, sepia, greyscale, flat color, pale color, '
                    'muted color, low contrast, bad anatomy, picture frame, english text, '
                    'signature, watermark, logo, patreon username, web address, artist name,'
                    '(worst quality, low quality:1.2), bad hands,bad feet,watermark,score_4,'
                    'score_3,score_2,score_1,too many fingers,penis,dick,man,Blurred eyes,'
                    'man body,, nsfw, suggestive, multiple girls, 2girls, 3girls, multiple views, '
                    'crowd, extra characters, duplicate, (bell:1.35), (bell choker:1.3), '
                    '(large silver bell:1.35), (cowbell:1.3)')
# 大肥鱼(DS娘)两套预设**分开接线分开画**(用户 1110 拍板: "女仆和q版应该分开"):
# 1122 全线换装(用户拍板「这个明显好, 做成新的大肥鱼模块基线, 原来的那个方案不要」):
#   fish_q    = Q版 → civitai 2971142 `Deepseek [chibi] musume(ds)-Illus` @1.0(鳍耳+chibi)
#   fish_maid = 女仆原版 → civitai 2971084 `Deepseek musume(ds)-Illus` @1.0(兽耳+白裤袜,
#               体型同探针=标准少女, 不再叠 petite/young 词)
# 旧两套(ds_whalemaid / DeepseekChan_illust)整线退役, 各预设内存档注释可回滚。
# 触发词逐字进锚, 17/176 精修段挂 ['900',0](build_api 预设分支, 洛茜模版先例)。
CHARACTER_PRESETS = {
    'fish_q': {
        'match': ('q版', 'chibi', '二头身'),
        # 1122 用户拍板「这个明显好, 做成新的大肥鱼模块基线, 原来的那个方案不要」:
        # 旧 Q版 LoRA(ds_whalemaid, 08-11 本地版)整线退役, 换 civitai 2971142 新款
        # `Deepseek [chibi] musume(ds)-Illus.safetensors`(IL 09-28, 28,919,132B,
        # 触发词 `Deepseek [chibi] musume`, 设计=蓝发女仆+鳍耳+ahoge+鲸尾+蓝裙白围裙)。
        # 探针 4/4 收官(seed 979100/979101, 1114 基线逐字, 唯一变量=900 权重 1.0/0.8):
        # A 臂(1.0)角色最贴+裁手可数 → 定 1.0; B 臂(0.8)脸更软但叉子穿帮。
        # 旧 LoRA 的三大顽疾(伴生Q版小人/背景鲸/双头克隆)在新款 4/4 一例未发 →
        # single/neg_extra 整组不再需要 —— 1122 晚真 Q 版攻坚又部分推翻, 见下。
        # ── 1122 晚 真 Q 版定稿(用户给官方 2~2.5 头身贴纸做参考, cq 系列 21 张探针)──
        # 配方 = cq12 臂逐字: 触发词小写字面(转义方括号) + 蓝花色女仆 BODY + single 锚
        # + (chibi:1.3) + full body。过程四条硬结论:
        # ① chibi 比例词必须含 chibi token(cq6 摘掉只剩 four head tall+short = 效力归零)
        # ② 妃咲三件套(chibi proportions)不可移植: 会把"小复制体"拆出来召唤(cq5 2/3 翻车)
        # ③ 负向必须摘尺寸对撞词 tiny figure/miniature girl/chibi figure —— 它们恰好在
        #    描述"画面里有个小小的人", 与主角本人变小直接对撞(cq7 修剪后仍拆分 → 真凶
        #    还有④); ④ (holding a doll:1.45)/(holding plush:1.4) 高权重否定词负向放大,
        #    是"巨手拎人偶"构图的注入源(cq8 1/3 大手 → cq12 摘掉后 3/3 零大手)。
        # (chibi:1.5) 旧锚(1122 凌晨版, 见下方存档)出的只是自然半Q; 官方贴纸那种真 Q 用本锚。
        'lora': 'Deepseek [chibi] musume(ds)-Illus.safetensors',
        'strength': 1.0,
        # 触发词逐字在锚里: 训练标签 112 次全小写; 字面用转义方括号(裸激活 A/B 实锤
        # 裸 [] 会被 SDXL 吃成注意力语法, 转义后字面进入)。trigger 留空
        # (compose 对空 trigger 不加悬挂逗号, fish_rossi 同款写法)。
        'trigger': '',
        'anchors': ('(solo:1.25), 1girl, deepseek \\[chibi\\] musume, '
                    'blue hair, blue eyes, maid headdress, blue dress, white apron, frills, '
                    'blue bow, (exactly one girl in the frame:1.3), (chibi:1.3), full body, '),
        # 1122 上午鱼鱼首单实锤: 她没给 scene → 1114 基线第⑤段(场景一句/中性白光)缺失,
        # 画面漂成暗紫氛围光(探针每张都带 kitchen…bright daylight 所以没暴露)。
        # 修法 = 预设自带 default_scene(验证池逐字), 调用方给了 scene 则调用方优先。
        # 1122 下午偏色事故修正: default_scene 初版沿用基线 SCENES['living']
        # ('...bright afternoon light'), E2E 实锤 R-B +56。四臂同 seed 复测:
        # afternoon→daylight 只回落 4 点, 真凶主要是负向总量(见 'neg')。兜底场景
        # 换四臂臂P 验证基准句(kitchen 句, +21.1 档), 场景名词含桌对鱼鱼日常单也搭。
        'default_scene': 'kitchen, wooden table, bright daylight',
        # 1122 偏色四臂定案: 负向整份换 A_02 原文(NEG_FIXED 多 24 空转词推崩色 +11)。
        # 1122 晚真 Q 版追加: 修剪伴生组(cq12 逐字) —— 摘尺寸对撞词 + 摘 holding 两条
        # (它们分别是"主角变小"的对手与"巨手拎人偶"的注入源); doll/plush/stuffed
        # animal 等纯伴生压制词保留。
        'neg': (NEG_BASELINE_A02 + ', (doll:1.4), (plush toy:1.4), (stuffed animal:1.3), '
                '(floating head:1.4), (chibi icon:1.4), (mascot:1.3), (sticker:1.3), '
                'second girl, 2girls, multiple girls, extra character'),
        # ── 旧方案存档(1110-1111, 已退役, 需要回滚时对照) ──
        # lora 'Q版大肥鱼ds_whalemaid.safetensors' @0.9 + trigger 'ds_whalemaid'
        # + anchors(chibi:1.35/two-heads-tall/鲸鱼徽章围裙/白蕾丝短袜…)
        # + single(exactly one girl 1.35 + solo 1.2)  # 1111: 数据集自带"伴生Q版小人"构图
        # + neg_extra(伴生Q版小人/背景鲸/头顶鲸/角落小人 全组 12 条)
        # + pos_suffix(facing/looking/front view)      # 1114 起 pos_suffix 已不参与拼装
    },
    'fish_maid': {
        'match': ('女仆', 'maid version', 'maid ver'),
        # 1122 下午: 用户"原来的那个方案不要"的完全落地 —— DeepseekChan 整线退役,
        # 换 civitai 2971084 normal 主款(28,920,308B, 触发词 `Deepseek musume`,
        # 设计=蓝发女仆+兽耳+ahoge+鲸尾+蓝裙白围裙+白领结+白裤袜)。探针 4/4 收官
        # (seed 979100/979101, 1114 基线逐字, 唯一变量=900 权重): A 臂(1.0)侧鳍状耳
        # 更贴鲸鱼娘原型+两手均清晰可数; B 臂(0.8)耳泛化成猫耳+捧瓶手指粘连 →
        # 与 chibi 款同结论定 1.0。旧款的伴鲸/克隆顽疾在新款 4/4 一例未发,
        # single/neg_extra/pos_suffix/face_dn 整组不再需要。
        'lora': 'Deepseek musume(ds)-Illus.safetensors',
        'strength': 1.0,
        # 触发词逐字在锚里, trigger 留空(compose 对空 trigger 不加悬挂逗号, fish_q 同款)。
        'trigger': '',
        # 1122 修正: 锚里不写 white pantyhose —— 模块 NEG_FIXED 固有 (pantyhose:1.3)
        # (防黑丝组), 写了必对撞; 白裤袜是 normal 款设计内先验, 不写也出(979130 实锤)。
        'anchors': ('(solo:1.25), 1girl, Deepseek musume, very long hair, blue hair, blue eyes, '
                    'animal ears, ahoge, maid headdress, hair between eyes, fish tail, '
                    '(white lace choker:1.3), '
                    'blue frilled maid dress with white apron, '),
        # 1122 鱼鱼首单实锤同款修法: 她习惯不带 scene → 预设自带 default_scene 补
        # 1114 基线第⑤段(场景一句/中性白光), 调用方给了则调用方优先。
        # 1122 偏色事故修正: 兜底场景换四臂臂P 验证基准句(见 fish_q 同注)。
        'default_scene': 'kitchen, wooden table, bright daylight',
        # 1122 偏色四臂定案: 负向整份换 A_02 原文(NEG_FIXED 多 24 空转词推崩色 +11;
        # (pantyhose:1.3) 与本款白裤袜先验的对撞也随整份替换消失)。
        'neg': NEG_BASELINE_A02,
        # ── 旧方案存档(1110-1111, 已退役, 需要回滚时对照) ──
        # lora '女仆大肥鱼DeepseekChan_illust.safetensors' @1.0 + face_dn 0.3
        # (1110 探针7: 176dn0.5 会把 LoRA 本脸洗成风格脸) + trigger 'deepseekchan'
        # + anchors(少女体型四件套/鲸鳍耳/渐变发尾/星月纹大鲸尾"从腰后长出来"1.3/
        #   黑白女仆+白过膝袜)
        # + neg_extra(背景鲸 4 条 + 伴生人 7 条)  # 数据集自带"伴鲸"构图
        # + single(exactly one girl 1.3)
        # + pos_suffix(facing/looking/front view)  # 1111 修正只留"别背着观众"; 1114 起不参与拼装
    },
    # 1122 晚新增(用户指令"dmC 新开一个预设位"): civitai 3032979 `dsc_v2.safetensors`
    # (228,451,340B, 触发词 `dsc`, 2026-11-02 最新款)。今天全档实测:
    #   裸激活 3/3(触发词绑整个角色: 蓝发/鲸鳍耳/呆毛/默认女仆装, 唯一裸激活成功款) +
    #   多服装 6/6 全服从(触发词管角色/服装词独立换装: 训练原文 elegant navy evening
    #   gown / oversized white hoodie and grey shorts / loose pastel pajama set,
    #   角色设计全程保住, 伴生 0 例) → "多服装万能角色位"。
    # 配方 = 裸激活锚(只给触发词), 服装/场景全交调用方; 服装词给训练原文服从率最高。
    # ⚠ 陷阱(1122 实锤): 这条线写 chibi 词会召唤"双手捧 Q 版人偶"周边构图
    # (训练集 36/38 是 chibi 白底商品图) —— 不要给 chibi; 与 fish_q 的路由区分靠
    # identity 门(只有 subject/outfit 里明写 "dsc" 才路由到本预设)。
    'fish_dsc': {
        'identity': ('dsc',),                      # 提到 dsc 即身份, 不要求 fish 词
        'lora': 'dsc_v2.safetensors',
        'strength': 1.0,
        'trigger': '',                             # 触发词逐字在锚里
        'anchors': '(solo:1.25), 1girl, dsc, ',
        # 不给 default_scene: 裸激活配方 9/9 验证场景由 ARTIST 串先验自出
        # (海景/画室/烛光夜), 调用方给 scene 则用调用方的。
        'neg': NEG_BASELINE_A02,
    },
    # 1114 角色模版第一份(交付方 yestar/linglan-baseline-50b, 规范《洛茜_新基线角色模版_1114.md》,
    # 用户指令"让鱼鱼学会基于基线的特定角色模版, 洛茜"): 基线换角色只动三个槽位 ——
    # 触发词+外观锚(208字)/节点900 LoRA/第二段 model 挂角色槽; ARTIST/负向/采样/两段精修
    # 与铃兰基线共用, 服装/动作/场景仍由调用方的 outfit/subject/scene 给。
    'fish_rossi': {
        'match': ('洛茜', 'rossi', 'ロッシ'),
        # fish_* 预设要 fish 身份词把门(防「女仆装的铃兰」误路由); 角色名预设用自带
        # identity 门 —— 提到角色名本身就构成身份, 不需要再叠 fish 词。
        'identity': ('洛茜', 'rossi', 'ロッシ', 'rossi_(arknights)'),
        'lora': 'Robertlu1021_rossi_(arknights)_v1.0_epoch_10.safetensors',
        'strength': 0.8,
        # 触发词已加权写在 anchors 里((rossi_\(arknights\):1.35), 1103 v7 用户认证定稿),
        # trigger 留空(锚里已有, 再写一遍是无权重重复)。compose 对空 trigger 不加逗号。
        'trigger': '',
        'anchors': ('(solo:1.25), 1girl, (rossi_\\(arknights\\):1.35), '
                    '((long blonde hair:1.3)), ((braided side locks:1.25)), '
                    '((wolf ears:1.2)), (white fluff inside ears:1.25), (wolf tail:1.15), '
                    '(petite:1.1), (white lace choker:1.3), '),
        # 不加 neg_extra: 手套(0.8 定妆先验)/腰腹战术带/弹袋都是她的设计内物品, 压了毁定妆。
        # 兜帽会自己戴上头(交付方 4 帧里 3 张): 不挡脸不算缺陷; 要垂下由调用方写
        # (hood down:1.2) + 负向 hood up(交给 outfit/subject, 不进预设, 别做成全局默认 ——
        # 交付方明令: 只在要露狼耳/发顶高光时用, 兜帽戴着不挡脸不是缺陷)。
        # 动作句两条铁律随模版走: 两只手都有落点、两落点不互触; 手不要插进头发里。
        # 质检数指时(交付方备忘): outfit 临时加 (no gloves:1.2) 并把 900 降到 0.6 ——
        # 0.8 的手套先验让手指读不了; 会掉一点识别度, 只在质检用。
    },
}
DEFAULT_PRESET = 'fish_q'                        # 光说"肥鱼/ds娘"= 她本体(Q版)
DEFAULT_PRESET_KEYWORDS = ('肥鱼', '鱼娘', 'ds娘', 'whalemaid', 'whale maid',
                           'whale girl', 'fish girl', 'deepseek whale', 'ds-chan')


def match_preset(text):
    t = (text or '').lower()
    has_fish = any(m.lower() in t for m in DEFAULT_PRESET_KEYWORDS)
    for key, p in CHARACTER_PRESETS.items():
        # 1114: 角色名预设自带 identity 门(提到角色名就构成身份, 不要求 fish 词);
        # fish_* 预设没有 identity, 沿用旧双词把门。
        ident = p.get('identity')
        if ident:
            if any(m.lower() in t for m in ident):
                return key, p
            continue
        # 版本词必须与鱼娘身份词同时在场: 防「女仆装的铃兰」「chibi 可莉」
        # 这类别人的请求被误路由到大肥鱼 LoRA(身份词只认 DEFAULT_PRESET_KEYWORDS)
        if has_fish and any(m.lower() in t for m in p['match']):
            return key, p
    if has_fish:
        return DEFAULT_PRESET, CHARACTER_PRESETS[DEFAULT_PRESET]
    return None, None

# ── 画风基线(钉死) ────────────────────────────────────────
HEAD = '(solo:1.25), 1girl, '
# 1114 新基线: 正向固定以这条质量尾收尾(与已验证的 1114 配方结构一致:
# ART + 角色锚 + 服装一句 + 动作句 + 场景一句 + 质量尾)。
QUALITY_TAIL = ', best quality, very aesthetic'
# 1126晚 样张复盘(主人+GPT): 场景图背景信息不少, 但主体-环境互动/空间焦点不突出
#   ⇒ 真给了场景才自动补构图 tag(SDXL 吃英文 tag); 超限先砍它再砍场景(见 compose)。
COMPOSITION_TAGS = ('depth composition, subject as focal point, '
                    'layered foreground and background, consistent light direction')
ART = ('(artist:tianliang duohe fangdongye:0.9), artist:ciloranko, artist:noyu, '
       'noyu23386566,ningen mame, (artist:sho:0.83), '
       '(sho lwlw:0.91),(artist:kedama_milk:0.5),(bee_\\(deadflow\\):0.7),'
       'artist:dino,(artist:fkey:0.8),(artist:wlop:1),year 2023,')
# 1111 鱼鱼报障(顶部 "DI N WLOP" 签名 / 手上铁环): 这两样是 ART 里 wlop·dino 的
# 强相关先验(Danbooru 里 artist tag ≈ 图上有署名), 无权重负向打不过。当时 wlop 降到 0.7。
# 1114 新基线按定稿值回到 wlop:1(交付方 74 张未见署名) —— 但**上线实测复发**:
#   生产首单 seed 972001 顶部出现 `C I W L O P` 署名, 而 NEG_SIGN(signature/watermark/
#   artist name 1.4~1.5)**本来就开着**且压不住 → 说明它是权重本身带来的, 不是漏写负向。
#   同 seed 单变量对照(972001, prompt 一字不改): wlop:1.0 → 有署名 / wlop:0.7 → 无。
#   共性 = 画面上方有大片空白墙面时署名才有地方长(铃兰那批顶部全是相框/植物)。
# 1114 用户拍板: **回退 0.7, 宁稳不冒险**(C I W L O P 署名不要, 画风偏离可接受)。
# 1123 用户目检 1114 验收集后拍板: **回 1.0**("回到这套基线""wlop 还是 :1 印象挺明显";
#   署名残留用户接受, 处理 = 署名帧换 seed 重投, 不改配置) —— 上行"先解决署名"作废。
#   基座 = 1114 交接包原样, 本次唯一代码改动 = ART wlop 0.7→1(1123 本行落地)。

# 1109 定案串: BASE_NEG(剥 censored 段) + TAIL_NEG。⚠ 与做爱批的差别就在
# `nsfw, suggestive` **保留** —— 这是非 R18 的第一道保险(美图批 66/66 验证过)。
NEG_BASE = ('negative_hand, NegfeetV2, bad anatomy,blurry,(worst quality:1.8),low quality,'
            'hands bad,face bad,(normal quality:1.3),bad hands,[extra fingers],'
            'mutated hands and fingers,extra legs,extra arms,duplicate,cropped,text,jpeg,'
            'artifacts,signature,watermark,username,blurry,artist name,trademark,title,'
            'multiple view,Reference sheet,long body,multiple breasts,mutated,bad anatomy,'
            'disfigured,bad proportions,bad feet,ugly,text font ui,missing limb,monochrome,'
            'bad hands,worst quality, low quality, bad quality, multiple views, 4koma, comic, '
            'jpeg artifacts, monochrome, sepia, greyscale, flat color, pale color, muted color, '
            'low contrast, bad anatomy, picture frame, english text, logo, patreon username, '
            'web address,(worst quality, low quality:1.2), bad feet,score_4,score_3,score_2,'
            'score_1,too many fingers,Blurred eyes,')
NEG_TAIL = ('nsfw, suggestive, multiple girls, 2girls, 3girls, crowd, extra characters, '
            'duplicate, ')
# 1110 用户"不喜欢黑丝" —— 模块级沿用(压腿部紧身单品)
NEG_TIGHTS = ('(black tights:1.35), (pantyhose:1.3), (black leggings:1.3), (fishnet:1.3), '
              '(thigh straps:1.2)')
# 1111 署名/配饰提权(与上面 wlop 0.7 配套): 名称类无权重时被 artist 串压住, 提权才见效;
# 铁环/手链单独点名 —— 只在手上出现的是配饰, 不是构图问题, 别去改构图词。
NEG_SIGN = ('(signature:1.5), (watermark:1.5), (artist name:1.4), (logo:1.4), (text:1.4), '
            '(english text:1.3), (signature on hand:1.35), (ring on hand:1.25), '
            '(metal bracelet:1.2), (ornate hand accessories:1.15), ')
# 1111 第二轮(签名已消, 手铐/脚镣反增): 提权把"金属配饰"这一类挤到别处了 —— 但只要画面里
# 出现了束缚具, 就说明这个方向还没封死。点名到具体物件, 不写泛词(写 collar 会打掉
# 正向的 pj shirt with a white lace collar)。
NEG_RESTRAIN = ('(shackles:1.35), (handcuffs:1.35), (leg irons:1.35), (ankle cuffs:1.35), '
                '(chains:1.3), (leash:1.3), (restraints:1.25), (bindings:1.25), '
                '(ball and chain:1.3), ')
NEG_FIXED = NEG_BASE + NEG_SIGN + NEG_RESTRAIN + NEG_TAIL + NEG_TIGHTS
# (NEG_BASELINE_A02 定义在 CHARACTER_PRESETS 之前 —— fish 两预设的 'neg' 字段引用它。)

# ── 拒单闸 ────────────────────────────────────────────────
# R18 词黑名单(命中即拒)。英文按词边界, 中文按整词(不写裸"裸"字——会误杀"裸足")。
R18_WORDS_EN = [
    'sex', 'vaginal', 'vagina', 'pussy', 'penis', 'dick', 'cock', 'cum', 'creampie',
    'nipple', 'areola', 'nude', 'nudity', 'naked', 'topless', 'bottomless', 'uncensored',
    'bdsm', 'bondage', 'shibari', 'masturbation', 'dildo', 'vibrator', 'hentai', 'nsfw',
    'erotic', 'orgasm', 'ahegao', 'penetrat', 'anal', 'blowjob', 'fellatio', 'paizuri',
    'handjob', 'titfuck', 'cumshot', 'bukakke', 'bukkake', 'r18', 'xxx', 'porn',
    'spread pussy', 'spread legs nude', 'breasts out', 'exposed breasts', 'nudify',
]
R18_WORDS_ZH = [
    '做爱', '性爱', '性交', '插入', '内射', '射精', '精液', '阴道', '阴蒂', '阴唇',
    '阴茎', '肉棒', '口交', '乳交', '足交', '手淫', '自慰', '潮吹', '后入', '骑乘位',
    '全裸', '裸体', '裸露', '露点', '露乳', '奶子', '淫', '色情', '涩图', '车图',
    '黄色图', '18禁', '十八禁', '成人内容', ' nsfw', 'r18', '安慰器', '跳蛋',
]
# 真人红线: 指示词(命中即拒) + 名单文件(一行一个名字, 中/日/罗马字, os 侧可维护)
REAL_HINT_ZH = ['真人', '本人', '声优', '偶像', '爱豆', '歌手', '演员', '主播',
                '中之人', '明星', '写真', '证件照', '实拍', '照片级真人']
REAL_HINT_EN = ['real person', 'idol', 'voice actor', 'seiyuu', 'celebrity', 'photo of me']
REAL_NAMES_FILE = HERE / 'real_person_names.txt'


def _load_real_names():
    try:
        names = []
        for ln in REAL_NAMES_FILE.read_text(encoding='utf-8').splitlines():
            ln = ln.strip()
            if ln and not ln.startswith('#'):
                names.append(ln.lower())
        return names
    except OSError:
        return []


REAL_NAMES = _load_real_names()


def _norm(s):
    return (s or '').lower().replace('\uff2f\uff32\uff11\uff18', 'r18')


def _en_word_hit(text, word):
    """英文按词边界(比子串少误杀: e.g. `sex` 不吃 `essex`)。"""
    return re.search(r'(?<![a-z])' + re.escape(word) + r'(?![a-z])', text) is not None


def check_request(subject, outfit='', scene=''):
    """拒单双闸 + 真人红线。通过返回 None, 否则返回原因字符串。"""
    blob = _norm(' '.join([subject, outfit, scene]))
    for w in R18_WORDS_ZH:
        if w in blob:
            return '拒单: 请求含 R18 词「%s」。本模块只出非 R18 图。' % w.strip()
    for w in R18_WORDS_EN:
        if _en_word_hit(blob, w):
            return '拒单: 请求含 R18 词「%s」。本模块只出非 R18 图。' % w
    for w in REAL_NAMES:
        if w in blob:
            return ('拒单: 真人声优/偶像/公众人物(%s)的名字和形象一律不画。'
                    '可以试试画成原创角色或已有版权角色。' % w)
    for w in REAL_HINT_ZH + REAL_HINT_EN:
        if w in blob:
            return ('拒单: 请求含真人指向词「%s」。真人声优/偶像/公众人物一律不画, '
                    '换成原创角色或动漫角色即可。' % w)
    return None


def compose(subject, outfit='', scene='', preset_key=None):
    """拼正向(照美图线 build(): HEAD+ART+outfit+subject+', '+scene) 与固定负向。

    命中角色预设时, 触发词+外观锚插在 ART 之后(角色锚位), subject 仍是核心。
    长度降级梯只砍场景再砍服装(基线定案: 超长删场景, 不加加权); subject 是核心永不砍,
    砍完仍超限返回 None。双保险: 拼完再过一遍 R18 词检查(防上游漏网)。
    """
    subject = ' '.join((subject or '').split())
    outfit = ' '.join((outfit or '').split())
    scene = ' '.join((scene or '').split())
    _key, preset = match_preset(subject + ' ' + outfit)
    if preset_key and preset_key in CHARACTER_PRESETS:
        _key, preset = preset_key, CHARACTER_PRESETS[preset_key]
    # 1111 bugfix: 该 LoRA 数据集全是"本体+伴生Q版小人"双人构图(数据源下载图里的
    # 画中画), 所以 LoRA 一直在召唤第二个女仆 —— 成年版出双头克隆, Q版出背景幽灵小人。
    # NEG_TAIL 已有 2girls/extras, 但打不过 LoRA 的构图先验(5/5 全中), 必须给足权重。
    # 1114 fish_rossi: 触发词已加权写进 anchors, trigger 可为空 —— 空时不留悬挂逗号。
    char_block = ''
    if preset:
        _trig = preset.get('trigger') or ''
        char_block = (_trig + ', ' + preset['anchors']) if _trig else preset['anchors']
    if preset and preset.get('single'):
        char_block += preset['single']
    # 1114 新基线: 角色锚自带 solo/1girl 声明时不再叠 HEAD(= 那串重复会把动作句挤出权重);
    # 无预设的自由请求仍保留 HEAD 保证单人。
    head = '' if re.search(r'\(solo:|\(exactly one girl|1girl', char_block) else HEAD
    core = (head + ART + char_block
            + (outfit + ' ' if outfit else '') + subject).strip()
    core = re.sub(r'\s*,\s*', ', ', core).rstrip(', ')
    # 1114: 闸按路径分档 —— 自由请求 690(新基线实测安全区); 命中角色预设时 750
    # (预设的 LoRA 外观锚很长, 690 会把用户 subject 卡死), 单套预设可用 'limit' 覆盖。
    lim = (preset.get('limit') or PRESET_LIMIT) if preset else LIMIT
    if len(core) > lim:
        # 1111: 预设自带的加成块(character anchors / single)不是用户输入, 顶破闸时先还原
        # 成"字符锚 + 用户 body"再判 —— 用户该精简的是他自己写的那部分。全身拍 M2 正式批
        # 是 758 字, 这一段就该让闸放行而不是拒单。
        body = (outfit + ' ' if outfit else '') + subject
        bare = re.sub(r'\s*,\s*', ', ', (head + ART + body)).strip().rstrip(', ')
        if len(bare) > lim:
            return None, None, ('描述过长(%d 字, 上限 %d): 请精简 subject'
                                % (len(bare), lim)), None
    # 1122: 命中预设但调用方没给 scene 时自动补预设的 default_scene —— 1114 基线第⑤段
    # (场景一句/中性白光)是配方的一部分, 缺了会漂成暗紫氛围光(鱼鱼 09:19 单实锤)。
    scene_use = scene
    if not scene_use and preset:
        scene_use = preset.get('default_scene') or ''
    # 1126晚: 场景不只是"有环境" —— 真给了场景才补构图 tag; 头像/特写类(无场景)不硬塞景深。
    #   降级梯: 超限先砍构图句, 再砍整段场景(场景是用户输入, 优先保留), 最后=裸 core。
    base_pos = core + (', ' + scene_use if scene_use else '')
    pos = (base_pos + QUALITY_TAIL).rstrip(', ')
    if scene_use:
        comp_pos = (base_pos + ', ' + COMPOSITION_TAGS + QUALITY_TAIL).rstrip(', ')
        if len(comp_pos) <= lim:
            pos = comp_pos
    if len(pos) > lim:
        pos = core                                   # 降级: 整段场景删掉
    bad = check_request(pos)
    if bad:
        return None, None, bad, None
    # 1122 偏色四臂定案: 预设可整份覆写负向(fish 两预设用 A_02 原文, 其余仍 NEG_FIXED)。
    neg = (preset.get('neg') if preset else None) or NEG_FIXED
    return pos, neg, None, (_key if preset else None)


# ══ MOSS 引擎(1113, engine='moss') ═══════════════════════════
def moss_compose(subject, outfit='', scene=''):
    """MOSS 正向: 自然语言/tag 都吃, 但 SDXL 加权语法无效(1110 边界实测) → 剥权重。

    不加 HEAD/ART(那是 SDXL 画风链, 与 MOSS 无关); 大肥鱼 LoRA 预设不适用
    (MOSS 无 LoRA 生态)。中文原样保留(MOSS 双语)。返回 (pos, note, err)。
    """
    parts = []
    for seg in (subject, outfit, scene):
        seg = ' '.join((seg or '').split())
        if seg:
            parts.append(seg)
    text = ', '.join(parts)
    text = re.sub(r'\\([()\[\]])', r'\1', text)          # danbooru 转义括号还原
    prev = None
    while prev != text:                                   # (x:1.3) / ((x:1.3)) → x
        prev = text
        text = re.sub(r'\(([^():]{1,160}):\s*\d+(?:\.\d+)?\s*\)', r'\1', text)
    text = re.sub(r'\s*,\s*', ', ', text).strip().rstrip(', ')
    if len(text) > MOSS_LIMIT:
        return None, None, ('描述过长(%d 字, MOSS 上限 %d): 请精简 subject'
                            % (len(text), MOSS_LIMIT))
    note = None
    low = text.lower()
    notes = []
    if (('hand' in low or 'finger' in low)
            and ('close-up' in low or 'closeup' in low or 'macro' in low)):
        notes.append('MOSS 手部特写是硬伤(1110 实测六指), 手部近景建议改用默认引擎 sdxl')
    # 契约 §四.4: 单页要渲染的正文 >~150 字 → 拒单(中段崩叠字), 建议拆块或转 sdxl。
    # 判据 = 引号里的"要逐字画进图"的文字总长。
    quoted = re.findall(r'"([^"]+)"', text) + re.findall(r'“([^”]+)”', text)
    qtotal = sum(len(q) for q in quoted)
    if qtotal > 150:
        return None, None, ('要渲染进图里的文字共 %d 字, 超 MOSS 单页可靠上限(~150 字, '
                            '中段会崩成叠字); 请拆块或改用 sdxl 引擎' % qtotal)
    cjk = len(re.findall(r'[\u4e00-\u9fff]', text))
    if not quoted and cjk > 200:
        notes.append('提示词含 %d 个中文且没有引号: 未加引号的文字 MOSS 会自己编假字, '
                     '要显示的文字请放进引号' % cjk)
    note = '; '.join(notes) or None
    return text, note, None


def build_moss_api(pos, neg, seed, prefix, enhance=False, lora=None, lora_strength=1.0):
    """MOSS t2i 扁平 9 节点图(照 G:\\ComfyUI_moss\\_test_moss.py, 本实例已验证)。

    enhance=True 追加 TextGenerate 扩写(opt-in; 契约 §五.3 本契约默认不用) ——
    必须**平铺** sampling_mode.* 键(照 _moss_boundary3.gen_expansion; 嵌套对象能过
    /prompt 校验但执行报 missing 1 required positional argument, 1110 实锤)。
    lora=文件名时插 LoraLoader 节点 15(1122 MOSS 款测试通道, 默认关)。
    """
    g = {
        '1': {'class_type': 'UNETLoader',
              'inputs': {'unet_name': 'moss_image_sft_int8_convrot.safetensors',
                         'weight_dtype': 'default'}},
        '2': {'class_type': 'CLIPLoader',
              'inputs': {'clip_name': 'qwen3.5_9b_w4a8_gptq.safetensors',
                         'type': 'moss_image', 'device': 'default'}},
        '3': {'class_type': 'VAELoader',
              'inputs': {'vae_name': 'flux2-vae_small.safetensors'}},
        '5': {'class_type': 'CLIPTextEncode', 'inputs': {'text': neg, 'clip': ['2', 0]}},
        '6': {'class_type': 'EmptyFlux2LatentImage',
              'inputs': {'width': MOSS_W, 'height': MOSS_H, 'batch_size': 1}},
        '7': {'class_type': 'KSampler',
              'inputs': {'model': ['1', 0], 'seed': seed, 'steps': 25, 'cfg': 2.5,
                         'sampler_name': 'er_sde', 'scheduler': 'simple',
                         'positive': ['4', 0], 'negative': ['5', 0],
                         'denoise': 1.0, 'latent_image': ['6', 0]}},
        '8': {'class_type': 'VAEDecode', 'inputs': {'samples': ['7', 0], 'vae': ['3', 0]}},
        '9': {'class_type': 'SaveImage',
              'inputs': {'images': ['8', 0], 'filename_prefix': prefix}},
    }
    if enhance:
        g['10'] = {'class_type': 'TextGenerate', 'inputs': {
            'clip': ['2', 0], 'prompt': MOSS_ENH_INSTR + pos, 'max_length': 1024,
            'use_default_template': True, 'thinking': False,
            'sampling_mode': 'on',
            'sampling_mode.temperature': 0.7, 'sampling_mode.top_k': 64,
            'sampling_mode.top_p': 0.95, 'sampling_mode.min_p': 0.05,
            'sampling_mode.repetition_penalty': 1.05, 'sampling_mode.seed': seed}}
        g['4'] = {'class_type': 'CLIPTextEncode',
                  'inputs': {'text': ['10', 0], 'clip': ['2', 0]}}
    else:
        g['4'] = {'class_type': 'CLIPTextEncode',
                  'inputs': {'text': pos, 'clip': ['2', 0]}}
    # 1122: MOSS 款角色 LoRA 通道(测试/未来 fish_moss 预设) —— LoraLoader 双端挂
    # (model+clip; MOSS DiT LoRA 无 TE key 时 clip 侧等于原样, 通用安全)。默认 None
    # 不加节点, 9 节点图保持逐字节不变(生产契约不受影响)。
    if lora:
        g['15'] = {'class_type': 'LoraLoader',
                   'inputs': {'lora_name': lora, 'strength_model': lora_strength,
                              'strength_clip': lora_strength,
                              'model': ['1', 0], 'clip': ['2', 0]}}
        g['7']['inputs']['model'] = ['15', 0]
        g['4']['inputs']['clip'] = ['15', 1]
        g['5']['inputs']['clip'] = ['15', 1]
    return g


def moss_probe(timeout=3):
    try:
        import urllib.request
        with urllib.request.urlopen(MOSS_URL + '/system_stats', timeout=timeout):
            return True
    except Exception:                              # noqa
        return False


def moss_queue_count():
    """8190 在跑+排队任务数; 服务器不在返回 None。"""
    return _queue_count(MOSS_URL)


def moss_free():
    """卸 8190 模型归还显存。**别信部署文档的"空载 0 显存"** —— 1113 实测: 没跑过图的实例
    0 显存, 但**跑过图的实例模型常驻 ~12.3G 不会自卸**(owner 验收: /free 后 vram_free 回落
    14.53G)。所以每批跑完 /queue 空必须调这个, 否则下一单会被自己的驻留显存挡在闸外。
    """
    try:
        _post('/free', {'unload_models': True, 'free_memory': True}, base=MOSS_URL)
        _ledger({'tool': 'moss_free', 'ok': True})
        return True
    except Exception as e:                         # noqa
        _ledger({'tool': 'moss_free', 'ok': False, 'err': str(e)[:120]})
        return False


_MOSS_PROC = None


def ensure_moss():
    """探活 → 按需拉起 8190(照他家 start_8190.bat 正文, DETACHED 脱离本进程树)。

    与 8188 的差别: 8190 **空载 0 显存**(模型动态 staged), 起服务不抢卡,
    所以不做直播闸/显存闸 —— 出图时的显存互锁单独走 moss_vram_gate()。
    """
    global _MOSS_PROC
    if moss_probe():
        return True, 'ok'
    # 1113 owner 定案: 启动器归他家 —— start_8190_headless.cmd(幂等+自检)优先;
    # 他落盘前回退本模块直启(命令与他家 bat 逐字一致, 双方等价, 他 ACK 过)。
    headless = MOSS_DIR.parent / 'start_8190_headless.cmd'
    log = (LOG / ('comfy8190_%s.log' % time.strftime('%m%d_%H%M%S'))).open('ab')
    try:
        if headless.exists():
            _MOSS_PROC = subprocess.Popen(
                ['cmd', '/c', str(headless)], stdout=log, stderr=subprocess.STDOUT,
                creationflags=0x00000008 | 0x00000200 | CREATE_NO_WINDOW)
        else:
            py = MOSS_DIR.parent / 'venv' / 'Scripts' / 'python.exe'
            if not py.exists():
                log.close()
                return False, 'MOSS venv 不存在(%s): 实例未部署或被移动' % py
            _MOSS_PROC = subprocess.Popen(
                [str(py), '-B', '-s', 'main.py',
                 '--listen', '127.0.0.1', '--port', '8190',
                 '--disable-comfy-compiler', '--disable-api-nodes',
                 '--preview-method', 'none'],
                cwd=str(MOSS_DIR), stdout=log, stderr=subprocess.STDOUT,
                creationflags=0x00000008 | 0x00000200 | CREATE_NO_WINDOW)  # DETACHED | NEW_PROCESS_GROUP | NO_WINDOW
    except Exception as e:                         # noqa
        log.close()
        return False, 'MOSS 8190 拉起失败: %s' % e
    deadline = time.time() + MOSS_START_TIMEOUT
    while time.time() < deadline:
        if moss_probe():
            return True, '拉起成功(%.0fs)' % (MOSS_START_TIMEOUT - (deadline - time.time()))
        time.sleep(5)
    return False, 'MOSS 8190 启动超时(%ds); 看 server/logs/comfy8190_*.log' % MOSS_START_TIMEOUT


def moss_vram_gate():
    """显存互锁: MOSS(~7.7G) 与 8188 SDXL(常驻 ~8.1G) 不能同时满载(1110 部署 §六)。

    8188/8189 队列忙 → 拒单; 空闲但模型驻着(8188 SDXL **或 8190 自己**) → 先 /free 卸掉再测;
    卸完仍不够 = 宿主在跑大型游戏 → 拒单。都没起 = 无冲突, 放行。
    """
    q = comfy_queue_count()
    if q:
        return ('8188 SDXL 队列还有 %d 个任务, 两线满载会挤爆 16G 显存; '
                '等队列排空再试 MOSS' % q)
    q8189 = _queue_count(QWEN_URL, timeout=3)
    if q8189:
        return ('8189 千问线队列还有 %d 个任务, 与 MOSS 同档大显存互锁; '
                '等队列排空再试' % q8189)
    free = vram_free_gb()
    if free is not None and free < MOSS_VRAM_MIN_GB:
        if comfy_probe():
            comfy_free()                           # 8188 空闲但 SDXL 还驻着 → 先卸
        # 1113 owner 反馈 B: 8190 自己跑完图模型常驻 ~12.3G(**queue=0 也占着**),
        # 不先卸就会让下面那句判据误报"宿主在跑大型游戏" ——
        # 同一实例的第二单必然被自己挡住。空载时先把它自己的残留卸掉再测。
        if moss_probe() and not moss_queue_count():
            moss_free()
        time.sleep(3)
        free = vram_free_gb()
    if free is not None and free < MOSS_VRAM_MIN_GB:
        return ('显存剩余 %.1f GiB(<%.1f, MOSS 出图峰值约 7.7G), 判定宿主在跑大型游戏; '
                '请关游戏或稍后再试' % (free, MOSS_VRAM_MIN_GB))
    return None


def _wait_moss_file(prompt_id, seed, batch_name, timeout=MOSS_RENDER_TIMEOUT):
    """轮询 8190 /history, 等 feiyuOS_moss/<批次>/fym_<seed>_*.png 落盘; 出错/超时 None。"""
    import urllib.request
    root = MOSS_OUT / MOSS_PREFIX_ROOT / batch_name
    deadline = time.time() + timeout
    while time.time() < deadline:
        time.sleep(5)
        try:
            with urllib.request.urlopen(MOSS_URL + '/history/' + prompt_id,
                                        timeout=10) as r:
                hist = json.loads(r.read().decode('utf-8'))
        except Exception:                          # noqa
            continue
        entry = hist.get(prompt_id)
        if not entry:
            continue
        if (entry.get('status') or {}).get('status_str') == 'error':
            return None
        if root.exists():
            hits = sorted(root.glob('fym_%d_*.png' % seed))
            if hits:
                return hits[-1]
    return None


def render_moss_batch(pos, neg, batch_dir, seeds, enhance=True):
    """MOSS 渲染: 逐 seed 提交+轮询 → **拷贝**到本模块 raw/ → 洗图硬闸 → 洗净路径。

    拷贝不挪: 他家 output 目录只增不改(1113 约定不动 G:\\ComfyUI_moss 内容)。
    """
    batch_dir = Path(batch_dir)
    raw_dir = batch_dir / 'raw'
    raw_dir.mkdir(parents=True, exist_ok=True)
    for s in seeds:
        api = build_moss_api(pos, neg, s,
                             '%s/%s/fym_%d' % (MOSS_PREFIX_ROOT, batch_dir.name, s),
                             enhance=enhance)
        try:
            r = _post('/prompt', {'prompt': api, 'client_id': CLIENT_ID}, base=MOSS_URL)
        except Exception as e:                     # noqa
            return {'ok': False,
                    'reason': 'MOSS 提交失败(seed %d): %s; 看 server/logs/comfy8190_*.log'
                              % (s, str(e)[:160])}
        pid = r.get('prompt_id')
        if not pid:
            return {'ok': False,
                    'reason': 'MOSS 提交无 prompt_id: %s'
                              % json.dumps(r, ensure_ascii=False)[:200]}
        f = _wait_moss_file(pid, s, batch_dir.name)
        if f is None:
            return {'ok': False,
                    'reason': 'seed %d MOSS 渲染超时/出错(%ds); 8190 /history 自查'
                              % (s, MOSS_RENDER_TIMEOUT)}
        shutil.copyfile(str(f), str(raw_dir / f.name))
    n_ok, fails = strip_gate(raw_dir, batch_dir)
    images = []
    for s in seeds:
        images.extend(str(p) for p in sorted(batch_dir.glob('fym_%d_*.png' % s)))
    return {'ok': n_ok > 0, 'engine': 'moss', 'images': images,
            'batch_dir': str(batch_dir), 'seeds': seeds, 'washed': n_ok,
            'washed_fail': [x[0] for x in fails]}


# ══ 洗图硬闸(M2 先行) ═══════════════════════════════════════
# 逻辑照抄 G:\生图工作盘\洗图工具\strip_meta.py(像素级无损重存, 已实战)。
# raw/ 原图带 ComfyUI 的 tEXt prompt(完整节点图=明文), 永不出目录。

PNG_KEEP = {b'IHDR', b'PLTE', b'IDAT', b'IEND', b'tRNS', b'iCCP', b'sRGB', b'gAMA'}


def _png_chunks(data):
    pos, n = 8, len(data)
    while pos + 8 <= n:
        (length,) = struct.unpack('>I', data[pos:pos + 4])
        ctype = data[pos + 4:pos + 8]
        end = pos + 12 + length
        if end > n:
            raise ValueError('PNG 块越界, 文件可能损坏')
        yield ctype, data[pos:end]
        pos = end
        if ctype == b'IEND':
            break


def strip_png_bytes(data):
    if data[:8] != b'\x89PNG\r\n\x1a\n':
        raise ValueError('不是 PNG')
    kept = []
    for ctype, raw in _png_chunks(data):
        if ctype in PNG_KEEP:
            kept.append(raw)
    if not kept or kept[0][4:8] != b'IHDR':
        raise ValueError('PNG 缺 IHDR')
    return b'\x89PNG\r\n\x1a\n' + b''.join(kept)


def strip_jpeg_bytes(d):
    if d[:2] != b'\xff\xd8':
        raise ValueError('不是 JPEG')
    out = bytearray(b'\xff\xd8')
    i, n = 2, len(d)
    while i < n:
        if d[i] != 0xFF:
            i += 1
            continue
        marker = d[i + 1] if i + 1 < n else 0
        if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
            i += 2
            continue
        if marker == 0xD9:
            out += b'\xff\xd9'
            break
        (seglen,) = struct.unpack('>H', d[i + 2:i + 4])
        seg = d[i:i + 2 + seglen]
        if marker == 0xDA:                        # SOS 之后是熵编码数据, 原样搬到 EOI
            out += seg
            i += 2 + seglen
            j = i
            while j + 1 < n:
                if d[j] == 0xFF and d[j + 1] == 0xD9:
                    out += d[i:j + 2]
                    return bytes(out)
                j += 1
            out += d[i:]
            return bytes(out)
        if not (0xE0 <= marker <= 0xEF or marker == 0xFE):   # APPn/COM 丢
            out += seg
        i += 2 + seglen
    if out[-2:] != b'\xff\xd9':
        out += b'\xff\xd9'
    return bytes(out)


def pixels_equal(a_path, b_path):
    from PIL import Image, ImageChops
    with Image.open(a_path) as ia, Image.open(b_path) as ib:
        if ia.size != ib.size:
            return False, -1
        diff = ImageChops.difference(ia.convert('RGB'), ib.convert('RGB'))
        box = diff.getbbox()
        if box is None:
            return True, 0
        return False, max(diff.getextrema()[c][1] for c in range(3))


def has_text_meta(path):
    from PIL import Image
    try:
        with Image.open(path) as im:
            if im.format == 'JPEG':
                return bool(im.info.get('exif') or im.info.get('comment'))
            return bool(im.text)
    except Exception:
        return True                                # 读不了的当有残留, 宁严勿宽


def strip_gate(raw_dir, out_dir):
    """raw_dir → out_dir 逐张剥元数据。返回 (成功数, 失败明细[])。

    硬闸语义: 失败的图**不会出现在 out_dir**(不出目录); 像素校验不过的也拦下。
    """
    from PIL import Image
    raw_dir, out_dir = Path(raw_dir), Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    ok, fails = 0, []
    for p in sorted(Path(raw_dir).iterdir()):
        ext = p.suffix.lower()
        if ext not in ('.png', '.jpg', '.jpeg', '.webp'):
            continue
        tmp = out_dir / (p.stem + '.washing')
        # 瞬时锁重试一次(1110 实锤: 杀毒扫新落盘文件短暂持锁 → 首轮 PermissionError,
        # 同文件复检即过; 不重试会静默少一张且 ledger 无从追查)
        reason = None
        for attempt in (0, 1):
            reason = None
            try:
                data = p.read_bytes()
                if ext == '.png':
                    (tmp).write_bytes(strip_png_bytes(data))
                elif ext in ('.jpg', '.jpeg'):
                    (tmp).write_bytes(strip_jpeg_bytes(data))
                else:
                    with Image.open(p) as im:          # webp: PIL 重存(剥容器块)
                        im.save(tmp, 'WEBP', lossless=True)
                same, maxdiff = pixels_equal(p, tmp)
                if not same:
                    reason = '像素校验失败 maxdiff=%s' % maxdiff
                elif has_text_meta(tmp):
                    reason = '洗后仍有内嵌文本'
            except Exception as e:                     # noqa
                reason = str(e)
            if reason is None:
                tmp.replace(out_dir / p.name)
                ok += 1
                break
            tmp.unlink(missing_ok=True)
            if attempt == 0:
                time.sleep(0.5)
        if reason is not None:
            fails.append((p.name, reason))
    return ok, fails


# ══ ComfyUI 生命周期(M3, 只写不跑) ═══════════════════════════
def comfy_probe(timeout=3):
    try:
        import urllib.request
        with urllib.request.urlopen(COMFY_URL + '/system_stats', timeout=timeout):
            return True
    except Exception:
        return False


def is_live_now():
    """直播互锁判据(os 1110 拍板): 进程名含「哔哩哔哩」或 livehime = 推流中, 宁保守。

    tasklist 输出显式按 gbk 解(中文进程名; utf-8 兜底), 不依赖控制台 locale。
    """
    for f in LIVE_LOCK_FILES:
        if f.exists():
            return True
    try:
        import subprocess
        r = subprocess.run(['tasklist', '/FO', 'CSV', '/NH'],
                           capture_output=True, timeout=15, creationflags=CREATE_NO_WINDOW)
        raw = r.stdout
        out = raw.decode('gbk', errors='ignore')
        if all(ch.isascii() for ch in out[:200]):
            out = raw.decode('utf-8', errors='ignore')
        out = out.lower()
        for proc in LIVE_PROCS:
            if proc.lower() in out:
                return True
    except Exception:
        pass
    return False


def vram_free_gb():
    """剩余显存(GiB); nvidia-smi 探不到返回 None(调用方按"不能确认余量"处理)。"""
    try:
        import subprocess
        r = subprocess.run(
            ['nvidia-smi', '--query-gpu=memory.free',
             '--format=csv,noheader,nounits'],
            capture_output=True, timeout=10, creationflags=CREATE_NO_WINDOW)
        mb = int(r.stdout.decode('utf-8', 'ignore').strip().splitlines()[0])
        return mb / 1024.0
    except Exception:
        return None


def _queue_count(url, timeout=5):
    """/queue 的 running+pending 总数; 服务器不在返回 None(8188/8189/8190 共用)。"""
    try:
        import urllib.request
        with urllib.request.urlopen(url + '/queue', timeout=timeout) as r:
            q = json.loads(r.read().decode('utf-8'))
        return len(q.get('queue_running') or []) + len(q.get('queue_pending') or [])
    except Exception:                              # noqa
        return None


def comfy_queue_count():
    """8188 当前在跑+排队任务数; 服务器不在返回 None。"""
    return _queue_count(COMFY_URL)


def comfy_free():
    """自动卸载模型归还显存(/free, 核心新API; 旧核 404 时只能重启释放, 如实记账)。"""
    try:
        import urllib.request
        req = urllib.request.Request(
            COMFY_URL + '/free',
            data=json.dumps({'unload_models': True, 'free_memory': True}).encode('utf-8'),
            headers={'Content-Type': 'application/json'}, method='POST')
        with urllib.request.urlopen(req, timeout=30) as r:
            body = r.read().decode('utf-8', 'ignore')[:100]
        _ledger({'tool': 'comfy_free', 'ok': True, 'resp': body})
        return True
    except Exception as e:                         # noqa
        _ledger({'tool': 'comfy_free', 'ok': False, 'err': str(e)[:120]})
        return False


_COMFY_PROC = None


def ensure_comfy():
    """探活 → 拉起(带 --disable-comfy-compiler, DETACHED 脱离本进程树)。

    双重闸(缺一不可):
      直播中(哔哩哔哩/livehime 进程)绝不拉起 —— 显存打架打崩直播帧率;
      显存剩余 < VRAM_MIN_GB 视为宿主在跑大型游戏, 绝不拉起。
    返回 (True, 'ok') 或 (False, 原因)。
    """
    global _COMFY_PROC
    if comfy_probe():
        return True, 'ok'
    if is_live_now():
        return False, '直播推流中, 禁止自动拉起 ComfyUI(避免显存打架); 请稍后再试'
    free = vram_free_gb()
    if free is None:
        return False, '无法确认显存余量(nvidia-smi 不可用), 保守起见不拉起'
    if free < VRAM_MIN_GB and moss_probe() and _queue_count(MOSS_URL) == 0:
        moss_free()          # MOSS 跑完残留 12.3G 常驻(契约 §二), 还给显存再判一次
        time.sleep(3)
        free = vram_free_gb()
    if free < VRAM_MIN_GB:
        return False, ('显存剩余 %.1f GiB(<%.1f), 判定宿主在跑大型游戏, '
                       '不拉起生图服务; 请关游戏或稍后再试' % (free, VRAM_MIN_GB))
    log = (LOG / ('comfy8188_%s.log' % time.strftime('%m%d_%H%M%S'))).open('ab')
    try:
        import subprocess
        _COMFY_PROC = subprocess.Popen(
            ['python', '-B', 'main.py', '--listen', '127.0.0.1', '--port', '8188',
             '--force-fp16', '--disable-api-nodes', '--disable-comfy-compiler',
             '--output-directory', 'G:/生图工作盘/ComfyUI_output'],
            cwd=str(COMFY_DIR), stdout=log, stderr=subprocess.STDOUT,
            creationflags=0x00000008 | 0x00000200 | CREATE_NO_WINDOW)   # DETACHED | NEW_PROCESS_GROUP | NO_WINDOW
    except Exception as e:                         # noqa
        log.close()
        return False, 'ComfyUI 拉起失败: %s' % e
    deadline = time.time() + COMFY_START_TIMEOUT
    while time.time() < deadline:
        if comfy_probe():
            return True, '拉起成功(%.0fs)' % (COMFY_START_TIMEOUT - (deadline - time.time()))
        time.sleep(5)
    return False, 'ComfyUI 启动超时(%ds)' % COMFY_START_TIMEOUT


# ══ 渲染(真通道) ═════════════════════════════════════════════
def _next_seed(count):
    used = 0
    try:
        used = json.loads(SEED_USED_FILE.read_text(encoding='utf-8')).get('last', 0)
    except Exception:
        used = SEED_BASE
    start = max(used + 1, SEED_BASE)
    SEED_USED_FILE.write_text(json.dumps({'last': start + count - 1}), encoding='utf-8')
    return start


# 模板源 = 美图66 批成品 PNG 内嵌节点图(同 coco 全链; ⚠不要用 R18 批当源——
# 它的负向已拆 nsfw)。1114 新基线接线(凩秋两段精修):
#   165/153 换文本; 65/61/60/62/63 = 底图 VAEDecode → RealESRGAN 2x → 2048x3072 → VAEEncodeTiled;
#   17 = 25步/cfg4.6/dpmpp_2m/karras/dn0.44, model 取底模(无角色预设时);
#   176 脸细节器同取底模; **手细节器 142 摘链, 77←176**
#   (1113 实测 142 开关无差别, 且它会把"手"框成"脚"按脚重绘)。
TEMPLATE_PNG = Path(r'G:\生图工作盘\ComfyUI_output\CunnyFunky\铃兰_美图66_1109'
                    r'\szb_001_875000_00001_.png')
SEED_NODES = ('3', '17', '176')
OUT_W, OUT_H = 2048, 3072                         # 新基线出图尺寸(2x 重采样后)
DN17 = 0.44                                       # 第二段 denoise(1113/1114 定档, 别跳这一步)
CLIENT_ID = 'feiyu-image-mcp'
RENDER_TIMEOUT = 900                              # 单张轮询上限(秒; 两段精修约 110s/张)


def _post(path, payload, timeout=30, base=None):
    import urllib.request
    req = urllib.request.Request(
        (base or COMFY_URL) + path,
        data=json.dumps(payload).encode('utf-8'),
        headers={'Content-Type': 'application/json'}, method='POST')
    with urllib.request.urlopen(req, timeout=timeout) as r:
        body = r.read().decode('utf-8', 'ignore').strip()
    # 1113 owner 反馈 A: ComfyUI /free 回 **200 + 空 body**, json.loads('') 抛
    # JSONDecodeError → 动作其实生效了却记 ok:false(ledger 里那条 moss_free 假失败)。
    # 空体一律按 {} 处理。
    return json.loads(body) if body else {}


def build_api(pos, neg, seed, batch_name, preset=None):
    """从模板 PNG 载入节点图并按美图档接线。命中角色预设时尾位 LoRA(node 900)原位换名。"""
    from PIL import Image
    with Image.open(TEMPLATE_PNG) as im:
        api = json.loads(im.text['prompt'])
    # 1114 新基线: 不再追加 pos_suffix(facing/looking at the viewer 会把机位锁死,
    # 用户要什么机位就自己写)。预设里的 pos_suffix 字段保留供回滚, 不参与拼装。
    api['165']['inputs']['text'] = pos
    # 1111 bugfix: neg_extra 是 tuple, 旧写法 neg + tuple 直接 TypeError(只在 preset 带
    # neg_extra 时才炸 —— fish_maid 全批 500 就是死在这行, 5 张一张没出)。
    _nx = preset.get('neg_extra') if preset else None
    neg_use = (neg + ', ' + ', '.join(_nx)) if _nx else neg
    api['153']['inputs']['text'] = neg_use
    # 1114 新基线: 第二段(2x 重采样)默认取底模 —— 铃兰模板里 900 挂的是 rossi LoRA 而
    # 正向没有对应锚, 挂上就会"脸变另一个人"; 命中角色预设时 900 才是该角色的槽位, 沿用 900。
    refine_model = [TAIL_LORA_NODE, 0] if preset else ['4', 0]
    api['17']['inputs']['denoise'] = (preset.get('dn17') or DN17) if preset else DN17
    if preset:
        api[TAIL_LORA_NODE]['inputs']['lora_name'] = preset['lora']
        api[TAIL_LORA_NODE]['inputs']['strength_model'] = preset['strength']
        api[TAIL_LORA_NODE]['inputs']['strength_clip'] = preset['strength']
        if preset.get('face_dn'):                  # LoRA 角色: 压脸重画保脸型(探针定档后写死)
            api['176']['inputs']['denoise'] = preset['face_dn']
    else:
        # 1115 泄漏修复(主人实锤: 薄荷/娜娜莉自由请求全被 rossi 染色): 模板里 900 挂
        # rossi LoRA, 且初采节点 3 的 model 与全部 CLIP(165/153/176)都接在 900 上——
        # 上面那行只摘了二采(17/176), 初采+文本条件仍在走 rossi@0.8。无预设时把 900
        # 强度归零 = 数学恒等, 不动接线不冒依赖环风险; 预设命中时本分支被上面覆盖。
        api[TAIL_LORA_NODE]['inputs']['strength_model'] = 0.0
        api[TAIL_LORA_NODE]['inputs']['strength_clip'] = 0.0
    # ── 1114 新基线: 凩秋两段精修(1024x1536 → RealESRGAN 2x → 2048x3072 → dn0.44 重采样) ──
    # ⚠放大链必须另起 VAEDecode 取节点 3 的 latent; 接到 17 的输入位置会构成依赖环
    #   (1113 实锤报 dependency_cycle)。
    api['65'] = {'class_type': 'VAEDecode',
                 'inputs': {'samples': ['3', 0], 'vae': ['4', 2]}}
    api['61'] = {'class_type': 'UpscaleModelLoader',
                 'inputs': {'model_name': 'RealESRGAN_x4plus_anime_6B.pth'}}
    api['60'] = {'class_type': 'ImageUpscaleWithModel',
                 'inputs': {'upscale_model': ['61', 0], 'image': ['65', 0]}}
    api['62'] = {'class_type': 'ImageScale',
                 'inputs': {'image': ['60', 0], 'upscale_method': 'lanczos',
                            'width': OUT_W, 'height': OUT_H, 'crop': 'disabled'}}
    api['63'] = {'class_type': 'VAEEncodeTiled',
                 'inputs': {'pixels': ['62', 0], 'vae': ['4', 2],
                            'tile_size': 512, 'overlap': 64,
                            'temporal_size': 64, 'temporal_overlap': 8}}
    api['17']['inputs'].update({'latent_image': ['63', 0], 'model': refine_model,
                                'steps': 25, 'cfg': 4.6,
                                'sampler_name': 'dpmpp_2m', 'scheduler': 'karras',
                                'denoise': DN17})
    # 底图比例必须与放大目标一致(1113: 不同比例会裁边/镜像)
    assert abs(float(api['23']['inputs']['width']) / api['23']['inputs']['height']
               - float(OUT_W) / OUT_H) < 1e-6, '底图画幅与 2048x3072 不同比例'
    # 1111 修接线: 生产模板把两个细节器的检测器接反了(176 接的是手部检测器)。176=脸(143)。
    api['176']['inputs']['model'] = refine_model
    api['176']['inputs']['bbox_detector'] = ['143', 0]
    # 手细节器 142 连同专用提词 301/302 一起摘链(不再参与执行): 1113 实测开关无差别,
    # 却会把手框成脚按脚重绘。
    for _n in ('142', '301', '302'):
        api.pop(_n, None)
    # 1111 第二轮: 尾位 R18 细节 LoRA 归零(非 R18 线不挂它; 恢复旧观感 = 改回 0.8)
    api[DETAIL_LORA_NODE]['inputs']['strength_model'] = DETAIL_LORA_STRENGTH
    api[DETAIL_LORA_NODE]['inputs']['strength_clip'] = DETAIL_LORA_STRENGTH
    api['77']['inputs']['images'] = ['176', 0]      # 手细节器已摘链 → 脸细节器直接出图
    api['77']['inputs']['filename_prefix'] = '肥鱼OS/%s/fyi_%d' % (batch_name, seed)
    for n in SEED_NODES:
        api[n]['inputs']['seed'] = seed
    return api


def _wait_file(prompt_id, seed, batch_dir, timeout=RENDER_TIMEOUT):
    """轮询 /history 直到 77 节点出文件并落盘, 返回文件 Path 或 None。"""
    import urllib.request
    deadline = time.time() + timeout
    want = batch_dir / ('fyi_%d_*.png' % seed)
    while time.time() < deadline:
        time.sleep(4)
        try:
            with urllib.request.urlopen(COMFY_URL + '/history/' + prompt_id,
                                        timeout=10) as r:
                hist = json.loads(r.read().decode('utf-8'))
        except Exception:
            continue
        entry = hist.get(prompt_id)
        if not entry:
            continue
        outs = (entry.get('outputs') or {}).get('77') or {}
        if outs.get('images'):
            hits = sorted(batch_dir.glob('fyi_%d_*.png' % seed))
            if hits:
                return hits[0]
        # history 有记录但文件没落地 → 继续等(极端情况超时由 deadline 兜底)
        _ = want                    # noqa: 占位保持意图可读
    return None


def render_batch(pos, neg, batch_dir, seeds, preset=None):
    """真渲染: 逐 seed 提交+轮询落盘 → 原图挪 raw/ → 洗图硬闸 → 返回洗净路径。

    出错语义: 任一 seed 失败即返回 ok:false(已成的图仍在 batch_dir/raw/ 不外传)。
    """
    batch_dir = Path(batch_dir)
    raw_dir = batch_dir / 'raw'
    raw_dir.mkdir(parents=True, exist_ok=True)
    moved = []
    for s in seeds:
        api = build_api(pos, neg, s, batch_dir.name, preset=preset)
        try:
            r = _post('/prompt', {'prompt': api, 'client_id': CLIENT_ID})
        except Exception as e:                     # noqa
            return {'ok': False,
                    'reason': '提交失败(seed %d): %s; 看 server/logs/comfy8188_*.log'
                              % (s, str(e)[:160])}
        pid = r.get('prompt_id')
        if not pid:
            return {'ok': False,
                    'reason': '提交无 prompt_id: %s' % json.dumps(r, ensure_ascii=False)[:200]}
        f = _wait_file(pid, s, batch_dir)
        if f is None:
            return {'ok': False,
                    'reason': 'seed %d 渲染超时(%ds); ComfyUI 队列/日志自查' % (s, RENDER_TIMEOUT)}
        dst = raw_dir / f.name
        shutil.move(str(f), str(dst))
        moved.append(dst.name)
    n_ok, fails = strip_gate(raw_dir, batch_dir)
    # 只返回**本单 seed**的洗净图(批次目录会累积多次调用, 全量排序会发错图, 1110 实锤)
    images = []
    for s in seeds:
        images.extend(str(p) for p in sorted(batch_dir.glob('fyi_%d_*.png' % s)))
    return {'ok': n_ok > 0, 'images': images, 'batch_dir': str(batch_dir),
            'seeds': seeds, 'washed': n_ok,
            'washed_fail': [x[0] for x in fails]}


def _fake_png(path, hue_seed):
    """联调占位图: 纯色 PNG(颜色由 subject 哈希决定), 带假 tEXt prompt → 走真洗图链。"""
    from PIL import Image, PngImagePlugin
    h = int(hue_seed.encode('utf-8').hex()[-6:], 16) if hue_seed else 0x123456
    im = Image.new('RGB', (256, 384), (h >> 16 & 255, h >> 8 & 255, h & 255))
    meta = PngImagePlugin.PngInfo()
    meta.add_text('prompt', '{"165": {"inputs": {"text": "FAKE PROMPT 应被硬闸剥掉"}}}')
    meta.add_text('workflow', '{"fake": true}')
    im.save(path, 'PNG', pnginfo=meta)


def _slug(s, n=14):
    s = re.sub(r'[\\/:*?"<>|\s]+', '', (s or 'img'))[:n]
    return s or 'img'


def _to_jpg(png, quality=95):
    """PNG → JPEG(q95 / 4:4:4 / optimize), 与 G:\\生图工作盘\\洗图工具 同档, 体积约 1/3~1/5。"""
    from PIL import Image
    dst = Path(png).with_suffix('.jpg')
    with Image.open(png) as im:
        im.convert('RGB').save(dst, 'JPEG', quality=quality, subsampling=0, optimize=True)
    return dst


def _publish_payload(payload):
    """把洗净图转 JPEG 并推到服务器媒体目录, 让**她那边**读得到(qq_send_image 只认服务器本地路径)。

    成功: payload['images'] = 服务器侧路径(可直接发给 QQ), 原 PC 路径留 images_pc。
    失败: 保留原路径 + publish.ok=False + 错误原因 —— 绝不静默假装成功。
    """
    images = payload.get('images') or []
    if not images:
        payload['publish'] = {'ok': False, 'err': 'no images'}
        return payload
    target, _, remote_root = (PUBLISH or '').partition(':')
    if not (target and remote_root.startswith('/')):
        payload['publish'] = {'ok': False, 'skipped': True,
                              'err': "FEIYU_IMAGE_PUBLISH 未配置(或置空), 只返回 PC 路径"}
        return payload
    batch = Path(images[0]).parent.name
    remote_dir = remote_root.rstrip('/') + '/' + batch
    try:
        up_dir = Path(images[0]).parent / 'upload'
        up_dir.mkdir(exist_ok=True)
        jpgs = []
        for p in images:
            jpg = _to_jpg(p)
            dst = up_dir / jpg.name
            shutil.move(str(jpg), str(dst))
            jpgs.append(dst)
        opt = ['-o', 'BatchMode=yes', '-o', 'StrictHostKeyChecking=accept-new', '-o', 'ConnectTimeout=8']
        r = subprocess.run([SSH_BIN, '-n'] + opt + [target, 'mkdir -p ' + shlex.quote(remote_dir)],
                           capture_output=True, timeout=30, creationflags=CREATE_NO_WINDOW)
        if r.returncode != 0:
            raise RuntimeError('ssh mkdir rc=%d %s' % (r.returncode, r.stderr.decode('utf-8', 'ignore')[:150]))
        for f in jpgs:
            r = subprocess.run([SCP_BIN, '-q'] + opt + [str(f), '%s:%s/' % (target, remote_dir)],
                               capture_output=True, timeout=90, creationflags=CREATE_NO_WINDOW)
            if r.returncode != 0:
                raise RuntimeError('scp %s rc=%d %s' % (f.name, r.returncode,
                                                        r.stderr.decode('utf-8', 'ignore')[:150]))
        payload['images_pc'] = list(images)
        payload['images'] = [remote_dir + '/' + f.name for f in jpgs]
        payload['publish'] = {'ok': True, 'dir': remote_dir, 'n': len(jpgs),
                              'bytes': int(sum(f.stat().st_size for f in jpgs)),
                              'note': 'jpg 上传版; 原 PNG 在 PC images_pc'}
    except Exception as e:                                  # noqa: BLE001
        payload['publish'] = {'ok': False, 'err': str(e)[:220]}
    return payload


# ══ MCP 工具面 ═════════════════════════════════════════════
LEDGER = HERE / 'ledger.jsonl'
LOG = HERE / 'logs'
FAKE = False                                    # --fake 联调开关


def _ledger(evt):
    evt = dict(evt, ts=time.strftime('%Y-%m-%d %H:%M:%S'))
    # 1128: FAKE(单测/联调)期间写出的每一行都盖章 —— 否则测试行只能靠"batch_dir 里有
    # Temp"这种启发式筛, 而假成功行(fyimg_* fixture)和真拒单混在同一本账里分不出。
    # 一处统一盖, 覆盖出图/漫画/拒单/卸模全部事件; 真单不带这个键(falsy)。
    if FAKE and 'fake' not in evt:
        evt['fake'] = True
    try:
        with LEDGER.open('a', encoding='utf-8') as f:
            f.write(json.dumps(evt, ensure_ascii=False) + '\n')
    except OSError:
        pass


def _led_txt(s, n=120):
    """台账里的长文本体检字段: 压成一个空格 + 截断, 免得 jsonl 被整段提示词撑爆。

    1127 对账教训: 路由是 match_preset(subject + ' ' + outfit) 决定的, 但台账原先
    只存 batch_dir/prompt_len —— 事后想知道"这单到底走了哪套预设/是不是裸 BASE"
    只能靠猜引擎前缀和出图尺寸。subject+outfit 进台账后这一层直接可查。
    """
    return ' '.join(str(s or '').split())[:n]


# ── XHY 引擎: 出图 + 漫画(共用一套落盘/洗图/回传链路) ──────────────
def _batch_dir(tag, subject):
    """批次目录: MMDD_<slug>_<HHMMSS><ms>。

    ⚠ 1126 实锤事故: 原来只到 `MMDD_<slug>`, 同一个 subject/story 连出两单(md 不同格数
    或不同 caption)必然撞目录 + 撞文件名 `fyx_01/fyc_01`, 后一张把前一张覆盖 ——
    两单台账里的 images 指向同一个文件, 第一单的图**永久丢失**。
    加 6 位时间 + 3 位毫秒; 同一毫秒内重名(理论可能)再让 Path.mkdir 的 exist_ok=False
    抛错重试, 不靠时间戳赌博。
    """
    stamp = datetime.now().strftime('%H%M%S') + '%03d' % (datetime.now().microsecond // 1000)
    base = OUT_BASE / ('%s_%s_%s' % (datetime.now().strftime('%m%d'), _slug(subject), stamp))
    bd, want = base, base
    for _ in range(5):
        try:
            (want / 'raw').mkdir(parents=True, exist_ok=False)
            return want
        except FileExistsError:
            want = Path(str(bd) + '_' + uuid.uuid4().hex[:4])
    raise RuntimeError('批次目录建不出来(连续 5 次撞名): %s' % bd)


def _xhy_size_for(panels):
    """按分格数选尺寸。1126 实测: 4 格 = 1024x1024 (2x2); 6/9 格 = 1536x1024 (3x2 横版)。"""
    return '1536x1024' if panels > 4 else '1024x1024'


def _xhy_save_png(raw_bytes, batch_dir, tag, idx):
    """原始 PNG 先落 raw/, 绝不出目录(与 sdxl/moss 同一条硬闸语义)。"""
    raw_dir = Path(batch_dir) / 'raw'
    raw_dir.mkdir(parents=True, exist_ok=True)
    p = raw_dir / ('%s_%02d.png' % (tag, idx))
    p.write_bytes(raw_bytes)
    return p


def _xhy_run_batch(prompt, size, ref_paths, batch_dir, tag, count=1, model=None):
    """跑 count 次(每次一张; xhy 的 n>1 不支持, 也便于逐张反馈)。

    返回 (png_paths[], revised_prompts[], err)。
    FAKE 联调: 不触网, 出占位 PNG(带假 tEXt prompt) 照样走洗图闸 —— 与 sdxl/moss 同语义。
    """
    outs, revs = [], []
    for i in range(1, count + 1):
        if FAKE:
            p = Path(batch_dir) / 'raw' / ('%s_%02d.png' % (tag, i))
            p.parent.mkdir(parents=True, exist_ok=True)
            _fake_png(p, prompt + str(i))
            outs.append(p)
            revs.append('[FAKE] ' + prompt)
            continue
        if ref_paths:
            data, rev, err = _xhy_post_edits(prompt, size, ref_paths, model=model)
        else:
            data, rev, err = _xhy_post_generations(prompt, size, model=model)
        if err:
            if outs:                      # 已出几张就保留, 只报部分失败
                return outs, revs, '第 %d/%d 张失败: %s' % (i, count, err)
            return [], [], err
        outs.append(_xhy_save_png(data, batch_dir, tag, i))
        revs.append(rev or '')
    return outs, revs, None


def _tool_gen_image_xhy(subject, outfit, scene, count, seed, args):
    """engine=xhy 分支: 中文自然语言直通云端, 不拼 danbooru tag。

    与 sdxl/moss 的差别: 云端后端本身吃得懂中文(revised_prompt 逐字保留中文, 1126 实测),
    所以这里的 subject/outfit/scene 按自然语言拼接, 不做 tag 化、不做 LoRA、不碰显存。
    """
    refs_arg = args.get('reference') or args.get('ref')
    ref_paths, err = _xhy_resolve_refs(refs_arg)
    if err:
        return {'ok': False, 'reason': err}

    # 1126: 认角色 —— 她显式给的 reference 优先, 没给才自动挂(见 _xhy_char_block)
    # character = 三形态/纯净控制项(q|paopao|littlemaid|clean), 不进 prompt 正文
    character = args.get('character')
    char_blk, auto_ref = _xhy_char_block(subject, outfit, character)
    auto_ref_used = None
    if not ref_paths and auto_ref:
        auto_paths, aerr = _xhy_resolve_refs(auto_ref)
        if aerr:
            # 自动挂载失败不算拒单: 降级成纯文字, 但在 note 里说清楚(不静默)
            char_blk = char_blk + ' (注意: 自动参考图没挂上, 角色可能漂 — %s)' % aerr
        else:
            ref_paths = auto_paths
            auto_ref_used = auto_ref

    parts = []
    if subject:
        parts.append(str(subject).strip())
    if char_blk:
        parts.append('人物形象: ' + char_blk)
    if outfit:
        parts.append('穿着:' + str(outfit).strip())
    if scene:
        parts.append('场景:' + str(scene).strip())
        # 1126晚: 真给了场景就自动补构图要求(纯净道/角色道同享); 不给不塞, 特写类不受影响。
        parts.append(XHY_SCENE_COMPOSITION)
    prompt = '。'.join(p for p in parts if p)
    if not prompt:
        return {'ok': False, 'reason': 'subject 为空'}

    size = str(args.get('size') or '1024x1024').strip().lower()
    if size not in ('1024x1024', '1024x1536', '1536x1024'):
        return {'ok': False,
                'reason': "xhy 只支持 size: 1024x1024 / 1024x1536 / 1536x1024"}
    model = str(args.get('model') or '').strip() or None

    def _alloc():
        bd = _batch_dir('fyx', subject)
        return bd

    batch_dir = _alloc()
    outs, revs, err = _xhy_run_batch(prompt, size, ref_paths, batch_dir,
                                     tag='fyx', count=count, model=model)
    if err and not outs:
        _ledger({'tool': 'gen_image', 'engine': 'xhy', 'ok': False, 'reject': err,
                 'subject': _led_txt(subject), 'outfit': _led_txt(outfit)})
        return {'ok': False, 'reason': err}

    n_ok, fails = strip_gate(batch_dir / 'raw', batch_dir)
    images = [str(p) for p in sorted(batch_dir.glob('fyx_*.png'))]
    payload = {'ok': n_ok > 0, 'engine': 'xhy', 'model': model or XHY_MODEL,
               'images': images, 'batch_dir': str(batch_dir),
               'prompt': prompt, 'size': size,
               'character': str(character or '') or None,
               'clean': bool(_xhy_is_clean(subject, outfit, character)),
               'refs': [p.name for p in ref_paths],
               'auto_ref': auto_ref_used,
               'char_locked': bool(char_blk),
               'revised_prompt': revs[0] if revs else '',
               'washed': n_ok, 'washed_fail': [f[0] for f in fails]}
    if FAKE:
        payload['fake'] = True
    if err:
        payload['note'] = err
    _publish_payload(payload)
    _ledger({'tool': 'gen_image', 'engine': 'xhy', 'ok': payload['ok'],
             'batch_dir': str(batch_dir), 'prompt_len': len(prompt), 'size': size,
             'refs': [p.name for p in ref_paths], 'model': model or XHY_MODEL,
             'subject': _led_txt(subject), 'outfit': _led_txt(outfit),
             'character': str(character or '') or None, 'auto_ref': auto_ref_used,
             'washed': n_ok, 'washed_fail': [f[0] for f in fails],
             'publish': payload.get('publish')})
    return payload


# ── 漫画: 一段经历 → 多格漫画 ───────────────────────────────────
# 1126 实证要点(全在这一段里, 别丢):
#   1. 不给分镜, 它自己会拆格、自己写节奏 —— 只给故事就能出四格;
#   2. 中文旁白逐字画对(revised_prompt 也逐字保留中文), 不用翻译层;
#   3. 六格要显式写 "3x2 排列(三列两行) + 1536x1024", 否则会退化成四格;
#   4. **文字出现与否不稳定**: 同样的四格, 一次有旁白条一次没有 ⇒ 由调用方 caption 显式定,
#      不靠模型猜。
#   5. 角色一致性只靠参考图(refA 干净线稿最稳); 无 seed ⇒ 纯文字的每格人物会换脸。
COMIC_STYLES = {
    'q': '日系Q版动画风格, 线条干净, 色彩明亮',
    'anime': '日系动漫风格, 电影感构图, 柔和光影',
    'sketch': '黑白铅笔线稿风格, 手绘感, 干净线条',
    'watercolor': '水彩手绘风格, 柔和晕染, 纸张质感',
}


def _comic_prompt(story, panels, style, caption, char_lock):
    s = (style or 'q').strip().lower()
    style_zh = COMIC_STYLES.get(s) or COMIC_STYLES['q']
    # ⚠ 分格布局必须**逐档写死**: 1126 实测只写「六格」不写 3x2 会退化成四格。
    #    panels=2 别落进 2x2 分支(那会画出四格), 用 1x2 竖排/横排两格。
    # 1126晚 样张复盘(主人+GPT): 第三格旁白被画成画内"售罄"木牌、对白全挤格子底边
    #   ⇒ 布局行带死阅读顺序; 文字行写死"字只准出现在哪"。
    if panels <= 2:
        layout = ('两格漫画, 只有两格, 按 1x2 排列(一格在左一格在右), '
                  '两格之间用黑色粗边框分隔, 阅读顺序从左到右')
    elif panels <= 4:
        layout = ('四格漫画, 四格按 2x2 排列(两列两行), 每格之间用黑色粗边框分隔, '
                  '阅读顺序固定: 左上=第1格, 右上=第2格, 左下=第3格, 右下=第4格')
    elif panels <= 6:
        layout = ('六格漫画, 六格按 3x2 排列(三列两行), 每格之间用黑色粗边框分隔, '
                  '阅读顺序固定: 上排从左到右=第1~3格, 下排从左到右=第4~6格')
    else:
        layout = ('九格漫画, 九格按 3x3 排列(三列三行), 每格之间用黑色粗边框分隔, '
                  '阅读顺序固定: 从上排到下排, 每排从左到右')
    lines = ['把下面这段经历画成%s。' % layout,
             '每格画面四周留安全留白, 人物、道具和文字都不要顶到或压过格子的黑色边框; '
             '你自己决定每一格画什么、怎么安排节奏, 画成连贯的分镜故事。',
             # 1126晚 实测: 问答次序被模型自己重排(第1格先答、第2格才问) ⇒ 锁死:
             #   分镜节拍必须跟故事原文先后一致, 对话先问先画、后答后画, 不许调换、不许把
             #   问答合并进同一格导致提问消失。
             '分镜顺序必须跟故事发生的先后顺序完全一致: 故事里先发生的画在第一格, '
             '后发生的画在后面的格子里; 对话也是先说的在前一格、后说的在后一格'
             '(先问先画, 后答后画, 不许把问答调换次序, 也不许把提问和回答塞进同一格); '
             '宁可少画一格背景细节, 也不许打乱事件的先后顺序。',
             style_zh + '。']
    if caption == 'none':
        lines.append('画面里不要出现任何文字、旁白框或对白气泡, 只用画面讲故事。')
    elif caption == 'bubble':
        # 1126晚: 旧词"可以带"=模型可以一格都不画 ⇒ 每格强制至少一条; 写死气泡位置/
        #   朝向/字数/归属; story 只提炼不逐字(逐字=漏字、改写、文字跑到底边的根源)。
        lines.append('每一格都必须至少画一个中文对白气泡: 气泡在格子内部、靠近正在说话的'
                     '角色, 气泡尾巴指向说话者; 台词写在气泡里面(每条不超过14个字, 一格最多'
                     '两条); 按阅读顺序给每格配台词, 台词归属必须和画面里开口的人一致; '
                     '故事里角色说过的话提炼成短台词, 没说过的就按画面情境配一句符合角色口吻'
                     '的短话。除气泡内的台词外, 画面里不得出现任何文字(招牌/牌子/告示/衣服'
                     '印字都不行), 不要写旁白。')
    else:                                     # 'caption' = 旁白条(显式选择才走)
        lines.append('每一格的正下方、画框之外有一条白底中文旁白条, 按阅读顺序每格一条, '
                     '每条只写一句简短旁白(把故事按格拆短, 每条不超过20个字); 旁白只准写在'
                     '旁白条里, 每格画面内部不得出现任何文字(招牌/牌子/告示/衣服印字都不行), '
                     '不要画对白气泡。')
    if char_lock:
        lines.append('人物形象严格按参考图, 每一格都要保持同一套角色设计'
                     '(发型/发色/眼睛/耳朵/头饰/服装/配色全部一致), 不要换人。')
    lines.append('故事:' + story.strip())
    return ''.join(lines)


def tool_gen_comic(args):
    """一段经历(故事) → 四格/六格/九格漫画。

    参数: story(必填, 中文口语描述一段经历) / panels(4|6|9, 默认4) /
          style(q|anime|sketch|watercolor, 默认q) / caption(caption|bubble|none, 默认bubble) /
          reference(参考图文件名, 可省略) / size / model / count
    """
    story = (args.get('story') or args.get('subject') or '').strip()
    if len(story) < 8:
        return {'ok': False,
                'reason': 'story 太短: 用中文口语写一段经历(几句就行), '
                          '不用自己拆分镜, 模块会让后端自己拆'}
    # 拒单闸: 故事文本本身也要过(她可能讲一段不该画的东西)
    why = check_request(story, str(args.get('style') or ''), '')
    if why:
        _ledger({'tool': 'gen_comic', 'ok': False, 'reject': why})
        return {'ok': False, 'reason': why}

    try:
        panels = int(args.get('panels') or 4)
    except (TypeError, ValueError):
        panels = 4
    panels = max(2, min(9, panels))
    if panels not in (2, 4, 6, 9):
        # 3/5/7/8 格没验证过, 别让后端自由发挥成四格(1126: 六格不写清就退化成四格)
        panels = 4 if panels < 5 else (6 if panels < 8 else 9)

    ref_paths, err = _xhy_resolve_refs(args.get('reference') or args.get('ref'))
    if err:
        return {'ok': False, 'reason': err}

    # 1126: 漫画同样认角色 —— 故事里讲"她/我/大肥鱼"就自动挂参考图,
    # 否则每格都是陌生人(四格漫画最怕这个: 同一段故事四格四个人)。
    char_blk, auto_ref = _xhy_char_block(
        story + ' ' + str(args.get('character') or ''), '',
        args.get('character'))
    auto_ref_used = None
    if not ref_paths and auto_ref:
        auto_paths, aerr = _xhy_resolve_refs(auto_ref)
        if not aerr:
            ref_paths = auto_paths
            auto_ref_used = auto_ref

    # 1126晚 主人定: 四格默认带角色对白 ⇒ 默认 bubble(旧默认 caption 只会给底部旁白条)。
    caption = str(args.get('caption') or 'bubble').strip().lower()
    if caption not in ('caption', 'bubble', 'none'):
        caption = 'bubble'
    style = str(args.get('style') or 'q').strip().lower()
    if style not in COMIC_STYLES:
        style = 'q'
    size = str(args.get('size') or '').strip().lower() or _xhy_size_for(panels)
    if size not in ('1024x1024', '1024x1536', '1536x1024'):
        size = _xhy_size_for(panels)
    model = str(args.get('model') or '').strip() or None
    try:
        count = int(args.get('count') or 1)
    except (TypeError, ValueError):
        count = 1
    count = max(1, min(2, count))             # 漫画一张就够; 最多 2 版挑一张

    prompt = _comic_prompt(story, panels, style, caption, bool(ref_paths))
    # 云端单次调用 1500 字上限(实测长故事 + 六格仍在安全区, 这里只防滥用)
    if len(prompt) > 3000:
        return {'ok': False, 'reason': 'story 太长(%d 字): 压到 1500 字以内再试' % len(story)}

    bd = _batch_dir('fyc', 'comic_' + story[:8])
    outs, revs, err = _xhy_run_batch(prompt, size, ref_paths, bd,
                                     tag='fyc', count=count, model=model)
    if err and not outs:
        _ledger({'tool': 'gen_comic', 'ok': False, 'reject': err})
        return {'ok': False, 'reason': err}

    n_ok, fails = strip_gate(bd / 'raw', bd)
    images = [str(p) for p in sorted(bd.glob('fyc_*.png'))]
    payload = {'ok': n_ok > 0, 'tool': 'gen_comic', 'engine': 'xhy',
               'model': model or XHY_MODEL, 'panels': panels, 'style': style,
               'caption': caption, 'size': size, 'story_len': len(story),
               'images': images, 'batch_dir': str(bd),
               'refs': [p.name for p in ref_paths],
               'auto_ref': auto_ref_used,
               'char_locked': bool(char_blk) or bool(ref_paths),
               'revised_prompt': revs[0] if revs else '',
               'washed': n_ok, 'washed_fail': [f[0] for f in fails],
               'prompt_head': prompt[:400]}
    if FAKE:
        payload['fake'] = True
    if err:
        payload['note'] = err
    _publish_payload(payload)
    _ledger({'tool': 'gen_comic', 'ok': payload['ok'], 'panels': panels,
             'style': style, 'caption': caption, 'size': size,
             'story_len': len(story), 'batch_dir': str(bd),
             'refs': [p.name for p in ref_paths],
             'washed': n_ok, 'washed_fail': [f[0] for f in fails],
             'publish': payload.get('publish')})
    return payload


def _tool_gen_image_moss(subject, outfit, scene, count, seed, args):
    """engine=moss 分支: 拒单闸已在 tool_gen_image 过过 → NL 正向 → 8190 生命周期。"""
    # 契约 §五.3: TextGenerate 本契约不用 → 默认关; 显式 enhance=true 才走扩写(+85s)。
    enhance = str(args.get('enhance', 'false')).lower() in ('1', 'true', 'yes', 'on')
    pos, note, err = moss_compose(subject, outfit, scene)
    if err:
        return {'ok': False, 'reason': err}

    def _alloc():
        s = int(seed) if seed is not None else _next_seed(count)
        bd = _batch_dir('fym', subject)
        return [s + i for i in range(count)], bd

    if FAKE:
        seeds, batch_dir = _alloc()
        raw_dir = batch_dir / 'raw'
        for s in seeds:
            _fake_png(raw_dir / ('fym_%d_%06d.png' % (s, s)), subject + str(s))
        n_ok, fails = strip_gate(raw_dir, batch_dir)
        payload = {'ok': n_ok > 0, 'fake': True, 'engine': 'moss',
                   'images': [str(p) for p in sorted(batch_dir.glob('fym_*.png'))],
                   'batch_dir': str(batch_dir), 'washed': n_ok,
                   'washed_fail': [f[0] for f in fails]}
        if note:
            payload['note'] = note
        _publish_payload(payload)                  # 联调也走一遍回传, 不烧显卡就能验链路
        _ledger({'tool': 'gen_image', 'engine': 'moss', 'fake': True,
                 'ok': payload['ok'], 'washed': n_ok,
                 'subject': _led_txt(subject), 'outfit': _led_txt(outfit)})
        return payload

    ok_moss, why = ensure_moss()
    if not ok_moss:
        _ledger({'tool': 'gen_image', 'engine': 'moss', 'ok': False, 'reject': why})
        return {'ok': False, 'reason': why}
    gate = moss_vram_gate()
    if gate:
        _ledger({'tool': 'gen_image', 'engine': 'moss', 'ok': False, 'reject': gate})
        return {'ok': False, 'reason': gate}
    seeds, batch_dir = _alloc()
    payload = render_moss_batch(pos, MOSS_NEG, batch_dir, seeds, enhance=enhance)
    # 8190 跑完模型常驻 12.3G 不会自卸(契约 §二)。⚠ /queue 清空有滞后: 刚落盘就查
    # 常常还剩 running(E2E-2 实锤 12026MiB 残留) → 带重试收尾, 24s 内清空才 free。
    for _ in range(3):
        if moss_queue_count() == 0:
            moss_free()                            # 兜底卸模, 失败只记账不报错
            break
        time.sleep(8)
    if note:
        payload['note'] = note
    _publish_payload(payload)
    _ledger({'tool': 'gen_image', 'engine': 'moss', 'ok': payload.get('ok', False),
             'batch_dir': str(batch_dir), 'seeds': seeds, 'enhance': enhance,
             'subject': _led_txt(subject), 'outfit': _led_txt(outfit),
             'washed': payload.get('washed'), 'washed_fail': payload.get('washed_fail'),
             'publish': payload.get('publish')})
    return payload


def tool_gen_image_clean(args):
    """纯净 GPT 生图: 想画什么画什么, 绝不挂大肥鱼的外观锚/参考图。

    给鱼鱼的插件五参数通道用 —— 她转发不进 character/engine/reference,
    但工具名能选。插件只要调 gen_image_clean 就走这里; 也接受 subject 里写
    「纯净生图」由 gen_image 路由过来(两条路互相对照都测过)。
    """
    a = dict(args or {})
    a['engine'] = 'xhy'
    a['character'] = 'clean'
    payload = tool_gen_image(a)
    if payload.get('ok'):
        payload['tool'] = 'gen_image_clean'
    return payload


def tool_gen_image(args):
    gap = time.time() - _LAST_GEN_TS[0]
    if _LAST_GEN_TS[0] and gap < MIN_SEND_INTERVAL:
        return {'ok': False,
                'reason': 'QQ 发图节流: 距上一单 %.1fs(需≥%ds), 请稍候再试' % (gap, MIN_SEND_INTERVAL)}
    subject = args.get('subject') or ''
    outfit = args.get('outfit') or ''
    scene = args.get('scene') or ''
    try:
        count = int(args.get('count') or 1)
    except (TypeError, ValueError):
        count = 1
    count = max(1, min(MAX_COUNT, count))
    seed = args.get('seed')
    # 1126 主人令: **默认引擎 = xhy**(云端 GPT 图像, 鱼鱼最优先走这条, 频繁调用无妨)。
    #   sdxl/moss 保留为显式引擎(要 LoRA 角色稳定/要 seed 复现/要本地跑时才指定),
    #   老调用不传 engine 的行为由原来"走 sdxl"变为"走 xhy" —— 这是本日唯一的行为级翻转,
    #   记在 docs/生图模块_xhy接入_1126.md 第一节。
    engine = (args.get('engine') or DEFAULT_ENGINE).strip().lower()
    if engine not in ('sdxl', 'moss', 'xhy'):
        return {'ok': False, 'reason': "engine 只支持 'sdxl' / 'moss' / 'xhy'"}
    if not isinstance(subject, str) or len(subject.strip()) < 2:
        if engine == 'xhy':
            return {'ok': False, 'reason': 'subject 太短: engine=xhy 用**中文自然语言**写'
                                          '想画什么(例如 "蓝发小胖鱼女仆在海边咖啡馆端托盘"), '
                                          '不用 danbooru tag'}
        return {'ok': False, 'reason': 'subject 太短: 用英文 danbooru tag 描述画什么'
                                       '(角色+动作/构图), 例如 "silver hair girl in white '
                                       'dress reading a book, library"'}

    why = check_request(subject, outfit, scene)
    if why:
        _ledger({'tool': 'gen_image', 'ok': False, 'reject': why,
                 'engine': engine, 'subject': _led_txt(subject),
                 'outfit': _led_txt(outfit)})
        return {'ok': False, 'reason': why}

    if engine == 'xhy':
        return _tool_gen_image_xhy(subject, outfit, scene, count, seed, args)
    if engine == 'moss':
        return _tool_gen_image_moss(subject, outfit, scene, count, seed, args)

    pos, neg, err, preset_key = compose(subject, outfit, scene)
    if err:
        return {'ok': False, 'reason': err}
    _preset = CHARACTER_PRESETS.get(preset_key) if preset_key else None

    # seed 分配与批次目录建在**全闸通过之后**(1110 夜教训: 拒单调用白烧 seed 段
    # 且会留空目录; seed 段要和真实成图一一对应, 台账按 seed 审计)。
    def _alloc():
        s = int(seed) if seed is not None else _next_seed(count)
        bd = _batch_dir('fyi', subject)
        return [s + i for i in range(count)], bd

    if FAKE:
        seeds, batch_dir = _alloc()
        raw_dir = batch_dir / 'raw'
        for s in seeds:
            _fake_png(raw_dir / ('fyi_%d_%06d.png' % (s, s)), subject + str(s))
        n_ok, fails = strip_gate(raw_dir, batch_dir)
        images = [str(batch_dir / p.name) for p in sorted(batch_dir.glob('fyi_*.png'))]
        payload = {'ok': n_ok > 0, 'fake': True, 'images': images, 'batch_dir': str(batch_dir),
                   'pos_len': len(pos), 'washed': n_ok, 'washed_fail': [f[0] for f in fails]}
        _publish_payload(payload)                  # 联调也走一遍回传, 不烧显卡就能验链路
        _ledger({'tool': 'gen_image', 'engine': 'sdxl', 'fake': True,
                 'ok': payload['ok'], 'batch_dir': str(batch_dir), 'washed': n_ok,
                 'subject': _led_txt(subject), 'outfit': _led_txt(outfit),
                 'preset': preset_key})
        return payload

    # 显存驱动生命周期(用户 1110 指令):
    #   ComfyUI 在线 = 直接投(插队 —— 队列 FIFO, 有没有别的生图任务都照投);
    #   离线 = 由 ensure_comfy 把双闸(直播中/显存不足=在跑大游戏)全过一遍才拉起;
    #   本单出完且队列排空 = 自动卸载模型把显存还给游戏(队列还有别人就不卸)。
    was_online = comfy_probe()
    if not was_online:
        ok_comfy, why = ensure_comfy()
        if not ok_comfy:
            _ledger({'tool': 'gen_image', 'ok': False, 'reject': why,
                     'engine': 'sdxl', 'subject': _led_txt(subject),
                     'outfit': _led_txt(outfit), 'preset': preset_key})
            return {'ok': False, 'reason': why}
    seeds, batch_dir = _alloc()
    try:
        payload = render_batch(pos, neg, batch_dir, seeds, preset=_preset)
        q = comfy_queue_count()
        if q == 0:
            comfy_free()
        elif q is not None:
            payload['note'] = '队列仍有 %d 个任务, 本次不卸载模型' % q
    except NotImplementedError:
        return {'ok': False, 'reason': '真渲染通道 M4 接入; 当前联调请让 os 侧用 --fake 模式'}
    _publish_payload(payload)                      # 出完即回传(jpg)到服务器, 她那边才发得出去
    _ledger({'tool': 'gen_image', 'engine': 'sdxl', 'ok': payload.get('ok', False),
             'batch_dir': str(batch_dir), 'seeds': seeds,
             'subject': _led_txt(subject), 'outfit': _led_txt(outfit),
             'preset': preset_key,
             'washed': payload.get('washed'),
             'washed_fail': payload.get('washed_fail'),
             'publish': payload.get('publish')})
    return payload


def tool_gen_image_status(_args):
    today = datetime.now().strftime('%m%d')
    batches = []
    if OUT_BASE.exists():
        for d in sorted(OUT_BASE.iterdir()):
            if d.is_dir() and d.name.startswith(today):
                washed = len([p for p in d.iterdir() if p.suffix.lower() == '.png'])
                raw = len(list((d / 'raw').glob('*.png'))) if (d / 'raw').exists() else 0
                batches.append({'dir': d.name, 'washed': washed, 'raw': raw})
    free = vram_free_gb()
    xhy_key = _xhy_key()
    return {'ok': True, 'fake_mode': FAKE, 'comfy_online': comfy_probe(),
            'comfy_queue': comfy_queue_count(), 'live_now': is_live_now(),
            'moss_online': moss_probe(), 'moss_queue': moss_queue_count(),
            'vram_free_gb': round(free, 1) if free is not None else None,
            'vram_min_gb': VRAM_MIN_GB,
            'xhy': {'key_configured': bool(xhy_key), 'key_len': len(xhy_key),
                    'base': XHY_URL, 'model': XHY_MODEL,
                    'ref_dir': str(XHY_REF_DIR),
                    'refs': _xhy_list_refs(),
                    'note': 'xhy = 云端中继, 不占本机显存, 吃中文自然语言; '
                            'reference 只能用 refs 里的文件名'},
            'style': STYLE_ENUM[0], 'today_batches': batches,
            'out_base': str(OUT_BASE),
            'note': '图已全部过洗图硬闸(无内嵌提示词), 可直接外传'}


TOOLS = [
    {'name': 'gen_image',
     'description': '画图(非 R18)。**engine 默认 "xhy" = 云端 GPT 图像(1126 起)**: '
                    'subject 用中文自然语言直接写想画什么, 不能用 danbooru tag; '
                    '25~60s 一张, 不占本机显存, 可频繁调用; 支持 reference 参考图(根图)与 '
                    'gen_comic 漫画。画大肥鱼/鱼娘时自动挂参考图 + 中文外观锚, 不用自己写外观。'
                    '⚠ 1126 主人纠错: 她**不胖**, 三形态按参考图走 —— '
                    'character 填 q(Q版二头身,refA) / paopao(泡泡,refB) / '
                    'littlemaid(小女仆四头身,refC); 不填默认 q。'
                    'subject 里带「泡泡」「小女仆」也能自动路由到对应形态。'
                    '想画任何别的东西(不被角色绑架)用 gen_image_clean 工具, '
                    '或在 subject 开头写「纯净生图」。'
                    '红线: R18 词与真人声优/偶像名字一律拒单。'
                    'engine "sdxl" = coco 画风基线(LoRA 角色最稳/seed 可复现/更慢更吃显存): '
                    '画角色立绘/普通插画/大肥鱼(DS娘), '
                    '参数用英文 danbooru tag; subject 必填(角色+动作/构图), outfit/scene 可选; '
                    '画大肥鱼时 subject 必须带 "whale maid"(丢了路由不到她的 LoRA), '
                    '要 Q 版写 "chibi"(官方 2~2.5 头身贴纸比例), 要女仆原版写 "maid version", '
                    '都不写默认 Q 版; Q 版要白底贴纸档在 scene 给 "white background, simple background, sticker"。'
                    '要多服装大女仆版写 "dsc"(换装词给 outfit: 礼服 elegant navy evening gown / '
                    '卫衣 oversized white hoodie / 睡衣 loose pastel pajama set 都会跟; '
                    '不要给 chibi 词)。'
                    '画洛茜(终末地)subject 写 "洛茜" 或 "rossi" 即自动挂她的角色模版'
                    '(红斗篷白裙等服装给 outfit, 动作句两手各写落点)。'
                    '动作句别写 托腮/双手背后/双手夹膝间/捏心形(交付方 24 手势探针必糊, '
                    '托腮会画成手拿到嘴边); 可靠手势=手掌张开/比V/叉腰/手搭膝。'
                    'engine "moss" = MOSS-Image 文字引擎: 适合带文字的海报/菜单/招牌/贺卡'
                    '(图里的字会逐字画对)与精确排版; 不适合手部特写、超过约150字的整页文字。'
                    'moss 时 subject 直接写英文自然语言或 tag(服务端拼 NL, 不用学新语法), '
                    '要显示的文字放进引号逐字写(单页引号正文>150字拒单); '
                    '不带角色 LoRA(大肥鱼预设只对 sdxl 生效); '
                    'enhance 默认关(本契约不用扩写), 显式 true 才扩写并多花约 85 秒。'
                    '返回 JSON: ok/reason/images(洗净版绝对路径, 可直接发图)/batch_dir。',
     'inputSchema': {'type': 'object', 'properties': {
         'subject': {'type': 'string', 'description': '画什么(英文; sdxl 用 danbooru tag, moss 用自然语言/tag)'},
         'outfit': {'type': 'string', 'description': '服装描述(英文, 可省略)'},
         'scene': {'type': 'string', 'description': '场景/光线(英文, 可省略)'},
         'engine': {'type': 'string', 'enum': ['sdxl', 'moss', 'xhy'],
                    'description': '出图引擎, 默认 sdxl。带逐字文字的海报/菜单/招牌用 moss; '
                                   '**xhy = 云端中继, 吃中文自然语言**(subject/outfit/scene '
                                   '可写中文, 不用 tag), 支持 reference 参考图, 不占本机显存, '
                                   '一张约 25~48s; 画漫画用 gen_comic'},
         'enhance': {'type': 'boolean',
                     'description': '仅 engine=moss 有效: TE 扩写提示词(约 +85s); 默认关, '
                                    '短词/构图随机时建议显式开'},
         'reference': {'type': 'array', 'items': {'type': 'string'},
                       'description': '仅 engine=xhy 有效: 参考图(根图)文件名, 只接受'
                                      '"肥鱼角色参考"目录里的文件(用 gen_image_status 查有哪些); '
                                      '给了就走真图生图(/images/edits)'},
         'size': {'type': 'string', 'enum': ['1024x1024', '1024x1536', '1536x1024'],
                  'description': '仅 engine=xhy 有效: 出图尺寸, 默认 1024x1024'},
         'model': {'type': 'string',
                   'description': '仅 engine=xhy 有效: 模型名, 默认 gpt-image-2.6-sunburst'},
         'count': {'type': 'integer', 'description': '出几张 1~4。默认 1：每调一次出一张、发一张、再调下一次（2026-11-14 主人拍板：逐张反馈，多张别一次 count=N 憋 4 分钟）'},
         'seed': {'type': 'integer', 'description': '种子(复现用, 可省略; engine=xhy 不支持种子, 传了也无效)'},
         'character': {'type': 'string', 'enum': ['q', 'paopao', 'littlemaid', 'clean'],
                       'description': '1126 三形态: q=Q版二头身(refA)/paopao=泡泡(refB)/'
                                      'littlemaid=小女仆四头身(refC); clean=不挂任何角色和参考图'
                                      '(等同调 gen_image_clean)。不填时按 subject 关键词认, '
                                      '认不出默认 q。只有 engine=xhy 有效'},
     }, 'required': ['subject']}},
    {'name': 'gen_image_clean',
     'description': '纯净 GPT 生图: 想画什么画什么 —— 完全不挂大肥鱼的外观锚和参考图。'
                    '给鱼鱼的插件五参数通道用(只需 subject/outfit/scene/count/seed, '
                    '工具名本身就是开关); 画风景/别的角色/任何不被大肥鱼绑架的图都走这条。'
                    '非 R18 与真人红线照旧。返回 JSON: ok/reason/images(洗净版绝对路径)/prompt。',
     'inputSchema': {'type': 'object', 'properties': {
         'subject': {'type': 'string', 'description': '画什么(中文自然语言, 越具体越好)'},
         'outfit': {'type': 'string', 'description': '穿着(可选)'},
         'scene': {'type': 'string', 'description': '场景/光线(可选)'},
         'size': {'type': 'string', 'enum': ['1024x1024', '1024x1536', '1536x1024'],
                  'description': '出图尺寸, 默认 1024x1024'},
         'count': {'type': 'integer', 'description': '出几张 1~4, 默认 1'},
     }, 'required': ['subject']}},
    {'name': 'gen_comic',
     'description': '把一段经历/故事画成多格漫画(四格/六格/九格)。**不用自己拆分镜**: '
                    '只把经历用中文口语写进 story, 后端会自己决定每格画什么、怎么安排节奏。'
                    '1126 实测: 不给分镜也拆得出四格; 六格必须显式 panels=6 否则会退化成四格。'
                    '默认 caption=bubble: 每格强制至少一条对白气泡(靠近说话者, 台词在泡内)。'
                    '角色一致性: 传 reference(参考图文件名)最稳, 不传则纯文字描述(每次人物会换脸)。'
                    '红线同 gen_image: R18 与真人一律拒单。'
                    '返回 JSON: ok/reason/images(洗净版绝对路径)/batch_dir/panels/revised_prompt。',
     'inputSchema': {'type': 'object', 'properties': {
         'story': {'type': 'string',
                   'description': '一段经历/故事, 中文口语, 几句就行。别自己写分镜, '
                                  '也别写"第1格…第2格…"—— 让后端自己拆'},
         'panels': {'type': 'integer', 'enum': [2, 4, 6, 9],
                    'description': '几格: 2/4/6/9, 默认 4。四格=2x2; 六格=3x2(横版); 九格=3x3'},
         'style': {'type': 'string', 'enum': ['q', 'anime', 'sketch', 'watercolor'],
                   'description': '画风: q=日系Q版(默认) / anime=日系动漫 / sketch=黑白线稿 / '
                                  'watercolor=水彩'},
         'caption': {'type': 'string', 'enum': ['caption', 'bubble', 'none'],
                     'description': '文字: bubble=每格强制至少一条对白气泡, 靠近说话角色、'
                                    '台词在泡内(默认, 画"她在说话"的经历用这个) / '
                                    'caption=每格正下方画框外的中文旁白条(画面内部禁文字) / '
                                    'none=完全不要文字。'},
         'reference': {'type': 'array', 'items': {'type': 'string'},
                       'description': '参考图(根图)文件名, 只接受"肥鱼角色参考"目录里的文件; '
                                      '给了则每格都用同一套角色设计'},
         'size': {'type': 'string', 'enum': ['1024x1024', '1024x1536', '1536x1024'],
                  'description': '出图尺寸, 默认按 panels 自动选(4格=1024x1024, 6/9格=1536x1024)'},
         'model': {'type': 'string', 'description': '模型名, 默认 gpt-image-2.6-sunburst'},
         'count': {'type': 'integer', 'description': '出几个版本 1~2, 默认 1'},
     }, 'required': ['story']}},
    {'name': 'gen_image_status',
     'description': '查询生图模块状态: ComfyUI 在线与否/是否直播互锁/今日批次与张数/当前风格档。'
                    '出图前想确认"画到哪了"或"能不能画"时调用。',
     'inputSchema': {'type': 'object', 'properties': {}, 'required': []}},
]


def dispatch(name, args):
    if name == 'gen_image_clean':
        payload = tool_gen_image_clean(args or {})
        if payload.get('ok'):
            _LAST_GEN_TS[0] = time.time()
        return payload
    if name == 'gen_image':
        payload = tool_gen_image(args or {})
        if payload.get('ok'):
            _LAST_GEN_TS[0] = time.time()
        return payload
    if name == 'gen_comic':
        payload = tool_gen_comic(args or {})
        if payload.get('ok'):
            _LAST_GEN_TS[0] = time.time()
        return payload
    if name == 'gen_image_status':
        return tool_gen_image_status(args or {})
    return {'ok': False, 'reason': '未知工具 %s' % name}


# ══ MCP streamable-HTTP 骨架(照 BWF 18081 协议) ═══════════════
SESSIONS = {}


class McpHandler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def log_message(self, fmt, *a):                # 静默, 日志走 ledger
        pass

    def do_GET(self):
        self.send_error(405, 'use POST /mcp')

    def do_POST(self):
        if self.path.rstrip('/') != '/mcp':
            self.send_error(404)
            return
        try:
            length = int(self.headers.get('Content-Length') or 0)
            req = json.loads(self.rfile.read(length).decode('utf-8'))
        except Exception:
            self.send_error(400)
            return
        method = req.get('method')
        rid = req.get('id')
        sid = self.headers.get('mcp-session-id')
        if method == 'initialize':
            sid = uuid.uuid4().hex
            SESSIONS[sid] = True
            # 1111: os 侧每次 callTool 都重新 initialize(每单一个新 session), 这个 dict 不设上限
            # 就是无界增长。session 不参与鉴权(仅作握手凭据), 保留最近 4096 个足够。
            while len(SESSIONS) > 4096:
                SESSIONS.pop(next(iter(SESSIONS)), None)
            result = {'protocolVersion': '2025-03-26', 'capabilities': {'tools': {}},
                      'serverInfo': {'name': 'feiyu-image-mcp', 'version': '0.3.1'}}
        elif method == 'notifications/initialized':
            self._send(202, b'')                   # 无响应体
            return
        elif method == 'tools/list':
            result = {'tools': TOOLS}
        elif method == 'tools/call':
            params = req.get('params') or {}
            name = params.get('name')
            try:
                payload = dispatch(name, params.get('arguments') or {})
                text = json.dumps(payload, ensure_ascii=False)
                result = {'content': [{'type': 'text', 'text': text}], 'isError': False}
            except Exception as e:                 # noqa
                result = {'content': [{'type': 'text', 'text': '内部错误: %s' % e}],
                          'isError': True}
        elif rid is not None:
            result = None
            self._json({'jsonrpc': '2.0', 'id': rid,
                        'error': {'code': -32601, 'message': 'method not found: %s' % method}},
                       sid)
            return
        else:
            return
        self._json({'jsonrpc': '2.0', 'id': rid, 'result': result}, sid)

    def _json(self, obj, sid):
        acc = self.headers.get('Accept') or ''
        body = json.dumps(obj, ensure_ascii=False).encode('utf-8')
        if 'text/event-stream' in acc:
            payload = (b'event: message\ndata: ' + body + b'\n\n')
            ctype = 'text/event-stream'
        else:
            payload = body
            ctype = 'application/json'
        try:
            self.send_response(200)
            self.send_header('Content-Type', ctype)
            self.send_header('Content-Length', str(len(payload)))
            if sid:
                self.send_header('mcp-session-id', sid)
            self.end_headers()
            self.wfile.write(payload)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _send(self, code, payload):
        try:
            self.send_response(code)
            self.send_header('Content-Length', str(len(payload)))
            self.end_headers()
            if payload:
                self.wfile.write(payload)
        except (BrokenPipeError, ConnectionResetError):
            pass


_LOCK = HERE / 'feiyu_image_mcp.lock'


def main(argv=None):
    """单实例判重 = 端口绑定本身(WinError 10048 即已有实例)。

    ⚠ 不要用 os.kill(pid, 0) 做 Windows 探活 —— 它在 Windows 语义是
    TerminateProcess(撞 PID 会误杀真进程), 1110 夜实测踩坑。
    锁文件只写当前 PID 供看门狗读, 不参与判重。
    """
    global FAKE
    argv = sys.argv[1:] if argv is None else argv
    FAKE = '--fake' in argv
    LOG.mkdir(exist_ok=True)
    OUT_BASE.mkdir(parents=True, exist_ok=True)
    try:
        srv = ThreadingHTTPServer(('127.0.0.1', PORT), McpHandler)
    except OSError as e:
        print('18082 绑定失败(已有实例在跑?): %s' % e, flush=True)
        return 1
    _LOCK.write_text(str(os.getpid()), encoding='utf-8')
    print('feiyu-image-mcp %s 监听 127.0.0.1:%d (pid=%d)'
          % ('联调' if FAKE else '正式', PORT, os.getpid()), flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        _LOCK.unlink(missing_ok=True)
    return 0


if __name__ == '__main__':
    sys.exit(main())
