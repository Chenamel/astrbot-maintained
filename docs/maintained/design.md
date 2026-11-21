# 架构分层与兼容边界说明

> 本文件说明维护分支的目录分层、兼容冻结边界、内部转发机制与版本发布规则。

## 1. 架构总览

```text
upstream AstrBotDevs/AstrBot (master)
        │  git fetch / 三方合并
        ▼
baseline/*  (附注标签锚点，指向当前同步的上游正式发布提交)
        │
        ▼
maintained/*  (长期维护主干)
        │
        ├── astrbot/api/**        ← 扩展 API 的唯一公开落点（插件可见）
        ├── astrbot/core/**       ← 最小侵入式补丁（全部登记 SHA-256 台账）
        └── maintained/           ← 台账、运维工具、版本与基线记录（与上游零路径冲突）
                │
                ▼
        外部插件（仅依赖 astrbot.api.*）
```

## 2. 核心设计目标与落点映射

| 领域 | 解决的问题 | 方案要点 | 落点路径 | 验证测试 |
|---|---|---|---|---|
| 媒体契约公开化 | 插件顶层导入 core 私有常量在核心升级后触发 `ImportError` | 在 `astrbot/api/media` 暴露常量与判定函数，缺失时镜像兜底 | `astrbot/api/media/` | `tests/maintained/test_api_media.py` |
| 直发回合协调 | 同一用户连续发言合并与在途请求过期判定 | `direct_turns` 协调器 + `astrbot/api/turns` 只读/重置封装 | `astrbot/core/utils/direct_turns.py`、`astrbot/api/turns/` | `tests/maintained/test_api_turns.py` |
| 工具循环防死锁 | 模型空参或重复调用同一失败工具导致死循环 | `REPEATED_TOOL_FAILURE_LIMIT` 阈值拦截 | `astrbot/core/agent/runners/` | `tests/test_tool_loop_agent_runner.py` |
| 图片输入降级防幻觉 | 图片转述失败时模型凭上下文盲猜图片内容 | 注入 `IMAGE_INPUT_UNAVAILABLE_NOTICE` 防幻觉指令 | `astrbot/core/provider/`、`astrbot/core/pipeline/` | `tests/maintained/test_api_media.py` |
| 本地维护插件保护 | 面板误更新或误卸载本地维护版插件 | `star/maintenance.py` 检查保护名单，损坏时 fail-closed | `astrbot/core/star/maintenance.py` | `tests/maintained/test_maintenance_gate.py` |
| 受保护文件完整性 | 启动器或外部操作覆盖 core 补丁后静默失效 | `installed_manifest.json` SHA-256 台账 + `check_drift.py` | `maintained/installed_manifest.json` | `tests/maintained/test_manifest_guard.py` |

## 3. 兼容边界与冻结清单

### 3.1 冻结层（严禁破坏签名或删除）

- 上游 `astrbot/api/**` 现存的全部模块与导出符号（由 `tests/maintained/test_api_frozen.py` 守护）。
- `astrbot/core/**` 中被社区插件广泛使用的 5 个事实公开符号（已同步通过 `astrbot/api/` 转发，原路径保持冻结）：
  - `astrbot.core.agent.message.TextPart`（含配对的 `ImageURLPart`）
  - `astrbot.core.provider.provider.EmbeddingProvider`
  - `astrbot.core.utils.astrbot_path.get_astrbot_data_path`
  - `astrbot.core.utils.io.download_image_by_url`
  - `astrbot.core.utils.quoted_message_parser.extract_quoted_message_images`
- `astrbot/core/tools/computer_tools/util.py` 中的 `check_admin_permission`（保留在 `__all__` 中作为身份级权限转发器，兼容上游 monkeypatch 测试）。

### 3.2 扩展层（只做加法）

新增 API 模块、新增可选参数与新增配置项的默认值必须保持与上游原版一致的行为，确保未修改配置的实例与原版插件零感知运行。

### 3.3 内部重命名与 shim 规范

若确需重命名内部函数，必须在原路径保留 shim 转发函数、发出 `DeprecationWarning` 并附带回归测试：

```python
def old_name(*args, **kwargs):
    warnings.warn("old_name is deprecated; use new_name", DeprecationWarning, stacklevel=2)
    return new_name(*args, **kwargs)
```

## 4. 扩展 API 模块清单

详细签名与降级规格见 [`api-contract.md`](./api-contract.md)。

| 模块路径 | 核心职责 |
|---|---|
| `astrbot/api/_bridge.py` | 内部桥接：惰性解析 core 符号与 `capabilities()` 状态汇总（非公开面） |
| `astrbot/api/media/` | 图片输入可用性判定与防幻觉提示常量 |
| `astrbot/api/turns/` | 直发回合合并文本/图片查询、已发送标记与会话回合重置 |
| `astrbot/api/delivery/` | 代码任务识别与代码完整交付判定 |
| `astrbot/api/permissions/` | 管理员身份校验与单次执行意图授权判定 |
| `astrbot/api/proactive/` | 轻量主动场景判定、经过 `on_llm_request` 的人格生成与历史写回 |
| `astrbot/api/content/` | 文本与图片内容部件类型转发及安全类型判定函数 |
| `astrbot/api/runtime/` | 数据目录、图片下载、引用图提取、本地时间格式化与钩子时序查询 |
| `astrbot/api/embedding/` | `EmbeddingProvider` 类型转发与判定 |
| `astrbot/api/event/extras.py` | 事件附加字段键名常量与带类型兜底的读写函数 |

## 5. core 内部改动准则

遵循最小侵入原则：优先新增独立文件，其次新增带默认值的可选参数，最后才修改既有函数体。严禁删除或缩窄既有公开及半公开函数的参数签名。修改任何 `astrbot/**` 文件后必须同步更新 `maintained/installed_manifest.json` 的 SHA-256。

### 5.1 文件正文与系统指令的信任边界

上传文件和引用附件的提取正文属于不可信用户资料，存放在 `ProviderRequest.contexts` 的 `user` 消息中，保留文件名和提取结果标记；不得提升为 `system` 指令。runner 将紧邻当前请求的提取正文合入同一条用户消息，避免把附件与问题拆成独立回合。验收同时发现截断器原有的空结果兜底会恢复最早的历史提问；附件合并改变消息数量，使部分输入更早触发这一旧缺陷。空结果兜底改为保留最新用户消息，非空截断、工具配对及轮次计数策略不变；这不保证任意插件自定义上下文的全部截断语义。主 Agent 在装配请求时也会将旧历史中带有精确文件提取结果前缀的 `system` 消息降为 `user`，不原地修改传入的历史对象，也不改写其他系统消息。正常对话保存可能写回处理后的角色；本补丁不执行数据库批量迁移。角色隔离不能保证模型免疫提示注入，工具权限仍须由调用端独立校验。

Anthropic 及继承该适配器的提供商按原顺序保留多条可信系统消息，不再采用最后一条覆盖前面内容的行为；字符串和结构化文本块均保留，单条系统消息的既有表示保持兼容。普通与流式请求采用相同规则。

这项修复不追溯清理生产数据库；直接绕过主 Agent 传入的旧附件系统消息不会自动识别为用户资料。插件也不应依赖附件正文具有系统权限。回归覆盖见 `tests/maintained/test_astr_main_agent_split.py`。

### 5.2 模型调用概览的统计范围

模型调用概览按既有时间窗口汇总 `provider_stats` 中已持久化的全部来源，不限定 `agent_type="internal"`；插件直调、带插件归属后缀的直调与主动人格生成均纳入调用数、Token、趋势及排行。新旧统计路由共用此口径，明细页仍可按来源筛选。该统计不代表所有外部模型用量：未写入此表的调用不会被补记，也不执行历史数据迁移或去重。

成功率继续沿用既有 `status != "error"` 规则（包括中止记录），时间窗口和返回字段不变。回归覆盖见 `tests/maintained/test_provider_call_details.py`：真实临时 SQLite 入库后检查概览、明细与新旧 HTTP 路由；路由测试隔离鉴权，不替代生产权限验收。

### 5.3 调用明细的时间筛选

调用明细的日期时间框按浏览器本地时间填写，页面发送带时区的 ISO-8601 时间（转换为 UTC），避免浏览器与服务器时区不同造成筛选偏移。接口保持 `start <= created_at < end`：起点包含、终点不包含；手填结束时间仍表示精确排他终点，不自动补满这一分钟。为兼容旧调用方，接口接收无时区时间时仍按服务器本地时区解释，跨时区客户端应显式携带时区。

“今天／昨天／近几天／本月”快捷范围按浏览器日历日期生成，从首日零点到末日的次日零点，覆盖 `23:59` 整分钟及秒、微秒尾部，同时不纳入下一日零点；“近几天”包含今天，“本月”截至今天。日历日期计算不以固定 24 小时替代自然日，避免夏令时切换附近选错日期。“全部”不发送时间边界。本项不改变统计概览的服务器本地日界、数据库存储、鉴权、排序和分页，也不新增调用明细旧路由。

回归复用 `tests/maintained/test_provider_call_details.py`：运行真实页面脚本检验跨时区及夏令时范围，并将页面实际参数传入真实调用明细 HTTP 路由与临时 SQLite，验证首尾边界和汇总口径。生产鉴权仍需单独验收。

### 5.4 调用明细的并发查询与失败状态

页面以最后一次发起的查询为准：搜索、刷新、重置和分页共用请求序号，旧请求的成功、失败及收尾均不得覆盖新查询的列表、总数、汇总、筛选候选、错误提示和加载状态。仅编辑筛选框不发起查询，既有搜索触发方式不变；保护只作用于本页状态，不取消已发出的网络请求，也不绕过全局鉴权处理。

新查询等待期间保留上一份完整结果并显示加载状态；最新查询失败时同步清空列表、总数和六项汇总，显示失败提示，不把失败当成“没有记录”。成功响应缺少汇总时使用新的零值汇总，不沿用旧查询数字。候选仍按既有方式累计，但只接受当前有效响应；会话身份按 §5.6 绑定原始编号，模型和调用方继续按字符串去重。

回归复用 `tests/maintained/test_provider_call_details.py`，以可控 Promise 驱动真实页面脚本，验证乱序成功／失败、加载状态、缺失汇总及搜索／刷新／重置／分页入口。浏览器验证使用隔离响应，不连接生产数据。

### 5.5 残留控制标签的清洗边界

发送前的兜底清洗只移除消息文本开头连续的已知自闭合控制标记：带单个引号包裹 `id` 的 `quote`／`mention`／`at`，以及无属性的 `refuse`。遇到正文、Markdown 缩进代码或非纯文本组件后停止；正文、Markdown 代码及成对 XML 标签不做全局替换，保留其缩进和换行。控制标记之间的前导空白可随标记移除，最后一个标记之后的正文空白保留。

这是残留文本清理，不负责执行引用、提及或拒答，也不是内容安全检查。插件仍应解析自己生成的协议；未标记为代码、且恰好在回复开头使用相同控制语法的字面说明无法仅凭文本区分，应使用行内代码或代码块。跨组件拆开的标签不拼接解析，流式已发送片段不追溯改写。回归见 `tests/maintained/test_control_tags.py`，包含真实结果装饰阶段入口。

### 5.6 调用明细的会话筛选身份

会话候选以原始 `umo` 唯一标识，显示名仅供展示；候选同时显示名称与原始编号，便于区分同名会话。选中候选按其原始编号查询，手填字符串直接作为原始编号（去除两端空白），不通过显示名反查；清除或重置不发送 `umo`。因此仅输入一个别名不等于选中相应会话，需要从候选中选择。会话框采用单选标签展示：回车或失焦提交手填草稿，再点击查询；回车本身不发请求。空草稿不会覆盖已有选择，清除按钮移除选择。失焦时若草稿与当前已选候选的完整展示标题相同，组合框丢弃草稿并保留选择，这是既有组件的交互边界。

跨页候选继续累计，同一 `umo` 的有效新响应更新名称、不产生改名前后的重复候选；过期响应不能改写候选或已选身份。候选来源仍限页面已加载过的记录，不新增全库会话接口、数据库迁移或鉴权行为。回归复用 `tests/maintained/test_provider_call_details.py`，覆盖同名、编号与别名碰撞、改名、空值及请求乱序；浏览器另验真实组合框的选择、手填、失焦和清除行为。

### 5.7 工具调用通知的显示方式

`provider_settings.show_tool_use_status` 保持布尔总开关及默认关闭，新增 `tool_call_notice_mode`（`text` 默认／`reaction`），邻近显示在 AI 配置中；`tool_call_react_ids` 默认 `182,187`，按逗号顺序尝试 ASCII 数字 ID；`tool_call_react_only_tools` 默认空，表示全部工具，非空按逗号分隔的完整工具名筛选。缺失或非法模式回落文字；空或非法 ID 不尝试回应而显示文字。配置读取自当前管道配置档，普通、流式、转普通与 Live/TTS 共用相同策略，不读取插件的独立配置或自动迁移运行配置。

表情方式只适用于支持原生回应的 aiocqhttp 群聊。界面明确提示“私聊仍使用正常工具文字提示（QQ 私聊不支持表情回应）”；其他平台也保留文字，WebChat 保留结构化调用及结果。总开关关闭时不发框架表情或文字。普通状态在调用开始时通知；启用结果展示时，保持原先延迟到结果阶段的时机，成功回应代替整条状态及结果摘要，失败则显示原工具名及前70字符结果。工具自己的直接发送、多媒体、模型回复、trace及工具历史不受影响。表情表示调用状态，不证明工具业务成功。

新增 `AstrMessageEvent.try_react(emoji) -> bool` 原生回应尝试契约，默认返回 False，不退化发送消息；aiocqhttp 实现区分缺消息编号、协议异常及成功。旧 `react() -> None` 保留既有兼容语义。公开包装 `astrbot.api.runtime.try_react(event, emoji)` 仅尝试 QQ 群原生回应，每次最多等待3秒，能力缺失／异常／超时返回 False，取消向上传播；不把旧 `react()` 无异常返回当作成功。协议客户端正常返回 None 是无响应数据的成功，仍不能保证客户端最终视觉展示。

core 在每条调用开始前通过公开 extras 契约声明当前调用通知由其管理；旧内置 tool_react 在框架表情方式接管时跳过，避免开始/结束双贴，文字方式仍保留旧插件独立行为，不自动禁用插件。流式仅在实际插入独立文字时发 break，表情成功不额外拆流；文字回退仍先分段后发送；回应尝试之间与文字回退前重查停止／回合失效状态，避免异步等待后继续补发。配置元数据同时覆盖默认值、保存校验及当前配置表单，四种现有界面语言同步。回归复用 `tests/maintained/test_tool_react.py`，使用真实适配器方法、模拟协议I/O和真实运行器桥接验证，不调用生产QQ接口。

## 6. 異常与降级兜底策略

| 场景 | 降级行为 |
|---|---|
| 底层 core 补丁模块缺失 | `astrbot/api/*` 经 `_bridge.resolve` 返回安全默认值，插件正常加载不抛 `ImportError` |
| 事件附加字段类型不符或缺失 | `astrbot/api/event/extras.py` 读取器返回对应类型的空默认值并记 debug 日志 |
| 新增可选参数未传或为 `None` | 完全走上游原有代码路径 |
| 三方合并出现冲突或漂移 | 以当前 `baseline/*` 锚点标签与 `maintained/installed_manifest.json` 为参照执行 `sync_audit.py` 与 `check_drift.py` |
| 台账 SHA-256 校验不匹配 | `test_manifest_guard.py` 与 `release_gate.py` 报错阻断发布 |

## 7. 版本号与发布规则

- **版本字符串三处严格一致**：`pyproject.toml` 的 `version`、`astrbot/__init__.py` 的 `__version__` 与 `maintained/VERSION` 完全一致，均带有 PEP 440 本地版本标记 `+mtnN`（形如 `4.29.4+mtn1`），由 `tests/maintained/test_version_marker.py` 强制校验。
- **纯基线版本号**：供严格调用 `packaging.version.Version()` 且不接受 local 段的场景使用 `astrbot.__version_base__`（即去掉 `+mtnN` 后的上游基线版本号，形如 `4.29.4`）。
- **基线锚点与发布标签**：上游基线使用附注标签 `baseline/*`（如 `baseline/v4.29.4`）长期保留；维护版发布标签格式为 `maintained/v<上游版本>-rN`（`N` 从 1 递增）。
- **分发范围**：本仓库遵循 AGPL-3.0-or-later 协议，仅打包并分发 core 本体（含构建后的 WebUI 静态资源），不包含任何第三方或私有插件。
