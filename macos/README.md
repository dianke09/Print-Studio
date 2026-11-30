# macOS 本地管理

P0 使用 `deploy/ctl` 管理 Hub、自启动、配对和 AirPrint 验收。运行 `deploy/ctl --help` 查看命令。Hub 的本地管理服务监听 `127.0.0.1`，管理凭证保存在 Hub 数据目录内，仅供当前 Mac 用户读取。

`airprint-evidence --queue QUEUE` 保存脱敏后的驱动队列名称、选项和标准介质属性。它只查询系统队列，纸张、单双面、缩放和出纸方向需对照实物验收。`probe submit` 是本机实机验收命令，要求显式传入 `--confirm-physical-print`。
