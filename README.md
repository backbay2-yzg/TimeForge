# TimeForge v1.0.0 — 文件时间全链路修改与防还原工具

> **小白也能三步上手的 Windows 桌面文件时间修改工具（< 1 秒极速启动）。**  
> 不仅修改文件外部看到的「创建时间 / 修改时间 / 访问时间」，还能深入同步 Office、PDF、图片、音视频、ZIP 内部隐藏的时间属性，并提供「双轨独立规则与预设」「数字签名保护」「保时间复制」「保时间压缩传输」与「备份空间管理与 SHA-256 校验还原」。

⬇️ **直接下载使用（GitHub Releases）**：<https://github.com/backbay2-yzg/TimeForge/releases/latest>  
📖 **在线使用指南（GitHub Pages）**：<https://backbay2-yzg.github.io/TimeForge/>  
📦 **项目源码仓库**：<https://github.com/backbay2-yzg/TimeForge>  
📝 **更新日志**：[CHANGELOG.md](CHANGELOG.md) · ⚖️ **开源协议**：[GPL-3.0-or-later](LICENSE)

![TimeForge 主界面总览](docs/images/01-batch-home.png)

---

## 目录

- [一、普通用户直接下载（免装 Python）](#一普通用户直接下载免装-python)
- [二、1 分钟看懂：为什么普通改时间工具不够用？](#二1-分钟看懂为什么普通改时间工具不够用)
- [三、小白 3 步快速上手](#三小白-3-步快速上手)
- [四、四大核心功能与 v1.0.0 生产特性](#四四大核心功能与-v100-生产特性)
  - [1. 批量修改与检测（双轨规则 + 预设 + 筛选/重试/导出）](#1-批量修改与检测双轨规则--预设--筛选重试导出)
  - [2. 保时间复制](#2-保时间复制)
  - [3. 压缩 / 解压（跨电脑传文件不丢时间）](#3-压缩--解压跨电脑传文件不丢时间)
  - [4. 备份还原（空间管理 + 文件清单 + SHA-256 校验）](#4-备份还原空间管理--文件清单--sha-256-校验)
- [五、支持的文件格式、修改层级与安全防护](#五支持的文件格式修改层级与安全防护)
- [六、新手常见问题（FAQ）](#六新手常见问题faq)
- [七、开发者源码运行、测试与打包发布](#七开发者源码运行测试与打包发布)
- [八、项目结构与第三方开源许可](#八项目结构与第三方开源许可)

---

## 一、普通用户直接下载（免装 Python）

无需安装 Python，前往 [GitHub Releases](https://github.com/backbay2-yzg/TimeForge/releases/latest) 按需下载以下任一版本（均支持 Windows 10 / 11 64 位，并提供 `SHA256SUMS.txt` 校验）：

| 版本类型 | 文件名 | 大小 | 特点与推荐场景 |
| --- | --- | --- | --- |
| **免安装便携版（推荐）** | `TimeForge-1.0.0-win64-portable.zip` | 约 **35 MB**（解压约 79 MB） | 绿色免安装，解压后双击 `TimeForge\TimeForge.exe` 秒开（< 1 秒），拷到 U 盘即用 |
| **标准安装版** | `TimeForge-1.0.0-win64-setup.exe` | 约 **30 MB** | 向导式安装，默认免管理员权限当前用户安装（也支持系统级安装），自动创建开始菜单与可选桌面图标 |

---

## 二、1 分钟看懂：为什么普通改时间工具不够用？

很多同学遇到过这种情况：明明用普通工具改了文件夹里的时间，结果**一查还是穿帮**，或者改坏了重要文件。TimeForge 从底到顶解决 5 大核心痛点：

| 问题场景 | 普通工具的漏洞 | TimeForge 的解决方案 |
| --- | --- | --- |
| **1. 只改了外层文件时间** | Word/PDF/照片内部还存着原来的创建日期（右键「属性 → 详细信息」就能看到） | 同步改写 Office / PDF / EXIF / XMP / MP4 等**内部元数据**，并清除 PDF 旧历史轨迹 |
| **2. Windows 复制文件重置时间** | 把文件复制到新文件夹或下载后，「创建时间」会变成今天 | 开启**智能对齐基准**后自动以修改时间或内部元时间为准；提供**保时间复制** |
| **3. 发微信 / 传网盘丢失时间** | 普通压缩包解压后，「创建时间」全变成解压当天的现在时间 | 内置原生 **NTFS `0x000a` 保时间 ZIP**（也可接 7z），解压还原全部创建时间 |
| **4. 批量时间一模一样** | 一堆文件全部显示同一个精确到秒的时间，一眼假 | **双轨独立规则**（创建/修改各自设规则）+ **规则预设** + 随机抖动、按序步进、防撞秒、文件夹自然错开 |
| **5. 误改签名文件或中途损坏** | 直接覆写原文件，断电/异常损坏原件，或破坏电子发票/合同数字签名 | **原位原子写入**（失败绝不损毁原文件）+ **数字签名保护**（自动拒绝破坏签名 PDF/Office）+ **SHA-256 校验备份** |

---

## 三、小白 3 步快速上手

以最常见的需求为例：**「把一批 2023 年的文件全部改成 2024 年，保留各自的月、日、时、分、秒」**。

1. **拖入文件**：打开 TimeForge（< 1 秒启动），直接把文件或整个文件夹拖进左侧列表（或按 `Ctrl+O` / 点击 **「添加文件」/「添加文件夹」**）。软件会自动扫描外层和内部时间，标出 `含 2023` 的风险项。
2. **选择预设或微调双轨规则**：可直接套用内置 **规则预设**（如「仅改年份（保持月日时分）」），或分别独立设置「创建时间」与「修改时间」规则，左侧列表**实时预览**改完后的目标时间；输出方式默认为 **「输出到新目录」**，**绝不改动原文件**。
3. **点击「开始修改」**（或按 `Ctrl+Enter`）：运行中可随时点击 **「取消」** 安全中止；完成后可一键 **「打开输出目录」**、**「导出 CSV 报告」**、对失败项 **「一键重试」**，或点击 **「将结果打包为保时间 ZIP」** 跨电脑无损传输。

> 💡 **安心提示**：只要不选「原地修改」，软件都会把结果输出到原文件旁边的 `输出_已修改时间` 新文件夹，你的原始文件完全不受影响，可以放心反复试错。

---

## 四、四大核心功能与 v1.0.0 生产特性

### 1. 批量修改与检测（双轨规则 + 预设 + 筛选/重试/导出）

这是启动后默认进入的主界面，负责**检测旧年份残留 + 双轨计算目标时间 + 全链路原子改写**。

#### (1) 顶部导航、工具栏与 5 列文件表

- **顶栏操作**：4 大功能页切换 + **「恢复默认」** 下拉菜单（重置当前页 / 全部页面恢复默认）+ **「关于」** 弹窗（查看版本、开源许可与一键打开日志目录 `%LOCALAPPDATA%\TimeForge\logs`）。
- **工具栏与筛选**：支持 `添加文件`、`添加文件夹`、`重新检测`、`清空`、实时文件名搜索、列标题点击排序，以及状态快捷筛选（全部 / 含警告 / `仅看失败项`）、**`重试失败项`**、**`导出报告 (CSV)`** 与 **`打开输出目录`**。
- **常用快捷键**：`Ctrl+O` 添加文件、`Ctrl+Shift+O` 添加文件夹、`Ctrl+1~4` 切换四大功能页、`Ctrl+Enter` 开始批量修改、`Esc` 取消当前任务、`Delete` 移除表格选中行（支持多选）。软件自动记住窗口大小、上次目录、自定义 `7z.exe` / 备份目录路径与检测年份等偏好设置。
- **表头复选框与第 5 列状态**：点击表头左上角复选框可一键全选/反选；黄色 `含 2023 (N)` 表示外层或内部元数据残留旧年份，绿色 `正常` 表示无残留。

#### (2) 查看文件内部隐藏时间详情

**双击表格任意行的第 5 列「检测 / 状态」**（或 **右键 → 查看全链路时间详情**），弹出逐层检测窗口：

![全链路时间检测详情弹窗](docs/images/03-inspect-detail.png)

每一层（`文件系统 NTFS`、`Office 元数据`、`OOXML 内部 ZIP 条目` 等）的原始值与是否含旧年份一目了然，改完之后可再次核对是否全部变绿。

#### (3) 微调单个文件的时间

**双击某行（除状态列外的任意位置）**（或 **右键 → 手动微调此文件时间**）可单独覆盖该文件的创建/修改/访问时间：

![单文件手动微调目标时间](docs/images/04-manual-override.png)

- 实时校验「创建 ≤ 修改 ≤ 访问」顺序：若出现时间倒挂会主动高亮提醒，并可一键点击 **「自动对齐顺序」** 或 **「修改/访问对齐创建时间」** 快速修正。
- 手动指定的文件在目标时间列会显示蓝色 `[手动]` 标记；右键 **「清除手动覆盖」** 或点击 **「恢复规则计算」** 即可撤销。

#### (4) 右侧双轨独立规则、预设与「高级选项」

- **规则预设（内置 + 自定义保存）**：内置 4 套高频场景预设（「仅改年份（保持月日时分）」「工作时间随机分布（保留编辑间隔）」「统一为同一固定时间」「递增序列（按顺序间隔分布）」），并支持将当前双轨配置一键保存为**个人自定义预设**（持久化至 `%LOCALAPPDATA%\TimeForge\presets.json`）。
- **双轨独立设置**：「创建时间」与「修改时间」可各自独立选择模式（局部替换 / 时间平移 / 固定时间 / 区间随机 / 保持原时间 / 跟随创建时间并加随机编辑耗时等），灵活适配真实办公时间线。

![展开高级选项与区间随机规则](docs/images/02-batch-advanced.png)

- **防雷同分散**：支持随机抖动、顺序递增、创=改时自动生成编辑耗时、自动去重防撞秒、文件夹自然错开（父目录创建时间早于最早文件、修改时间晚于最晚文件）。
- **深度防残留**：默认开启重写 Office 内部 ZIP 条目时间、清除 PDF 增量修订与 XMP 历史轨迹、同步目录时间；检测到正文批注/修订日期时主动提示按需平移。

---

### 2. 保时间复制

直接用 Windows `Ctrl+C` / `Ctrl+V` 复制会让新副本的「创建时间」变成今天。切换到 **「保时间复制」** 可 1:1 完整保留或按双轨规则调整创建时间、修改时间、访问时间和目录结构，并支持运行中取消与一键打开目标目录：

![保时间复制界面](docs/images/05-copy-preserve.png)

---

### 3. 压缩 / 解压（跨电脑传文件不丢时间）

普通压缩包或微信/QQ/网盘传输会丢失文件「创建时间」。TimeForge 生成 `.zip` 时自动写入 **NTFS `0x000a` 与 `0x5455` 扩展时间戳头**（也支持自动识别注册表与标准目录中的 `7z.exe` 解锁 `.7z`），对方使用 7-Zip、WinRAR 或本软件的「解压还原」即可完整恢复创建时间（支持运行中安全取消）：

![压缩打包子页](docs/images/06-archive-pack.png)

![解压还原子页](docs/images/07-archive-extract.png)

---

### 4. 备份还原（空间管理 + 文件清单 + SHA-256 校验）

选择 **「原地修改」** 并勾选默认的 **「修改前自动备份」** 时，修改前会将原文件字节、文件属性（含只读/隐藏/系统）和原始 NTFS 时间完整备份至 `%LOCALAPPDATA%\TimeForge\backups`，并记录每份文件的大小与 **SHA-256 校验和**。

![备份还原界面](docs/images/08-backup-restore.png)

- 顶栏实时显示备份批次数与总占用空间，支持 **「自定义备份目录」** 与 **「打开备份目录」**。
- 选中备份记录可点击 **「查看文件清单」** 核对逐文件原路径、体积与 SHA-256；点击 **「一键还原」** 时自动核验 SHA-256 并以原子方式恢复原文件与时间戳（支持中途 **「取消还原」**，还原完成后**自动刷新主表**对应文件时间）。
- 支持 **「清理旧备份」**（仅保留最近 N 份并清理不完整孤儿快照），避免长期使用占用过多磁盘空间。

---

## 五、支持的文件格式、修改层级与安全防护

TimeForge 通过文件魔数（Magic Bytes）与扩展名双重识别，所有写操作均采用**同目录临时文件原子替换**，并内置**数字签名保护**与**符号链接/NTFS 联接点防逃逸保护**：

| 格式类别 | 支持扩展名 | 读取 / 改写与安全保护层级 |
| --- | --- | --- |
| **Office OOXML（新版）** | `.docx` `.xlsx` `.pptx` `.docm` `.xlsm` `.pptm` `.dotx` `.xltx` `.potx` 新版 `.wps` `.et` `.dps` | `docProps/core.xml`、`docProps/custom.xml`（`vt:filetime`）、ZIP 内部 XML 条目流式重写、可选正文批注/修订日期、嵌入对象（`word/embeddings/`）提示、**自动检测并保护含 `_xmlsignatures`/`vbaSignature.bin` 的签名文档**、Win32 NTFS |
| **Office OLE2（旧版）** | `.doc` `.xls` `.ppt` `.dot` `.xlt` `.pot` 旧版 `.wps` `.et` `.dps` | 复合文档 `\x05SummaryInformation` 流 FILETIME（支持 MiniFAT 小流原子修补；严格限定旧版 Office 后缀，不误伤 `.msi`/`.msg`）、Win32 NTFS |
| **PDF 文档** | `.pdf` | PDF `/Info` 字典（保留原 `/Producer`/`/Creator`）、XMP 元数据、清理 `xmpMM:History` 与增量修订历史、**自动检测并拒绝改写带数字签名的电子发票/合同（`/Perms`/`/Sig`）**、Win32 NTFS |
| **图片（无损处理）** | `.jpg` `.jpeg` `.png` `.tiff` `.tif` `.webp` | JPEG/WebP EXIF（含 `OffsetTime*` 与 UTC `GPSDateStamp`）与全量 XMP（`tiff:DateTime`、`exif:DateTimeDigitized`、`Iptc4xmpCore:DateCreated`、`dc:date` 等，完整保留 WebP `VP8X` 标志）；PNG `tIME`/`tEXt`/`zTXt`/压缩 `iTXt`；多页 TIFF 全帧与 ICC 保留；**不重编码像素**、Win32 NTFS |
| **音视频媒体** | `.mp4` `.mov` `.m4a` `.m4v` `.3gp` `.mp3` `.flac` `.ogg` | MP4/MOV `mvhd`/`tkhd`/`mdhd` 原子（v0/v1）与 UTC `©day`（自动排除 HEIC/AVIF 等非视频品牌）；MP3 ID3v2；FLAC/OGG 日期标签；原子写入、Win32 NTFS |
| **ZIP 压缩包** | `.zip` | 流式重写所有条目 DOS 时间与 NTFS `0x000a`/`0x5455` 扩展头（自动清理过期 ZIP64 偏移并防路径穿越与 Windows 保留设备名）、Win32 NTFS |
| **其他普通文件 & 文件夹** | 任意格式（`.txt` `.md` `.csv` 等）与目录 | Win32 API 高精度创/改/访问时间（兼容只读/隐藏/系统属性并自动恢复；安全跳过符号链接与 NTFS 联接点；目录自底向上因果错开且不破坏未选中同级文件） |

---

## 六、新手常见问题（FAQ）

**1. 为什么我在资源管理器改了时间，用 Word/WPS 或 PDF 阅读器看「文件属性」还是去年的？**  
因为系统资源管理器改的只是外层文件系统时间，文档内部还存着 `docProps/core.xml` 或 PDF `/Info`、XMP 里的创建日期。使用 TimeForge 的「批量修改」会外层 + 内层全链路同步改掉，并可双击状态列核对每一层。

**2. 改完时间后，发给微信好友或传到网盘再下载，为什么创建时间变成今天了？**  
微信、QQ、浏览器下载或常规打包都会新建文件，Windows 会赋予当前系统时间作为「创建时间」。请用 TimeForge 的 **「压缩 / 解压 → 压缩打包」** 生成保时间 `.zip` 再发送，对方用 7-Zip、WinRAR 或本软件「解压还原」即可完整恢复创建时间。

**3. 为什么某些电子发票或电子合同 PDF 提示带数字签名并拒绝修改？**  
改写带数字签名的 PDF 或 Office 文档会导致电子签章/发票校验立即失效。TimeForge 会主动检测签名标记并拒绝破坏文件；若确需处理无签名副本，请先另存或打印为无签名版本后再操作。

**4. 为什么默认提供约 35 MB 的便携版 ZIP（解压目录版）而不是单文件 EXE？**  
旧版单文件 EXE 每次双击都要往临时目录解压上百 MB 的运行库并触发杀毒软件扫描，导致启动耗时 3.5~8 秒。v1.0.0 默认改为精简 `--onedir` 目录架构（裁剪了约 65 MB 无用 Qt/图像组件 + 全链路懒加载），便携压缩包仅 **~35 MB**（解压约 **79 MB**），实测启动耗时 **< 1 秒**，同时也更符合 PySide6 LGPLv3 动态链接规范。如需单文件版本，开发者可执行 `.\build_exe.ps1 -OneFile`。

**5. 选了「原地修改」不小心改错了怎么办？**  
只要没有手动取消勾选「修改前自动备份」，打开顶部 **「备份还原」** 标签，选中对应记录点击 **「一键还原」** 即可通过 SHA-256 校验将原文件内容、属性与时间戳完整恢复。

---

## 七、开发者源码运行、测试与打包发布

> 普通用户直接下载 [GitHub Releases](https://github.com/backbay2-yzg/TimeForge/releases/latest) 即可，以下内容仅面向希望从源码运行或二次打包的开发者。

### 1. 源码运行与测试（Windows 10 / 11，Python 3.10+）

```powershell
# 1. 克隆仓库并进入目录
git clone https://github.com/backbay2-yzg/TimeForge.git
cd TimeForge

# 2. 创建虚拟环境并安装固定版本依赖
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt

# 3. 启动图形界面（也可以直接双击 run.bat）
.\.venv\Scripts\python.exe main.py

# 4. 运行全套自动化测试（63 项单元测试、安全回归、真实多线程 E2E 与无头 GUI 测试）
.\.venv\Scripts\python.exe -m pytest -q

# 5. 运行命令行版本校验与端到端冒烟自检
.\.venv\Scripts\python.exe main.py --version
.\.venv\Scripts\python.exe main.py --smoke-test
```

### 2. 一键打包便携版 ZIP 与 Inno Setup 安装包

`build_exe.ps1` 会自动执行 **全量 `pytest` 门禁 → PyInstaller 精简打包 → 冻结态 `--version` 与 `--smoke-test` 验证 → 生成便携 ZIP 与 `SHA256SUMS.txt`**：

```powershell
# 默认打包：生成 dist\TimeForge\、dist\TimeForge-1.0.0-win64-portable.zip 与 dist\SHA256SUMS.txt
.\build_exe.ps1

# 同时构建 Inno Setup 6 安装包（需本机已安装 Inno Setup 6）
.\build_exe.ps1 -BuildInstaller

# 可选：按需打包传统单文件 EXE（启动速度较目录版慢）
.\build_exe.ps1 -OneFile
```

项目已配置 GitHub Actions 工作流：
- `.github/workflows/ci.yml`：每次 Push / PR 在 `windows-latest` 自动运行 `pytest` 与无头 `--smoke-test`。
- `.github/workflows/release.yml`：推送 `v*` 标签后自动打包便携 ZIP、Inno Setup 安装包与 `SHA256SUMS.txt` 并发布至 GitHub Releases。

---

## 八、项目结构与第三方开源许可

```text
TimeForge/
├── main.py                        # 程序入口（懒加载、单实例锁、UTF-8 控制台、日志与异常捕获）
├── run.bat                        # Windows 快捷启动脚本
├── build_exe.ps1                  # 一键测试、打包、自检与发版脚本
├── TimeForge.spec                 # PyInstaller 精简打包配置（默认 --onedir，支持 TIMEFORGE_ONEFILE=1）
├── pytest.ini                     # Pytest 配置
├── requirements.txt               # 固定版本运行时依赖
├── requirements-dev.txt           # 固定版本开发/测试/打包依赖
├── LICENSE                        # GNU General Public License v3.0 (GPL-3.0)
├── CHANGELOG.md                   # 版本更新日志
├── THIRD_PARTY_LICENSES.txt       # 第三方开源组件许可清单与合规声明
├── assets/                        # 应用多分辨率图标、Win32 版本资源与 PerMonitorV2 清单
├── installer/TimeForge.iss        # Inno Setup 6 Windows 安装包脚本
├── .github/workflows/             # CI 自动化测试与 Tag 发版流水线
├── src/
│   ├── __version__.py             # 统一版本与产品元数据
│   ├── core/                      # 模型、预设、Win32 FS、规则引擎、复制、ZIP/7z、备份与格式处理器
│   └── ui/                        # 主窗口、主题、可取消后台 Worker 与各功能页/弹窗
├── tests/                         # 63 项全链路单元测试、安全回归、真实多线程 E2E 与无头 GUI 测试
└── docs/                          # GitHub Pages 在线图文指南
```

### 开源协议与第三方组件许可说明

TimeForge 采用 **GNU General Public License v3.0（GPL-3.0-or-later）** 协议开源发布，完整协议文本见根目录 [LICENSE](LICENSE)。

本工具依赖并分发多项开源组件，包括 **PySide6 / shiboken6**（LGPL-3.0-only / GPL-3.0-only，默认 `--onedir` 动态链接）、**pikepdf**（MPL-2.0 / QPDF Apache-2.0）、**Pillow**（HPND）、**piexif**（MIT）、**lxml**（BSD-3-Clause）、**olefile**（BSD-2-Clause）、**python-dateutil**（Apache-2.0 / BSD-3-Clause）以及 **mutagen**（GPL-2.0-or-later）。采用 GPL-3.0 发布可全面兼容并满足上述全部组件的许可义务，完整清单与版本信息请查看 [THIRD_PARTY_LICENSES.txt](THIRD_PARTY_LICENSES.txt)。
