# P0-S 扫描仪验证

`ScannerProbe.swift` 使用 macOS 的 ImageCaptureCore 发现本地和 Bonjour 扫描仪，可打开设备会话、选择平板或 ADF，并读取该来源报告的 DPI。工具供登录用户在 Mac 终端手动执行。当前源码尚未在 macOS SDK 下编译，也未在目标 Brother 实测。

先关闭可能占用扫描会话的图像捕捉及其他扫描窗口。在项目根目录用 macOS Command Line Tools 构建。Mac 系统的权限提示需由用户处理。

```bash
mkdir -p work
xcrun swiftc -framework ImageCaptureCore native/scan-helper/ScannerProbe.swift -o work/scanner-probe
work/scanner-probe list
work/scanner-probe check '实际设备名称' flatbed
work/scanner-probe check '实际设备名称' adf
```

`list` 等待设备发现并输出名称。两次 `check` 分别记录对应来源与可用 DPI。如显示空列表，先确认 macOS 系统扫描可用，再复查本地网络权限、AirPrint/Bonjour 和网络隔离。设备名称、固件、两种来源及 DPI 查询结果随本地验收报告记录。

此工具覆盖 P0-S 的发现与能力查询。实际扫描启动、ADF 逐页、取消、空纸及部分成功恢复仍须实测，微信端远程扫描保持关闭。可继续使用 macOS 系统扫描后导入 PDF 或图片。

Apple 文档涵盖设备浏览掩码、扫描仪会话和来源选择、分辨率字段。[ICDeviceBrowser](https://developer.apple.com/documentation/imagecapturecore/icdevicebrowser) · [ICScannerDevice](https://developer.apple.com/documentation/imagecapturecore/icscannerdevice) · [ICScannerFunctionalUnit](https://developer.apple.com/documentation/imagecapturecore/icscannerfunctionalunit)
