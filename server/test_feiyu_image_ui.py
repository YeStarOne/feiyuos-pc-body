"""feiyu 生图台(18084)的入参台账单测。

1128 起因: 141418296「大肥鱼少女爬山」是主人手填界面下的单，但界面当时不落请求体 →
`character='littlemaid'` 只能靠 prompt_len=56 反推才定案。现在每单先落
`server/_ui_18084_req.log`（一行一条 JSON，只记入参，结果仍归 ledger）。

这里只钉两件事：
  ① 入参**逐字**落盘（尤其 character —— 就是它查不到才出事）；
  ② 写日志失败绝不影响出图（吞 OSError，和 _log 同纪律）。

跑法: cd server && python -I test_feiyu_image_ui.py
"""
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))          # python -I 不把脚本目录塞进 sys.path(同 mcp 套件)

import feiyu_image_ui as U  # noqa


class TUiReqLog(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix='uireq_'))
        self._old = U.REQ_LOG
        U.REQ_LOG = self.tmp / 'req.log'

    def tearDown(self):
        U.REQ_LOG = self._old
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _rows(self):
        return [json.loads(l) for l in U.REQ_LOG.read_text(encoding='utf-8').splitlines()
                if l.strip()]

    def test_req_log_keeps_character_verbatim(self):
        """141418296 原样式: 手填 subject 7 字 + character=littlemaid + outfit/scene 空。"""
        U._req_log('gen_image', {'subject': '大肥鱼少女爬山', 'engine': 'xhy',
                                 'size': '1024x1024', 'count': 1,
                                 'character': 'littlemaid'})
        rows = self._rows()
        self.assertEqual(len(rows), 1)
        d = rows[0]
        self.assertEqual(d['character'], 'littlemaid')     # 逐字, 不许归一化
        self.assertEqual(d['subject'], '大肥鱼少女爬山')
        self.assertEqual(d['tool'], 'gen_image')
        self.assertIn('ts', d)
        # 空字段省略: 没填 outfit/scene 就不该出现空串(否则会误读成"填了但为空")
        self.assertNotIn('outfit', d)
        self.assertNotIn('scene', d)

    def test_req_log_covers_comic_and_reference(self):
        U._req_log('gen_comic', {'story': '今天钓鱼', 'panels': 4, 'caption': 'bubble',
                                'character': 'q'})
        U._req_log('gen_image', {'subject': '站在银杏树下', 'reference': ['a.png', 'b.png']})
        rows = self._rows()
        self.assertEqual(rows[0]['tool'], 'gen_comic')
        self.assertEqual(rows[0]['character'], 'q')
        self.assertEqual(rows[1]['reference'], ['a.png', 'b.png'])

    def test_req_log_never_raises(self):
        """目录不存在/只读 → 静默返回; 日志坏了绝不能把出图也搞挂。"""
        U.REQ_LOG = self.tmp / 'no_such_dir' / 'deep' / 'req.log'
        U._req_log('gen_image', {'subject': 'x'})          # 不抛异常即通过
        self.assertFalse(U.REQ_LOG.exists())


if __name__ == '__main__':
    unittest.main(verbosity=2)
