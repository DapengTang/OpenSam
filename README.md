# OpenSam

OpenSam 是 CyberSAM 的开源版本，把 macOS 桌面聊天和飞书、钉钉、微信消息接到同一个本地工作区。你可以让内置的 Sam 帮你整理需求，也可以直接点名本机 Codex、DeepSeek Harness、TRAE 个人版或已配置的 HTTP Agent。Python 后端负责收发消息、分派任务和保存会话，桌面客户端使用 SwiftUI。

[GitHub 仓库](https://github.com/DreamBoy12/OpenSam) · [Gitee 仓库](https://gitee.com/dreamboy0909/OpenSam) · [Apache-2.0 许可证](LICENSE)

**当前源码版本为 0.6.4（构建 18）。** 首次使用，按[快速开始](#快速开始)构建桌面 App，然后选择一个项目文件夹，在「配置引导」中启用要使用的 Agent。已有安装可以直接查看[工作区与模型配置](#工作区与模型配置)。

切换窗口或对话时，后台刷新被取消会保留上一次的结果。如果发送消息时连接中断，请先刷新原对话，确认消息是否送达。草稿会保留，方便在原对话重试。

## 继续处理上一条答复

默认由 SAM 接待时，在桌面聊天、钉钉或飞书私聊直接说「给我一个简短的总结」「再短一点」或「你说呢」。SAM 会在当前会话和工作区内读取本人上一条可用答复，单独调用只读模型整理内容。不会重新执行原任务、确认环境或发起新的业务派单。说「文档打不开，直接发正文」可以分段接收原文，不再生成附件。长回答的附件前也会展示多行内容摘录。

「现在有哪些项目」等盘点问题不会创建任务。要明确创建任务，请使用 \`/task new 项目 / 任务\`。如需处理更早的回复，可使用平台引用。无法核实引用时请贴出正文。群聊只接续已启用的公开窗口内可用的答复，个人记忆和任务不会因此共享。

## 群聊上下文

在「设置 → 当前项目 → 群聊上下文」选择飞书或钉钉，选择已准入的群，启用「允许跨成员接续公开话题」并保存。默认关闭。群设置优先于平台默认值，可恢复继承。「模拟接话」使用虚构示例，不发送消息。启用模型判断可能产生费用，模型无法确定时 SAM 会请你引用原消息。

窗口默认保留最近 30 分钟、最多 10 轮已成功发送的公开问答，不回填旧记录。引用优先。只有当前群、机器人、组织及工作空间内符合条件的文本可以接续。个人记忆、业务排查、附件和代回复不进入窗口。清空窗口保留聊天记录。脱敏规则无法覆盖所有敏感信息，请勿在群中发送密钥或完整个人信息。

启用 SAM 业务路由后，普通聊天由 SAM 回复，生产故障排查交给 Codex，测试排查和项目咨询交给 DeepSeek Harness。未说明环境时先追问，只有提问人能补充确认。闲聊不取消待确认问题，多个问题同时等待时请说明具体业务。关闭公开窗口仍保留个人隔离、业务追问和群聊脱敏。

## 在一次对话里能做什么

| 场景 | 用法 |
| --- | --- |
| 找合适的 Agent | 直接提问，由内置的 DeepSeek 接待、追问或分派。输入 `@codex 帮我列一份发布前检查清单` 可以指定执行者。回复末尾会标明参与处理的 Agent。 |
| 在一个窗口处理多个任务 | 用 `/task new 示例项目 / 发布准备` 建立任务，`/task list` 查看任务编号，再用 `/task use 编号` 切回。会话保存在本地 SQLite 中，支持续接的执行端可以沿用原来的对话。 |
| 带着材料提问 | 桌面可以选择、粘贴或拖入 JPEG、PNG、WebP 图片。CSV 等普通文件可以通过后端会话附件接口提交，解析出的内容可随问题交给模型。 |
| 从聊天工具接入 | 飞书支持机器人私聊和群聊，钉钉支持企业机器人 Stream 或 DWS，个人微信可在桌面扫码配对本人账号。每个渠道单独配置。 |

飞书云文档知识库和每日工作汇报由独立流程维护。桌面语音、动态形象、Gemini 网页接入以及可选的 Deep Agents 接待模式属于 CyberSAM 完整版。

## 快速开始

### 1. 准备 Python 环境

以下命令使用 Python 3.13。桌面和接收服务要求 Python 实际加载的 SQLite 至少为 3.51.3，并启用线程安全支持。

```bash
git clone https://github.com/DreamBoy12/OpenSam.git
cd OpenSam
python3.13 -m venv .venv
.venv/bin/python -m pip install -r im_bridge/requirements.txt -r im_bridge/requirements-files.txt
.venv/bin/python -c 'from im_bridge.sqlite_runtime import require_safe_sqlite; require_safe_sqlite()'
```

最后一条命令成功时没有输出。如果提示 SQLite 版本过低，请用链接到新版 SQLite 的 Python 重新创建虚拟环境。可以运行 `.venv/bin/python -c 'import sqlite3; print(sqlite3.sqlite_version)'` 查看当前解释器加载的版本。

### 2. 在本机验证服务

将下面的最小配置保存为仓库根目录的 `config.yaml`。它启用本地会话，关闭飞书和钉钉接收器。首次检查只访问本机，无需模型密钥或 IM 账号。

```yaml
agent:
  type: codex
  loop_enabled: true
  topic_routing: true
session:
  enabled: true
dingtalk:
  enabled: false
feishu:
  enabled: false
api:
  enabled: true
  host: 127.0.0.1
  port: 8793
```

在仓库根目录启动 API，在另一个终端检查状态。

```bash
.venv/bin/python -m im_bridge --config config.yaml --api-only
```

```bash
curl -fsS http://127.0.0.1:8793/api/health
```

出现 `{"status":"ok","services":{"dingtalk":false,"feishu":false}}` 表示本地 API 已就绪。按 `Ctrl+C` 结束检查。

### 3. 在 macOS 开始聊天

客户端需要 macOS 13 或以上，以及含 Swift 5.9 或以上版本的工具链。在仓库根目录构建并打开应用。应用在 Finder 中显示为 **CyberSAM**。

```bash
bash macos/build-cybersam.sh
open macos/dist/CyberSAM.app
```

1. 打开「设置 → 连接设置」，确认「Bridge 程序目录」指向本仓库，Python 为本仓库的 `.venv/bin/python`，配置文件为刚保存的 `config.yaml`，然后点击「连接本地服务」。
2. 在「设置 → 项目工作区」选择要处理的项目文件夹。以后也可以从聊天窗口顶部切换。下次打开 App 时会保留选择。
3. 在「设置 → 配置引导 → SAM」填写自己的 API Key，点「保存并检测连接」。检测通过后回到桌面聊天，发送「帮我把发布准备拆成三个待办」，即可验证接待与回复。如果只想先录入配置，可以点「仅保存配置」，稍后再检测。

## 工作区与模型配置

「项目工作区」决定下一条本机项目任务在哪个目录执行。多个项目共用同一套 Agent 配置，切换目录时会建立对应的执行端会话绑定。远程 HTTP 接口不会收到所选目录的本机路径。

在「设置 → 配置引导」选择组件并启用。SAM 的连接检测核对服务返回的模型列表，其他三个组件会发送一条简短请求并等待回复。

| 组件 | 在 App 内如何配置 | 模型如何选择 |
| --- | --- | --- |
| SAM | 填写兼容 Chat Completions 的完整请求地址、接待模型、推理模型和 API Key。 | 默认接待模型为 `deepseek-flash`，推理模型为 `deepseek-v4-pro`，可分别填写接口支持的模型 ID。 |
| Codex | 指定本机 CLI 和账号目录。需要登录时，点「复制终端登录命令」，在终端执行后回到 App 检测连接。 | 开源版提供一个 Codex。示例配置调用 `codex`，常规项目任务可指定模型，留空沿用 CLI 配置。 |
| DeepSeek Harness | 选「本机客户端」，登录已安装的 DeepSeek Harness，按需指定程序和 CLI profile。 | 本机方式使用所选 profile，默认 `headless`，以只读方式运行项目任务。 |
| TRAE 个人版 | 选「本机客户端」，在 TRAE 的 Agent 窗口打开同一项目，点「授权桌面助手…」，在 macOS 中允许 OpenSam TRAE Bridge 使用辅助功能。 | 本机方式沿用 TRAE 的模型选择。检测或派单时，OpenSam 会在项目的 `.trae/hooks.json` 登记回传 Hook，并保留已有 Hook。 |

在「设置 → Agent」展开已保存的内置组件，点「配置此组件」会直接打开对应配置。配置页和详情页展示同一份已保存的登录信息。SAM 显示接待模型和推理模型，Codex 按所选 CLI 与账号目录核对登录身份，DeepSeek Harness 按所选 profile 区分客户端账号和模型凭据。API Key 仅显示掩码，短密钥完全隐藏。编辑后点「保存并检测连接」，收到模型回复后才会显示检测成功。

TRAE 本机模式可点「重新检查权限」静默查询当前助手。若系统中已开启同名开关但仍提示未授权，点「在 Finder 中显示助手」，在 macOS 辅助功能设置中重新添加该助手。打开所选 TRAE 窗口的账号菜单后可刷新登录信息。项目实际收发通过「检测已保存的连接」验证。

DeepSeek Harness 和 TRAE 也可选「兼容 HTTP 接口」，填写完整地址、模型 ID 和可选的 API Key。更换请求地址后，如新服务需要认证，须为该地址填写凭据。通过 App 保存的密钥由 macOS 钥匙串保管。SAM 官方接口也支持环境变量 `DEEPSEEK_API_KEY`。

## 项目任务、记忆与验收

1. 在「项目工作区」登记工作空间和子项目，切换当前项目。桌面与私聊默认使用当前目录。若要让某个私聊始终在同一项目工作，在「私聊入口绑定」中为钉钉或飞书绑定目录。停用或移走目录会暂停相关任务，请核对后重新绑定。
2. 用「需求与任务」创建草稿、拆解和指派。可以设置次数、模型费率和费用上限，查看各步执行记录。平台未返回用量的项目需要人工核对，估算值不代表实际账单。
3. 提交文件修改时，选择 Git 已跟踪、无本地修改的文本文件。执行和复核使用同一个 Codex 账号的不同只读会话。核对整组差异后手动确认写入。对需要不同账号交叉审批的任务，请另行安排人工复核。
4. 在「记忆与执行记录」审核项目记忆。自动整理、项目 MCP 和智能路由均需单独启用。记忆模型可按工作空间配置，启用 Codex 后复用配置引导中的账号。MCP 授权按项目控制，切换桌面目录不会扩大授权。
5. 钉钉企业机器人使用 Stream 模式时，可在「聊天权限」选中已核实企业 ID 和用户 ID 的唯一「任务本人」。绑定项目后，在本人私聊发送「帮我规划：具体目标」，再用 `/project-task 进度 任务编号` 查询。群聊和其他用户不会继承该授权。
6. 在「配置引导」查看本机部署检查。重启前先保存配置并等待任务结束，重启后核对项目、绑定和记录数量。

## 为每个入口选择 Agent

在 **设置 → 入口与 Agent** 中，六个入口分别配置。点一行或交叉格，勾选允许的 Agent 和型号，选择默认回复者，再点「保存此入口」。带星号的是该入口的默认回复者。你可以用 `@别名[型号] 问题` 从允许的型号中临时选一个。关闭一行的全部 Agent 会停止该入口的模型回复，恢复原设置后重新沿用既有路由。

| 交互入口 | 消息与答复的位置 |
| --- | --- |
| 桌面聊天 | 在本机 OpenSam 对话中收发。 |
| 飞书私聊、飞书群聊 | 先通过对应的聊天权限检查，再按私聊或群聊各自的设置回复。 |
| 钉钉私聊、钉钉群聊 | 企业机器人分别使用私聊和群聊设置。 |
| 钉钉群内本人待回 | 匹配已配置的个人账号、群与待回复事件后，使用本行规则代本人回复。 |

在「设置 → SAM 智能路由」开启「允许 SAM 自动指派任务」和「按业务问题分派」，勾选 Codex、DeepSeek Harness，保存到当前工作空间。要在群聊使用，再打开「同时用于已准入的钉钉和飞书群聊」。入口需允许相应执行者，以 SAM 为默认回复者。原有配置升级后默认不开启业务分派。

- 对于交给 SAM 的新文字请求，生产故障排查由 Codex 处理，测试环境排查、环境咨询和项目咨询交给 DeepSeek Harness。日常对话由 SAM 处理。可选择 DeepSeek 模型辅助判断其他请求。
- 排查缺少环境时，SAM 会先问生产还是测试。原提问人可在同一会话和工作空间内于 15 分钟内补充，也可以回复「取消」。群内其他人的回答不会接续这次追问。
- 业务分派保留点名、任务指派、群准入和型号限制。目标不可用时停止派单。群内代本人回复、项目记忆授权及外部工具审批保持原有规则。分派成功不代表取得了生产数据。

在启用「钉钉群内本人待回」的群里，OpenSam 会识别消息开头的 `@本人姓名` 和 `@群昵称☞本人姓名`。例如，`@小李☞李明 帮忙看一下进度` 会交给此入口的默认 Agent，`@小李☞李明 @codex 检查测试结果` 会在入口权限允许时交给 Codex。仅 @ 本人且没有正文的文字消息不会触发回复。原始消息保留在本地历史中，点名错误、模型错误和配置诊断不会以本人身份发到群里。

桌面与 IM 接收器共用会话数据库时，会读取同一套 Agent 配置。使用独立飞书接收器时，飞书私聊和群聊读取该接收器自己的配置与数据库。

## 头像与外观

单击聊天侧栏的圆形头像，或打开「设置 → 外观」，可以修改助手名称，并从本机选择 PNG、JPEG、HEIC 或 WebP 图片作为头像。修改会立即显示在侧栏和新对话欢迎页，并保存在当前 Mac 上。移除图片后会显示名称缩写，清空名称可恢复默认名称。双击侧栏头像仍可新建对话，聊天中可继续用 `@sam` 点名内置助手。

「外观」还可以选择跟随系统、浅色或深色主题，并调整强调色。

## DeepSeek 接待与主题续聊

从 0.2.0 起，使用 Codex CLI 配置时，桌面和消息接收器默认启用顶层 SAM。SAM 使用 DeepSeek 接待消息，可以直接回答、追问，也可以把工作交给已启用的 Codex、DeepSeek Harness、TRAE 或兼容 HTTP Agent。每个安装使用自己的 DeepSeek 密钥。升级前若明确设置了 `agent.loop_enabled: false`，将它改成 `true` 并重启应用和接收器即可启用。

在桌面或私聊中试试 `@codex 列出这个项目的三条上线风险`，再发「把第二条展开」。OpenSam 会把追问接回原主题和执行者。「单独看看回滚计划」会另开主题。一个窗口可以保留多个主题，指代不清时，SAM 会列出候选供选择。主题和执行端会话绑定保存在本地 SQLite 中，重启后仍可续聊。

输入 `/topic list` 查看当前范围内的主题编号。已核验的本人可以用 `/topic assign 编号 Agent` 指定后续任务的执行者。[主题续接与其他命令](docs/im-bridge/session-routing.md#opensam-的主题会话)

## 接入消息平台和项目文件

在「设置 → 聊天权限」中选择「钉钉」或「飞书」，可以分别设置该平台的群聊和单聊规则。两个平台各自保存名单，使用 Codex、HTTP Agent 或内置 DeepSeek 接待时都能切换。

飞书单通道配置可参考 `cybersam.example.yaml`，飞书和钉钉的组合配置可参考 `config.example.yaml`。把需要的段落合并到自己的 `config.yaml`，完成平台授权后，可运行 `.venv/bin/python -m im_bridge --config config.yaml` 启动已启用的接收器。若桌面已通过「服务管理」启动接收器，使用桌面管理同一工作区的进程。[平台授权与凭据](docs/AUTHORIZATION.md) · [飞书与钉钉配置指南](docs/im-bridge/platform-setup.md)

若要让 Codex 查询项目文件，将 `docs/workspace_policy.example.yaml` 复制为 `docs/workspace_policy.yaml`，按需登记项目和可读目录。真实配置、会话数据库和下载的附件保存在本机。使用在线模型或 HTTP Agent 时，处理该请求所需的消息和附件内容会发往所选服务。[工作区读取策略](docs/im-bridge/workspace-access.md)

## 开发与测试

Python 后端的消息入口负责启动接收器，任务路由模块负责选择或续接当前任务。桌面界面和连接设置在 SwiftUI 客户端中。[后端入口](im_bridge/main.py) · [任务路由](im_bridge/task_routing.py) · [桌面客户端](macos/Sources/HarnessApp/)

验证工作区切换、模型配置、入口权限与会话续接，可以在仓库根目录运行以下离线测试。

```bash
.venv/bin/python -m pip install pytest
.venv/bin/python -m pytest -q tests/test_component_setup.py tests/test_entry_permissions.py tests/test_desktop_agents.py tests/test_deepseek_loop.py tests/test_session_continuity.py
```

上述测试覆盖配置与路由。要验证本机账号和客户端是否能实际回复，请在 App 中检测已保存的连接，并在聊天页点名对应的 Agent。

## 许可证

OpenSam 采用 Apache License 2.0。[许可证全文](LICENSE)
