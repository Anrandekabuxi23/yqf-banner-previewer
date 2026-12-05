# -*- coding: utf-8 -*-
"""
yqf.py —— 绘通软件 .yqf（U盘条幅打印文件）解析 / 预览工具
================================================================
格式已通过「反汇编 绘通软件.exe」+「232.yqf 实测」完全确认。

----------------------------------------------------------------
[1] 32 字节文件头（8 × little-endian u32）
----------------------------------------------------------------
  +00  0xF1426FDA   魔数
  +04  1000         行数相关（历史字段，新版本路径不以此为准确行数）
  +08  0x2000=8192  每行位宽（bit）—— 打印头/缓冲宽度，固定 8192
  +0C  1            打印份数
  +10  1600         加热档 HOT × 100（PrinterSet.ini: HOT=16）
  +14  3300         速度常量 A（140m/h）
  +18  1877         速度常量 B（= 0x755 × QUOTIETY）
  +1C  数据区字节数 = 文件长度 - 32

  速度常量对照（A×B ≈ 6.19e6）：
    140m/h→(3300,1877) 180→(2600,2382) 210→(2200,2815)
    240→(1900,3260)    280→(1700,3643) 360→(1400,4424)

----------------------------------------------------------------
[2] 数据区（偏移 0x20 起）：一串"记录"
----------------------------------------------------------------
  记录 = u16 L            载荷字节数（不含这 2 字节）
         u8  payload[L]

  记录分两种：

  (A) 位图行记录  —— payload 是一串 u16 游程：
        · 白/黑交替，**从白段开始**，最后一段也是白段（所以 u16 个数恒为奇数）
        · 每个 u16：bit14=1 → 黑段，否则白段；长度 = value & 0x3FFF
        · 一行所有游程之和恒等于 8192（= 每行位宽），可用于校验
        · 位在字节内 **低位在前**（bit i = byte[i>>3] & (1<<(i&7))）
        · 一行 = 一个记录，记录按行顺序排列，无显式行号

  (B) 跳行命令  —— payload 只有 1 个 u16 且 bit15=1：
        · 跳过 (value & 0x7FFF) 行空白（省色带/走纸）
        · 本样本中 value 恒为 0x8104 → 跳过 260 行

  为什么旧解析看起来像浮点：黑段 u16 = 0x4000|len ∈ [0x4000,0x7FFF]，
  按 float32 解释正好落在 2.0~3.99，于是呈现出"2.0 偏置 + 8 倍数网格"的假象。

----------------------------------------------------------------
[3] 物理尺寸
----------------------------------------------------------------
  分辨率 8 dot/mm（≈203dpi），两轴相同（方形像素）。
    · 每行 8192 bit ÷ 8 = 1024mm   —— 缓冲/幅面宽（实际文档宽度可小于此，其余补白）
    · 行数 ÷ 8 = 长度 mm
  232.yqf：行数 80003 ÷ 8 ≈ 10000mm，与 BannerSize.ini 的 10000 一致；
           内容横跨 1743~3711 bit = 218~464mm，在 700mm 幅面上居中。

================================================================
用法
================================================================
  python yqf.py info   232.yqf
  python yqf.py png    232.yqf -o out.png [--dpi 8] [--crop] [--rotate 90]
  python yqf.py runs   232.yqf -n 40          # 逐条打印记录内容
"""
import struct, sys, argparse

MAGIC = 0xF1426FDA
ROW_BITS = 8192          # 每行位宽（bit）


class Record:
    __slots__ = ('off', 'length', 'words')

    def __init__(self, off, length, words):
        self.off = off
        self.length = length
        self.words = words

    # ---- 类型判定 ----
    @property
    def is_command(self):
        return len(self.words) == 1 and (self.words[0] & 0x8000)

    @property
    def skip_rows(self):
        return self.words[0] & 0x7FFF

    @property
    def is_bitmap(self):
        return not self.is_command

    def runs(self):
        """[(是否黑, 长度), ...]"""
        out = []
        for w in self.words:
            out.append((bool(w & 0x4000), w & 0x3FFF))
        return out

    def ink_runs(self):
        """[(x起始bit, 长度), ...] 仅黑段"""
        out = []
        x = 0
        for w in self.words:
            n = w & 0x3FFF
            if w & 0x4000:
                out.append((x, n))
            x += n
        return out

    def total_bits(self):
        return sum(w & 0x3FFF for w in self.words)


class YQF:
    def __init__(self, path, dpi=8.0):
        self.path = path
        self.data = open(path, 'rb').read()
        self.dpi = dpi
        if len(self.data) < 32:
            raise ValueError('文件太短')
        self.header = struct.unpack_from('<8I', self.data, 0)
        if self.header[0] != MAGIC:
            raise ValueError('不是 yqf 文件（魔数不符: 0x%08X）' % self.header[0])
        self.width_bits = self.header[2] or ROW_BITS
        self.records = []
        self.parse()
        self.row_count = None
        self.ink_bbox = None

    # ------------------------------------------------------------------
    def parse(self):
        d = self.data
        p = 0x20
        n = len(d)
        bad = []
        while p + 2 <= n:
            L = struct.unpack_from('<H', d, p)[0]
            if L < 2 or p + 2 + L > n:
                break
            words = tuple(struct.unpack_from('<%dH' % (L // 2), d, p + 2)) if L >= 2 else ()
            rec = Record(p, L, words)
            if rec.is_bitmap and rec.total_bits() != self.width_bits:
                bad.append((p, rec.total_bits()))
            self.records.append(rec)
            p += 2 + L
        self.end = p
        self.exact = (p == n)
        self.bad_rows = bad

    # ------------------------------------------------------------------
    def scan(self):
        """统计行数 / 内容外框（复杂度只看记录数，不做位图展开）"""
        row = 0
        x0 = y0 = 1 << 60
        x1 = y1 = -1
        for r in self.records:
            if r.is_command:
                row += r.skip_rows
                continue
            for sx, n in r.ink_runs():
                x0 = min(x0, sx); x1 = max(x1, sx + n)
                y0 = min(y0, row); y1 = max(y1, row + 1)
            row += 1
        self.row_count = row
        self.ink_bbox = None if x1 < 0 else (x0, y0, x1, y1)
        return row

    # ------------------------------------------------------------------
    def render(self, path, crop=True, scale=1.0, rotate=0, margin=None):
        """输出 PNG。scale = 每 bit 对应的像素数（<1 为缩小）"""
        from PIL import Image
        self.scan()
        W = self.width_bits
        H = self.row_count
        if crop and self.ink_bbox:
            x0, y0, x1, y1 = self.ink_bbox
            pad = max(8, int(margin if margin is not None else W // 64))
            x0 = max(0, x0 - pad); y0 = max(0, y0 - pad)
            x1 = min(W, x1 + pad); y1 = min(H, y1 + pad)
        else:
            x0, y0, x1, y1 = 0, 0, W, H
        cw, ch = x1 - x0, y1 - y0
        ow = max(1, int(round(cw * scale)))
        oh = max(1, int(round(ch * scale)))
        buf = bytearray((ow + 7) // 8 * oh)
        bpr = (ow + 7) // 8
        row = 0
        sy = oh / ch
        for r in self.records:
            if r.is_command:
                row += r.skip_rows
                continue
            if y0 <= row < y1:
                ty = int((row - y0) * sy)
                base = ty * bpr
                sxp = ow / cw
                for sx, n in r.ink_runs():
                    a = int((sx - x0) * sxp)
                    b = int((sx + n - x0) * sxp)
                    if a < 0: a = 0
                    if b > ow: b = ow
                    for i in range(a, max(a + 1, b) if b > a else a + 1):
                        if 0 <= i < ow:
                            buf[base + (i >> 3)] |= (0x80 >> (i & 7))
            row += 1
        im = Image.frombytes('1', (ow, oh), bytes(buf)).convert('L').point(lambda v: 0 if v else 255)
        if rotate:
            im = im.rotate(rotate, expand=True)
        im.save(path)
        return im.size

    # ------------------------------------------------------------------
    def info(self):
        h = self.header
        names = ['魔数', '字段1(行数/历史)', '每行位宽', '打印份数',
                 '加热档×100', '速度A', '速度B', '数据字节数']
        print('文件: %s   %d 字节' % (self.path, len(self.data)))
        print('--- 文件头 ---')
        for i, v in enumerate(h):
            print('  +%02X  %-16s %d  (0x%X)' % (i * 4, names[i], v, v))
        ok = (h[7] == len(self.data) - 32)
        print('  长度字段自校验: %d vs 实际 %d → %s'
              % (h[7], len(self.data) - 32, '一致' if ok else '不一致'))
        print('--- 数据区 ---')
        print('  记录数 %d，解析到 0x%X，精确对齐 = %s'
              % (len(self.records), self.end, self.exact))
        if self.bad_rows:
            print('  !! 有 %d 行游程总和 != %d，前 5 个: %s'
                  % (len(self.bad_rows), self.width_bits, self.bad_rows[:5]))
        else:
            print('  所有位图行游程总和均 = %d  ✔' % self.width_bits)
        ncmd = sum(1 for r in self.records if r.is_command)
        skips = sorted({r.skip_rows for r in self.records if r.is_command})
        print('  位图行 %d，跳行命令 %d（跳行值 %s）'
              % (len(self.records) - ncmd, ncmd, skips))
        rows = self.scan()
        print('--- 几何 ---')
        print('  总行数 %d  → 长度 %.1f mm  (%.1f mm 若不含跳行)'
              % (rows, rows / self.dpi,
                 (len(self.records) - ncmd) / self.dpi))
        print('  每行 %d bit → 幅面宽 %.1f mm（%.1f dot/mm）'
              % (self.width_bits, self.width_bits / self.dpi, self.dpi))
        if self.ink_bbox:
            x0, y0, x1, y1 = self.ink_bbox
            print('  内容外框 X %d..%d bit  Y %d..%d 行' % (x0, x1, y0, y1))
            print('             = %.1f..%.1f mm × %.1f..%.1f mm'
                  % (x0 / self.dpi, x1 / self.dpi, y0 / self.dpi, y1 / self.dpi))
            print('  内容尺寸 %.1f × %.1f mm'
                  % ((x1 - x0) / self.dpi, (y1 - y0) / self.dpi))
        else:
            print('  没有墨迹')

    # ------------------------------------------------------------------
    def dump(self, n=40):
        for i, r in enumerate(self.records[:n]):
            if r.is_command:
                print('%3d @%06X L=%2d  CMD 跳过 %d 行' % (i, r.off, r.length, r.skip_rows))
                continue
            runs = ' '.join(('B%d' if b else 'w%d') % n2 for b, n2 in r.runs())
            print('%3d @%06X L=%2d  和=%d  %s' % (i, r.off, r.length, r.total_bits(), runs))


def main():
    ap = argparse.ArgumentParser(description='绘通 .yqf 解析 / 预览')
    ap.add_argument('cmd', choices=['info', 'png', 'runs'])
    ap.add_argument('file')
    ap.add_argument('-n', type=int, default=40)
    ap.add_argument('-o', '--out', default='yqf_preview.png')
    ap.add_argument('--dpi', type=float, default=8.0, help='每毫米点数，默认 8（203dpi）')
    ap.add_argument('--scale', type=float, default=1.0, help='输出缩放，0.25=四分之一')
    ap.add_argument('--no-crop', action='store_true', help='不裁剪空白')
    ap.add_argument('--rotate', type=int, default=0, choices=[0, 90, 180, 270])
    a = ap.parse_args()
    y = YQF(a.file, dpi=a.dpi)
    if a.cmd == 'info':
        y.info()
    elif a.cmd == 'runs':
        y.dump(a.n)
    else:
        size = y.render(a.out, crop=not a.no_crop, scale=a.scale, rotate=a.rotate)
        print('已写出 %s  %dx%d' % (a.out, size[0], size[1]))


if __name__ == '__main__':
    main()
