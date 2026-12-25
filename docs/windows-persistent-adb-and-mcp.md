# Windows 常驻 ADB 与热连接 MCP 优化指南

面向 Windows 宿主机上的多步 Android 真机自动化，说明如何消除短命令进程树清理导致的 `adb` 冷启动、保持热连接 MCP 会话，以及规避 OEM ROM 上的输入法阻塞。

## 1. 现代 `adb` 自动解析与无线调试

`agent-mobile-auto` 会在运行时扫描 `PATH` 中全部候选以及 `adbutils` 内置的 `adb` 二进制，优先选用协议版本 `>= 1.0.41` 的最新可用 `adb`，并在 `ADBUTILS_ADB_PATH` 未设置时自动将其钉住，避免系统里残留的旧版 `adb 1.0.32` 遮蔽无线调试与 mDNS 发现。

- 如需显式指定 `adb` 路径，设置环境变量 `AGENT_MOBILE_ADB_EXE`。
- 首次无线调试配对：在手机打开「无线调试 → 使用配对码配对设备」后执行：
  ```powershell
  uv run agent-mobile wifi pair <IP:配对端口> <6位配对码>
  ```
- 日常无线连接：先用 `wifi mdns` 发现 `_adb-tls-connect._tcp` 动态端口（冷启动自动等待并重试一次），再连接：
  ```powershell
  uv run agent-mobile wifi mdns --wait 2.0
  uv run agent-mobile wifi connect <IP:连接端口>
  ```
- `adb_connect` 会校验完整输出，即使 `adb connect` 返回退出码 `0`，只要包含 `failed to connect` 或 `cannot connect` 仍会如实返回 `ok=False`。

## 2. 用户态常驻 ADB Server（消除 5s+ 冷启动）

Windows Agent 执行短命令退出时，通常会清理该命令拉起的子进程树。若 `adb.exe` server 由短命令首次启动，下一次命令就会重新经历 `* daemon not running` 的 5 秒级冷启动。

推荐在当前用户态注册登录自启计划任务保活 `adb start-server`（无需管理员权限，可随时回滚）：

```powershell
$adb = uv run python -c "from agent_mobile_auto.paths import resolve_adb_exe; print(resolve_adb_exe())"
$action = New-ScheduledTaskAction -Execute $adb -Argument "start-server"
$trigger = New-ScheduledTaskTrigger -AtLogOn
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
Register-ScheduledTask -TaskName "AgentMobileAuto-AdbServer" -Action $action -Trigger $trigger -Settings $settings -Force
Start-ScheduledTask -TaskName "AgentMobileAuto-AdbServer"
```

回滚方式：

```powershell
schtasks /Delete /TN "AgentMobileAuto-AdbServer" /F
```

## 3. 热连接优先级：MCP > 常驻 Daemon > 单次 `batch` / `exec`

1. **首选 stdio MCP (`agent-mobile mcp`)**：在宿主 `mcp_config.json` 中直接挂载本地 `.venv\Scripts\agent-mobile.exe mcp`（或 `uv run --directory <repo> agent-mobile mcp`）。进程内共享 `SessionPool`，复用 `uiautomator2` 长连接与屏幕尺寸缓存。
2. **备选本地回环 Daemon (`agent-mobile daemon start`)**：严格仅绑 `127.0.0.1` + Bearer Token + 15 分钟空闲自退；CLI 会自动将 `--no-pre-tap-verify` 与 `batch --receipt` 透传给支持该能力的 Daemon。若写请求在 Daemon 响应返回前断连（非 `ConnectionRefusedError`），CLI 绝不会盲目回退重放，而是直接返回 `NEEDS_REVIEW`。
3. **单步批处理回执 (`batch --receipt`)**：当多步流水线只需确认状态与耗时时，添加 `--receipt` 可跳过中间快照文本渲染并输出紧凑单行 JSON 回执；一旦任意步骤返回 `NEEDS_REVIEW` 会立即停机。
4. **可选零视频 Scrcpy 触控通道**：本机装有 `scrcpy` 且设置 `AGENT_MOBILE_PREFER_SCRCPY_INPUT=1`（并通过 `AGENT_MOBILE_SCRCPY_VERSION` 对齐版本）时，优先经纯控制 socket 注入点击与滑动（`video=false audio=false`）。

## 4. OEM ROM 输入法与热路径实践

- **禁止静默切换/安装 IME**：在 ColorOS / HyperOS 等 OEM ROM 上，调用 `u2.set_input_ime(True)` / `u2.set_fastinput_ime(True)` 往往会触发 APK 安装弹窗阻塞并导致滚轮坐标偏移。
- **优先原生 `set_text` + 剪贴板兜底**：为高频表单 App 的 `learnings/` 配置设置 `"prefer_native_set_text": true`，或调用 `type_text(..., prefer_native_set_text=True)`，即可完全跳过 IME shell 查询与切换，直接走 UiAutomation `focused.set_text` 并在无障碍受限时回退至剪贴板 `KEYCODE_PASTE (279)`。
- **避免重复取树**：`tap_locator(refresh=True)` 与 `tap_rel(snapshot_id=None)` 在刚刚完成刷新后不再执行第二次 `_verify_live_before_tap` dump；`observe()` 会缓存屏幕尺寸并在 `reconnect()` / `close()` 时清空；`find` / `wait` / `screenshot_som` 内部统一以 `mode="full"` 取快照，避免无意义的 L1 文本格式化。
