# YQF 条幅打印预览器

逆向 **`.yqf` 条幅（横幅）打印机文件格式**，并提供可视化预览工具，用于在打印前确认内容、位置与尺寸是否正确。

`.yqf` 是「绘通软件」导出到 U 盘、供条幅机直接打印的二进制文件。原软件没有预览功能，一旦内容错位或条幅长度不足，消耗的是整卷耗材。本工具直接解析该格式，还原出画布尺寸、内容位置与位图，输出与真实打印一致。

![格式](https://img.shields.io/badge/format-reverse--engineered-blue) ![platform](https://img.shields.io/badge/platform-Windows-lightgrey) ![python](https://img.shields.io/badge/python-3.9%2B-blue)

## 功能

| 工具 | 说明 |
|---|---|
| `bin/YQFViewer.exe` | 桌面预览器（单文件，免安装）。双击打开或拖入 `.yqf`，显示整幅画布、内容位置、幅面框、mm 标尺，可导出 PNG |
| `src/yqfview.py` | 桌面预览器源码（tkinter + Pillow），可自行修改后重新打包 |
| `src/yqf.py` | 命令行解析器：`info` / `png` / `runs` |
| `src/yqfocr.py` | 附加功能：从位图**推断**文字内容、字体、字号、字距 |
| `web/yqf_preview.html` | 单文件网页预览器（内嵌示例文件，双击即可在浏览器中使用） |
| `tools/set_yqf_default.bat` | 把 `.yqf` 默认打开方式设为 YQFViewer，**不修改文件图标** |

预览器关键行为：

- **默认整幅显示**（0°，真实出图方向）：1024 × 10000 mm 的长画布里，内容通常只占一小段，一眼可见位置是否正确
- **两根 1D 剖面条**：宽度方向 / 走纸方向的画布、幅面、内容位置比例
- **mm 标尺**：随旋转换轴、随滚动偏移
- **告警**：内容超出幅面宽度、内容不居中、内容超出设定条幅长、文件损坏（游程和不符）
- 旋转 0/90/180/270（文字在文件中被旋转 90° 写入，转正阅读需旋转）、缩放、反色、裁剪空白、同目录上下切换

## 快速开始

**直接用：** 双击 `bin/YQFViewer.exe`，或把 `.yqf` 文件拖进窗口，或命令行传路径：

```bat
YQFViewer.exe D:\232.yqf
```

**用源码：**

```bash
pip install pillow numpy
python src/yqfview.py samples/232.yqf
```

**命令行查信息：**

```bash
python src/yqf.py info samples/232.yqf
python src/yqf.py png  samples/232.yqf -o out.png
python src/yqf.py runs samples/232.yqf
```

示例输出（`samples/232.yqf`）：

```text
画布   8192 × 80000 dot = 1024.0 × 10000.0 mm
内容 X 1736..3712 dot = 217.0..464.0 mm
内容 Y 7024..12239 dot = 878.0..1529.9 mm
内容尺寸 247.0 × 651.9 mm
留白 左 217.0 / 右 560.0 / 前 878.0 / 后 8470.1 mm
```

## 格式速览

- 32 字节头（8 × u32 LE）：魔数 `0xF1426FDA`、分块行数、每行位宽 8192 bit、份数、加热档、速度常量 A/B、数据区长度
- 数据区：`u16 长度 + 载荷` 记录流
  - **位图行**：载荷为 u16 游程，白/黑交替（首尾均为白段），`bit14=1` 表示黑段，长度 `& 0x3FFF`；一行游程和恒等于 8192，可作为完整性校验
  - **跳行命令**：载荷仅 1 个 u16 且 `bit15=1`，跳过 `& 0x7FFF` 行空白
- 物理标定：两轴同为 **8 dot/mm**（约 203 dpi）。画布长 = 全部行数 ÷ 8，宽 = 8192 ÷ 8 = 1024 mm（打印缓冲，大于常见 700 mm 幅面）
- 位序：字节内**低位在前**

完整规格（含反汇编依据、坐标换算、校验方法）见 **[docs/yqf_format.md](docs/yqf_format.md)**。

## 目录结构

```
YQF_Repo/
├─ bin/       YQFViewer.exe          打包好的桌面预览器
├─ src/       yqfview.py             预览器（GUI）
│             yqf.py                 命令行解析
│             yqfocr.py              文字识别（推断）
│             yqf_templ.npz          识别用模板库（GB2312 + ASCII × 5 种黑体）
│             yqfview.ico
├─ tools/     set_yqf_default.bat    设为默认打开方式（不改图标）
├─ web/       yqf_preview.html       网页版预览器
├─ samples/   232.yqf 等             测试样本（仅字母 ghffg 字模，无真实内容）
└─ docs/      yqf_format.md          格式规格
              original-software/     原始软件的配置记录（不含软件本体）
```

## 关于原始软件

本仓库**不包含**「绘通软件」本体、运行库、图库与说明书——它们是第三方商业软件，著作权与商标权归其权利人，本仓库不作公开再分发。

`docs/original-software/` 只保留与格式相关的配置证据：

- `BannerSize.ini`（12 字节）：`0, 10000, 768`，其中 **10000 mm 是 8 dot/mm 标定的直接来源**（80000 行 ÷ 10000 mm）
- `PrinterSet.ini.sample`：**脱敏示例**，打印机编号与序列号已替换为占位符；字段与文件头的对应关系见该目录说明
- `FontConfig.ini`：默认字体名

软件请通过设备厂商渠道获取。

## 重新打包 exe

```bat
pip install pillow numpy pyinstaller tkinterdnd2
pyinstaller --onefile --windowed --name YQFViewer ^
  --icon src\yqfview.ico --add-data "src\yqfview.ico;." ^
  --add-data "src\yqfocr.py;." --add-data "src\yqf_templ.npz;." ^
  --collect-all tkinterdnd2 src\yqfview.py
```

## 关于文字识别

`.yqf` 只保存最终点阵，文字在导出时已栅格化，**文件内没有字体名、字号、字距等元数据**。`yqfocr.py` 把内容位图分割成字符，与 `yqf_templ.npz` 中的模板做形状比对，得出：

- 文字内容（匹配分最高者，含空格与分行检测）
- 字体（得票最多的模板字体，**近似判断**）
- 字号（由墨迹高 / em 比例反推）
- 字距（相邻字符框间隙）、行距

结果为推断而非原始数据；艺术字、图片、特殊字体置信度会明显偏低。

## 已知限制

- 8 dot/mm 的标定基于样本实测与打印机配置文件（`BannerSize.ini` 中 10000 mm 与 80000 行吻合），不同机型可能存在差异
- 画布宽度取头部硬编码的 8192 bit；若其他版本固件改变缓冲宽度，需相应调整
- 跳行命令只观察到 260 行一种取值，其他取值按 `& 0x7FFF` 通用处理
- 仅支持 Windows 桌面端（exe）；源码在 Linux/macOS 下只要有 tkinter + Pillow 也可运行

## 免责声明

本项目与「绘通软件」及其开发商无关，未使用其任何源代码。文件格式通过对样本的黑盒分析与可执行文件静态反汇编得到，仅用于个人核对打印内容。

仓库中**不含**原软件本体、运行库、商标图库与说明书，也不提供其下载；仅保留少量配置证据用于说明格式标定。相关软件、文档与商标的权利归各自权利人所有。如权利人认为本仓库任何内容不妥，请提 issue 联系，将立即移除。

## License

MIT
