# Artorias for Mac

在 macOS 14+ 安装 Xcode 16 或对应命令行工具、uv，首次构建需要联网下载 Python 依赖。请在完整仓库根目录执行以下命令。

```sh
bash apps/macos/build.sh
open apps/macos/build/Artorias.app
```

脚本使用 uv.lock 同步项目 .venv 并保留额外安装的包。生成的 .app 已做本地临时签名，可复制到「应用程序」。它记录构建时的仓库绝对路径，移动仓库后请重新构建。分发给其他电脑需要在目标机器构建。源码压缩包解压后使用新的 data 目录。要查看原有会话，请将 apps/macos 放到原仓库相同版本下构建，或预先启动原有本地服务。

## 使用

- 默认连接 127.0.0.1:8765。端口空闲时通过用户级 launchd 从仓库启动 artorias-assistant --memory auto --no-browser --port 8765，沿用原有 .env 数据和工作区配置。使用外部 Memory 时请先启动对应的 Assistant。
- 首次使用按 ⌘, 配置模型。⌘N 新会话，⌘F 搜索标题，⌘L 聚焦输入，⇧⌘R 重新连接。重新连接会重新加载页面，请先保留尚未发送的草稿。
- 输入框下切换工作区与模型。工具栏依次打开项目文件、会话权限和变更记录。新会话的建议只填入空输入框，按回车发送。
- ⌘Q 只退出客户端，服务继续运行。「助理」菜单可管理登录自启动、显式停止常驻服务，并打开自动化管理。若本地服务由终端启动，请在终端管理它。启动日志位于 ~/Library/Logs/Artorias.log。
- 桌面资源依赖 master 90036b3 的 Web 控件 ID 和会话按钮标题格式。升级时执行下列测试，并在 Mac 验证弹窗、文件下载、浅深色、关闭重开、服务退出和外部服务复用。

## 常驻与自动化

通过「助理 → 常驻与自动化」设置每日/每周/一次性或文件、进程退出和运行完成触发器。暂停派发、规则历史和服务健康在该页面管理。详见[本地常驻设计](../../docs/design/cua/03-resident.md)。

## CUR 浏览器

`build.sh` 会同步 `browser` extra 并安装 Playwright Chromium，供本地 CUR 执行浏览器工作单元。

启用方式（写入仓库根 `.env` 后重启 App）：

```dotenv
ARTORIAS_CUR_ENABLED=1
ARTORIAS_CUR_BASE_URL=https://dashscope.aliyuncs.com/compatible-mode/v1
ARTORIAS_CUR_MODEL=qwen3.8-flash
ARTORIAS_CUR_API_KEY=
ARTORIAS_BROWSER_SECURITY_MODE=balanced
ARTORIAS_BROWSER_ORIGINS=https://example.com
# 需要可见窗口人工登录/接管时：
# ARTORIAS_BROWSER_HEADLESS=0
```

启用浏览器后默认使用 **balanced**。白名单管理主页面，新站点按工作单元审批，页面的公网 HTTPS 资源、iframe 和播放接口自动加载。**若需保持原来的全请求白名单，请显式设置 strict**。open 允许直接浏览公网 HTTPS，建议仅用于匿名浏览。三种模式均保留文件上传审批。详见阶段 2.1 设计。

- 浏览器交互由本机的 `computer_use` 单元执行。
- 默认无头运行。人工接管需要 `ARTORIAS_BROWSER_HEADLESS=0`。
- 每个工作单元使用临时独立 Profile，不使用系统默认浏览器配置；
- 目前仍属 CUA MVP，真实 Chromium 在 macOS 上的完整验收见 [浏览器设计与验收](../../docs/design/cua/02-browser.md)。

## 交互测试

```sh
uv run --no-project --with playwright playwright install chromium
uv run --no-project --with playwright python apps/macos/Tests/desktop.py
```

测试加载真实 Web 模块，用模拟 HTTP/SSE 和消息桥验证交互。可指定 CHROMIUM 环境变量使用已有浏览器。原生构建使用 build.sh。

## 云端账户和设备

侧栏底部可登录、注册，点击已登录的用户名可退出。齿轮提供模型设置与设备管理。侧栏折叠时可从「助理」菜单操作。设备管理可绑定本机、启停连接、发布工作空间、查看设备和已发布目录的访问权限。通过工具栏「返回会话」继续原会话。

本地服务从项目 .env 读取 ARTORIAS_LOCAL_CLOUD_URL（默认 http://127.0.0.1:18765）和 ARTORIAS_LOCAL_GATEWAY_URL（默认本机联调时为 http://127.0.0.1:18769，其他部署默认沿用云端地址）。连接已有服务时使用该服务的配置。修改后重启本地服务。云端和网关需另行部署。登录凭据由本地服务管理，服务重启或会话过期后需重新登录。Mac 与浏览器各自维护登录状态。
