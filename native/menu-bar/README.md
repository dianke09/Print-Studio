# macOS 菜单栏

在 Apple Silicon Mac 上安装 Hub 后，使用 macOS 13 或更新版本和 Xcode Command Line Tools 构建并打开菜单栏应用。

```bash
bash native/menu-bar/build.sh /tmp/PrintStudioMenu.app
open /tmp/PrintStudioMenu.app
```

菜单栏可以查看本机 Hub 和打印队列状态、显示短时配对码、批准或拒绝设备连接，以及撤销设备访问。关闭菜单栏后，Hub 继续通过登录 LaunchAgent 运行。恢复备份后，用 `ctl pair-confirm SESSION_ID --recover-device DEVICE_ID` 把原设备的文件交给重新配对的设备。

构建命令生成供本机验证的应用。Apple SDK 编译、真机运行、签名和 Gatekeeper 验收需在目标 Mac 上完成。
