# zulip-im 2.1 · 后端逐条批量转发

开发分支为 feature/batch-message-forward，起点为 main 的 32b2ed5818。原工作区只有未跟踪的 IM-Architecture.md，已保留。全部新增文件留在工作区审查，未提交、未推送。

## 变更范围

|文件|新增行数（含空行）|用途|
|---|---:|---|
|zerver/actions/message_forward.py|82|纯文本引用、权限检查、组批和结果映射|
|zerver/tests/test_message_forward.py|156|12 个 ZulipTestCase 测试方法|
|IM-Phase2-1.md|81|本报告|

未修改现有代码、数据库结构、HTTP 路由、前端或幂等框架。当前没有可直接调用的网络接口。

## 调用约定

zerver/actions/message_forward.py 38–82 的 forward_messages 接受以下位置参数或同名关键字参数。

|参数|类型与语义|
|---|---|
|sender|当前已认证的 UserProfile，调用方负责从登录上下文取得，作为实际发送者|
|client|Client，按 default_read_by_sender() 决定是否把新消息对发送者标记已读|
|source_message_ids|Sequence[int]，1 至 100 个互异正整数，按输入顺序处理|
|target|一个服务端构造的 Addressee，整批共用。单聊用 for_user_profile，多人用 for_user_profiles，频道用 for_stream_id(stream.id, topic)。构造器见 zerver/lib/addressee.py 182–229|

示例仅供已初始化的 Django 业务上下文使用。

~~~python
pairs = forward_messages(sender, client, [9, 2, 5], Addressee.for_stream_id(stream.id, "复盘"))
~~~

返回 list[tuple[int, int]]，例如 [(9, 501), (2, 507), (5, 523)]。示例数字仅说明映射。使用 zip(strict=True) 按返回位置配对，数量不匹配会抛错并回滚。

## 调用链与安全约束

~~~mermaid
flowchart TD
    A["forward_messages · 外层 atomic"] --> B["校验数量、正整数、去重"]
    B --> C["逐条 access_message → has_message_access"]
    C --> D["_plain_text_quote → get_unused_fence → normalize_body"]
    D --> E["check_message · 目标私聊或频道权限"]
    E --> F["build_message_send_dict → get_recipient_info → render_incoming_message"]
    F --> G["检查渲染结果并追加 SendMessageRequest"]
    G -->|还有源消息| C
    G -->|全部通过| H["一次 do_send_messages"]
    H --> I["Message.bulk_create → create_user_messages → bulk_insert_ums"]
    I --> J["逐条 send_event_on_commit → 有序结果映射"]
    J -->|最外层提交| K["Tornado process_notification → process_message_event → add_event"]
    J -->|提交前发生异常| L["回滚写入并丢弃本批提交回调"]
~~~

- 源权限由 zerver/lib/message.py 399–462 的 access_message 逐条校验，is_modifying_message=False。作者、内容均来自数据库。不会复制源 UserMessage，也不调用源消息的已读更新接口。
- 引用见新增业务文件 16–35。拒绝特殊系统消息、带链接、图片、附件标志或含 user_uploads/ 的源内容，包括部分只是讨论该路径的普通文本。作者名和原文放进同一个显式 text 代码块，Markdown 按字面显示。zerver/lib/markdown/fenced_code.py 164–178 的 get_unused_fence 避免原文提前结束围栏。若 normalize_body 会截断则拒绝该批。
- 目标权限沿用 zerver/actions/message_send.py 的 check_message（2010–2233），不跳过频道、话题、私聊和提及权限检查。新增文件 54–77 还拒绝渲染器识别出的用户、用户组、全频道、话题提及以及潜在附件、链接、图片。普通新消息通知与提醒词规则仍照常生效。允许读取并不等于组织允许向外转述，当前没有增加跨会话内容治理策略。
- 同文件 message_send.py 的 build_message_send_dict（779–970）、get_recipient_info（359–681）、do_send_messages（1208–1609）负责准备、批量保存、个人状态和事件注册。状态写入见 zerver/lib/user_message.py 的 bulk_insert_ums（52–83）。事件经 zerver/tornado/django_api.py 的 send_event_on_commit（274–291）交给 zerver/tornado/event_queue.py 的 process_notification（1790–1796）、process_message_event（1139–1354）和 add_event（218–228）。

## 事务边界

外层 transaction.atomic 从输入校验覆盖到返回列表构造，内部 do_send_messages 使用 atomic(savepoint=False)。准备阶段可能查建私聊组、Recipient 和 Subscription（zerver/models/recipients.py 143–247），也可能执行渲染和缓存访问。同库事务内新增的记录随失败回滚。缓存、日志及其他非事务性外部副作用没有回滚保证。未锁定源消息，引用的是逐条读取时的内容，不保证并发编辑时整批来自同一时刻。

异常向外传播，提交前失败时整批 Message、UserMessage 写入回滚，on_commit 注册随回滚丢弃。若嵌入上层事务，实际提交由上层控制。数据库提交后才执行通知回调，此时投递失败无法撤销已提交的消息。不能承诺数据库和外部消息队列跨系统原子交付。

## 测试记录

|检查|结果|
|---|---|
|Ruff 0.17.8 check、format --check|两个 Python 文件均通过。仓库 uv.lock 锁定 0.17.1，实际用了本机现有版本|
|Python 3.13 py_compile|两个文件编译通过|
|一次性隔离检查|16 项通过。用模拟依赖加载实际业务函数，覆盖 1/3/100 条、有序且不连续的新 ID、只发送一次、空批、重复、101 条、零、布尔值、中间附件以及七种不安全渲染字段。脚本未入库，未调用真实 ORM、Markdown 或事务|
|官方后端测试与覆盖率|启动失败。PolarDev 缺少仓库 .venv，tools/test-backend 提前退出。Ubuntu 启动报 ERROR_FILE_NOT_FOUND，无法挂载 ext4.vhdx。12 个方法均未执行，未得到覆盖率或数据库集成结果|
|其他|未运行全量回归、mypy 或压力测试|

在已 provision 的 Zulip 环境中复跑命令为 `./tools/test-backend --coverage zerver.tests.test_message_forward`。

测试文件 40–83 行覆盖非连续单聊、多人私聊与频道话题，84–107 行覆盖源不存在、源不可见、目标不可写、非法列表和中间内容失败。108–124 行让首次发送事件正常注册，在第二次注册时注入异常，检查消息数、用户状态行数及提交回调。125–156 行验证非连续结果 ID、源消息和状态不变、提及保持字面文本。以上为用例设计，真实运行结果仍待确认。

## 后续工作

1. 每条独立访问、目标检查与渲染带来重复查询。状态构造工作量随消息数和收件人数增加，外层事务还涵盖准备时间。建议按 1、10、50、100 条记录 SQL 数、状态行数及事务时长，当前没有性能数字。
2. API 只接受源 ID 数组和一个目标描述。服务端解析身份及组织范围，返回有序的 source_id、message_id 对，并限制调用频率与总输入大小。
3. 当前重复调用会再次发送。后续结合 zerver/lib/idempotency.py 116–183 的 run_with_lock 和 run_idempotently，在现有原子函数外管理批次幂等，避免在内部嵌套 durable 事务。绑定操作类型、有序 ID、目标与选项的指纹，同键不同内容拒绝，同键成功重试返回原映射。
