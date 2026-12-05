# -*- coding: utf-8 -*-
"""
yqfocr.py —— 从 .yqf 位图中自动识别文字内容 / 字体 / 字号 / 字距
================================================================
原理: .yqf 只存最终点阵(无矢量元数据),字体名/文字内容等信息在
导出时已丢失。本模块把内容位图分割成字符,与内置模板库
(yqf_templ.npz: GB2312 全字库 + ASCII + 常用符号 × 5 种中文黑体)
做形状比对(Jaccard 距离),取得分最高的字符与字体。

  · 方向: 依次尝试 4 个旋转,取整体匹配分最好的方向
  · 分行: 行投影空隙;分字符: 列投影空隙(合并 <3dot 的笔画缝)
  · 字号: 模板库记录了每个字符"墨迹高/em"比例,由位图字高反推 em,
          再换算 mm / 磅
  · 字距: 相邻字符框之间的空隙(mm);含空格检测(间隙 > 1.8×中位数)

匹配结果是"最像什么",不是原始数据——条幅上如果是软件里没有的
艺术字/图片,识别会标注低置信度(?)。

提速说明（本版）:
  · 定向(阶段 A)改用 16×16 粗模板 + "只取最小距离、不排序"的批量比对,
    并在 1/4 分辨率(stride 采样)上先判向,速度约为原 32×32 全量比对
    的一半以上,判向结果与原版一致。
  · 新增 orient(bits) 快速判向接口,供查看器"先出方向、立即自动适应、
    再补全文识别"使用;recognize 接受已算好的 rot,避免重复判向。
"""
import os
import struct
import numpy as np

N = 32
DOT_MM = 1.0 / 8.0                 # 8 dot/mm
PT_MM = 25.4 / 72.0                # 1 pt = 0.3528 mm


def _res(bw, n=N):
    from PIL import Image
    im = Image.fromarray((bw * 255).astype(np.uint8)).resize((n, n), Image.BOX)
    return (np.asarray(im) > 127)


def _res16(bw):
    """缩到 16×16 布尔图（粗模板专用，速度约为 32×32 的 4 倍）"""
    from PIL import Image
    im = Image.fromarray((bw * 255).astype(np.uint8)).resize((16, 16), Image.BOX)
    return (np.asarray(im) > 127)


class Recognizer(object):
    def __init__(self, npz_path=None):
        if npz_path is None:
            base = getattr(sys_mod(), '_MEIPASS', None)
            cands = []
            if base:
                cands.append(os.path.join(base, 'yqf_templ.npz'))
            here = os.path.dirname(os.path.abspath(__file__))
            cands.append(os.path.join(here, 'yqf_templ.npz'))
            for c in cands:
                if os.path.exists(c):
                    npz_path = c
                    break
        if not npz_path or not os.path.exists(npz_path):
            raise IOError('找不到模板库 yqf_templ.npz')
        z = np.load(npz_path, allow_pickle=True)
        self.n = int(z['n'])
        bits = z['bits']                       # [n, packed] uint8
        nb = (self.n * self.n + 7) // 8
        # 位打包 + popcount 匹配（numpy≥2.0 的 bitwise_count，比布尔矩阵快数倍）
        self.Tp = np.ascontiguousarray(bits[:, :nb]).view(np.uint64)
        self.Tones = np.bitwise_count(self.Tp).sum(axis=1).astype(np.int32)
        # 16×16 粗模板（定向专用）：把 32×32 每 2×2 块“任一墨”合并成 16×16 再打包。
        # 定向只比大小、不排序，用粗模板能省约一半时间，且不降低判向准确度。
        try:
            T32 = np.unpackbits(bits[:, :nb], axis=1)[:, :self.n * self.n]
            T32 = T32.reshape(T32.shape[0], self.n, self.n)
            T16 = np.zeros((T32.shape[0], 16, 16), dtype=np.uint8)
            for i in range(16):
                blk = T32[:, i * 2:i * 2 + 2]
                for j in range(16):
                    T16[:, i, j] = blk[:, :, j * 2:j * 2 + 2].any(axis=(1, 2))
            self.Tp16 = np.ascontiguousarray(
                np.packbits(T16.reshape(T16.shape[0], -1), axis=1)).view(np.uint64)
            self.Tones16 = np.bitwise_count(self.Tp16).sum(axis=1).astype(np.int32)
            del T32, T16
        except Exception:
            self.Tp16 = None
            self.Tones16 = None
        self.codes = z['codes']
        self.fonts = z['fonts']
        self.inkh = z['inkh']
        self.font_names = [str(s) for s in z['font_names']]
        self.font_paths = [str(s) for s in z['font_paths']]
        self._charcache = {int(c): chr(c) for c in np.unique(self.codes)}

    # --------------------------------------------------------------
    def _match(self, bw):
        """返回 [(dist, idx), ...] 前 3（Jaccard 距离，位打包加速）"""
        v = np.packbits(_res(bw, self.n).reshape(-1)).view(np.uint64)
        inter = np.bitwise_count(self.Tp & v).sum(axis=1)
        ones_v = int(np.bitwise_count(v).sum())
        union = self.Tones + ones_v - inter
        d = 1.0 - inter / np.maximum(union, 1)
        idx = np.argsort(d, kind='stable')[:3]
        return [(float(d[i]), int(i)) for i in idx]

    # --------------------------------------------------------------
    def _match_many(self, bws):
        """批量匹配：一次广播比对多个字符，返回每字符 [(dist, idx) 前3]"""
        if not bws:
            return []
        Vs = np.stack([np.packbits(_res(bw, self.n).reshape(-1)).view(np.uint64)
                       for bw in bws])                                  # [k,16]
        out = []
        # 分块，限制单次内存
        for s in range(0, len(Vs), 8):
            V = Vs[s:s + 8]                                             # [k,16]
            inter = np.bitwise_count(self.Tp[None, :, :] & V[:, None, :]).sum(axis=2)
            ones_v = np.bitwise_count(V).sum(axis=1)[:, None]
            union = self.Tones[None, :] + ones_v - inter
            d = 1.0 - inter / np.maximum(union, 1)                      # [k, n]
            for row in d:
                idx = np.argsort(row, kind='stable')[:3]
                out.append([(float(row[i]), int(i)) for i in idx])
        return out

    # --------------------------------------------------------------
    def _match_min16(self, bws):
        """只取每个字符对全部粗模板的最小 Jaccard 距离（不排序），用于定向。
        相比 _match_many 省掉 3.4 万模板的 argsort，是判向提速的关键。"""
        if not bws or self.Tp16 is None:
            return []
        Vs = np.stack([np.packbits(_res16(bw).reshape(-1)).view(np.uint64)
                       for bw in bws])
        out = []
        for s in range(0, len(Vs), 8):
            V = Vs[s:s + 8]
            inter = np.bitwise_count(self.Tp16[None, :, :] & V[:, None, :]).sum(axis=2)
            ones_v = np.bitwise_count(V).sum(axis=1)[:, None]
            union = self.Tones16[None, :] + ones_v - inter
            d = 1.0 - inter / np.maximum(union, 1)
            out.extend(float(x) for x in d.min(axis=1))
        return out

    # --------------------------------------------------------------
    def _orient_at_scale(self, work):
        """在一个降采样图上做 4 方向判向，返回 (rot, 段数) 或 (None, 0)。
        只取少量方正字符段，用 16×16 粗模板批量比对，选整体中位距离最小的方向。"""
        if self.Tp16 is None:
            return None, 0
        best = None
        best_n = 0
        for r in (90, 0, 270, 180):
            rb = rot_bitmap(work, r)
            lines = self.segment_lines(rb)
            segs = []
            for (ly0, ly1) in lines[:3]:           # 每行取几个、跨行均衡
                cnt = 0
                for (a, b, c, d) in self.segment_chars(rb, ly0, ly1):
                    if self._ok_seg(a, b, c, d):
                        segs.append(rb[c:d, a:b])
                        cnt += 1
                        if cnt >= 4:
                            break
                if len(segs) >= 12:
                    break
            if not segs:
                continue
            dists = self._match_min16(segs)
            score = float(np.median(dists))
            if best is None or score < best[0]:
                best = (score, r)
                best_n = len(segs)
            if score < 0.22:
                break
        return (best[1] if best else None), best_n

    # --------------------------------------------------------------
    def orient(self, bits):
        """快速判向：从内容位图得到阅读方向 rot（90/0/270/180）。
        先在 1/4 分辨率（stride 采样，保留笔画结构）上判向，段不足时退回 1/2。"""
        for scale in (4, 2):
            if scale > 1:
                work = bits[::scale, ::scale]
            else:
                work = bits
            rot, _n = self._orient_at_scale(work)
            if rot is not None:
                return rot
        return None

    # --------------------------------------------------------------
    @staticmethod
    def _ok_seg(a, b, c, d, ratio=3.2):
        """剔除细长条段（躺倒文字被切片产生的横条/竖条，会完美匹配'一'等
        简单模板从而污染方向判定）"""
        w, h = b - a, d - c
        if w < 8 or h < 8:
            return False
        return max(w, h) / max(1, min(w, h)) <= ratio

    # --------------------------------------------------------------
    def segment_lines(self, bits):
        rs = bits.sum(axis=1)
        nz = np.nonzero(rs)[0]
        if not len(nz):
            return []
        br = np.nonzero(np.diff(nz) > 1)[0]
        starts = np.concatenate(([nz[0]], nz[br + 1]))
        ends = np.concatenate((nz[br], [nz[-1]]))
        return [(int(s), int(e) + 1) for s, e in zip(starts, ends)
                if e + 1 - s >= 8]

    def segment_chars(self, bits, y0, y1, min_gap=3, min_size=8):
        sub = bits[y0:y1]
        cs = sub.sum(axis=0)
        nz = np.nonzero(cs)[0]
        if not len(nz):
            return []
        br = np.nonzero(np.diff(nz) > min_gap)[0]
        starts = list(np.concatenate(([nz[0]], nz[br + 1])))
        ends = list(np.concatenate((nz[br], [nz[-1]])))
        out = []
        for a, b in zip(starts, ends):
            if b + 1 - a < min_size:
                continue
            s2 = sub[:, a:b + 1]
            rs = np.nonzero(s2.sum(axis=1))[0]
            if len(rs):
                out.append((int(a), int(b) + 1, y0 + int(rs[0]), y0 + int(rs[-1]) + 1))
        return out

    # --------------------------------------------------------------
    def recognize(self, bits, rot=None, dpi=8.0):
        """bits: 原始文件方向位图(1=墨)。内部两阶段：
        A. 定向——用 16×16 粗模板快速判向（若 rot 已算好则直接跳过）；
        B. 内容——仅在选定方向上完整匹配所有字符。
        大图统一半分辨率处理（匹配本身缩到 32×32，细节足够），
        输出坐标按 sc 还原到全分辨率。"""
        sc = 2 if max(bits.shape) > 4000 else 1
        work = bits[::sc, ::sc] if sc > 1 else bits

        # ---- 阶段 A：定向（快路径，rot 可复用） ----
        if rot is None:
            rot = self.orient(bits)
        if rot is None:
            return None

        # ---- 阶段 B：选定方向完整识别 ----
        rb = rot_bitmap(work, rot)
        lines = self.segment_lines(rb)
        recog = []
        dists = []
        for (ly0, ly1) in lines:
            boxes = [s for s in self.segment_chars(rb, ly0, ly1)
                     if self._ok_seg(s[0], s[1], s[2], s[3], ratio=6.0)]
            ms = self._match_many([rb[c:d, a:b] for (a, b, c, d) in boxes])
            row = [(a, b, c, d, m) for (a, b, c, d), m in zip(boxes, ms)]
            recog.append(row)
            dists.extend(m[0][0] for m in ms)
        if not dists:
            return None
        score = float(np.median(dists))
        out_lines = []
        all_gaps = []
        for li, row in enumerate(recog):
            chars = []
            for ci, (a, b, c, d, m) in enumerate(row):
                dv, ti = m[0]
                tch = self._charcache.get(self.codes[ti], '?')
                tfont = self.font_names[int(self.fonts[ti])]
                em_dot = None
                if dv < 0.45:
                    r = float(self.inkh[ti])
                    if r > 0.05:
                        em_dot = (d - c) * sc / r
                chars.append({
                    'ch': tch, 'dist': dv, 'font': tfont,
                    'x0': a * sc, 'x1': b * sc, 'y0': c * sc, 'y1': d * sc,
                    'w_mm': (b - a) * sc * DOT_MM,
                    'h_mm': (d - c) * sc * DOT_MM,
                    'em_dot': em_dot,
                    'alt': [(self._charcache.get(self.codes[j], '?'), float(dj))
                            for dj, j in m[1:]],
                })
                if ci > 0:
                    all_gaps.append((a - row[ci - 1][1]) * sc)
            text = ''.join(c['ch'] for c in chars)
            out_lines.append({'chars': chars, 'text': text,
                              'y0': lines[li][0] * sc, 'y1': lines[li][1] * sc})
        # 空格:间隙显著大于中位数
        med = float(np.median(all_gaps)) if all_gaps else 0
        for ln in out_lines:
            tx = ''
            for i, c in enumerate(ln['chars']):
                if i > 0:
                    gap = c['x0'] - ln['chars'][i - 1]['x1']
                    if med > 0 and gap > med * 1.8 and gap * DOT_MM > 8:
                        tx += ' '
                tx += c['ch']
            ln['text'] = tx
        fonts = [c['font'] for ln in out_lines for c in ln['chars']
                 if c['dist'] < 0.35]
        font_guess, font_score = None, None
        if fonts:
            cnt = {}
            for f in fonts:
                cnt[f] = cnt.get(f, 0) + 1
            font_guess = max(cnt, key=cnt.get)
            ds = [c['dist'] for ln in out_lines for c in ln['chars']
                  if c['font'] == font_guess]
            font_score = float(np.mean(ds))
        ems = [c['em_dot'] for ln in out_lines for c in ln['chars']
               if c['em_dot']]
        em_med = float(np.median(ems)) if ems else None
        return {
            'rot': rot, 'score': score, 'lines': out_lines,
            'font_guess': font_guess, 'font_score': font_score,
            'em_dot': em_med,
            'gap_med_mm': med * DOT_MM if all_gaps else None,
            'gaps_mm': [g * DOT_MM for g in all_gaps],
        }


def rot_bitmap(bits, rot):
    """逆时针旋转 rot 度(与查看器旋转选项一致)，numpy 实现"""
    if rot == 0:
        return bits
    if rot == 90:
        return np.ascontiguousarray(np.rot90(bits, k=1))
    if rot == 180:
        return bits[::-1, ::-1]
    if rot == 270:
        return np.ascontiguousarray(np.rot90(bits, k=3))
    raise ValueError('rot must be 0/90/180/270')


def content_bitmap(doc, pad=4):
    """从 Doc 提取内容区位图(文件方向)"""
    b = doc.bbox
    if not b:
        return None
    x0, y0, x1, y1 = b
    x0 = max(0, x0 - pad); y0 = max(0, y0 - pad)
    x1 = min(doc.width_bits, x1 + pad); y1 = min(doc.row_count, y1 + pad)
    H, W = y1 - y0, x1 - x0
    bits = np.zeros((H, W), dtype=np.uint8)
    row = 0
    for r in doc.records:
        if r.cmd:
            row += r.skip
            continue
        if y0 <= row < y1 and r.ink:
            ink = r.ink
            for i in range(0, len(ink), 2):
                a = max(0, ink[i] - x0)
                c = min(W, ink[i] + ink[i + 1] - x0)
                if c > a:
                    bits[row - y0, a:c] = 1
        row += 1
    return bits, (x0, y0)


def sys_mod():
    import sys
    return sys


def format_report(res, dpi=8.0):
    """结果 → 信息面板紧凑行 [(key, value, tag)]"""
    if not res:
        return []
    rows = []
    lines = res['lines']
    rot = res['rot']
    vert = len(lines) > 1 and all(len(ln['chars']) == 1 for ln in lines)
    layout = '竖条幅' if rot in (0, 180) else '横条幅'
    if vert:
        txt = ''.join(ln['text'] for ln in lines)
        arrange = '竖排 %d 字' % len(lines)
    else:
        txt = ' / '.join(ln['text'] for ln in lines)
        arrange = ('%d 行' % len(lines)) if len(lines) > 1 else '单行'
    rows.append(('版式', '%s · %s' % (layout, arrange), 'v'))
    rows.append(('内容', txt if len(txt) <= 28 else txt[:28] + '…', 'h'))
    if res['font_guess']:
        sim = max(0.0, 1.0 - (res['font_score'] or 1.0))
        rows.append(('字体', '%s（相似 %d%%）'
                     % (res['font_guess'], int(sim * 100)), 'v'))
    if res['em_dot']:
        em_mm = res['em_dot'] * DOT_MM
        rows.append(('字号', '≈%.0f mm（%.0f pt）'
                     % (em_mm, em_mm / PT_MM), 'v'))
    if res['gap_med_mm'] is not None:
        rows.append(('字距', '%.1f mm' % res['gap_med_mm'], 'v'))
    return rows
