# -*- coding: utf-8 -*-
"""
YQF 条幅打印文件预览器  (yqfview.py)
================================================================
用于预览「绘通软件」生成的 .yqf（U 盘条幅打印文件）。

----------------------------------------------------------------
[1] 32 字节文件头（8 × little-endian u32）
----------------------------------------------------------------
  +00  0xF1426FDA   魔数
  +04  1000         分块行数（送数时 1000 行一块 × 80 块 = 80000 行）
                    —— 已反汇编确认：0x45BD00 在 0x417BDA 被用作循环上界，
                       0x417C04 的 shl eax,0xa 表示 i×1024 字节/行，
                       **它是分块行数，不是画布尺寸**
  +08  0x2000=8192  每行位宽（bit）—— 打印缓冲宽度（硬编码）
  +0C  1            打印份数
  +10  1600         加热档 HOT × 100
  +14  3300         速度常量 A
  +18  1877         速度常量 B
  +1C  数据区字节数 = 文件长度 - 32

----------------------------------------------------------------
[2] 数据区（偏移 0x20 起）：记录流
----------------------------------------------------------------
  记录 = u16 L（载荷字节数）+ 载荷

  (A) 位图行：载荷是一串 u16 游程
      · 白/黑交替，从白段开始，末段也是白段（u16 个数恒为奇数）
      · bit14 = 1 → 黑段；长度 = 值 & 0x3FFF
      · 一行所有游程之和恒等于每行位宽（8192），可用于校验
      · 位在字节内低位在前：bit i = byte[i>>3] & (1 << (i & 7))

  (B) 跳行命令：载荷只有 1 个 u16 且 bit15 = 1
      · 跳过 (值 & 0x7FFF) 行空白（省色带 / 走纸）

----------------------------------------------------------------
[3] 物理尺寸
----------------------------------------------------------------
  两轴同为 8 dot/mm（≈203 dpi），像素是方的。
    行方向 = 走纸长度：行数 ÷ 8 = mm   （80000 行 = 10000 mm，
                                        与 BannerSize.ini 的 10000 一致）
    位方向 = 幅面宽度：8192 bit = 1024 mm（打印缓冲，比 700 mm 幅面宽）
  **画布尺寸 = 8192 × 全部行数，不由头字段 1 决定**；
  内容的实际范围由扫描墨迹得到（bbox），通常只占画布的一小段。
  文字在写入时被旋转 90°：字符横跨幅宽方向、沿走纸方向依次排列，
  所以要看正的需把图逆时针旋转 90°。

----------------------------------------------------------------
[4] 文字内容 / 字体 / 字号 / 字距（自动识别，见 yqfocr.py）
----------------------------------------------------------------
  .yqf 只保存最终点阵，导出时文字已栅格化，文件里没有字体名、
  字号等元数据。本工具把内容位图分割成字符，与模板库
  （yqf_templ.npz：GB2312 全字库 + ASCII + 符号 × 5 种中文黑体，
  共 3.4 万模板）做形状比对：
    · 文字内容 = 匹配分最高的字符（含空格/分行检测）
    · 字体     = 得票最多的模板字体（近似判断）
    · 字号     = 由「墨迹高/em」比例反推 em → mm / 磅
    · 字距     = 相邻字符框间隙（mm）；行距 = 行框间隙
  识别结果是推断而非原始数据，艺术字/图片会显示低置信度。

----------------------------------------------------------------
用法
----------------------------------------------------------------
  yqfview.py                    # 打开窗口后手动选文件
  yqfview.py 232.yqf            # 直接打开
  yqfview.py --info 232.yqf     # 只打印信息后退出（无界面）
"""
import os
import sys
import struct

try:
    import tkinter as tk
    from tkinter import filedialog, messagebox
    HAVE_TK = True
except Exception:                      # 无 tkinter 时仍可用 --info
    tk = None
    HAVE_TK = False

try:
    import numpy                       # yqfocr 依赖
    HAVE_NUMPY = True
except Exception:
    HAVE_NUMPY = False

MAGIC = 0xF1426FDA
DEFAULT_DPI = 8.0
HDR_NAMES = ['魔数', '字段1（历史）', '每行位宽 bit', '打印份数',
             '加热档 ×100', '速度常量 A', '速度常量 B', '数据区字节数']
SPEED = {3300: '140m/h', 2600: '180m/h', 2200: '210m/h',
         1900: '240m/h', 1700: '280m/h', 1400: '360m/h'}


# ==================================================================
#  解析
# ==================================================================
class Record(object):
    __slots__ = ('off', 'length', 'words', 'cmd', 'skip', 'ink')

    def __init__(self, off, length, words):
        self.off = off
        self.length = length
        self.words = words
        self.cmd = False
        self.skip = 0
        self.ink = None


class Doc(object):
    def __init__(self, path):
        self.path = path
        with open(path, 'rb') as f:
            self.data = f.read()
        self.size = len(self.data)
        if self.size < 32:
            raise ValueError('文件太短，不是 yqf')
        self.header = struct.unpack_from('<8I', self.data, 0)
        if self.header[0] != MAGIC:
            raise ValueError('不是 yqf 文件（魔数 0x%08X，应为 F1426FDA）'
                             % (self.header[0] & 0xFFFFFFFF))
        self.width_bits = self.header[2] or 8192
        self.records = []
        self.bad_rows = []
        self.end = 0x20
        self.exact = False
        self._parse()
        self.row_count = 0
        self.ink_rows = 0
        self.bbox = None
        self.scan()

    # --------------------------------------------------------------
    def _parse(self):
        d = self.data
        n = self.size
        p = 0x20
        W = self.width_bits
        while p + 2 <= n:
            L = struct.unpack_from('<H', d, p)[0]
            if L < 2 or p + 2 + L > n:
                break
            words = struct.unpack_from('<%dH' % (L // 2), d, p + 2)
            r = Record(p, L, words)
            if len(words) == 1 and (words[0] & 0x8000):
                r.cmd = True
                r.skip = words[0] & 0x7FFF
            else:
                total = 0
                x = 0
                ink = []
                for w in words:
                    ln = w & 0x3FFF
                    if w & 0x4000:
                        ink.append(x)
                        ink.append(ln)
                    x += ln
                    total += ln
                r.ink = ink
                if total != W:
                    self.bad_rows.append((p, total))
            self.records.append(r)
            p += 2 + L
        self.end = p
        self.exact = (p == n)

    # --------------------------------------------------------------
    def scan(self):
        row = 0
        x0 = y0 = 1 << 60
        x1 = y1 = -1
        ink_rows = 0
        for r in self.records:
            if r.cmd:
                row += r.skip
                continue
            if r.ink:
                ink_rows += 1
                if row < y0:
                    y0 = row
                if row + 1 > y1:
                    y1 = row + 1
                ink = r.ink
                for i in range(0, len(ink), 2):
                    if ink[i] < x0:
                        x0 = ink[i]
                    if ink[i] + ink[i + 1] > x1:
                        x1 = ink[i] + ink[i + 1]
            row += 1
        self.row_count = row
        self.ink_rows = ink_rows
        self.bbox = None if x1 < 0 else (x0, y0, x1, y1)

    @property
    def n_cmd(self):
        return sum(1 for r in self.records if r.cmd)


# ==================================================================
#  渲染
# ==================================================================
def render(doc, win, ow, oh, invert=False, media_dots=None, bbox=None):
    """渲染窗口 win=(wx0,wy0,wx1,wy1) 到 ow×oh 的灰度图。
    墨段直接实心填充（同一目标像素被多次覆盖也不变），保证细笔画不丢失。"""
    from PIL import Image, ImageDraw
    wx0, wy0, wx1, wy1 = win
    paper, ink_v = (0, 255) if invert else (255, 0)
    img = Image.new('L', (ow, oh), paper)
    dr = ImageDraw.Draw(img)
    cw = wx1 - wx0
    ch = wy1 - wy0
    kx = float(ow) / cw
    ky = float(oh) / ch
    row = 0
    for r in doc.records:
        if r.cmd:
            row += r.skip
            if row >= wy1:
                break
            continue
        if row >= wy1:
            break
        if row >= wy0 and r.ink:
            tya = int((row - wy0) * ky)
            tyb = int((row + 1 - wy0) * ky)
            if tyb <= tya:
                tyb = tya + 1
            if tya < 0:
                tya = 0
            if tyb > oh:
                tyb = oh
            if tya < oh:
                ink = r.ink
                for i in range(0, len(ink), 2):
                    a = int((ink[i] - wx0) * kx)
                    b = int((ink[i] + ink[i + 1] - wx0) * kx)
                    if b <= a:
                        b = a + 1
                    if a < 0:
                        a = 0
                    if b > ow:
                        b = ow
                    if b > a:
                        dr.rectangle([a, tya, b - 1, tyb - 1], fill=ink_v)
        row += 1
    return img


def overlay(img, doc, win, media_dots, show_media, show_bbox, disp_sc=1.0):
    """在渲染好的灰度图上叠加幅面框 / 内容框（源坐标系）。
    disp_sc = 显示像素 / 底图像素，框线宽按它补偿，缩得很小时也看得清。"""
    from PIL import ImageDraw
    wx0, wy0, wx1, wy1 = win
    ow, oh = img.size
    kx = float(ow) / (wx1 - wx0)
    ky = float(oh) / (wy1 - wy0)
    if img.mode != 'RGB':
        img = img.convert('RGB')
    dr = ImageDraw.Draw(img)
    sc = max(disp_sc, 1e-6)

    def box(x0, y0, x1, y1, color, dash=0, width=1):
        a = max(0, min(ow, int(round((x0 - wx0) * kx))))
        b = max(0, min(ow, int(round((x1 - wx0) * kx))))
        c = max(0, min(oh, int(round((y0 - wy0) * ky))))
        d = max(0, min(oh, int(round((y1 - wy0) * ky))))
        if b > a and d > c:
            if dash:
                for i in range(a, b, dash * 2):
                    dr.line([i, c, min(i + dash, b), c], fill=color, width=width)
                    dr.line([i, d - 1, min(i + dash, b), d - 1], fill=color, width=width)
                for i in range(c, d, dash * 2):
                    dr.line([a, i, a, min(i + dash, d)], fill=color, width=width)
                    dr.line([b - 1, i, b - 1, min(i + dash, d)], fill=color, width=width)
            else:
                dr.rectangle([a, c, b - 1, d - 1], outline=color, width=width)

    # 幅面框只在幅面边缘真正落在视图内时才画：竖条幅文件宽（如 0.15m）
    # 比幅面（如 0.7m）窄得多，幅面边缘在视图外，画出来只会贴满整个图
    if show_media and media_dots and media_dots > 0 and media_dots < (wx1 - wx0):
        dash = min(int(round(max(4, ow // 120) / sc)), max(8, ow // 20))
        wm = max(1, int(round(1 / max(disp_sc, 1.0))))
        box(0, wy0, media_dots, wy1, (208, 40, 40), dash=dash, width=wm)
    if show_bbox and doc.bbox:
        b0, b1, b2, b3 = doc.bbox
        wb = min(int(round(max(2, ow // 700) / sc)), max(6, ow // 40))
        box(b0, b1, b2, b3, (30, 110, 220), width=wb)
    return img


# ==================================================================
#  CLI：--info
# ==================================================================
def print_info(path, dpi=DEFAULT_DPI, out=None):
    import io
    buf = out if out is not None else io.StringIO()
    w = lambda s='': buf.write(s + '\n')
    d = Doc(path)
    h = d.header
    w('文件: %s   %d 字节' % (path, d.size))
    w('--- 文件头 ---')
    for i, v in enumerate(h):
        ex = ''
        if i == 2:
            ex = ' → %.1f mm' % (v / dpi)
        elif i == 4:
            ex = ' → HOT=%d' % (v / 100)
        elif i == 5:
            ex = ' → ' + SPEED.get(v, '')
        elif i == 7:
            ex = ' → %s' % ('一致' if v == d.size - 32 else '不一致!')
        w('  +%02X  %-14s %10d  (0x%X)%s' % (i * 4, HDR_NAMES[i], v, v, ex))
    w('--- 数据区 ---')
    w('  记录 %d，解析到 0x%X，精确对齐 = %s'
      % (len(d.records), d.end, d.exact))
    w('  位图行 %d（有墨 %d），跳行命令 %d'
      % (len(d.records) - d.n_cmd, d.ink_rows, d.n_cmd))
    w('  行和校验: %s'
      % ('全部 = %d' % d.width_bits if not d.bad_rows
         else '%d 行不符!' % len(d.bad_rows)))
    w('--- 画布 / 内容（%.0f dot/mm）---' % dpi)
    w('  画布   %d × %d dot = %.1f × %.1f mm'
      % (d.width_bits, d.row_count, d.width_bits / dpi, d.row_count / dpi))
    if d.bbox:
        b = d.bbox
        w('  内容 X %d..%d dot = %.1f..%.1f mm'
          % (b[0], b[2], b[0] / dpi, b[2] / dpi))
        w('  内容 Y %d..%d dot = %.1f..%.1f mm'
          % (b[1], b[3], b[1] / dpi, b[3] / dpi))
        w('  内容尺寸 %.1f × %.1f mm'
          % ((b[2] - b[0]) / dpi, (b[3] - b[1]) / dpi))
        w('  留白 左 %.1f / 右 %.1f / 前 %.1f / 后 %.1f mm'
          % (b[0] / dpi, (d.width_bits - b[2]) / dpi,
             b[1] / dpi, (d.row_count - b[3]) / dpi))
    else:
        w('  无墨迹')
    if out is None:
        sys.stdout.write(buf.getvalue())
    return buf


# ==================================================================
#  GUI
# ==================================================================
def make_icon(path):
    """生成程序图标"""
    from PIL import Image, ImageDraw
    im = Image.new('RGBA', (64, 64), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    d.rectangle([8, 4, 55, 59], fill=(255, 255, 255, 255), outline=(60, 60, 60, 255), width=2)
    d.rectangle([16, 14, 47, 20], fill=(25, 25, 25, 255))
    d.rectangle([16, 26, 40, 31], fill=(25, 25, 25, 255))
    d.rectangle([16, 37, 47, 42], fill=(25, 25, 25, 255))
    d.rectangle([16, 47, 33, 51], fill=(25, 25, 25, 255))
    im.save(path, sizes=[(16, 16), (32, 32), (48, 48), (64, 64), (256, 256)])
    return path


class Viewer(object):
    MAXPX = 20e6
    MAXDISP = 9000

    def __init__(self, root, path=None):
        self.root = root
        self.doc = None
        self.base = None          # 叠加框之后的底图（源坐标系渲染结果）
        self.base_raw = None      # 未叠加框的渲染结果（缓存）
        self.rot_img = None       # 旋转后
        self.photo = None
        self.win_ = None
        self.zoom = 1.0
        self.fit = 1.0
        self.item = None
        self.img_ox = 0
        self.img_oy = 0

        self.var_angle = tk.IntVar(value=0)       # 默认整幅：真实出图方向
        self.var_crop = tk.BooleanVar(value=False)
        self.var_invert = tk.BooleanVar(value=False)
        self.var_media_on = tk.BooleanVar(value=True)
        self.var_bbox_on = tk.BooleanVar(value=True)
        self.var_limit = tk.BooleanVar(value=False)
        self.var_dpi = tk.StringVar(value='8')
        self.var_media = tk.StringVar(value='700')
        self.var_blen = tk.StringVar(value='10000')

        self._busy = False
        self.manual_win = None
        self.ocr_res = None          # 文字识别结果
        self.ocr_state = None
        self.ocr_err = None
        self.ocr_gen = 0             # 换文件后丢弃过期结果
        self._rec = None
        self._user_touched = False   # 用户手动调过视图后不再自动转向
        self._auto_applying = False
        self._await_orient = False   # 首帧等判向结果（避免横幅先竖后横闪烁）
        self._build_ui()
        self._bind()
        if path:
            self.load(path)

    # --------------------------------------------------------------
    def _build_ui(self):
        r = self.root
        r.title('YQF 条幅打印预览器')
        r.geometry('1360x860')
        r.minsize(900, 600)
        try:
            r.iconbitmap(ICON_PATH)
        except Exception:
            pass

        F = ('Microsoft YaHei UI', 9)
        FB = ('Microsoft YaHei UI', 9, 'bold')

        top = tk.Frame(r, bd=0)
        top.pack(side='top', fill='x')
        bar = tk.Frame(top, bg='#f0f2f5', height=38)
        bar.pack(fill='x')

        def btn(t, c, w=6):
            return tk.Button(bar, text=t, command=c, font=F, width=w,
                             relief='flat', bg='#f0f2f5', activebackground='#dce6f5')

        btn('打开文件', self.open_file, 8).pack(side='left', padx=(8, 2), pady=5)
        btn('◀', lambda: self.goto(-1), 3).pack(side='left', padx=1)
        btn('▶', lambda: self.goto(1), 3).pack(side='left', padx=(1, 6))
        btn('导出', self.export_png, 5).pack(side='left', padx=2)
        btn('关联', self.associate, 5).pack(side='left', padx=2)
        tk.Frame(bar, width=1, bg='#ccd').pack(side='left', fill='y', padx=6, pady=4)

        tk.Label(bar, text='旋转', bg='#f0f2f5', font=F).pack(side='left')
        cb = tk.OptionMenu(bar, self.var_angle, 0, 90, 180, 270,
                           command=lambda _v: self._mark_touched())
        cb.config(font=F, width=3, relief='flat', bg='#f0f2f5')
        cb.pack(side='left', padx=(2, 8))
        btn('−', lambda: self.set_zoom(1 / 1.25), 3).pack(side='left', padx=1)
        self.lab_zoom = tk.Label(bar, text='100%', bg='#f0f2f5', font=F, width=6)
        self.lab_zoom.pack(side='left')
        btn('+', lambda: self.set_zoom(1.25), 3).pack(side='left', padx=1)
        btn('适应', lambda: self.set_zoom(0), 5).pack(side='left', padx=(1, 4))
        btn('整幅', self.show_full, 5).pack(side='left', padx=(1, 1))
        btn('内容', self.show_content, 5).pack(side='left', padx=(1, 8))

        for t, v in (('裁剪空白', self.var_crop), ('反色', self.var_invert),
                     ('幅面框', self.var_media_on), ('内容框', self.var_bbox_on)):
            tk.Checkbutton(bar, text=t, variable=v, bg='#f0f2f5', font=F,
                           activebackground='#f0f2f5').pack(side='left', padx=2)
        tk.Label(bar, text='幅面宽', bg='#f0f2f5', font=F).pack(side='left', padx=(8, 0))
        tk.Entry(bar, textvariable=self.var_media, width=6, font=F).pack(side='left')
        tk.Label(bar, text='mm  条幅长', bg='#f0f2f5', font=F).pack(side='left')
        tk.Entry(bar, textvariable=self.var_blen, width=8, font=F).pack(side='left')
        tk.Checkbutton(bar, text='只看该长度内', variable=self.var_limit,
                       bg='#f0f2f5', font=F,
                       activebackground='#f0f2f5').pack(side='left', padx=2)

        mid = tk.Frame(r)
        mid.pack(side='top', fill='both', expand=True)

        # 画布区
        cf = tk.Frame(mid, bg='#8a8f98')
        cf.pack(side='left', fill='both', expand=True)
        self.canvas = tk.Canvas(cf, bg='#8a8f98', highlightthickness=0)
        self.vsb = tk.Scrollbar(cf, orient='vertical', command=self.canvas.yview)
        self.hsb = tk.Scrollbar(cf, orient='horizontal', command=self.canvas.xview)
        self.canvas.configure(yscrollcommand=self._yscroll,
                              xscrollcommand=self._xscroll)
        # 大字文件信息条：固定在画布顶部（横竖条幅同一位置）
        self.filebar_lbl = tk.Label(cf, text='', bg='#2f3b52', fg='#ffffff',
                                    font=('Microsoft YaHei UI', 15, 'bold'),
                                    pady=9)
        self._filebar_key = None
        self.ruler_top = tk.Canvas(cf, height=22, bg='#f7f8fa', highlightthickness=0)
        self.ruler_left = tk.Canvas(cf, width=52, bg='#f7f8fa', highlightthickness=0)
        corner = tk.Frame(cf, width=52, height=22, bg='#f7f8fa')
        corner.grid(row=1, column=1, sticky='nsew')
        self.ruler_top.grid(row=1, column=2, sticky='ew')
        self.ruler_left.grid(row=2, column=1, sticky='ns')
        self.canvas.grid(row=2, column=2, sticky='nsew')
        self.vsb.grid(row=2, column=3, sticky='ns')
        self.hsb.grid(row=3, column=2, sticky='ew')
        cf.rowconfigure(2, weight=1)
        cf.columnconfigure(2, weight=1)
        self.ruler_top.bind('<Configure>', lambda e: self.draw_rulers())
        self.ruler_left.bind('<Configure>', lambda e: self.draw_rulers())

        # 右侧信息面板：默认折叠成竖排窄标签，点击展开
        side = tk.Frame(mid, width=36, bg='#ffffff')
        side.pack(side='right', fill='y')
        side.pack_propagate(False)
        self.side = side
        self.panel_open = False
        self.side_toggle = tk.Button(side, text='详\n细\n信\n息',
                                     command=self.toggle_panel,
                                     relief='flat', bd=0,
                                     bg='#eef1f6', fg='#2f3b52',
                                     font=('Microsoft YaHei UI', 11, 'bold'),
                                     activebackground='#dce4f0',
                                     cursor='hand2')
        self.side_toggle.pack(side='top', fill='both', expand=True)
        self.side_body = tk.Frame(side, bg='#ffffff')

        tk.Label(self.side_body, text='画布全景与内容位置', bg='#ffffff',
                 fg='#1f2328', font=('Microsoft YaHei UI', 9, 'bold')).pack(
            side='top', anchor='w', padx=10, pady=(8, 2))
        self.prof_x = tk.Canvas(self.side_body, height=64, bg='#ffffff',
                                highlightthickness=1,
                                highlightbackground='#dcdfe5')
        self.prof_x.pack(side='top', fill='x', padx=8)
        self.prof_y = tk.Canvas(self.side_body, height=64, bg='#ffffff',
                                highlightthickness=1,
                                highlightbackground='#dcdfe5')
        self.prof_y.pack(side='top', fill='x', padx=8, pady=(4, 2))
        tk.Label(self.side_body, text='蓝块=内容位置，橙框=当前视图；点长度条可跳到该处',
                 font=('Microsoft YaHei UI', 8), fg='#98a2b3',
                 bg='#ffffff').pack(side='top', anchor='w', padx=10)
        self.prof_y.bind('<Button-1>', self.on_prof_y_click)
        self.prof_y.bind('<B1-Motion>', self.on_prof_y_click)

        self.warn = tk.Text(self.side_body, height=4,
                            font=('Microsoft YaHei UI', 9),
                            fg='#c92a2a', bg='#fff5f5', bd=0, wrap='word')
        self.info = tk.Text(self.side_body, font=('Consolas', 9), bg='#ffffff',
                            bd=0, wrap='none', padx=8, spacing1=3, spacing3=2)
        self.info.pack(side='top', fill='both', expand=True)
        self.info.tag_config('k', foreground='#667085')
        self.info.tag_config('h', foreground='#1f2328',
                             font=('Microsoft YaHei UI', 9, 'bold'))
        self.info.tag_config('v', foreground='#1f2328')
        self.info.tag_config('ok', foreground='#1a7f37')
        self.info.tag_config('bad', foreground='#c92a2a')
        self.info.tag_config('sec', foreground='#2f6feb',
                             font=('Microsoft YaHei UI', 9, 'bold'))

        self.status = tk.Label(r, text='就绪', anchor='w', font=F,
                               bg='#f0f2f5', fg='#667085')
        self.status.pack(side='bottom', fill='x')

    # --------------------------------------------------------------
    def _bind(self):
        self.var_angle.trace_add('write', lambda *a: self.on_angle())
        for v in (self.var_crop, self.var_invert,
                  self.var_media_on, self.var_bbox_on, self.var_limit):
            v.trace_add('write',
                        lambda *a, _v=None: (self._mark_touched(), self.on_opt()))
        self._opt_job = None

        def sched(*_a):                       # 输入框防抖，避免逐字符重渲染
            if getattr(self, '_prog_set', False):
                return                        # 程序赋值（换文件）不重渲染
            if self._opt_job:
                self.root.after_cancel(self._opt_job)
            self._opt_job = self.root.after(350, self.on_opt)

        for v in (self.var_dpi, self.var_media, self.var_blen):
            v.trace_add('write', sched)
        self.canvas.bind('<Configure>', lambda e: self.redraw())
        self.root.bind('<Control-o>', lambda e: self.open_file())
        self.root.bind('<Control-s>', lambda e: self.export_png())
        self.root.bind('<Left>', lambda e: self.goto(-1))
        self.root.bind('<Right>', lambda e: self.goto(1))
        self.root.bind('<MouseWheel>', self.on_wheel)
        self.root.bind('<Control-MouseWheel>', self.on_wheel_ctrl)
        try:
            from tkinterdnd2 import DND_FILES
            if hasattr(self.root, 'drop_target_register'):
                self.root.drop_target_register(DND_FILES)
                self.root.dnd_bind('<<Drop>>', self.on_drop)
        except Exception:
            pass

    def on_drop(self, ev):
        p = ev.data.strip()
        if p.startswith('{') and '}' in p:
            p = p[1:p.index('}')]
        else:
            p = p.split()[0] if p.split() else p
        self.load(p)

    def _yscroll(self, first, last):
        self.vsb.set(first, last)
        self.draw_rulers()

    def _xscroll(self, first, last):
        self.hsb.set(first, last)
        self.draw_rulers()

    def on_wheel(self, ev):
        if self.canvas.winfo_containing(ev.x_root, ev.y_root) is self.canvas:
            self.canvas.yview_scroll(-1 if ev.delta > 0 else 1, 'units')

    def on_wheel_ctrl(self, ev):
        if self.canvas.winfo_containing(ev.x_root, ev.y_root) is self.canvas:
            self.set_zoom(1.25 if ev.delta > 0 else 1 / 1.25, anchor=(ev.x, ev.y))

    def on_angle(self, *_):
        if self.doc:
            self.rot_img = None       # 只重算旋转，不重渲染位图
            self._update_filebar()
            self.redraw()

    def on_opt(self, *_):
        self._opt_job = None
        if self.doc:
            self._update_filebar()
            self.redraw(force=True)

    def _mark_touched(self):
        """用户手动调过视图后，本次打开不再自动转向"""
        if not self._auto_applying:
            self._user_touched = True

    def set_zoom(self, z, anchor=None):
        """缩放。anchor=(x,y) 为画布控件坐标（Ctrl+滚轮时光标位置），
        缩放后该点不动；不传则以视口中心为锚。
        以前缩放后总跳回图左上角，竖条幅一放大就找不到刚才看的位置。"""
        if not self.doc or getattr(self, '_await_orient', False):
            return
        self._mark_touched()
        c = self.canvas
        dispw, disph = getattr(self, 'disp_w', 0), getattr(self, 'disp_h', 0)
        if anchor is not None and dispw > 0 and disph > 0 and self.rot_img is not None:
            ax, ay = anchor
            fx = (c.canvasx(ax) - self.img_ox) / float(dispw)
            fy = (c.canvasy(ay) - self.img_oy) / float(disph)
        else:
            vw, vh = c.winfo_width(), c.winfo_height()
            fx = ((c.canvasx(0) + vw / 2.0) - self.img_ox) / float(dispw) if dispw else 0.5
            fy = ((c.canvasy(0) + vh / 2.0) - self.img_oy) / float(disph) if disph else 0.5
        fx = min(1.0, max(0.0, fx))
        fy = min(1.0, max(0.0, fy))
        self.zoom = 1.0 if z == 0 else min(12.0, max(0.05, self.zoom * z))
        self.redraw()
        # 缩放后把同一内容点滚回锚点处
        dispw, disph = self.disp_w, self.disp_h
        vw, vh = c.winfo_width(), c.winfo_height()
        sr_w = max(vw, dispw)
        sr_h = max(vh, disph)
        if anchor is not None:
            ax, ay = anchor
        else:
            ax, ay = vw / 2.0, vh / 2.0
        px = self.img_ox + fx * dispw - ax
        py = self.img_oy + fy * disph - ay
        if sr_w > vw:
            c.xview_moveto(min(1.0, max(0.0, px / sr_w)))
        if sr_h > vh:
            c.yview_moveto(min(1.0, max(0.0, py / sr_h)))
        self.draw_rulers()

    def _fitk(self, dw, dh, aw, ah):
        """适配倍率：整幅完整落进视口，横竖条幅同一规则。
        横幅长 > 宽时等价于按宽度铺满；竖幅长 > 高时按高度铺满——
        以前只按宽度适配，窄长的竖幅会以 1:1 显示成几千像素的长条，
        要翻十几屏才看得完，窗口大小怎么变它都不动。"""
        if dw <= 0 or dh <= 0:
            return 1.0
        return min(1.0, aw / float(dw), ah / float(dh))

    def show_full(self):
        """整幅画布：真实出图方向，一眼看出画布有多长、内容只占一小段"""
        if not self.doc:
            return
        self._mark_touched()
        self._await_orient = False          # 用户已插手，不再等判向
        self.manual_win = None
        self.zoom = 1.0
        self.var_angle.set(0)
        if self.var_crop.get():
            self.var_crop.set(False)       # 触发重绘
        else:
            self.redraw(force=True)
        self.center_on_content()

    def show_content(self):
        """放大到内容并转正阅读（朝向跟随自动识别结果）"""
        if not self.doc:
            return
        self._mark_touched()
        self._await_orient = False          # 用户已插手，不再等判向
        self.manual_win = None
        self.zoom = 1.0
        rot = self.ocr_res['rot'] if self.ocr_res and self.ocr_res.get('rot') is not None else 90
        self.var_angle.set(rot)
        if not self.var_crop.get():
            self.var_crop.set(True)
        else:
            self.redraw(force=True)

    # --------------------------------------------------------------
    def toggle_panel(self):
        """右侧详细信息面板：折叠（正立竖排标签）/ 展开"""
        self.panel_open = not self.panel_open
        if self.panel_open:
            self.side.configure(width=360)
            self.side_toggle.config(text='详细信息 ▾',
                                    font=('Microsoft YaHei UI', 9, 'bold'),
                                    pady=6)
            self.side_toggle.pack(side='top', fill='x')
            self.side_body.pack(side='top', fill='both', expand=True,
                                after=self.side_toggle)
            self.root.after(80, self.draw_profiles)
        else:
            self.side_body.pack_forget()
            self.side.configure(width=36)
            self.side_toggle.config(text='详\n细\n信\n息',
                                    font=('Microsoft YaHei UI', 11, 'bold'),
                                    pady=0)
            self.side_toggle.pack(side='top', fill='both', expand=True)
        self.redraw()

    # --------------------------------------------------------------
    def _update_filebar(self):
        """大字文件信息条：固定显示在画布顶部（横竖条幅同一位置）。
        内容 = 文件名 + 条幅尺寸（长 × 宽，米）。"""
        if not self.doc:
            return
        dpi = self.getf(self.var_dpi, DEFAULT_DPI)
        Wmm = self.doc.width_bits / dpi
        mw = self.getf(self.var_media, 0)
        mw = min(mw, Wmm) if mw > 0 else Wmm
        Lmm = self.doc.row_count / dpi

        def fm(v):
            s = ('%.2f' % (v / 1000.0)) if v < 950 else ('%.1f' % (v / 1000.0))
            return s.rstrip('0').rstrip('.')

        name = os.path.basename(self.doc.path)
        text = '%s · %s米条幅（%sm × %sm）' % (name, fm(Lmm), fm(Lmm), fm(mw))
        if text == self._filebar_key:
            return
        self._filebar_key = text
        self.filebar_lbl.config(text=text)
        self.filebar_lbl.grid(row=0, column=1, columnspan=3, sticky='ew')

    # --------------------------------------------------------------
    def open_file(self):
        p = filedialog.askopenfilename(
            title='选择 .yqf 文件',
            filetypes=[('YQF 条幅打印文件', '*.yqf'), ('所有文件', '*.*')])
        if p:
            self.load(p)

    def export_png(self):
        if self.rot_img is None:
            return
        p = filedialog.asksaveasfilename(
            title='导出 PNG', defaultextension='.png',
            initialfile=os.path.splitext(os.path.basename(self.doc.path))[0] + '.png',
            filetypes=[('PNG 图片', '*.png')])
        if not p:
            return
        self.rot_img.save(p)
        self.status.config(text='已导出 %s  %dx%d' % (p, self.rot_img.size[0], self.rot_img.size[1]))

    # --------------------------------------------------------------
    def load(self, path):
        try:
            doc = Doc(path)
        except Exception as e:
            messagebox.showerror('打不开', '%s\n\n%s' % (path, e))
            return
        self.doc = doc
        self.manual_win = None
        self._scan_dir(path)
        n = len(self.files)
        self.root.title('YQF 条幅打印预览器 — %s%s'
                        % (os.path.basename(path),
                           '' if n <= 1 else '  (%d/%d)' % (self.fidx + 1, n)))
        dpi = self.getf(self.var_dpi, DEFAULT_DPI)
        self._prog_set = True               # 程序赋值不触发输入框防抖重渲染
        try:
            self.var_blen.set(str(int(round(doc.row_count / dpi))))
        finally:
            self._prog_set = False
        # 视图状态全部重置（不携带上一个文件的裁剪/旋转/缩放）
        self._auto_applying = True
        try:
            self.manual_win = None
            self.zoom = 1.0
            if self.var_crop.get():
                self.var_crop.set(False)
            self.var_angle.set(0)
        finally:
            self._auto_applying = False
        self._user_touched = False          # 新文件重新允许自动转向
        self._filebar_key = None
        self._update_filebar()
        self._ocr_start(doc)                # 识别线程与首帧渲染并行
        # 首帧等判向结果出来再显示：以前先按文件原始方向（竖放长条）立即显示，
        # 横幅等判向完成又转成横向，看起来"先竖后横"闪一下。
        # 现在清掉旧画面，等判向直接显示正确方向；识别卡住 4.5 秒后兜底显示。
        self.win_ = None
        self.base_raw = None
        self.base = None
        self.rot_img = None
        self.photo = None
        if self.item is not None:
            self.canvas.delete(self.item)
            self.item = None
        self.canvas.delete('orienthint')
        self.show_info()
        self.draw_rulers()
        self.draw_profiles()
        if HAVE_NUMPY and doc.bbox:
            self._await_orient = True
            self.canvas.update_idletasks()
            self.canvas.create_text(
                max(60, self.canvas.winfo_width() // 2),
                max(40, self.canvas.winfo_height() // 2),
                text='正在识别文字方向…', fill='#e8ebf2',
                font=('Microsoft YaHei UI', 13, 'bold'), tags='orienthint')
            self.status.config(text='正在识别文字方向…（马上显示）')
            self.root.after(4500, self._orient_fallback, self.ocr_gen)
        else:
            self._await_orient = False
            self.redraw(force=True)
            self.center_on_content()

    def _orient_fallback(self, gen):
        """方向识别迟迟没出时按文件原始方向先显示（兜底）"""
        if gen != self.ocr_gen or not self.doc or self.rot_img is not None:
            return
        self._await_orient = False
        self.redraw(force=True)
        self.center_on_content()

    def _scan_dir(self, path):
        """同目录的 .yqf 列表，支持上一张 / 下一张"""
        ap = os.path.normcase(os.path.abspath(path))
        d = os.path.dirname(ap)
        fs = []
        try:
            for f in os.listdir(d):
                if f.lower().endswith('.yqf'):
                    p = os.path.join(d, f)
                    if os.path.isfile(p):
                        fs.append(os.path.normcase(p))
        except Exception:
            pass
        fs.sort(key=lambda s: os.path.basename(s).lower())
        self.files = fs if fs else [ap]
        self.fidx = self.files.index(ap) if ap in self.files else 0

    # --------------------------------------------------------------
    #  文字识别（后台线程；先出方向立即自动适应，全文识别随后补充）
    # --------------------------------------------------------------
    def _ocr_start(self, doc):
        self.ocr_gen += 1
        gen = self.ocr_gen
        self.ocr_res = None
        self.ocr_err = None
        self.ocr_full = False              # 是否已有完整文字结果（中间态只有方向）
        self.ocr_state = '识别中…' if HAVE_NUMPY else None
        self._ocr_box = (gen, None, None, 'run')   # (gen, res, err, state)  run/orient/done
        import threading
        t = threading.Thread(target=self._ocr_run, args=(doc, gen), daemon=True)
        t.start()
        self.root.after(100, self._ocr_poll, gen)

    def _ocr_run(self, doc, gen):
        try:
            from yqfocr import Recognizer, content_bitmap
            if self._rec is None:
                self._rec = Recognizer()
            cb = content_bitmap(doc)
            rot = None
            if cb is not None:
                rot = self._rec.orient(cb[0])
                if rot is not None:          # 先出方向：让查看器立刻自动适应
                    self._ocr_box = (gen, {'rot': rot}, None, 'orient')
                res = self._rec.recognize(cb[0], rot=rot)
                self._ocr_box = (gen, res if res is not None
                                 else ({'rot': rot} if rot is not None else None),
                                 None, 'done')
            else:
                self._ocr_box = (gen, None, None, 'done')
        except Exception as e:
            self._ocr_box = (gen, None, str(e), 'done')

    def _apply_title(self, res, interim=False):
        if not res or not self.doc:
            return
        base = 'YQF 条幅打印预览器 — %s' % os.path.basename(self.doc.path)
        n = len(getattr(self, 'files', []) or [])
        if n > 1:
            base += '  (%d/%d)' % (self.fidx + 1, n)
        layout = '竖条幅' if res.get('rot', 0) in (0, 180) else '横条幅'
        if interim:
            self.root.title('%s  │ %s 识别中…' % (base, layout))
            return
        lines = res.get('lines') or []
        vert = len(lines) > 1 and all(len(ln.get('chars', [])) == 1 for ln in lines)
        txt = ''.join(ln.get('text', '') for ln in lines) if vert else \
            ' / '.join(ln.get('text', '') for ln in lines)
        if len(txt) > 24:
            txt = txt[:24] + '…'
        self.root.title('%s  │ %s 文字: %s' % (base, layout, txt))

    def _ocr_poll(self, gen):
        if gen != self.ocr_gen:            # 已换了文件，丢弃
            return
        g, res, err, state = getattr(self, '_ocr_box', (gen, None, None, 'run'))
        if state == 'run':
            self.root.after(100, self._ocr_poll, gen)
            return
        self.ocr_state = None
        self.ocr_err = err
        if state == 'orient':              # 只有方向：先自动适应，标题带版式
            self.ocr_res = res
            self.ocr_full = False
            self.show_info()
            if res:
                self._apply_title(res, interim=True)
                if not self._user_touched:
                    self._auto_best_view()
        else:                              # done：完整文字结果
            self.ocr_res = res
            self.ocr_full = True
            self.show_info()
            if res:
                self._apply_title(res)
                if not self._user_touched:
                    self._auto_best_view()

    def _auto_best_view(self, rot=None):
        """整幅（幅面宽 × 全长）+ 阅读朝向；内容保持在画布上的真实位置。
        rot=None 时使用完整识别结果的朝向。"""
        if not self.doc:
            return
        if rot is None:
            if not self.ocr_res:
                return
            rot = self.ocr_res.get('rot', 90)
        if rot is None:
            return
        self._await_orient = False          # 判向已出，允许渲染
        # 已经是这个方向、也没有其它视图改动 → 不必重渲染（免闪烁）
        if (self.rot_img is not None
                and self.var_angle.get() == rot
                and not self.var_crop.get()
                and self.manual_win is None
                and self.zoom == 1.0):
            return
        self._auto_applying = True
        try:
            self.manual_win = None
            self.zoom = 1.0
            had_crop = self.var_crop.get()
            if had_crop:
                self.var_crop.set(False)            # 触发 on_opt 整幅重绘
            if self.var_angle.get() != rot:
                self.var_angle.set(rot)             # 触发 on_angle 旋转
            elif not had_crop:
                self.redraw(force=True)
            self.center_on_content()
        finally:
            self._auto_applying = False

    def goto(self, delta):
        files = getattr(self, 'files', None)
        if not files or len(files) <= 1:
            return
        i = (self.fidx + delta) % len(files)
        self.load(self.files[i])

    def getf(self, var, dflt):
        try:
            v = float(var.get())
            return v if v > 0 else dflt
        except Exception:
            return dflt

    # --------------------------------------------------------------
    def compute_win(self):
        d = self.doc
        W = d.width_bits
        H = d.row_count
        dpi = self.getf(self.var_dpi, DEFAULT_DPI)
        if self.var_crop.get() and d.bbox:
            pad = max(16, int(W / 64))
            wx0 = max(0, d.bbox[0] - pad)
            wy0 = max(0, d.bbox[1] - pad)
            wx1 = min(W, d.bbox[2] + pad)
            wy1 = min(H, d.bbox[3] + pad)
        elif getattr(self, 'manual_win', None):
            return self.manual_win
        else:
            # 整幅 = 幅面宽 × 全长（打印缓冲比幅面宽，右侧未用部分不显示）
            mw = self.getf(self.var_media, 0)
            wx0, wy0 = 0, 0
            wx1 = min(W, int(round(mw * dpi))) if mw > 0 else W
            wx1 = max(wx1, 1)
            wy1 = H
        if self.var_limit.get():
            L = self.getf(self.var_blen, 0) * dpi
            wy1 = min(wy1, max(wy0 + 1, int(round(L))))
        return (wx0, wy0, wx1, wy1)

    def redraw(self, force=False):
        if not self.doc or self._busy or getattr(self, '_await_orient', False):
            return
        self._busy = True
        try:
            self._redraw(force)
        finally:
            self._busy = False

    def _redraw(self, force=False):
        d = self.doc
        dpi = self.getf(self.var_dpi, DEFAULT_DPI)
        win_ = self.compute_win()
        cw = win_[2] - win_[0]
        chh = win_[3] - win_[1]
        if cw <= 0 or chh <= 0:
            return
        self.canvas.delete('orienthint')    # 首帧已渲染，撤掉判向提示

        if force or self.win_ != win_ or self.base_raw is None:
            import time
            t0 = time.time()
            auto = min(1.0, (self.MAXPX / float(cw * chh)) ** 0.5)
            ow = max(1, int(round(cw * auto)))
            oh = max(1, int(round(chh * auto)))
            self.base_raw = render(d, win_, ow, oh, self.var_invert.get())
            self.win_ = win_
            self.render_ms = int((time.time() - t0) * 1000)
            self.rend_scale = float(ow) / cw

        # 先算显示尺寸，框线宽按显示缩放补偿
        bw, bh = self.base_raw.size
        ang = self.var_angle.get()
        dw, dh = (bh, bw) if ang in (90, 270) else (bw, bh)
        self.canvas.update_idletasks()
        aw = max(50, self.canvas.winfo_width() - 4)
        ah = max(50, self.canvas.winfo_height() - 4)
        self.fit = self._fitk(dw, dh, aw, ah)
        k = self.fit * self.zoom
        # 单图上限同时约束两个方向：宽高各自截断会把图压扁
        if max(dw, dh) * k > self.MAXDISP:
            k = self.MAXDISP / float(max(dw, dh))
        disp_w = int(max(1, round(dw * k)))
        # 高由宽推导，避免两个方向各自取整后宽高比失真
        # （极端长宽比时 1px 取整误差在窄方向上会放大成百分之几）
        disp_h = int(max(1, round(disp_w * dh / float(dw)))) if dw else 1
        disp_sc = disp_w / float(dw)

        # 叠加幅面框 / 内容框（每次按当前显示尺寸重画，随图旋转）
        media = self.getf(self.var_media, 0) * dpi
        if self.var_media_on.get() or self.var_bbox_on.get():
            self.base = overlay(self.base_raw.copy(), d, win_, media,
                                self.var_media_on.get(), self.var_bbox_on.get(),
                                disp_sc)
        else:
            self.base = self.base_raw
        self.rot_img = self.base if ang == 0 else self.base.rotate(ang, expand=True)

        from PIL import Image
        view = self.rot_img if (disp_w, disp_h) == (dw, dh) else \
            self.rot_img.resize((disp_w, disp_h),
                                Image.NEAREST if k >= 1 else Image.BOX)

        from PIL import ImageTk
        self.photo = ImageTk.PhotoImage(view)
        # 图像小于视口时居中显示（不贴左上角）
        vw = max(50, self.canvas.winfo_width())
        vh = max(50, self.canvas.winfo_height())
        self.img_ox = (vw - disp_w) // 2 if disp_w < vw else 0
        self.img_oy = (vh - disp_h) // 2 if disp_h < vh else 0
        if self.item is None:
            self.item = self.canvas.create_image(self.img_ox, self.img_oy,
                                                 image=self.photo, anchor='nw')
        else:
            self.canvas.itemconfig(self.item, image=self.photo)
            self.canvas.coords(self.item, self.img_ox, self.img_oy)
        self.disp_w, self.disp_h = disp_w, disp_h
        self.canvas.configure(scrollregion=(0, 0, max(vw, disp_w), max(vh, disp_h)))
        self.lab_zoom.config(text='%d%%' % int(round(self.zoom * 100)))

        self.show_info()
        self.draw_profiles()
        self.draw_rulers()
        rs = getattr(self, 'rend_scale', 1.0)
        dpi = self.getf(self.var_dpi, DEFAULT_DPI)
        wx0, wy0, wx1, wy1 = self.win_
        self.status.config(
            text='位图 %dx%d（%s） 渲染 %d ms | 视图 X %s–%s mm，Y %s–%s mm | 画布 %s×%s mm | %s'
            % (self.base.size[0], self.base.size[1],
               '1:1' if rs >= 0.999 else '1:%.1f' % (1.0 / rs),
               getattr(self, 'render_ms', 0),
               self.fm(wx0 / dpi), self.fm(wx1 / dpi),
               self.fm(wy0 / dpi), self.fm(wy1 / dpi),
               self.fm(d.width_bits / dpi), self.fm(d.row_count / dpi),
               os.path.basename(d.path)))

    # --------------------------------------------------------------
    def show_info(self):
        d = self.doc
        dpi = self.getf(self.var_dpi, DEFAULT_DPI)
        t = self.info
        t.delete('1.0', 'end')

        def dw(s):                       # 显示宽度:汉字按 2 列
            return sum(2 if ord(c) > 0x2E7F else 1 for c in s)

        def sec(s):
            t.insert('end', '\n%s\n' % s, 'sec')

        def kv(k, v, tag='v'):
            t.insert('end', ' %s' % k, 'k')
            t.insert('end', ' ' * max(1, 13 - dw(k)))
            t.insert('end', '%s\n' % v, tag)

        mw = self.getf(self.var_media, 0)
        Wmm = d.width_bits / dpi
        Lmm = d.row_count / dpi
        mwm = mw if mw > 0 else Wmm

        # ---- 幅面 ----
        sec('幅面')
        kv('宽 × 长', '%.0f × %.0f mm（%.1f m）' % (mwm, Lmm, Lmm / 1000), 'h')
        kv('点阵', '%s × %s · %.0f dot/mm'
           % (format(int(round(mwm * dpi)), ','), format(d.row_count, ','), dpi))
        if Wmm - mwm > 0.5:
            kv('打印缓冲', '%.0f mm（多出 %.0f mm 不显示）' % (Wmm, Wmm - mwm))

        # ---- 内容位置（阅读方向）----
        sec('内容位置')
        if not d.bbox:
            kv('内容', '无墨迹', 'bad')
        else:
            b = d.bbox
            x0m, x1m = b[0] / dpi, b[2] / dpi
            y0m, y1m = b[1] / dpi, b[3] / dpi
            rot = self.ocr_res['rot'] if self.ocr_res else 0
            if rot in (0, 180):          # 阅读横向 = 幅宽方向
                if rot == 0:
                    left, right, top, bot = x0m, mwm - x1m, y0m, Lmm - y1m
                else:
                    left, right, top, bot = mwm - x1m, x0m, Lmm - y1m, y0m
                size = (x1m - x0m, y1m - y0m)
            else:                        # 阅读横向 = 走纸方向
                left, right = y0m, Lmm - y1m
                if rot == 90:
                    top, bot = mwm - x1m, x0m
                else:
                    top, bot = x0m, mwm - x1m
                size = (y1m - y0m, x1m - x0m)
            kv('尺寸', '%.1f × %.1f mm' % size, 'h')
            kv('距左端', '%.1f mm' % left)
            kv('距右端', '%.1f mm' % right)
            kv('距顶边', '%.1f mm' % top)
            kv('距底边', '%.1f mm' % bot)

        # ---- 文字识别 ----
        sec('文字识别')
        if self.ocr_state:
            kv('状态', self.ocr_state)
        elif not HAVE_NUMPY:
            kv('状态', '未启用（缺 numpy）', 'k')
        elif self.ocr_err:
            kv('失败', self.ocr_err[:40], 'bad')
        elif self.ocr_res and getattr(self, 'ocr_full', False):
            from yqfocr import format_report
            for k, v, tg in format_report(self.ocr_res):
                kv(k, v, tg)
            t.insert('end', ' 注：.yqf 只存点阵，以上为形状匹配推断\n', 'k')
        elif d.bbox:
            kv('状态', '识别中…')
        else:
            kv('状态', '无墨迹')

        # ---- 文件 ----
        sec('文件')
        kv('文件名', os.path.basename(d.path))
        kv('大小', '%s KB' % format(d.size // 1024, ','))
        kv('数据', '记录 %s · 位图 %s · 跳行 %d'
           % (format(len(d.records), ','),
              format(len(d.records) - d.n_cmd, ','), d.n_cmd))
        ok = (not d.bad_rows) and d.exact
        kv('校验', '行和通过 · 精确对齐' if ok
           else '%d 行异常%s' % (len(d.bad_rows),
                                 '' if d.exact else ' · 有剩余字节'),
           'ok' if ok else 'bad')

        # ---- 告警（仅有问题时显示）----
        msgs = self._warnings()
        w = self.warn
        w.delete('1.0', 'end')
        if msgs:
            w.insert('end', '\n'.join('⚠ ' + m for m in msgs))
            w.configure(bg='#fff5f5', fg='#c92a2a')
            w.pack(fill='x', padx=8, pady=(6, 2), before=self.info)
        else:
            w.pack_forget()

    # --------------------------------------------------------------
    def _warnings(self):
        d = self.doc
        if not d:
            return []
        dpi = self.getf(self.var_dpi, DEFAULT_DPI)
        mw = self.getf(self.var_media, 0)
        L = self.getf(self.var_blen, 0)
        msgs = []
        if d.bbox:
            b = d.bbox
            cw_mm = (b[2] - b[0]) / dpi
            if mw > 0:
                if cw_mm > mw:
                    msgs.append('内容宽 %.0f mm 超出幅面 %d mm，会被裁掉'
                                % (cw_mm, mw))
                if b[2] / dpi > mw:
                    msgs.append('内容右边缘 %.0f mm 超出幅面 %d mm'
                                % (b[2] / dpi, mw))
            if L > 0:
                y0 = b[1] / dpi
                y1 = b[3] / dpi
                if y0 >= L:
                    msgs.append('内容从 %.0f mm 才开始，条幅长 %d mm，打印看不到内容'
                                % (y0, L))
                elif y1 > L:
                    msgs.append('内容到 %.0f mm，超出条幅长 %d mm，截掉 %.0f mm'
                                % (y1, L, y1 - L))
        if d.bad_rows:
            msgs.append('%d 行游程总和异常，文件可能损坏' % len(d.bad_rows))
        if not d.exact:
            msgs.append('数据区解析后有剩余字节')
        return msgs

    # --------------------------------------------------------------
    # ---- 画布全景：宽度方向 / 长度方向 两个剖面 ----
    def draw_profiles(self):
        for c in (self.prof_x, self.prof_y):
            c.delete('all')
            c.update_idletasks()
        if not self.doc:
            return
        d = self.doc
        dpi = self.getf(self.var_dpi, DEFAULT_DPI)

        def bar(c, total_mm, a_mm, b_mm, view, title, unit_top):
            CW = c.winfo_width() or 330
            CH = c.winfo_height() or 64
            m = 10
            bar_y0, bar_y1 = 26, CH - 14
            s = (CW - 2 * m) / max(total_mm, 1e-9)
            X = lambda mm: m + mm * s
            c.create_text(m, 8, anchor='nw', text=title,
                          font=('Microsoft YaHei UI', 8), fill='#667085')
            c.create_text(CW - m, 8, anchor='ne', text=unit_top,
                          font=('Microsoft YaHei UI', 8), fill='#1f2328')
            # 画布
            c.create_rectangle(X(0), bar_y0, X(total_mm), bar_y1,
                               fill='#ffffff', outline='#98a2b3')
            # 幅面（仅宽度方向）
            mw = self.getf(self.var_media, 0)
            if c is self.prof_x and mw > 0:
                c.create_rectangle(X(0), bar_y0, X(min(mw, total_mm)), bar_y1,
                                   outline='#e03131', dash=(3, 2))
                c.create_text(X(min(mw, total_mm)) - 2, bar_y1 - 2, anchor='se',
                              text='幅面 %s' % self.fm(mw),
                              font=('Microsoft YaHei UI', 7), fill='#e03131')
            # 内容
            if a_mm is not None and b_mm > a_mm:
                x0, x1 = X(a_mm), X(b_mm)
                c.create_rectangle(x0, bar_y0, x1, bar_y1,
                                   fill='#1e6fd9', outline='')
                if x1 - x0 > 44:
                    c.create_text((x0 + x1) / 2, (bar_y0 + bar_y1) / 2,
                                  text='内容', font=('Microsoft YaHei UI', 7),
                                  fill='#ffffff')
                elif x1 - x0 < 3:
                    c.create_rectangle(x0 - 1, bar_y0, x1 + 1, bar_y1, fill='#1e6fd9')
                lab = '%s–%s mm' % (self.fm(a_mm), self.fm(b_mm))
                c.create_text(min(max((x0 + x1) / 2, m + 26), CW - m - 26),
                              bar_y1 + 1, anchor='n', text=lab,
                              font=('Microsoft YaHei UI', 7), fill='#1e6fd9')
            # 刻度
            steps = (1, 2, 5, 10, 20, 50, 100, 200, 500, 1000, 2000, 5000, 10000)
            want = 70.0 * total_mm / max(CW - 2 * m, 1)
            st = next((v for v in steps if v >= want), steps[-1])
            i = 0
            while i <= total_mm + 1e-9:
                x = X(i)
                c.create_line(x, bar_y1, x, bar_y1 + 3, fill='#98a2b3')
                if i % (st * 2) == 0 or st >= total_mm / 4:
                    c.create_text(x, bar_y1 + 3, anchor='n',
                                  text=('%g' % i), font=('Microsoft YaHei UI', 7),
                                  fill='#98a2b3')
                i += st
            # 当前视图
            if view:
                v0, v1 = X(view[0]), X(view[1])
                c.create_rectangle(v0, bar_y0 - 3, max(v1, v0 + 2), bar_y1 + 3,
                                   outline='#f08c00', width=2)

        wx0, wy0, wx1, wy1 = self.win_ or (0, 0, d.width_bits, d.row_count)
        bar(self.prof_x, d.width_bits / dpi,
            d.bbox[0] / dpi if d.bbox else None,
            d.bbox[2] / dpi if d.bbox else None,
            (wx0 / dpi, wx1 / dpi),
            '① 宽度方向（每个打印行）',
            '画布宽 %s mm' % self.fm(d.width_bits / dpi))
        bar(self.prof_y, d.row_count / dpi,
            d.bbox[1] / dpi if d.bbox else None,
            d.bbox[3] / dpi if d.bbox else None,
            (wy0 / dpi, wy1 / dpi),
            '② 走纸/长度方向',
            '画布长 %s mm（%s m）' % (self.fm(d.row_count / dpi),
                                      self.fm(d.row_count / dpi / 1000)))

    def fm(self, v):
        return '%.1f' % v

    def center_on_content(self):
        """整幅很长时把内容滚进视野（只动纵向，横向不动）"""
        d = self.doc
        if not d or not d.bbox or self.rot_img is None or not self.win_:
            return
        self.canvas.update_idletasks()
        dw, dh = self.rot_img.size
        disp_h = getattr(self, 'disp_h', dh)
        if disp_h <= 0:
            return
        sc = disp_h / float(dh)
        ow, oh = self.base.size
        wx0, wy0, wx1, wy1 = self.win_
        kx = ow / float(wx1 - wx0)
        ky = oh / float(wy1 - wy0)
        cx = (d.bbox[0] + d.bbox[2]) / 2.0
        cy = (d.bbox[1] + d.bbox[3]) / 2.0
        px = (cx - wx0) * kx
        py = (cy - wy0) * ky
        ang = self.var_angle.get()
        if ang == 0:
            t = py
        elif ang == 90:
            t = ow - px
        elif ang == 180:
            t = oh - py
        else:
            t = px                                  # 270
        t *= sc
        ah = max(1, self.canvas.winfo_height())
        frac = (t - ah / 2.0) / float(disp_h)
        self.canvas.yview_moveto(min(1.0, max(0.0, frac)))
        self.draw_rulers()

    def on_prof_y_click(self, ev):
        """点击长度条跳到该位置"""
        if not self.doc:
            return
        self._mark_touched()
        c = self.prof_y
        CW = c.winfo_width() or 330
        m = 10
        dpi = self.getf(self.var_dpi, DEFAULT_DPI)
        total = self.doc.row_count / dpi
        frac = (ev.x - m) / max(CW - 2 * m, 1)
        frac = min(1.0, max(0.0, frac))
        center_mm = frac * total
        wx0, wy0, wx1, wy1 = self.win_ or (0, 0, self.doc.width_bits, self.doc.row_count)
        ch = wy1 - wy0
        cy = center_mm * dpi
        y0 = int(max(0, min(self.doc.row_count - ch, cy - ch / 2.0)))
        # 保持当前视图的横向范围不变——用缓冲全宽会让横条幅点击后
        # 突然多出幅面之外的空白、内容骤缩
        self.manual_win = (wx0, y0, wx1, y0 + ch)
        if self.var_crop.get():
            self.var_crop.set(False)
        else:
            self.redraw(force=True)

    # ---- 主视图标尺 ----
    def draw_rulers(self):
        for c in (self.ruler_top, self.ruler_left):
            c.delete('all')
        if not self.doc or not self.win_ or self.rot_img is None:
            return
        d = self.doc
        dpi = self.getf(self.var_dpi, DEFAULT_DPI)
        ow, oh = self.base.size
        dw, dh = self.rot_img.size
        self.ruler_top.update_idletasks()
        self.ruler_left.update_idletasks()
        TW = self.ruler_top.winfo_width() or 600
        TH = self.ruler_top.winfo_height() or 22
        LW = self.ruler_left.winfo_width() or 52
        LH = self.ruler_left.winfo_height() or 400
        if dw <= 0 or dh <= 0:
            return
        ang = self.var_angle.get()
        wx0, wy0, wx1, wy1 = self.win_
        kx = ow / float(wx1 - wx0)
        ky = oh / float(wy1 - wy0)

        def src2rot(sx, sy):
            """源坐标(bit,row) → 旋转后图像的像素坐标"""
            px = (sx - wx0) * kx
            py = (sy - wy0) * ky
            if ang == 0:
                return px, py
            if ang == 90:
                return oh - py, px
            if ang == 180:
                return ow - px, oh - py
            return py, ow - px                      # 270

        if ang in (0, 180):
            ax, ay = ('X', 'Y')
        else:
            ax, ay = ('Y', 'X')
        span_a = ((wx1 - wx0) if ax == 'X' else (wy1 - wy0)) / dpi
        span_b = ((wy1 - wy0) if ay == 'Y' else (wx1 - wx0)) / dpi

        steps = (1, 2, 5, 10, 20, 50, 100, 200, 500, 1000, 2000, 5000, 10000)
        disp_w = getattr(self, 'disp_w', dw)
        disp_h = getattr(self, 'disp_h', dh)
        ox = self.canvas.canvasx(0)
        oy = self.canvas.canvasy(0)

        def ruler(c, c_len, img_len, base_len, span_mm, horizontal, axis, off):
            if span_mm <= 0 or img_len <= 0 or base_len <= 0:
                return
            want = 80.0 * span_mm / max(img_len, 1)
            st = next((v for v in steps if v >= want), steps[-1])
            a0 = ((wx0 if axis == 'X' else wy0) / dpi)
            a1 = ((wx1 if axis == 'X' else wy1) / dpi)
            v = (int(a0 / st) + 1) * st
            sc = img_len / float(base_len)
            while v < a1:
                if axis == 'X':
                    s0 = src2rot(v * dpi, wy0)
                    s1 = src2rot(v * dpi, wy1)
                else:
                    s0 = src2rot(wx0, v * dpi)
                    s1 = src2rot(wx1, v * dpi)
                if horizontal:
                    p = self.img_ox + (s0[0] + s1[0]) / 2.0 * sc - off
                    if -2 <= p <= c_len + 2:
                        c.create_line(p, 14, p, 20, fill='#98a2b3')
                        c.create_text(p + 2, 2, anchor='nw', text='%g' % v,
                                      font=('Microsoft YaHei UI', 7), fill='#667085')
                else:
                    p = self.img_oy + (s0[1] + s1[1]) / 2.0 * sc - off
                    if -2 <= p <= c_len + 2:
                        c.create_line(44, p, 50, p, fill='#98a2b3')
                        c.create_text(3, p, anchor='w', text='%g' % v,
                                      font=('Microsoft YaHei UI', 7), fill='#667085')
                v += st
            c.create_text(3, 2, anchor='nw', text='mm',
                          font=('Microsoft YaHei UI', 7), fill='#98a2b3')

        ruler(self.ruler_top, TW, disp_w, dw, span_a, True, ax, ox)
        ruler(self.ruler_left, LH, disp_h, dh, span_b, False, ay, oy)

    # --------------------------------------------------------------
    def associate(self):
        exe = sys.executable
        if not exe.lower().endswith('.exe'):
            messagebox.showinfo('提示', '请先打包成 exe 后再关联。\n当前解释器: %s' % exe)
            return
        try:
            import winreg
            k = winreg.CreateKey(winreg.HKEY_CURRENT_USER, r'Software\Classes\.yqf')
            winreg.SetValueEx(k, '', 0, winreg.REG_SZ, 'YQFPrintFile')
            winreg.CloseKey(k)
            k = winreg.CreateKey(winreg.HKEY_CURRENT_USER,
                                 r'Software\Classes\YQFPrintFile')
            winreg.SetValueEx(k, '', 0, winreg.REG_SZ, 'YQF 条幅打印文件')
            winreg.CloseKey(k)
            k = winreg.CreateKey(winreg.HKEY_CURRENT_USER,
                                 r'Software\Classes\YQFPrintFile\DefaultIcon')
            winreg.SetValueEx(k, '', 0, winreg.REG_SZ, '"%s",0' % exe)
            winreg.CloseKey(k)
            k = winreg.CreateKey(winreg.HKEY_CURRENT_USER,
                                 r'Software\Classes\YQFPrintFile\shell\open\command')
            winreg.SetValueEx(k, '', 0, winreg.REG_SZ, '"%s" "%%1"' % exe)
            winreg.CloseKey(k)
            messagebox.showinfo('已关联', '已把 .yqf 关联到：\n%s\n\n'
                                          '以后双击 .yqf 文件即可用本程序打开。' % exe)
        except Exception as e:
            messagebox.showerror('失败', str(e))


def _icon_path():
    if getattr(sys, 'frozen', False):
        return os.path.join(getattr(sys, '_MEIPASS',
                                    os.path.dirname(sys.executable)),
                            'yqfview.ico')
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), 'yqfview.ico')


ICON_PATH = _icon_path()


def print_ocr(path):
    """CLI：--ocr  识别文字内容/字体/字号/字距"""
    if not HAVE_NUMPY:
        sys.stderr.write('需要 numpy 才能识别\n')
        return 1
    from yqfocr import Recognizer, content_bitmap, format_report
    d = Doc(path)
    cb = content_bitmap(d)
    if cb is None:
        print('无墨迹')
        return 0
    rec = Recognizer()
    res = rec.recognize(cb[0])
    if not res:
        print('识别失败')
        return 1
    ox, oy = cb[1]
    print('== 文字识别（点阵形状匹配推断，位置为文件坐标 mm） ==')
    for k, v, _tg in format_report(res):
        print('  %-10s %s' % (k, v))
    print('  逐字符:')
    for li, ln in enumerate(res['lines']):
        for c in ln['chars']:
            alt = ' / '.join('%s(%.2f)' % (a, dv) for a, dv in c['alt'][:2])
            print('    行%d  %-2s 距离%.3f  %s  %.1f×%.1f mm  @(%s, %s) mm'
                  % (li + 1, c['ch'], c['dist'], c['font'],
                     c['w_mm'], c['h_mm'],
                     '%.1f' % ((ox + c['x0']) / 8.0),
                     '%.1f' % ((oy + c['y0']) / 8.0))
                  + ('   次选: ' + alt if c['dist'] > 0.3 else ''))
    return 0


def main():
    args = [a for a in sys.argv[1:]]
    if args and args[0] in ('--icon',):
        make_icon(args[1] if len(args) > 1 else 'yqfview.ico')
        return 0
    if args and args[0] in ('--info', '-i'):
        yqf = args[1] if len(args) > 1 else '232.yqf'
        if '--out' in args:
            i = args.index('--out')
            fn = args[i + 1] if i + 1 < len(args) else 'yqf_info.txt'
            with open(fn, 'w', encoding='utf-8') as f:
                print_info(yqf, out=f)
        else:
            print_info(yqf)
        return 0
    if args and args[0] in ('--ocr',):
        yqf = args[1] if len(args) > 1 else '232.yqf'
        return print_ocr(yqf)

    path = None
    for a in args:
        if not a.startswith('-') and os.path.isfile(a):
            path = a
            break

    try:
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass

    root = None
    try:
        from tkinterdnd2 import TkinterDnD
        root = TkinterDnD.Tk()
    except Exception:
        import tkinter
        root = tkinter.Tk()

    if not os.path.exists(ICON_PATH):
        try:
            make_icon(ICON_PATH)
        except Exception:
            pass

    Viewer(root, path)
    root.mainloop()
    return 0


if __name__ == '__main__':
    sys.exit(main())
