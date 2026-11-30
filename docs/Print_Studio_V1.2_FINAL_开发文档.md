# Print Studio · 轻印
个人与家庭打印及影像工作站 | V1.2 FINAL · 正式开发基线（目标软件 V1.0） | 2026-11-30

## 01 产品定位与范围
**定位**：微信小程序作为手机端工作台，本地 Print Studio Hub 负责文件处理、照片推理、打印机接入和持久化。只为授权个人/家庭使用，不引入支付、订单、广告、会员、公开文件分享、门店、第三方收费 API。
**设计目标**：日常打印三步（选文件、确认预览及参数、打印）；照片编辑可随时导出或继续打印；数据默认保留在家庭电脑；故障时有可理解的提示和可操作的恢复入口。界面简洁不代表后端省略任务状态、幂等或安全控制。
|级别|纳入功能|交付约束|
|---|---|---|
|P0 验证|局域网连接、配对、打印机枚举、真实出纸|先确定真机和驱动能力|
|V0.1|文档/PDF、图片导入、预览、页码、份数、黑白、单双面、纸型|能力动态显示；PDF 导出兜底|
|V0.2|证件照、背景替换、自由尺寸、普通照片编辑、相纸拼版|不依赖付费抠图；物理尺寸可校准|
|V0.3|拍照扫描、PDF 工具、批量、历史、收藏、设备管理；设备扫描（条件项）|同一资产和任务体系；硬件扫描以 P0-S 通过为前提|
|V1.0|隐私、安全、异常恢复、安装升级、真机验收|家庭长期使用的稳定版本|
|V1.1+|远程中继、OCR、复杂混合规格拼版、手动双面辅助、AI 超分|不阻塞 V1.0；按实际使用频率迭代|
**不做**：云端强制登录、第三方云打印绑定、证件合规承诺、自动美颜换装默认开启、全量 Office 在线编辑、绕开微信平台限制。
**冻结基线**：Mac Studio（Apple Silicon ARM64）+ Brother DCP-T735DW（中国版规格为依据，实际地区/固件以实机为准）+ 微信手机小程序。禁止引入 Windows 专用组件、C#、.NET 或 WPF。本文档 V1.2 FINAL 替代 V1.0/V1.1 文档；软件首个稳定交付仍命名 V1.0。本文为设计定稿，不是实机测试报告；数值目标均须验收。变更须在 docs/adr 记录原因、影响、验证和批准，不擅自改变范围。

## 02 总体架构与技术选型
**推荐 Local-first 架构**：手机连接家庭 Wi-Fi，微信小程序通过同网段 HTTP(S) 访问 Hub；Hub 通过 macOS 已添加的 DCP-T735DW AirPrint 队列连接；直接 IPP 仅在验证后启用。无需公网服务器、域名和对象存储作为 V1.0 前置条件。电脑不在线时无法实际打印，界面需明确提示；可保存本地编辑草稿（受微信存储配额约束）。
```text
微信小程序（原生 TypeScript + WXML/WXSS）
  │  局域网 API / 上传 / 状态轮询
  ▼
Print Studio Hub（Python 3.12 / FastAPI）
  ├─ 文件资产 / SQLite / 任务调度 / 配对鉴权
  ├─ DocumentWorker：LibreOffice + pypdfium2 + pikepdf / ReportLab
  ├─ PhotoWorker：OpenCV / Pillow / ONNX Runtime
  ├─ ScanAdapter：Swift / ImageCaptureCore（条件项）
  └─ PrintAdapter：macOS CUPS / AirPrint / IPP
          │  Wi-Fi / 有线局域网 / 本地 USB
          ▼  Brother DCP-T735DW（家庭 Wi-Fi）
```
|层级|建议技术|选择理由|
|---|---|---|
|小程序|原生 TypeScript、WXML、WXSS、Canvas 2D|体积可控，减少跨端框架依赖|
|Hub|Python 3.12、FastAPI、Uvicorn、SQLite WAL、SQLAlchemy|ARM64 原生运行；持久任务与 API|
|macOS UI|SwiftUI 菜单栏应用（独立项目）|配对二维码、诊断、队列及自启动|
|照片|Python 独立 Worker + ONNX Runtime / OpenCV / Pillow|本地 ONNX；Core ML 可选，CPU 兜底|
|文档|LibreOffice CLI、pypdfium2、pikepdf、ReportLab|Office 转换、预览与矢量 PDF 排版分离|
|通信|HTTP API + 轮询；后台可选 WebSocket|小规模无需 Redis/MQTT；后台切换易恢复|
**运行方式**：macOS ARM64 优先。FastAPI 独立服务与 SwiftUI 菜单栏 UI 分离；单 Uvicorn worker，SQLite 持久化队列，重型转换/推理使用受限子进程。launchd LaunchAgent 用户登录后启动，关闭 UI 不停止服务；注销、睡眠时不可保证可用。远程版本可用出站 HTTPS 中继，不开放家庭公网端口。

## 03 网络连接、配对与设备部署
微信网络规则对同网段非本机 IP 有例外，不能笼统称真机无法访问局域网；但不同客户端、基础库、局域网权限、HTTP/TLS 与接口行为须实测。[1–3] 体验版也需配置必要隐私指引；体验权限与可用期限以账号后台为准，不承诺永久免审核。
|连接方式|优先级|操作与边界|
|---|---|---|
|扫描 Hub 二维码|默认|Hub 显示地址、hubId、短时配对随机码；小程序扫码发起配对，Hub 上确认|
|手动输入 IP:端口|必备|路由器 DHCP 地址保留；更换地址可重新发现，保持 hubId 不变|
|mDNS 局域网发现|增强|wx.startLocalServiceDiscovery 等能力真机验证，失败自动回退手输/扫码|
|公网中继|V1.1+|公网 HTTPS 合法域名、Hub 主动连中继，授权设备才能派单；无端口映射|
配对流程：二维码有效 120 秒（建议值），单次使用；Hub 界面显示发起设备，授权后发放随机设备 token；服务端只存 token 哈希，提供撤销与轮换。配对发起返回短时 sessionId 和轮询凭证，手机轮询领取一次性 token；确认操作只允许 Hub loopback 管理端。小程序不持有管理员密钥，token 仅限指定 hubId；二维码中不含长期 token。纯 LAN 模式无须把微信 AppSecret 发到手机；若远程使用 wx.login，由可信后端换取身份并与已配对用户绑定。wx.login 的 code 不能当 token 或 openid 使用。
**安全默认**：只监听指定 LAN 网卡、受信任私有网络及白名单；不向 WAN 开放、禁用 UPnP 映射；优先使用真机可验证的可信 TLS；若 P0 仅能使用 HTTP，必须由用户在 Hub 主动开启可信家庭网络模式，并在小程序首次连接时明确确认明文风险。HTTP 中 token 和文档可被同网段攻击者窃取或篡改，证件照流程、用户标记的敏感文件默认阻止 HTTP 上传；用户可选择可信 TLS、改用 Mac 本地导入，或对单次任务明确授权可信 LAN 明文传输（不得静默记住授权）；不声称系统能自动识别所有敏感内容；不自动降级、不绕过证书校验。若 LAN 权限拒绝，解释设置入口；AP 隔离、不同 VLAN、VPN、电脑睡眠、系统防火墙均有独立诊断提示。
**安装选择**：Mac 在系统设置→打印机与扫描仪添加 AirPrint 队列；DCP-T735DW 不提供独立 Mac 驱动下载。优先使用系统队列，直接 IPP 作为经验证的备选。NAS/Linux 仅在后续验证后部署。可运行于已有电脑，不要求新买设备；需常开时再评估低功耗主机。Hub 首次启动检测端口、磁盘、LibreOffice、字体、模型、打印机和防火墙，生成诊断报告。

## 04 信息架构与视觉规范
底部导航仅设四项：首页、照片、文件、设置。首页的主要入口是“文档打印”“照片打印”，其次为“证件照”“拍照扫描”“PDF 工具”；避免入口重复堆积。文件页用分段控件切换最近、收藏、作品；任务状态由首页顶部设备条及文件页记录联动。
|页面 / 路由|主要内容|主操作|
|---|---|---|
|home/index|默认打印机、在线状态、最近任务、四类快捷入口|选择文件|
|print/import|微信聊天文件、相册、拍照、常用文件、多选列表|继续|
|print/preview|分页预览、页码、纸型、方向、参数底部抽屉|立即打印|
|photo/index|证件照、尺寸调整、换背景、普通照片、拼版|选择照片|
|photo/editor|画布、参考线、裁剪/背景/尺寸/调整工具栏|保存或下一步|
|photo/layout|相纸、张数、边距、裁切线、横竖版|导出 / 打印|
|scan/editor|多页扫描、四角透视、滤镜、排序|生成 PDF|
|pdf/tools|合并、提取、旋转、图片转换、压缩|生成文件|
|library/index|资产、作品、打印记录、搜索、清理|重打 / 打开|
|settings/index|Hub、打印机、默认参数、隐私、校准、诊断|连接 / 管理|
**设计语言**：暖白 #F7F8F5 背景、深墨绿 #17352D 主按钮、#202724 正文、#68756F 辅助文字、#DDE4DF 分隔、#B42318 错误。避免渐变堆叠、厚阴影和大面积高饱和；图标统一线性 24px，圆角 12–16px，8px 栅格；页面边距 16px，正文 15–16px，标题 22–26px（按 rpx/屏宽换算）。主要触控区域不少于 44px，底部按钮避开安全区；深色模式后续可加。
**交互规范**：预览为中心，参数默认折叠高级选项；一个页面只有一个高强调主按钮。加载显示骨架/阶段进度，操作期间禁用重复提交。错误说明原因和下一步，权限拒绝不弹无限循环。状态不只靠颜色，设备名称旁显示在线/休眠/未知文字。

## 05 文档导入与标准化
|来源|接口/实现|限制及处理|
|---|---|---|
|微信聊天文件/照片|wx.chooseMessageFile，分别用 file/image 类型|用户主动选择；不能遍历任意聊天记录；客户端支持须真机验证|
|相册/相机|wx.chooseMedia，优先原图|处理权限、EXIF 方向、HEIC/大图兼容；不默认压缩打印原图|
|小程序历史/收藏|Hub assetId|文件已清理则提示重选，不假装可重打|
|外部本地文件|按客户端提供的文件选择能力|不能假设任意系统文件管理器均可访问|
支持 PDF、DOC/DOCX、XLS/XLSX、PPT/PPTX、TXT、JPG/JPEG、PNG、WebP；HEIC、TIFF、OFD 通过能力探测或后续插件，失败可提示另存 PDF/JPG。首版限单文件 50MB（若微信真机接口上限更低，以较小值为准）、单批 10 个、PDF 300 页、图像 40MP（可配置），上传进度/取消/失败重试；大文件避免 base64 和整文件内存加载。服务端校验魔数、扩展名、页数、像素、解压大小及安全路径。
**转换流水线**：上传流式写临时文件 → SHA-256/格式识别 → 安全预检 → 转换为 Canonical PDF（PDF 原件尽量保留矢量/字体）→ 记录尺寸、旋转、页数 → 生成缩略图与按需高清页预览。Office 用独立 LibreOffice profile、低权限进程、禁止宏及外部网络资源（由受控配置和隔离/网络限制共同实施，不能仅依赖 headless 参数），限定 120s 超时；失败杀进程并清理。Excel 依据打印区域、分页、隐藏工作表与纸张设置，显示转换后页数，超宽表格提供“按一页宽适配”后重新转换。PPT 默认每张幻灯片一页，不自动输出备注。缺失字体显示警告，优先安装合法字体与 Noto CJK；不保证与 Microsoft Office 像素级一致。
**预览**：缩略图长边约 240–400px，按需 1200–1600px 高清页；虚拟化列表，优先加载可视区；支持缩放、滑动、页码跳转。wx.openDocument 作为外部查看补充，不承担精确页选择和排版预览。加密 PDF 要求用户本次输入密码（不保存），签名 PDF 派生文件提示签名可能失效；原件不可修改。

## 06 打印参数、页码与版式语义
|参数|取值 / 默认|关键约束|
|---|---|---|
|printerId|默认打印机|提交时重新验证设备能力版本|
|paper/mediaType/tray|A4 / 普通纸 / 自动|A4、A5、A6、B5(JIS)、Letter、4R 等按设备能力；T735DW 禁止 A3|
|colorMode|auto / mono / color|仅展示可用值；灰度内容不代表只用黑墨|
|duplex|simplex / long / short|硬件支持才可用；不支持不静默替换|
|copies / collate|1–99 / true|逐份排序、奇数页双面份间隔离|
|pageRange / order|all、1-3,7、奇/偶页 / 正序|基于 Canonical PDF 的 1-based 页码|
|nUp / orientation|1、2、4 / auto|原内容页先选择再拼版；支持横/竖方向|
|scale / alignment|fit / actual / custom|照片默认 actual；可打印区域内居中|
|quality / borderless|normal / false|照片高质量，边缘扩张明确提示|
**默认快捷预设**：学习资料＝A4 普通纸、黑白、长边双面（已验证时，否则单面）；普通文档＝A4 普通纸、单面、彩色/自动；相纸照片＝4R、彩色、高质量、单面；证件照＝4R、彩色、高质量、实际尺寸、有边距。预设可编辑并保存为本地个人偏好。切换纸型或介质导致冲突时，解释原因、要求确认更新，绝不静默改写已确认任务。
**页码规则**：支持中文标点归一、空格、逗号和区间；默认去重升序，反向打印独立开关；非法 0、越界、倒置、空选均提示。奇偶页筛选按原始页码，不按打印纸页；自定义顺序作为显式拖拽功能。
**版式引擎**：先选原始页，再按纸张、方向和边距进行缩放、N 合 1、居中/旋转，生成不可变 PrintReady PDF。再应用设备层纸型、介质、单双面、色彩、份数、纸盒及质量。严禁 PDF 已经筛页后再次把原页码传驱动；严禁服务端已 N 合 1 后驱动重复拼版。矢量文档尽量不栅格化；灰度要求通过打印设备模式实现，可选内容级灰度仅用于导出或确有需要。
**预览一致性**：预览最终 PrintReady PDF，而非仅原文；显示内容页、输出面、每份物理纸数和总数。例：选择 1–5 页，2 合 1 得 3 面，双面每份 2 张，2 份共 4 张；多份逐份双面且输出面为奇数时，打印用 PDF 每份末尾补空白面，并按验证过的逐份策略提交；若驱动逐份不可信，服务端展开所有份并以 copies=1 提交。预览标示补白；单份允许最后一张背面自然留空。copies、collate 不允许在两层同时展开。非逐份双面默认禁用，避免页序歧义。混合纸型首版统一输出目标纸型，自动方向在 N 合 1 或双面时统一，不可打印区域/裁切必须可视化。

## 07 无线打印适配层与设备能力
抽象 IPrinterAdapter：Discover、GetCapabilities、GetStatus、Submit、QueryJob、Cancel、Reconcile。每种适配器返回相同的能力模型，未知和不支持区分；设备离线时仅显示上次能力和更新时间。打印机通过 Wi-Fi 接入家庭路由器，Hub 与其可通信；手机不需要直接连接打印机热点。
|适配器|优先顺序|实现与限制|
|---|---|---|
|IPP/IPPS|系统队列不足时备选|Get-Printer-Attributes 查询 media、sides、color、formats；仅在支持的文档格式下直接投递；不支持 PDF 则转系统队列或受支持的光栅格式|
|macOS CUPS / AirPrint|V0 首选实机路径|系统设置添加打印机；lpstat / lpoptions / IPP 查询，lp 投递 PDF，记录队列 job-id；逐项验证参数与实际出纸|
|macOS 原生打印桥（Swift/AppKit）|条件备选|仅当 CUPS CLI 无法控制已验证的系统选项时评估；仍使用 AirPrint，不假设存在独立厂商 Mac 驱动|
|PDF 导出|始终可用|输出可保存的打印就绪 PDF，由系统/其他应用手动打印；不将导出成功标记为已出纸|
IPP 属性：media-supported/media-col-database、sides-supported、print-color-mode-supported、copies-supported、printer-resolution-supported、document-format-supported、printer-state-reasons。组合能力需验证，如相纸可能不支持双面。以当前 macOS 队列和 IPP 能力为准，CUPS 的选项名须动态映射。[4–6,17]
**macOS 架构**：Hub 启动时解析并验证系统 lp、lpstat、lpoptions、cancel 的绝对路径（通常位于 /usr/bin 或 /usr/sbin）；优先结构化 IPP 查询任务状态，命令行仅作兼容路径。使用 subprocess 参数数组、shell=False、固定可执行路径及超时；不修改全局默认配置。启动时验证队列、介质、双面、色彩和 actual size；无可靠状态时标记 Unknown。Mac 锁屏、睡眠唤醒、重启恢复须实测。CUPS 示例（仅 P0 手动验证，非生产硬编码）：lp -d QUEUE -n 2 -o media=A4 -o sides=two-sided-long-edge FILE.pdf。生产按能力映射色彩、缩放、纸型及纸盒，提交前记录有效选项；优先查询 IPP print-scaling-supported、media-col-database、job-creation-attributes-supported，必要时验证 Validate-Job / ipp-attribute-fidelity（设备支持才用）。禁止把 lp 退出码 0 当作出纸成功。

### 07.1 DCP-T735DW 专项设备配置（中国地区基线）
官方确认 A4 幅面自动双面、无线打印、AirPrint 打印/扫描、150 页标准纸盒、单页手动进纸、20 页 ADF；官方纸型和介质作为保守允许列表，不代表当前 macOS 队列支持所有选项。[11–15] 不把 Windows 专用最高分辨率作为 Mac 质量承诺。
|功能/介质|默认准入规则|实际验收|
|---|---|---|
|A4 普通/再生纸|单面；自动双面仅实测通过后开放|长边、短边各测纵/横向；黑白和彩色|
|A5/A6、B5(JIS)、B6(JIS)、Letter、16K 等|仅队列与本机支持交集；默认单面|逐个核对纸型及边距；其他纸型双面须单独认证|
|4R（Photo 102×152mm / 4×6）|标准纸盒或手动进纸；相纸单面|普通相纸打印与精确尺寸校准|
|5R（Photo-2L 127×178mm / 5×7）|标准纸盒或手动进纸；单面|介质、可打印范围、尺寸实测|
|Photo-L（约 9×13cm / 3.5×5）|按中国产品页仅手动进纸；单面|提示逐张装纸；若队列不支持则导出|
|A4/4R 等无边距|仅明确通过的纸型、介质、质量组合|照片可选；证件照默认禁用；禁止与双面组合|
|墨量/纸盒余量|设备实际返回才展示|未知显示“不可读取”，不估造墨量或剩余张数|
|A3 / 相纸双面|不支持或禁止组合|前后端双重拦截|
**能力合并算法**：厂商地区配置 ∩ 系统队列能力 ∩ 已验证组合；未知属性标记 unknown 而非 true。能力状态分 declared、discovered、verified、unsupported、unknown；核心功能只有 verified 才允许实际投递。能力快照含队列 URI、固件（如可读取）、系统版本、选项映射、介质尺寸和四边边距、验证时间与 capVersion。队列、固件、macOS 更新后失效并重新验证关键组合。通过 Bonjour 添加打印机，路由器 DHCP 保留打印机/Hub IP；Mac 可有线连接路由器，无须与手机使用相同无线频段，只需可达同一 LAN。
**纸张装载**：相纸任务在确认页展示目标纸型、介质、进纸来源、装纸方向（按该机说明书/实测），用户确认已装纸才进入队列。Photo-L 手动进纸若不能自动连续进纸，则每张子任务由用户确认，默认禁止后台批量投递。换纸后重新核对打印机纸张设置；机器报尺寸不符时暂停，不能循环重发。

### 07.2 设备配置契约与投递策略
`config/printers/brother-dcp-t735dw-cn.json` 只保存出厂保守规则；运行时 `capability-profile.json` 保存实测结果，二者不能混为一谈。示例（非实测，初始均未认证）：
```json
{
  "model": "DCP-T735DW", "region": "CN", "adapter": "macos-airprint",
  "queueName": null, "capVersion": "unverified", "verifiedAt": null,
  "rules": {"denyMedia": ["A3"], "duplexDefaultMedia": ["A4"],
            "denyDuplexMediaTypes": ["glossy", "photo", "envelope"],
            "photoLTray": "manual", "idPhotoBorderless": false},
  "verifiedCombinations": [], "rawOptions": {}, "scanVerified": false
}
```
映射层依据实测键值构造 `EffectivePrintOptions`（media、media-type、media-source、sides、print-color-mode、print-quality、print-scaling、copies 等）；实际值由队列返回，避免固定写死 ColorModel 或 tray 名称。打印就绪 PDF 采用正向已旋转的页面坐标、明确 MediaBox/CropBox；驱动不重复自动旋转、fit、N 合 1 或筛页。精确尺寸无法证明时拒绝精确模式而允许普通 fit 打印或 PDF 导出。对黑白打印，设备 monochrome 模式是主要约束；喷墨机仍可能消耗彩色墨水，不作纯黑墨承诺。普通照片采用 sRGB，实际打印颜色受纸张/墨水/驱动影响，不默认二次色彩管理；禁止虚构墨量、分辨率或质量指标。

## 08 任务调度、幂等和异常恢复
```text
Prepared → Queued → Dispatching → Submitted → Printing → Completed
                 │          │          │         │
                 └── Failed / Cancelled / Unknown / NeedsAttention
```
Prepared 代表预览已冻结；Queued 等待可用设备；Dispatching 代表提交正在进行；Submitted 仅代表系统队列接受；Printing 仅在设备确有信号时显示；Completed 表示系统/设备报告完成，未取得物理出纸确认时标注“队列已完成（出纸未验证）”。未知提交结果必须进入 Unknown，不自动重打。缺纸、卡纸、脱机进入 NeedsAttention；若打印机队列正在等待恢复，不重新提交。
**幂等**：客户端每次确认生成 idempotencyKey；同 key + 同 payload 返回原 jobId，不同 payload 返回 409。SQLite 事务同时插入 Job、冻结 PDF hash、PrintSpec 和能力快照；调度器原子认领，单台打印机串行、多台有限并行。提交前持久化 attemptId/系统任务名；收到 spooler/IPP id 后立即写库。若提交后进程崩溃，先按唯一任务名、队列、时间窗口等对账；无法确认就提示用户人工检查，不能保证外部打印机严格 exactly-once。
**重试原则**：上传、转换、明确未发送的任务可自动退避重试（1/3/10 秒，最多 3 次）；已提交、可能已出纸的任务禁止自动重打。用户确认“重新打印”创建新任务及 key，保留父 jobId。取消只保证尚未提交的任务不再派发；系统取消与纸张实际出纸存在竞争，页面显示取消请求/确认/不可取消。
**批量打印**：多文件同一打印配置按指定顺序进入队列，每个文档独立任务、可单独重试；不同纸型拆任务。默认每个文件从新纸开始，保留每份页数、预计用纸；汇总状态由子任务计算。打印机离线可选择“仅保存任务”或“等待上线（最长 30 分钟）”，明确提醒可能稍后出纸；任务过期自动暂停而非突然启动。

## 09 证件照规格、图像管线与自动裁剪
尺寸以 mm 和 DPI 或指定像素为准，避免用“一寸”等名称作为唯一标识。所有常用模板为参考规格，报名/护照要求以申请机构通知为准。
|规格|物理尺寸（mm）|300 DPI 像素（四舍五入）|
|---|---|---|
|小一寸|22 × 32|260 × 378|
|一寸|25 × 35|295 × 413|
|大一寸|33 × 48|390 × 567|
|小二寸|35 × 45|413 × 531|
|二寸|35 × 53|413 × 626|
|自定义|用户输入|按 mm × DPI / 25.4 计算|
模板字段：id、version、label、widthMm/heightMm、pixelWidth/Height（可选固定值）、dpi、背景色、最大 KB、允许格式、人脸占比/头顶留白等约束来源及日期。固定像素和物理尺寸冲突时提示并明确以哪个为准。没有正式规则的比例仅为构图引导，不宣称证件合规。
**处理链**：解码原图（EXIF 旋转、ICC→sRGB）→ 人脸检测（单人正脸及关键点）→ 人像 alpha matting → 边缘去色污染、轻量羽化 → 智能裁剪/留白 → 输出透明前景及编辑参数 → 合成背景 → 原尺寸渲染。先复用 HivisionIDPhotos 的本地推理能力，封装 PhotoWorker；ARM64 ONNX Runtime CPU 为稳定基线，CoreMLExecutionProvider 实测通过后启用，失败回退 CPU。Apple Vision 人像分割可通过 Swift CLI 作为备选，质量与速度以真实照片评测为准；固定模型版本/hash，核查代码与权重许可，禁止在未同意时调用外部人脸接口。[9]
**错误与质量提示**：零人脸、多张脸、侧脸、闭眼/遮挡（有可靠模型才判定）、低清晰度、头顶截断、强逆光等提供重拍或手工裁剪建议。儿童照片不改变五官或脸型；不采集身份识别 embedding。照片原件、透明前景和成品分开保存，切换背景无需再次抠图；失败不覆盖原图。

## 10 照片编辑、尺寸调整和导出
编辑器采用非破坏性 Recipe：sourceAssetId、maskAssetId、cropNormalized、rotation、flip、scale、offset、background、adjustments、outputSpec、recipeVersion。手机 Canvas 只做交互预览，最终由 Hub 以原始分辨率重新渲染，避免手机端截图导致分辨率缩水。背景是底层、前景是 alpha 层；叠加装饰或辅助参考线仅显示在编辑层，不污染原始照片。
|工具|行为|限制|
|---|---|---|
|一键换底|白、蓝、红、浅蓝、灰及自定义色|预设颜色可编辑；严格规格用指定 RGB|
|裁剪与旋转|自由/固定比例、90°、微旋转、镜像|保留源像素；手势缩放和位置可重置|
|尺寸|mm/cm/px、DPI、锁定比例|可选裁剪、留边、拉伸（默认不建议）；尺寸变更实时预估|
|手动修补|画笔保留/擦除 mask、撤销恢复|画笔坐标归一化，支持软硬边；后端高分辨率重放|
|基础调整|曝光/亮度、对比度、饱和度、轻微锐化|默认不自动美颜；效果可对比、可一键还原|
|导出|JPG、PNG（透明）、排版 PDF|JPG 不支持透明；sRGB、EXIF 隐私清理、DPI 元数据|
**文件大小压缩**：目标 KB 模式先在指定像素尺寸下二分尝试 JPEG 质量；无法达标时告知，不自动缩小硬性规定像素。像素不足的照片显示有效 DPI/清晰度警告，放大插值不能恢复真实细节；AI 超分属于可选未来功能，不用于掩盖原图质量。
**常规照片**：4R/5R/A4、自由裁剪、留白、边框、横竖版、批量同尺寸、图片拼接（V0.3）；支持保留完整照片 Fit 和裁切填充 Fill，显示裁切区域。输出单张电子照和拼版照是两个独立资产。保存相册使用 wx.saveImageToPhotosAlbum，处理权限、下载本地临时路径；文件导出使用客户端可用的打开/分享能力，不能保证系统 AirPrint 自动弹出。

## 11 精确相纸排版与物理尺寸校准
相纸按实际包装实测、队列报告的物理尺寸和介质名称设置；DCP-T735DW 以 Brother 地区纸型表为准，若包装标称与队列尺寸冲突，提示用户并通过校准确认，不自动混用：常见 4×6 inch 为 101.6×152.4mm（300DPI 为 1200×1800px），5×7 inch 为 127×177.8mm；5寸常见 3.5×5 inch（88.9×127mm）。另有公制 102×152mm，不能与 4×6 inch 无条件混用。A4 为 210×297mm；纸张规格和可打印范围从设备配置或手动校准读取。
**排版算法**：以 mm 作为统一坐标系，usableW/H = 纸张尺寸 - 四边不可打印边距；遍历相纸横竖方向及照片 0/90° 排列，计算 cols=floor((usableW+gap)/(photoW+gap))，rows 同理；最大张数相同则优先裁切方便、对称居中。首版使用规则网格，支持指定张数、间距、对齐、裁切角标；未来混合规格用矩形装箱，不承诺最大化全局最优。
**例**：4R 101.6×152.4mm，四边各预留 3mm，间距 2mm；一寸 25×35mm。按 35×25mm 横放，每行 2 张、每列 5 张，10 张理论可排；按 25×35mm 竖放为 3×4=12 张理论可排。最终张数由实际设备有效区域、裁切线间隙和用户指定数量决定，不能固定说一寸必为 8 张。（这里的 12 张是理想网格示例，不是设备保证。）
**输出**：PDF MediaBox 使用 mm×72/25.4 转 pt，按位置嵌入照片，保留原像素与物理尺寸；PNG/JPG 使用总画布像素取整，单个矩形坐标从 mm 直接换算，避免逐张累积误差。裁切线置于照片外、必要时留裁切间距。照片实际打印默认关闭 fit、N 合 1、自动边缘扩张、无边距放大；无边距模式需提示裁切风险。
**校准页**：在 A4 输出 100×50mm 矩形和水平/垂直刻度；4R 等窄纸改用可打印区域内的 60×40mm 矩形（按实际参考长度计算比例）；打印后用尺测量，计算 scaleX=参考宽/实测宽、scaleY=参考高/实测高；按 printerId+media+mediaType+tray+quality+borderless+capVersion 保存校准。先排除驱动缩放、纸张选择错误，只有轻微可重复偏差才补偿，超 2% 应诊断而非盲调。验收目标：经校准、设备允许时证件照尺寸误差 ≤0.5mm，实际以测量为准。

## 12 扫描、PDF 工具与个人文件空间
|功能|V1.0 行为|
|---|---|
|拍照扫描|多张拍摄/导入，自动找纸边，四角手调，透视矫正，旋转，原色/灰度/黑白/去阴影，生成 PDF|
|设备扫描（条件项）|DCP-T735DW 平板 / ADF 扫描，导入 PDF/图片并进入同一编辑与文件流程；P0-S 通过才启用远程触发|
|PDF 合并/拆分|按文件排序合并，按原始页码提取，分组拆分，输出新文件|
|页面管理|拖拽重排、删除、旋转；预览确认后生成派生文件|
|图片转 PDF|多图、纸型、fit/fill、边距、质量；批量排序|
|PDF 转图片|指定页、DPI、JPG/PNG；逐页按需渲染并限制像素|
|PDF 压缩|仅按选择降低大图分辨率/质量；优先保留矢量文字；提示签名影响|
|常用文件|收藏、改名、分类/搜索、查看源文件，明确延长保留期|
|作品/历史|编辑 Recipe 重开、打印设置快照、重打、删除；文件过期时重选|
扫描算法：缩小图像 → 灰度/降噪 → Canny/轮廓拟合 → 四边形评分（面积、矩形性、边缘）→ 用户调整角点 → 原图透视变换 → 局部背景估计/自适应阈值去阴影。不能可靠识别时默认全图并进入手调；彩色学习资料默认保留色彩，不能把彩色图表强制二值化。
PDF 压缩不保证每次缩小；比较前后大小和页数，若无收益可保留原件。V1.1 可加入本地 PaddleOCR 等识别能力和可搜索 PDF，先评估模型体积、中文准确率和方向检测。不做全功能 PDF 编辑器。常用资料（例如孩子作业、练习表）可直接收藏后重打，支持文件失效提醒。敏感人像原件不因进入历史自动永久保存。

### 12.1 设备扫描专项（P0-S 独立门槛）
DCP-T735DW 可通过 macOS AirPrint 扫描。[11,15] V1.0 增加“设备扫描”入口，优先验证 Swift ImageCaptureCore（ICDeviceBrowser、ICScannerDevice、flatbed/documentFeeder functional unit）；以登录用户会话内的 Swift helper 访问设备，Hub 通过受保护的本地 IPC 发送固定参数和接收进度，不开放任意命令。设备是否可由该 API 自动发现、启动扫描及返回逐页数据须实机验证，不能把系统扫描 UI 能用等同于程序接口可用。[16]
支持 150/300/600 DPI（以设备查询交集为准），默认 300 DPI；彩色/灰度/黑白、A4、平板单页追加、ADF 单面多页（80g/m² 最多 20 页）；不承诺自动双面扫描。扫描前确认设备已放纸，打印与扫描共享设备锁，避免并发冲突。输出逐页临时图、实时页数、取消、卡纸/空进稿器/部分成功提示，保留成功页并允许继续追加；确认后生成 PDF 或 JPG/PNG。未通过 P0-S 时不提供微信远程启动按钮，保留 Mac 系统“打印机与扫描仪→打开扫描仪”/图像捕捉→本地文件导入 Hub 的流程，拍照扫描照常交付；不依赖模拟鼠标点击、不调用未公开厂商接口。

## 13 API 契约与错误约定
REST /api/v1；JSON UTF-8，上传 multipart，二进制下载；除最小 /health 与配对发起/领取接口外均需授权 token；配对确认仅管理员 loopback。任务返回 202+id，查询使用 cursor 分页；HTTP 400/401/403/404/409/410/413/422/429/503 区分语义。统一响应包含 requestId、data 或 error{code,message,retryable,details}。文件预览通过鉴权下载或短时一次用途 URL，不在 URL 中嵌入长期 token。
|接口|核心请求 / 响应|
|---|---|
|GET /health|hubId、版本、可用性、依赖状态；未认证仅最少信息|
|POST /pair / POST /pair/{id}/claim|短时随机码、会话、轮询凭证；本地批准后一次性领取 token|
|POST /admin/pair/{id}/confirm|仅 loopback 管理授权，批准或拒绝|
|GET /printers / GET /printers/{id}/capabilities|status、能力、capVersion、实际介质|
|POST /assets|multipart → assetId、sha256、size、mime|
|POST /conversions / GET /tasks/{id}|assetId、转换设置 → taskId；结果 pdfAssetId、pageCount、warning|
|GET /assets/{id}/pages/{n}|缩略图或高清页；按原始页码|
|POST /print-previews|assetId、spec、capVersion → previewId、readyAssetId、counts、warnings|
|POST /print-jobs|previewId、Idempotency-Key 请求头 → jobId、state|
|GET /print-jobs/{id} / POST /print-jobs/{id}/cancel|状态、设备任务号、取消结果|
|POST /photo/matting / POST /photo/render|sourceAssetId / recipe → taskId；mask、成品、quality warnings|
|POST /photo/layout / POST /pdf/operations|纸型、照片列表 / action、assetIds、pages → taskId|
|GET /assets/{id}/download / DELETE /assets/{id}|授权下载、删除或被引用提示|
|GET /scanners / POST /scan-jobs|能力；source、dpi、mode、size → taskId（条件项）|
|POST /tasks/{id}/cancel|取消转换、推理或扫描；返回实际取消状态|
|GET /library / POST /favorites|分页资产、收藏及分类|
|POST /print-jobs/{id}/reprint|新预览和新幂等键；重新校验当前能力|
|GET /calibrations / PUT /calibrations/{id}|按介质组合读写实测标定；版本变化使预览失效|
**典型错误码**：PAIR_EXPIRED、HUB_OFFLINE（客户端）、PRINTER_OFFLINE、CAPABILITY_CHANGED、UNSUPPORTED_MEDIA、INVALID_PAGE_RANGE、FILE_TOO_LARGE、PDF_PASSWORD_REQUIRED、FONT_MISSING（警告）、CONVERT_TIMEOUT、MULTIPLE_FACES、MODEL_UNAVAILABLE、PRINT_OUTCOME_UNKNOWN、ASSET_EXPIRED、SCAN_UNAVAILABLE、SCAN_NO_PAPER、MEDIA_CONFIRM_REQUIRED、INSECURE_TRANSPORT、PREVIEW_EXPIRED。前端按码给出重连/重选/改参数/人工检查等操作，详细堆栈只留本地诊断日志。

**契约补充**：POST /print-previews 返回 previewId、readyAssetId、readySha256、capVersion、expiresAt、contentPages、outputSides、sheetsPerCopy、totalSheets、warnings[]；大任务可先返回 202 和 taskId，完成后由 GET /tasks/{id} 取得相同结构。POST /print-jobs 以 Idempotency-Key 头和 previewId 为输入，冻结 server-side spec（不接受客户端另传纸数或路径）；确认使用手动纸盒时提交 mediaConfirmed=true。预览默认有效期 30 分钟，能力/校准版本变化即 409，过期 410；已确认任务不受预览 TTL 影响。授权失败不泄露资产存在性。GET /tasks/{id} 返回 state、phase、progress（未知可为 null）、result、error；所有写操作持久化、下载只允许已授权资产。
**幂等键约定**：UUID 随一次确认生成并保存至客户端草稿；网络超时先以同 key 查询/重试，不生成新 key。/print-jobs/{id}/reprint 返回新预览，必须重新确认后再提交。

## 14 数据模型、目录与核心契约
|SQLite 表|关键字段（所有时间 UTC）|
|---|---|
|paired_devices|id, token_hash, name, last_seen, revoked_at|
|assets|id, sha256, kind, mime, bytes, path, parent_id, expires_at, pinned|
|tasks|id, type, state, progress, input_json, output_json, error_code, updated_at|
|printers|id, adapter, endpoint, display_name, cap_json, cap_version, last_seen|
|print_previews|id, asset_id, ready_asset_id, spec_json, cap_version, counts_json, expires_at|
|print_jobs|id, device_id, preview_id, key, payload_hash, state, spool_id, attempt_id, parent_job_id, version, created_at, updated_at|
|calibrations|id, printer_id, media_key, cap_version, scale_x, scale_y, measured_at|
|scan_jobs（条件）|id, device_id, scanner_id, task_id, settings_json, state, page_count|
|job_events|id, job_id, from_state, to_state, code, timestamp|
|photo_recipes|id, source_id, mask_id, recipe_json, schema_version, result_id|
|favorites / settings|id, asset_id, title / key, value, updated_at|
约束：UNIQUE(device_id,key)、外键、索引 jobs(state,created_at)、assets(expires_at)、sha256；文件用随机 ID 命名而非用户原文件名。写入临时路径后原子 rename，再登记数据库；启动扫孤儿文件和缺失记录。迁移备份、失败回滚；任务引用未释放时不删除源文件；同文件 hash 去重时需独立引用计数与授权检查。
```json
{
  "printerId": "p01", "capVersion": "rev3", "paper": "iso_a4_210x297mm",
  "mediaType": "plain", "tray": "auto", "colorMode": "mono",
  "duplex": "long", "copies": 2, "collate": true,
  "pageRange": "1-3,7", "pageOrder": "asc", "nUp": 2,
  "orientation": "portrait", "scale": "fit", "quality": "normal",
  "borderless": false, "marginMm": [5,5,5,5]
}
```
Spec 校验：枚举强类型，服务端重算页数、纸数；设备能力变化需重新预览，不使用客户端传入的纸数或文件路径。所有 PrintReady PDF 与已确认参数以 hash/version 冻结。

## 15 项目组织与开发规范
```text
PrintStudio/
  miniapp/                 # 原生 TS + WXML/WXSS
    pages/ components/ services/ stores/ utils/ assets/
    app.ts app.json project.config.json
  hub/                   # Python package / pyproject.toml / uv.lock
    api/ schemas/         # FastAPI、Pydantic DTO、错误码
    core/ storage/        # 任务、资产、SQLite、Alembic
    documents/           # Office、PDF 渲染、排版
    printing/            # CUPS、IPP、能力映射
    photo/               # 图像处理、Recipe、推理接口
  macos/                 # SwiftUI 菜单栏、配对、诊断
  native/vision-cli/      # 可选 Swift Vision helper
  native/scan-helper/     # 条件项 ImageCaptureCore helper
  workers/photo/          # Python、本地 ONNX、模型清单
  config/                 # 规格库、默认配置、介质表
  tests/                  # 单元、集成、真机验收脚本
  deploy/ docs/ fixtures/ # 安装、自检、测试样本、ADR
```
**编码要求**：核心 Python 模块不依赖 SwiftUI、HTTP 或具体打印驱动；IAssetStore、IDocumentConverter、IPdfComposer、IPhotoProcessor、IPrinterAdapter、IJobRepository 通过 Python Protocol / 依赖注入替换。前端所有网络访问走统一 transport（LocalTransport，未来 RelayTransport）；以 hubId 区分资产缓存与登录。Editor Recipe 与 PreviewSpec 序列化、版本化，UI 不直接操作打印机参数。端点 OpenAPI + TypeScript DTO 同步，错误码生成共享枚举。
**部署**：固定依赖版本与权重 SHA-256；安装包或 zip 含依赖检测、start/stop、备份和卸载脚本；模型下载失败支持手动导入。配置与用户数据分离，升级保留数据库及文件；SwiftUI 管理端与 Hub 通过受保护的 loopback API 版本握手；不在 UI 中重复实现任务逻辑。日志按日滚动、脱敏，不记录 token、原始文档文本或人像。测试样本仅使用自制/脱敏文件。无收费 API；云远程、域名、硬件及耗材仍可能有成本。开发使用 Xcode Command Line Tools、ARM64 Python 3.12、uv（锁定 uv.lock）、微信开发者工具、LibreOffice；不依赖 Rosetta、Docker 或 CUDA。数据放 ~/Library/Application Support/PrintStudio，日志放 ~/Library/Logs/PrintStudio。LaunchAgent plist 使用绝对路径、用户权限和 KeepAlive；安装/卸载明确保留或清除数据。V0 用命令行及本地管理页完成诊断，V1 再提供 SwiftUI MenuBarExtra、APP/DMG、签名与本机 Gatekeeper 验证；个人使用不要求付费开发者账号，跨机分发另行评估签名/公证。

## 16 隐私、安全、性能和运维
**保留策略建议**：未完成上传 1h，普通临时源与转换件 24h，未收藏人像/透明层/作品 24h，打印历史元数据 30 天；收藏/用户主动保留的文件直到删除（清楚标示长期保存）。已确认并在运行的任务文件租约优先，完成后按 TTL 清理。用户可立即清理照片/历史/全部临时数据；清理 SQLite 关联、预览缓存、备份策略与 Worker 临时目录，不能承诺 SSD 或打印机内部缓存的安全擦除。
**最小权限**：Hub 独立数据目录、ACL/磁盘加密建议开启；禁止任意路径、目录穿越、任意 URL 下载及远程命令执行；文件解析器低权限、超时、进程内存/并发限制、Office 宏/外链禁用；文件内容不发第三方。配对失败限流、token 撤销；私有网络 HTTP 不用于不可信 Wi-Fi。隐私指引声明选取文件、相册、拍照、保存等实际使用接口；拒绝授权后仍能访问无需权限的页面。正式发布须重新核验主体、类目、备案和隐私要求。[2–3]
|指标|目标（待 P0/P1 实测校准）|
|---|---|
|小程序首页|已连接时常用入口 1s 内可交互，不阻塞首屏于设备查询|
|预览|10 页 PDF 首张 ≤2s（上传后）；按需渲染，不一次解码所有页|
|Office 转码|普通 20 页文档 ≤15s，超时 120s 可配置|
|证件照|普通 12MP 输入 CPU ≤15s（参考目标），Core ML 可选|
|调度|在线设备确认后 2s 内进入系统提交流程，不含出纸时间|
|资源|转换并发 1、推理并发 1，打印每队列串行；磁盘低于阈值拒收|
运维：Hub 状态页展示磁盘、队列、Worker、模型、版本；小程序切后台停止高频轮询，回前台刷新状态（打印继续由 Hub 执行）；空闲指数退避、活跃任务 1–2 秒轮询。SQLite 在线备份、定期测试恢复，敏感资产默认不自动同步公网。Mac 锁屏与显示器熄灭不等于系统睡眠；在系统设置中按需启用接电时防止自动睡眠，打印活动期间可由原生进程持有电源 assertion，任务结束释放。用户主动睡眠/注销/关机后不承诺可用；不把“网络唤醒”当默认功能。打印机唤醒等待单独测试，WoL 只做后续增强。

## 17 开发里程碑与验收矩阵
|里程碑|交付与退出条件|估算（单人工作日）|
|---|---|---|
|P0 可行性|iOS/Android 真机体验版配对/上传/下载；目标机黑白、彩色、单双面、真实尺寸、队列状态实测|3–5|
|V0.1 打印|Hub、文件转换、预览、参数、单机及 PDF 兜底；断线不重复打印|6–10|
|V0.2 照片|规格库、抠图、编辑 Recipe、输出、拼版、校准；实拍质量评审|6–10|
|V0.3 工具|拍照扫描、PDF、批量、收藏、历史；P0-S 通过则加设备扫描|6–10|
|V1.0 稳定|安装升级、备份、隐私、权限、异常恢复、真机验收|4–7|
估算合计 25–42 个工作日（不含设备扫描深度兼容工作和公网中继），非承诺工期；打印驱动和真机差异可能拉长。P0 不达标时先解决连接/驱动，不投入完整前端。每阶段交付源码、运行包、配置示例、变更记录、测试报告、已知限制。
|测试编号|场景|通过条件|
|---|---|---|
|T01|iOS/Android、体验版、不同网段、权限拒绝|同网段完整链路；失败有明确提示，不依赖开发工具关闭校验|
|T02|PDF/Word/Excel/PPT/加密/大文件|格式正确；页数、警告、超时、密码处理符合约定|
|T03|页码 1-3,7、奇偶、2/4 合 1、双面奇数、2 份|预览与实际页序、份数、纸数匹配|
|T04|打印机断线、缺纸、取消、提交后崩溃、双击|不重复派单，状态准确，未知结果人工确认|
|T05|一寸/二寸、自定义 px、4R、实际尺寸|像素及物理尺寸按公式，校准后实测目标达标|
|T06|复杂发丝、儿童、多人、低清晰度、HEIC|质量警告、编辑可恢复、失败不覆盖原件|
|T07|删除、过期、token 撤销、非法路径/文件|授权校验有效，过期无法取回，引用保护正常|
|T08|连续 50 次任务、升级/数据库恢复|无未预期重复打印、无资源持续泄漏，历史可恢复|
|T09|T735DW A4 普通纸双面、相纸、Photo-L 手动托板|长短边方向正确；相纸双面禁用；装纸提示明确|
|T10|4R 有边距/无边距、不同质量、标尺与 5 张证件照|有边距精确模式逐张宽高偏差 ≤0.5mm；无边距裁切提示正确|
|T11|ADF 10 页/平板、扫描取消、空纸、卡纸|条件项：页序准确、部分成功可恢复；未通过则按降级交付|
|T12|锁屏、睡眠、重启、IP 改变、设备权限|可恢复连接；Unknown 无自动重派；无端口公网暴露|
|T13|HTTP/TLS 切换、二维码重放、越权下载|明文风险提示、敏感文件默认拦截与逐任务授权，撤销生效，无静默降级|
|T14|微信相册保存、聊天文件未下载、回前台|文件源/导出可用；失败提示可执行；任务继续由 Hub 管理|

## 18 P0 执行清单、决策与参考资料
### 18.1 P0 开发执行与准入门槛
|步骤|执行内容|退出条件 / 记录|
|---|---|---|
|P0-A Mac/网络|Brother 接家庭 Wi-Fi；Mac 系统设置添加 AirPrint；检查实际 macOS、固件、队列 URI、IP、Bonjour|系统预览打印 A4 成功；保存 lpstat -p -d、lpstat -v、lpoptions -p QUEUE -l 和 IPP 属性（脱敏）|
|P0-B 微信真机|用体验版 iOS/Android 各测试扫码、配对、wx.request、wx.uploadFile、wx.downloadFile、聊天文件、相册保存|在关闭调试豁免后实测核心接口成功；记录基础库/客户端/网络/TLS；不以模拟器替代|
|P0-C 打印能力|生成带页码、方向箭头和色块的 6 页 PDF；测 A4 黑白/彩色、单面、长短边双面、2 份逐份、指定页 1-3,5|核对实物页序、方向、纸数和颜色；记录实际参数、队列状态及可用组合|
|P0-D 相纸|4R 光面相纸、有边距精确尺寸、Photo-2L、Photo-L 手动进纸；对有边距/无边距分别测标尺|记录实际纸宽高、边距及缩放；核心 4R/A4 精确模式达标；未验证的附加纸型关闭|
|P0-E 故障|模拟断网、缺纸、取消、提交后 Hub 崩溃、双击、休眠/唤醒|提交不确定时 Unknown，无自动重打；可恢复并解释状态|
|P0-S 设备扫描|macOS 系统扫描及 ImageCaptureCore 实机调用；平板、ADF、300 DPI、取消|通过后纳入 V0.3；失败仅降级系统扫描导入，不阻塞打印与照片|
|P0-F 结论|输出 capability-profile.json、测试记录、照片标尺、网络结论及 ADR|A/B/C/D/E 核心通过后进入 V0.1；核心失败先排障；S 单独判定|
若微信局域网连接失败，先排查基础库、系统权限、防火墙、AP 隔离、地址与 HTTPS；仍失败时不规避校验，保持 Mac 手动打印/PDF 导出降级，可信 HTTPS 中继作为独立方案重新评审，不默认购买云资源。若 AirPrint 无法实现核心双面或精确尺寸，验证直接 IPP 或原生系统打印桥后再决定；未达标不得宣称无线打印完整交付。
### 18.2 正式开发交付物与 Definition of Done
源码仓库必须包含 miniapp、hub、macos、native、config、fixtures、tests、deploy、docs；README 含 Mac ARM64 安装、微信 AppID 配置、体验版上传、打印机配置、局域网故障排查、模型安装与权限说明；交付 uv.lock、模型 SHA-256/许可清单、API OpenAPI JSON、能力配置样例、SQLite migration、自动化测试及实际机型验收报告、APP/安装卸载脚本（DMG 可选）、版本变更与已知问题。禁止将真实 AppSecret、token、个人照片、真实文档提交 Git。所有核心模块提供单元/集成测试（含 MockPrinterAdapter 模拟状态），以实机测试补足驱动和微信权限行为；模拟通过不可替代真机。每阶段发布可回滚 tag，测试报告标明 pass/fail/not run 与机器/版本；所有核心测试通过才可标记 V1.0，条件项未通过须在 UI 和 release notes 标注降级。体验版可作为个人安装渠道，但不能承诺永久免审核；根据微信账号后台配置隐私、体验成员和类目。
**最终冻结决策**：LAN 优先、macOS ARM64、TypeScript + Python/FastAPI + SwiftUI、AirPrint/CUPS 首选、本地 ONNX、SQLite、不可变 PrintReady PDF、设备真实能力驱动、持久化防重复任务。无付费 API、商业订单、默认云中转。打印机型号已确认，但实际 macOS 版本、打印机固件、队列能力、微信真机、相纸尺寸校准、扫描接口和模型质量尚未实测；这些是明确的 P0/验收任务，不是隐藏风险。
**技术参考（核对日期 2026-11-30）**：微信官方开发者页面本次无法直接打开，网络和隐私部分通过腾讯文档及可访问的文档镜像交叉核对，具体基础库/API 兼容性仍须在真机复验。
[1] 微信小程序网络文档（官方入口）：https://developers.weixin.qq.com/miniprogram/dev/framework/ability/network.html
[2] 腾讯云网络说明：https://indonesia.tencentcloud.com/zh/document/product/1219/61745
[3] 腾讯云隐私指引：https://cloud.tencent.com/document/product/1301/97930
[4] PWG IPP Everywhere：https://www.pwg.org/ipp/everywhere.html
[5] CUPS 打印选项：https://www.cups.org/doc/options.html
[6] Apple 添加打印机：https://support.apple.com/guide/mac-help/add-and-manage-printers-mh14004/mac
[7] ONNX Runtime Core ML：https://onnxruntime.ai/docs/execution-providers/CoreML-ExecutionProvider.html
[8] LibreOffice PDF CLI：https://help.libreoffice.org/latest/en-US/text/shared/guide/pdf_params.html
[9] HivisionIDPhotos：https://github.com/Zeyi-Lin/HivisionIDPhotos
[10] Apple Vision：https://developer.apple.com/documentation/vision/applying-matte-effects-to-people-in-images-and-video
[11] Brother 中国 DCP-T735DW 产品页：https://www.brother.cn/printer/fb/dcp-t735dw
[12] Brother 中文系列规格（含 DCP-T735DW）：https://support.brother.com/g/s/id/htmldoc/mfc/cv_dcpt830dw/sch/html/GUID-2A5FC4AA-2B7F-4D72-8562-24FF6A146AFD_1.html?c=cn&lang=zh&prod=dcpt835dw_cn
[13] Brother DCP-T735DW 中国支持/说明书：https://support.brother.com/g/b/manualtop.aspx?c=cn&lang=zh&prod=dcpt735dw_eu_cn
[14] Brother 添加 AirPrint（macOS）：https://support.brother.com/g/b/faqend.aspx?c=cn_ot&faqid=faq00100735_000&lang=en&prod=dcpt735dw_eu_cn
[15] Brother 使用 AirPrint 扫描（macOS）：https://origin.supportbrothercom.brother.co.jp/g/s/id/htmldoc/mfc/cv_dcpt830dw/sch/html/GUID-B063C0A5-E343-44FC-B742-82A34C9FFEA0_1.html
[16] Apple ImageCaptureCore：https://developer.apple.com/documentation/imagecapturecore/icscannerdevice
[17] PWG IPP 实施指南：https://www.pwg.org/ipp/ippguide.html
[18] Brother 支持下载（核对当前 macOS）：https://support.brother.com/g/b/downloadtop.aspx?c=cn&lang=zh&prod=dcpt735dw_eu_cn
补充来源说明：Brother 中国产品页已读取；系列规格部分页面仅取得搜索索引摘要，区域、纸型组合及当前 AirPrint 能力以 P0 实测为准。以上参考为实施依据，不代表已运行代码。
