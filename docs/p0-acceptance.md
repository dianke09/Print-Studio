# P0 验收指南与记录

目标配置为 Apple Silicon Mac Studio、Brother DCP‑T735DW 中国版、iOS 和 Android 微信体验版。开始前准备 A4 普通纸、4R 光面相纸、毫米刻度尺和网络连接。5R 与 Photo-L 按实际可用介质验证。样张是自制 PDF，无需使用个人文档或照片。

## 当前结果

| 编号 | 验收项 | 目标设备结果 | 证据 |
|---|---|---|---|
| P0-A | Mac 连接 AirPrint、系统预览出纸、保存队列发现信息 | Not run | 待现场记录 |
| P0-B | iOS 与 Android 体验版配对、上传、下载、保存相册 | Not run | 待现场记录 |
| P0-C | A4 彩色、黑白、单双面、指定页及两份逐份 | Not run | 待现场记录 |
| P0-D | A4 与 4R 物理尺寸、相纸装载及边距 | Not run | 待现场记录 |
| P0-E | 断线、撤销、取消、重复请求、进程异常和唤醒 | Not run | 待现场记录 |
| P0-S | 系统扫描与 ImageCaptureCore 平板/ADF 300 DPI | Not run | 待现场记录 |
| P0-F | 汇总实测配置、报告、标尺和连接结论 | Not run | 依赖 P0-A 至 P0-E |

当前开发环境为 Linux x86_64。目标 Mac、Brother 和手机体验版待现场验证。自动化结果可通过 README 中的测试命令复验，实机结果逐条填写 Pass、Fail 或 Not run。

记录 macOS 版本及构建号、处理器架构、Brother 地区型号及固件、队列名称和连接方式。每部手机单独记录系统版本、微信客户端版本、基础库版本、体验版版本、网络类型、HTTP/TLS、测试时间、首张预览用时和错误码。截图、日志及队列 URI 对外提供前脱敏，实际运行配置留在 Mac 本地。

## P0-A AirPrint 的系统链路

1. 在同一家庭网内添加 AirPrint 队列。在 macOS 系统预览中打开 `fixtures/p0-print-a4.pdf` 并打印一张 A4 测试页。
2. 记下实物颜色、方向和尺寸。用操作系统的队列窗口核对任务状态。
3. 在 Mac 执行以下命令。把 `QUEUE` 改成设备实际队列名，保留本机探测输出用于填写运行时能力配置。

```bash
ctl="$HOME/Library/Application Support/PrintStudio/app/deploy/ctl"
"$ctl" diagnostics
"$ctl" airprint-evidence --queue QUEUE > airprint-evidence.json
"$ctl" probe inspect --queue QUEUE > capability-profile.draft.json
```

可以在本地对照 macOS 的 `lpstat -p -d`、`lpstat -v`、`lpoptions -p QUEUE -l`。如能查询 IPP 属性，记录 `media-supported`、`media-col-database`、`sides-supported`、`print-color-mode-supported`、`print-scaling-supported`、`job-creation-attributes-supported`、`printer-state-reasons` 和实际可打印边距。保留不可读属性为未知。通过条件为系统预览实际出纸，并存有队列与能力记录。

## P0-B 微信真机与家庭局域网

在 iOS、Android 各执行一遍。安装体验版后保持开发者工具的网络与 HTTPS 校验开启。

1. 将手机和 Mac 连同一可信网络，检查微信的局域网权限。通过扫码配对，等待 Mac 上手动批准并确认小程序获得连接。另用配对新码试一次手动输入地址。
2. 通过聊天文件选择 6 页样张，上传后核对页数，查看第 1 页和第 5 页。中断一次上传，确认可重新选择或重试。下载并打开样张对照页数与内容。
3. 把 `fixtures/p0-album.png` 存入手机相册，选择该 PNG 上传，下载并尝试「保存相册」。分别验证同意、拒绝权限后再开启，以及把小程序放后台再返回。
4. 测试体验版请求必须记录 `wx.request`、`wx.uploadFile`、`wx.downloadFile`、聊天文件选择、`wx.saveImageToPhotosAlbum` 的实际结果。拒绝局域网权限、换到访客网络或不同网段时检查错误提示。
5. 如使用 HTTP，记录首次连接的明文危险确认。上传标记为敏感的测试文件，先取消本次授权确认拦截，再明确授权一次，确认下次仍需明确授权。TLS 配置下检查证书验证并记录连接结果。
6. 试过期码、已经使用的二维码、另一设备下载已上传文件和本机撤销已配对设备。对照客户端错误及 Hub 诊断日志。

通过条件为两个平台均完成完整 LAN 文件链路，失败路径能明确提示下一步。仅能在开发者工具模拟器复现时，体验版真机项继续记录为 Not run 或 Fail，按现象填写。

## P0-C A4 队列与实体输出

先用本机探测命令验证实际 CUPS 选项。在项目根目录执行下面的命令可让选定队列处理自制 PDF。每次提交前确认正确的设备、纸型和任务选项，将 `OPTION_KEY=OPTION_VALUE` 替换为实机返回的选项和值。可重复传入 `--option`。

```bash
"$ctl" probe submit --queue QUEUE --pdf "$PWD/fixtures/p0-print-a4.pdf" \
  --option OPTION_KEY=OPTION_VALUE --confirm-physical-print
"$ctl" probe status --queue QUEUE --job-id QUEUE-N
```

用 PDF 大页码核对原始顺序。用 TOP 箭头核对翻转和旋转。RGB 与黑色块用于对照彩色和黑白模式。物理结果与队列任务号都要保留。探测工具固定将一份已排好的 PDF 送入队列。验证指定页、横版和两份逐份时，先用 Hub 的版式引擎生成对应样张，再把探测命令的 PDF 路径换成样张的绝对路径。

```bash
uv run --locked python - <<'PYTHON'
from pathlib import Path
from hub.documents import compose_print_ready

work = Path("work/p0-fixtures")
work.mkdir(parents=True, exist_ok=True)
source = Path("fixtures/p0-print-a4.pdf")
cases = {
    "a4-landscape.pdf": {"orientation": "landscape"},
    "a4-selected-pages.pdf": {"pageRange": "1-3,5"},
    "a4-duplex-two-copies.pdf": {
        "pageRange": "1-5", "nUp": 2, "duplex": "long", "copies": 2,
    },
}
for name, spec in cases.items():
    print(name, compose_print_ready(source, work / name, spec))
PYTHON
```

| 场景 | 核对内容 | 结果与证据 |
|---|---|---|
| 普通纸、彩色、单面 | 1 至 6 页，六张纸，色块和页头方向正确 | |
| 普通纸、黑白、单面 | 顺序正确，色块以灰阶打印 | |
| 普通纸长边双面 | 纵向与横向各验证，页头与长边翻转一致 | |
| 普通纸短边双面 | 纵向与横向各验证，页头与短边翻转一致 | |
| 页码 `1-3,5` | 预览及实物顺序为 1、2、3、5 | |
| 奇数面、双面、两份逐份 | 选择 `1-5` 且 2 合 1，每份三面并补一空白面，两份共四张，份与份分开 | |
| 队列取消与完成 | 记录任务号、队列状态和已出纸页数 | |

以探测输出 `capability-profile.draft.json` 及 [配置样例](../config/printers/capability-profile.example.json) 为底稿填写配置。

- 保留探测得到的 `queueName`、`queueUri`、`macOS` 和 `fingerprint`。将 `verifiedAt` 填为包含时区的 ISO 8601 实测时间。
- 在 `verifiedCombinations` 为每个实测通过的组合填写 `spec`、`options` 和 `evidence`。每个 `spec` 都包含 `paper`、`mediaType`、`tray`、`colorMode`、`duplex`、`quality`、`scale`、`borderless`、`orientation`。
- `options` 填写实测的 CUPS 键值，明确队列纸型、单双面及禁用额外缩放的设置。验证黑白/彩色、非默认介质或非默认纸盒时记录其对应键值。`evidence` 引用本地记录，关联任务号、实物和测量。
- 将结果保存到 Mac 本地 `~/Library/Application Support/PrintStudio/data/capability-profile.json`。设备固件、macOS 或队列更新后先移出原配置，再重验关键组合。

在小程序刷新能力，选通过的组合重新预览并提交，再对照纸数、页序、方向和状态。队列接受、队列完成和确认实体出纸分别记录。

## P0-D 相纸与标尺

| 文件 | 纸张 | 参考矩形 |
|---|---|---|
| `fixtures/calibration-a4.pdf` | A4，210 × 297 mm | 100 × 50 mm |
| `fixtures/calibration-4r-inch.pdf` | 4 × 6 英寸，101.6 × 152.4 mm | 60 × 40 mm |
| `fixtures/calibration-4r-metric.pdf` | 4R 公制，102 × 152 mm | 60 × 40 mm |

1. 核对相纸外包装、宽高、队列介质尺寸和实际装纸方向。根据适用尺寸选择对应样张。
2. 用有边距、单面、实际尺寸打印。确认驱动的缩放、自动旋转、无边距扩张与拼版设置和测试目的吻合。分别记录 A4 和 4R 的实际宽高及四边可打印范围。
3. 测量矩形线条中心间的宽高。记录参考宽/实测宽和参考高/实测高，用于后续标定。误差超过 2% 时先检查驱动缩放与纸型。经校准的证件照宽高误差 ≤0.5 mm 属于后续实物验收目标。
4. 若队列支持无边距，单独打印并记录扩张、裁切及测量结果。核对 Photo-2L（5R）及 Photo-L 手动进纸。Photo-L 按机器和队列的可用行为逐张确认。未经验证的附加纸型保持禁用。

| 记录 | 值 |
|---|---|
| 样张与测试时间 | |
| 纸张宽高、介质、来源、质量和有/无边距 | |
| 队列/固件/能力版本、有效打印参数 | |
| 实测矩形宽、高和四边边距（mm） | |
| 宽高偏差与比例 | |
| 实物照片或测量记录路径 | |

## P0-E 故障与恢复

使用自制样张，并在 Mac 打印队列旁观察。保留一个确认前的预览和对应任务号，记录页数、状态和实物。

| 情形 | 预期行为 | 结果与证据 |
|---|---|---|
| 快速双击、响应丢失后使用原幂等键重试 | 返回同一个任务号，队列只接收一次 | |
| 取消尚未派发的任务 | 取消后停止派发 | |
| 系统受理后取消 | 分别记录取消状态和已出纸纸张 | |
| 缺纸、打印机离线再上线 | 核对队列与任务提示，恢复期间无二次提交 | |
| dispatching 阶段 Hub 意外退出 | 重启后按任务名和队列线索核对，无法确认则显示 Unknown 并等人工检查 | |
| 手机断网、重连或切回前台 | 恢复已确认任务的状态 | |
| Mac 锁屏、睡眠及唤醒，重启，局域网 IP 变化 | 记录可达性与重连过程，检查是否需要手动更新地址 | |
| 配对重放和撤销 | 过期或已使用的配对码不可再用，撤销后的设备不可访问文件 | |

对未知结果只在检查过队列和实物后人工重新发起打印。重新发起后记录新任务号。

## P0-S 条件项与 P0-F 结论

先在 macOS「打印机与扫描仪 → 打开扫描仪」或「图像捕捉」测试平板单页、ADF 多页、彩色 300 DPI、取消和空纸情况。系统扫描输出可导入当前文件流程。使用 [本机扫描仪检测工具](../native/scan-helper/README.md) 验证 ImageCaptureCore 发现、会话和进纸来源查询。P0-S 还需在登录用户会话中实测扫描启动、逐页返回、取消和部分成功。只有该链路全部实测通过才开放微信远程启动入口。

P0-F 汇总 P0-A 至 P0-E 的逐项结果、实测能力配置、实物标尺、连接结论和需要批准的 ADR。P0-S 单独判定。P0 核心通过后进入 V0.1。失败时记录可复现条件、运行版本和下一次验证方式。当前可用的 Mac 系统打印及 PDF 导出支持家庭流程。
