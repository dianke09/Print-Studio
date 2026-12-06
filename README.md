# Print Studio · 轻印

轻印是一套面向家庭的打印工作站。微信小程序通过家庭局域网访问 Mac 上的 Hub，由 Hub 使用 macOS 的 AirPrint 队列处理打印。目标设备为 Apple Silicon Mac Studio 和中国版 Brother DCP‑T735DW。当前源码包含文档打印、照片编辑和 V0.3 工具开发。

项目提供原生微信小程序、FastAPI Hub、文件上传及 PDF 预览/导出、AirPrint 探测和 macOS 部署脚本。普通 A4 打印可直接使用 Mac 队列报告的纸张和单双面方式。自动化验证见 [P0 构建验证记录](docs/p0-build-report.md)，真机验证按 [P0 验收指南](docs/p0-acceptance.md)执行。

## 在 Mac 上安装

1. 让 Brother 接入家庭网络。在 macOS「系统设置 → 打印机与扫描仪」添加设备，选用 **AirPrint**。打开一个自制 PDF，用系统预览先打印一张 A4 普通纸。
2. 准备 Apple Silicon 原生工具链、Python 3.12 和 [uv](https://docs.astral.sh/uv/)。在解压后的项目目录执行以下命令。首次安装默认只监听 Mac 本机，安装不需要 sudo。
3. 如需连接手机，以 Mac 的实际局域网 IPv4 和对应网段重新运行安装脚本。Mac 上的地址可从系统设置中的使用中网络接口查看。路由器可为 Mac 保留 DHCP 地址。

```bash
xcode-select --install # 已安装命令行工具时可跳过
uv python install 3.12
./deploy/install.sh
```

优先使用手机微信可验证的可信 TLS。Hub 绑定指定的私有 IPv4。扫码使用默认绑定 IP，证书的 SAN 需包含该 IP。若家庭 DNS 已将证书匹配的主机名解析到 Mac，可在小程序中手动输入该主机名。证书链须受手机与微信信任，证书和密钥均用 macOS 绝对路径。安装示例中的地址、网段和证书路径均需替换。

```bash
./deploy/install.sh --lan-host 192.168.1.10 --lan-cidr 192.168.1.0/24 \
  --tls-cert /absolute/path/to/fullchain.pem --tls-key /absolute/path/to/key.pem
```

若 P0 暂时只能验证 HTTP，可在可信家庭网络手动开启。手机必须确认明文风险后才发起配对。HTTP 中的文件和凭证可能被同网段成员读取或篡改。标记为敏感的上传需要本次明确授权。用自制非敏感文件验收，避免为 Hub 开启路由器端口映射。

```bash
./deploy/install.sh --lan-host 192.168.1.10 --lan-cidr 192.168.1.0/24 --allow-http
```

## 安装微信体验版并配对

1. 安装微信开发者工具，导入项目内的 `miniapp/` 目录，并将项目 AppID 改成自己的小程序 AppID。按账号后台配置对应类目、备案、体验成员及实际使用接口的隐私指引。至少覆盖选取聊天文件、相册、拍照和保存相册。保持网络域名及 HTTPS 校验开启，依据真实客户端对局域网的支持结果判断连接。
2. 在开发者工具上传代码，到小程序后台选为体验版，用 iOS、Android 各自的体验成员账号打开。记录微信客户端及基础库版本。
3. 在 Mac 终端执行下面的命令，生成 120 秒有效的配对码。小程序打开「首页 → 连接 Mac」，点「扫描配对二维码」，或在「手动配对」输入 Hub 地址与配对码，地址可查看 `ctl diagnostics` 的 `hub.baseUrl`。TLS 用 `https://`，明确开启的家庭网络 HTTP 用 `http://`。
4. 在 Mac 查看待批准会话，核对设备再确认。确认后小程序自动领取设备凭证。配对截图和日志公开分享前需遮挡配对码、设备凭证及本地网络标识。

```bash
ctl="$HOME/Library/Application Support/PrintStudio/app/deploy/ctl"
"$ctl" diagnostics
"$ctl" pair-code
"$ctl" pair-sessions
"$ctl" pair-confirm SESSION_ID
```

5. 打开「工作台 → 文件打印」，用「聊天文件」或「相册 / 拍照」选测试文件上传。多选后可以先检查清单，再上传和预览。可将 `fixtures/p0-album.png` 存到手机相册，上传后下载并保存回相册。使用 [P0 验收指南](docs/p0-acceptance.md)记录每一步。
6. 上传后点「设置打印」。在「打印设置」中选打印机、份数、页码、颜色、单双面、纸张或方向，生成预览后确认打印。每面页数和排序在「布局与排序」里调整。点「刷新打印机」可重新读取 Mac 队列。

### 小程序底部导航

| 页面 | 功能 |
|---|---|
| 首页 | 查看 Mac 连接状态，管理配对，进入文件打印。 |
| 工作台 | 打开文件打印、照片编辑、拍照扫描、PDF 工具和文件库。 |
| 我的 | 查看本机配对、收藏和打印历史，打开设置与微信隐私指引。 |

在「我的 → 设置与资料管理」中查看 Hub 状态、管理连接和清理资料。

### A4 单面和双面

升级 Mac Hub 和小程序后，在「文件打印 → 打印设置」选择 AirPrint 队列。轻印读取 Mac 系统队列提供的 A4 打印选项。队列报告的单双面信息不完整时，Hub 会按这条队列已配置的 AirPrint 地址查询设备能力。手机显示可用的选项，实际打印仍由 Mac 队列处理。A4 纵向文档的长边双面像翻书，短边双面像翻台历。要修改已经生成的预览，点「修改打印设置」再重新预览。

如果需要记录核对过的 A4 样张，可在 Mac 上用实测向导。用 `/usr/bin/lpstat -p -d` 查到队列名后，把命令中的示例名称换成实际名称。

```bash
./deploy/ctl setup-a4 --queue Brother_DCP_T735DW
```

1. 向导会列出队列可测试的 A4 纵向普通纸模式。想测试哪项，就在对应提示输入 `PRINT` 并回车。每项提交两页样张。
2. 看到正确出纸后再按提示输入 `PASS`。单面应出两张纸，双面应出一张正反面都有内容的纸。也可以加 `--mode simplex`、`--mode long` 或 `--mode short` 只测试一项。
3. 向导写入已安装 Hub 的能力配置。回到轻印点「刷新打印机」，即可读取已核对的组合。

只记录核对通过的模式。遇到未知打印结果时，在 Mac 队列和实物上确认后再决定是否重试。其他纸型、方向和精确尺寸仍可按 [AirPrint 实测步骤](docs/p0-acceptance.md#p0-c-a4-队列与实体输出)配置。

## 本地开发

在项目根目录执行下面的命令。默认公共 Hub 地址为 `http://127.0.0.1:8765`，管理服务为 `http://127.0.0.1:8766`。开发数据目录请选开发专用路径。局域网绑定、HTTP 或 TLS 选项请参阅 `python -m hub serve --help`。

```bash
uv sync --locked --group dev
uv run --locked pytest
uv run --locked python -m hub serve --data-dir ./work/p0-data
```

```bash
cd miniapp
npm ci
npm run typecheck
```

更新 Hub 接口后可重新导出 [OpenAPI](docs/openapi.json)。

```bash
uv run --locked python -m hub openapi > docs/openapi.json
```

### 文档转换

在小程序的「聊天文件」中选择 TXT 或 Office 文件。上传后可查看转换进度、取消或重试。转换完成后，可预览和下载生成的 PDF，或继续设置页码与打印参数。TXT 支持 UTF-8 和带 BOM 的 UTF-16，上限 8 MiB。

Office 支持 DOC/DOCX、XLS/XLSX 和 PPT/PPTX，需要 Linux 上通过启动检查的 LibreOffice 与 Bubblewrap。Hub 在隔离进程中执行转换。通过 `ctl diagnostics` 的 `hub.conversionMimeTypes` 查看可转换格式。Mac 或其他未通过隔离检查的环境可在本机将 Office 文件另存为 PDF 后上传。转换后请核对页数、字体和分页。

API 客户端先上传原件，再通过 `POST /api/v1/conversions` 提交原件 ID，通过 `GET /api/v1/tasks/{id}` 获取状态。成功后使用返回的 `pdfAssetId` 进行预览和打印。

### 照片编辑与相纸拼版

在小程序「工作台」打开照片编辑，从相册或相机选图。可以使用一寸、二寸等参考规格，或指定毫米、像素和 DPI。调整裁剪、方向、背景和颜色后，Hub 用原图生成 JPG 或 PNG。JPG 可指定文件大小上限，保留指定像素尺寸。照片及其派生文件使用敏感传输规则。

拼版支持 A4、英制 4R（101.6 × 152.4 mm）、公制 4R（102 × 152 mm）和 5R。选择与相纸包装一致的规格，设置张数、边距和角标，然后下载 PDF。在系统打印面板选相同纸型与 100% 实际尺寸，用 [P0 验收指南](docs/p0-acceptance.md) 中的标尺核对实物尺寸。证件照参考规格请与申请机构的要求核对。

如需自动抠图，准备具备使用许可的本地 MODNet 兼容 ONNX 模型，并从可信发布渠道核对 SHA-256。模型输入为 512 × 512 RGB，输出为对应的单通道透明度。开发环境以可选依赖运行 CPU 推理。

```bash
export PRINT_STUDIO_MATTING_MODEL=/absolute/path/to/model.onnx
export PRINT_STUDIO_MATTING_SHA256='填入可信来源提供的 SHA-256'
uv run --locked --extra matting python -m hub serve --data-dir ./data/p2-dev
```

自动抠图依赖本地模型配置。模型权重需单独准备，真实人像效果仍需在目标设备上验证。小程序中的手动裁剪、尺寸调整和透明 PNG 合成无需模型。

在 Apple Silicon Mac 上，可将校验后的模型配置保存到 LaunchAgent。已有部署先通过 `ctl backup` 备份，再在项目根目录运行安装命令。重装会保留该配置。使用 `./deploy/install.sh --disable-matting` 可停用模型并保留模型文件。

```bash
./deploy/install.sh --matting-model "$PRINT_STUDIO_MATTING_MODEL" \
  --matting-sha256 "$PRINT_STUDIO_MATTING_SHA256"
```

### 拍照扫描、PDF 工具与文件空间

在小程序「工作台」打开「拍照扫描」。拍照或导入多张图片后，可调整页序和四角，选择原色、灰度、黑白或去阴影，然后导出 PDF。纸边无法可靠识别时，Hub 使用全图作为手调起点。

PDF 工具支持合并、提取、分组拆分、页面重排与旋转、图片和 PDF 互转，以及压缩。压缩会优先处理大图并保留矢量内容。派生文件各自保存，可在「文件与历史」中打开、搜索、分类或收藏。收藏会延长文件及必要预览源件的保留期，取消收藏后恢复原有到期时间。

通过「文件与历史」查看近期打印任务。重打会使用当前队列能力生成新预览，确认后创建新任务。批量打印先为所选文件按相同设置分别生成预览，再按选择顺序提交独立任务。队列暂无可用设置时可导出 PDF。

## 连接与打印排查

| 现象 | 排查 |
|---|---|
| 手机连不上 Hub | 在 Mac 执行 `ctl status` 和 `ctl diagnostics`。检查 Mac 是否睡眠、LAN 监听地址有无变化、微信是否有本地网络权限。核对防火墙、VPN、访客网/AP 隔离和 VLAN。 |
| TLS 校验失败 | 核对输入地址、证书名称、有效期和证书链。在同一手机验证信任状态，保持微信校验开启。若切换到 HTTP，需在两端重新明确授权。 |
| 配对一直等待或配对码过期 | 执行 `ctl pair-sessions` 确认设备是否到达。若码已过期或被使用，生成新的短时码后重试。 |
| 聊天文件或照片仍选不了 | 在「首页 → 管理连接 → 连接诊断」确认显示「文件导入 3」及当前运行版本。先从「文件传输助手」选择能在微信聊天里打开的小 PDF。选完显示文件名后再点上传。记录失败提示末尾的诊断码。 |
| 选择文件或照片时报隐私声明缺失或未授权 | 在体验版对应 AppID 的后台更新「用户隐私保护指引」，声明选择聊天文件、访问相册、拍照和保存到相册所需用途。重新打开体验版后，选择文件时阅读并同意隐私指引。 |
| 从手机「文件」导入 PDF | 先把 PDF 分享或发送到微信聊天，在聊天中打开确认可读取，然后回轻印使用「聊天文件」。相册入口用于照片。 |
| Mac 能打印，小程序查不到 | 先在小程序点「刷新打印机」。在连接到的 Mac 上执行下方两条命令，核对系统队列和 Hub 的发现结果。升级时要更新 Mac 上的 Hub 和微信体验版。 |
| 打印机已出现，但没有双面 | 核对 Mac 系统打印面板在 A4 普通纸下提供哪些双面选项，更新 Hub 和小程序后刷新队列。可以先用可用的单面模式。 |
| 无可投递组合 | 核对 Mac 已添加 AirPrint 队列，可先导出 PDF。其他纸型或精确尺寸可按实测步骤配置。 |
| 队列结果未知 | 在 Mac 查看队列并人工检查纸张或任务状态。仅在确认后手工重新发起。 |
| 装纸、相册权限报错 | 核对打印机纸型、介质和进纸方式。相册权限可在微信的小程序设置和系统设置中重新开启。 |

```bash
/usr/bin/lpstat -p -d
"$HOME/Library/Application Support/PrintStudio/app/deploy/ctl" diagnostics
```

轻印通过 Mac 提交打印。iPhone 已有 PDF 时，也可以在「文件」中打开，点「分享 → 打印」。只要 iPhone 和 AirPrint 打印机在同一可达的 Wi-Fi，系统打印面板就可以尝试直接发现打印机。[Apple AirPrint 使用说明](https://support.apple.com/zh-cn/109349)

## 管理、升级和备份

数据默认放在 `~/Library/Application Support/PrintStudio/data`，日志在 `~/Library/Logs/PrintStudio`。安装的 LaunchAgent 在用户登录后运行，Mac 睡眠、关机或注销时 Hub 可能不可达。

```bash
"$ctl" diagnostics
"$ctl" devices
"$ctl" revoke DEVICE_ID
"$ctl" backup /absolute/path/PrintStudio-backup.zip
"$ctl" verify-backup /absolute/path/PrintStudio-backup.zip
"$ctl" stop
"$ctl" start
"$ctl" uninstall
```

备份会短时停止 Hub，并恢复之前的运行状态。ZIP 包含文件、SQLite 快照和已保存的打印配置，使用 SHA-256 检查完整性。备份含私密资料，请保存在可信位置。卸载会保留数据和日志。

升级时，从新版本目录运行 `./deploy/install.sh`。候选 Hub 在维护模式启动并核对本地管理服务，完成后恢复设备连接和队列。安装器保留升级前的数据目录。候选启动失败时，确认候选已停止后才恢复旧版本。安装输出会注明恢复目录。日常运行日志位于 `~/Library/Logs/PrintStudio/operations.log`，按日轮转。

### 从备份恢复

先在 Mac 上安装支持维护模式的当前版本，再运行校验和恢复命令。恢复会保留被替换的本地数据目录，重置配对凭证，并在历史中标记快照里的未完成打印任务。结果不确定的打印任务需要核对实体出纸或系统队列。

```bash
"$ctl" verify-backup /absolute/path/PrintStudio-backup.zip
"$ctl" restore /absolute/path/PrintStudio-backup.zip --confirm
```

在小程序用新配对码发起连接。通过 `ctl devices` 查找被撤销的原设备 ID，通过 `ctl pair-sessions` 核对新会话，随后在 Mac 上执行 `ctl pair-confirm SESSION_ID --recover-device DEVICE_ID`。新的凭证沿用原设备的文件归属。

### 设置与隐私

小程序「设置」可查看 Hub 状态、磁盘和功能可用性，预览清理范围，或撤销本机设备凭证。清理范围包括临时文件、照片和已结束的打印历史。收藏和活动任务引用会保留。另存的备份由使用者管理。

切换回仅本机访问时，从项目目录运行 `./deploy/install.sh --local-only`。菜单栏应用的构建与操作见 [macOS 菜单栏说明](native/menu-bar/README.md)。

文档打印和拍照扫描流程无需加载模型。设备扫描先走 macOS 系统扫描后导入的路径，远程触发须通过独立的 P0-S 验收，设备发现与能力查询可用 [本机扫描仪检测工具](native/scan-helper/README.md)。变更与限制见 [变更记录](docs/CHANGELOG.md)。
