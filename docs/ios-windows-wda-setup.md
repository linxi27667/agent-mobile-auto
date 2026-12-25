# Windows 宿主机配置与非越狱 iOS 15–27+ WDA 免费签名运维指南

适用于使用 `agent-mobile-auto` 操控非越狱 iPhone（iOS 15–27+ 实机），基于 **专用免费 Apple ID + `iloader`**（无需 Mac / Xcode / `$99` 开发者账号）。

## 1. 关键事实与约束

- **有效周期与重签节奏**：免费 Apple ID 签名有效期为 **7 天**；建议 **每 6 天**重签一次，避免临期中断自动化任务。`IosWdaBackend.health_check()` 会在距离 `signing_expires_at` 不足 24 小时或已过期时置位 `signing.warning=True`。
- **免费账号限制**：同一设备同时最多安装 **3 个**自签名 App；同一账号 7 天内最多注册 **10 个 App ID**。
- **凭据安全边界**：
  - 专用免费 Apple ID 账号、密码与双重认证 **仅由操作员本人在 `iloader` GUI 中交互输入**，AI 不接触、不保存、不回显。
  - 若导出或备份 `.p12` / `.mobileprovision` 等签名材料，仅允许存放在仓库外 `%LOCALAPPDATA%\agent-mobile-auto\signing\` 或个人密码管理器条目附件；严禁提交进 Git 仓库。
  - 本地记录仅保留脱敏后的 `signing_expires_at`（UTC ISO-8601），绝不写入真实 UDID、Team ID、Apple ID 邮箱或证书序列号。
- **回环安全红线**：`usbmux forward` 仅允许绑定 `127.0.0.1`；启动后必须用 `Get-NetTCPConnection -LocalPort 8100 -State Listen` 核验所有监听均为 `127.0.0.1`。

## 2. Windows 新机前置准备与仓外工具（均位于 Git 仓库外 `C:\Tools\`）

### 2.1 Windows 新机一次性前置准备

1. **Apple USB 驱动与 `usbmuxd` 服务（需管理员权限）**：安装经典桌面版 `iTunes`（`winget install --id Apple.iTunes --exact` 或官方 `iTunes64Setup.exe`），确认 `Apple Mobile Device Service` 处于 `Running` 并监听 `127.0.0.1:27015`。
2. **安装 `pymobiledevice3` CLI**：
   ```powershell
   uv tool install --python 3.13 "pymobiledevice3==11.66.1"
   ```
   确认 `%USERPROFILE%\.local\bin` 在 `PATH` 中，且 `pymobiledevice3 version` 输出 `11.66.1`。
3. **部署仓外工具与桌面签名器**：将下表二进制与镜像落盘至 `C:\Tools\`（可选设置用户环境变量 `AGENT_MOBILE_GO_IOS_EXE=C:\Tools\go-ios\v1.3.2\ios.exe`），并以普通用户静默安装 `iloader` 至 `%LOCALAPPDATA%\iloader\`（`C:\Tools\iloader\v2.4.2\iloader-windows-x64.exe /S`）。
4. **跨主机安全红线**：新机初始化时，严禁从其他主机复制 `%APPDATA%\iloader`、`C:\ProgramData\Apple\Lockdown` 或 `%USERPROFILE%\.pymobiledevice3\` 根目录下的设备配对 `*.plist`（仅公共的 `Xcode_iOS_DDI_Cryptex\` 镜像缓存可复用）。

### 2.2 参考工具与组件版本

| 组件 | 参考路径 / 版本 | 说明 |
|---|---|---|
| 控制核心 | `pymobiledevice3 11.66.1`（`uv tool`） | 负责 `usbmux` 发现、DDI 挂载、免管理员 `--userspace` 隧道（iOS 17+/27+）、端口转发与 `xcuitest` |
| 签名器 | `C:\Tools\iloader\v2.4.2\iloader-windows-x64.exe`（`iloader v2.4.2`，MIT） | 使用 `isideload` / `apple-codesign-quick`，可递归签名 `PlugIns/*.xctest` 与 `Frameworks/*.framework` |
| WDA IPA | `C:\Tools\wda\17.1.10\WebDriverAgentRunner-Runner-iloader.ipa` | 基于官方 `appium/appium-ios` `appium-webdriveragent@17.1.10`（`MinimumOSVersion=13.0`），已剥离 `.dSYM` 并把 `PlugIns/WebDriverAgentRunner.xctest/Info.plist` 的 `CFBundleIdentifier` 适配为 `com.facebook.WebDriverAgentRunner.xctrunner.xctest` |
| 备选 Runner | `C:\Tools\go-ios\v1.3.2\ios.exe`（`go-ios v1.3.2`） | `IosWdaBackend` 备选 `runwda` 执行器（经 `AGENT_MOBILE_GO_IOS_EXE` 指定） |
| DDI 镜像 | `C:\Tools\ddi\15.8\DeveloperDiskImage.dmg` + `.signature`；`%USERPROFILE%\.pymobiledevice3\Xcode_iOS_DDI_Cryptex\` | iOS 15/16 使用本地经典镜像；iOS 17+/27+ 由 `mounter auto-mount` 联网过 Apple TSS 并自动缓存 Cryptex1/Personalized DDI |

> **为什么不推荐 `Impactor v2.7.3`**：实测 `claration/impactor v2.7.3` 的 `BundleType` 不识别 `.xctest` 扩展名，导致跳过 `PlugIns/WebDriverAgentRunner.xctest` 签名，真机启动直接报 `mapped file has no cdhash`（`XCTestErrorDomain Code=103`）。改用 `iloader v2.4.2` + 适配 `.ipa` 后可通过实测。

## 3. 版本差异与每 6 天人工重签流程

### 3.1 iOS 15 / 16 / 17–27+ 控制差异

| 版本区间 | 开发者模式（Developer Mode） | 开发者镜像（DDI）挂载 | 通信隧道 |
|---|---|---|---|
| **iOS 15** | 无此开关，无需开启 | 本地离线经典镜像（`mounter mount-developer`） | 直连 `usbmux` |
| **iOS 16** | **必须开启**（关闭将拦截 DDI 与 WDA） | 本地离线经典镜像（`mounter mount-developer`） | 直连 `usbmux` |
| **iOS 17–27+** | **必须开启** | 需联网过 Apple TSS（`mounter auto-mount`，本机自动缓存 Cryptex1 DDI） | `pymobiledevice3 11.66.1` 默认走免管理员 `--userspace` 隧道 |

> **开启与复原开发者模式（iOS 16+）**：设备设有锁屏密码时 `enable-developer-mode` 会被系统拒绝，须先运行 `pymobiledevice3 --no-color amfi reveal-developer-mode --udid <UDID>` 暴露菜单，再在手机 **设置 → 隐私与安全性 → 开发者模式** 手动开启并重启输密码确认；非越狱且完全可逆，日常无需自动化时关闭并重启即可复原（注意极少数高风控 App 可能检测该开关）。

### 3.2 每 6 天人工重签流程

1. USB 连接目标 iPhone 并**解锁屏幕**，确认 `pymobiledevice3 --no-color usbmux list` 可识别设备。
2. 若为 iOS 16+ 且尚未开启开发者模式，按 §3.1 暴露开关并在手机端开启后重启。
3. 在桌面打开已安装的 `iloader`（或 `C:\Tools\iloader\v2.4.2\iloader-windows-x64.exe`），选中目标设备并用**专用免费 Apple ID + 双重认证**登录。
4. 导入并签名安装 `C:\Tools\wda\17.1.10\WebDriverAgentRunner-Runner-iloader.ipa`：
   - 若弹窗询问如何处理 `PlugIns/WebDriverAgentRunner.xctest`（App Extensions），务必选择**保留扩展**（如 `Reuse Main App ID` 或 `Register Extensions`），切勿移除扩展。
5. 首次安装或证书重建后，在 iPhone 上确认 **设置 → 通用 → VPN 与设备管理** 中已信任该开发者。
6. 签名完成后更新本机（仓外）的 `signing_expires_at` 参数（UTC ISO-8601，安装时间 +7 天），调用时通过 `--signing-expires-at` 或 `AGENT_MOBILE_WDA_SIGNING_EXPIRES_AT` 传入。

## 4. 挂载 DDI、启动 WDA 与回环核验

每次设备重启后或运行自动化前：

1. **检查与挂载 DDI**：
   ```powershell
   pymobiledevice3 --no-color mounter list --udid <UDID>
   # 若为空列表：
   # iOS 17+/27+（需联网过 Apple TSS）：
   pymobiledevice3 --no-color mounter auto-mount --udid <UDID>
   # iOS 15/16 离线经典镜像：
   pymobiledevice3 --no-color mounter mount-developer --udid <UDID> `
     C:\Tools\ddi\15.8\DeveloperDiskImage.dmg `
     C:\Tools\ddi\15.8\DeveloperDiskImage.dmg.signature
   ```
2. **动态查询实际 WDA Bundle ID**（免费签名会追加个人 Team ID 后缀，禁止硬编码进代码库）：
   ```powershell
   pymobiledevice3 --no-color apps list --udid <UDID>
   # 查找含 WebDriverAgentRunner / xctrunner 的 CFBundleIdentifier
   ```
3. **启动条件**：启动 `xcuitest` 时手机必须处于**已解锁且亮屏状态**（否则 `enabling automation mode` 会挂起，或 `launch/activate` 报 `FBSOpenApplicationErrorDomain Code=7 Locked`）。
4. **仅绑定 `127.0.0.1` 拉起端口转发与 WDA Runner**：
   ```powershell
   pymobiledevice3 --no-color usbmux forward --udid <UDID> --host 127.0.0.1 8100 8100
   pymobiledevice3 --no-color developer dvt xcuitest --udid <UDID> <WDA_BUNDLE_ID>
   ```
5. **强校验监听地址与状态**：
   ```powershell
   Get-NetTCPConnection -LocalPort 8100 -State Listen | Select-Object LocalAddress, LocalPort, OwningProcess
   # 必须全部为 127.0.0.1；若出现 0.0.0.0 或 ::，立即终止进程停用
   Invoke-RestMethod http://127.0.0.1:8100/status
   ```

## 5. 常见故障与单设备恢复（严禁全局杀服务）

- **`XCTest` 停在 `enabling automation mode` 或 `Locked`**：确认手机已解锁亮屏；长时间连续跑 `/source` 时，任务中需定时轻触安全导航栏区域避免自动息屏。
- **Runner 崩溃 / `/status` 超时**：不要跨设备杀全局进程，仅针对当前 UDID 清理并重启：
  ```powershell
  pymobiledevice3 --no-color developer dvt pkill --udid <UDID> WebDriverAgentRunner-Runner
  ```
  或直接执行：
  ```powershell
  uv run agent-mobile lease --platform ios --device <UDID> --recover
  ```
- **`ProfileValidated` 失效 / 启动即闪退**：检查 `signing_expires_at` 是否超过 7 天，按第 3 节重新签名覆盖安装即可。
