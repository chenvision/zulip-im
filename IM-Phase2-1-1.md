# Zulip IM · Phase 2.1.1 批量转发复审整改

基准为 feature/batch-message-forward 上的 5bbf779144263cce1018b59726aebb4da1047029。开始时 git status -sb 只显示该分支与 portfolio/feature/batch-message-forward 同步，工作区干净。portfolio 指向 chenvision/zulip-im，origin 仍指向官方项目。未改动历史分析与阶段报告。

## 改动与验证范围

|相对仓库根目录的文件|增加|删除|
|---|---:|---:|
|zerver/actions/message_forward.py|24|2|
|zerver/tests/test_message_forward.py|320|2|
|zerver/transaction_tests/test_message_forward.py|54|0|
|IM-Phase2-1-1.md|101|0|

下文 S 指 zerver/actions/message_send.py，F 指 zerver/actions/message_forward.py，T 指 zerver/tests/test_message_forward.py。行号对应本阶段代码。未改通用消息发送逻辑，未增加 HTTP、前端或幂等性。

## 四项 P1

### 01 空频道首消息与激活状态 · 已复现并修复

对照实验将本阶段同一组 28 个测试分别用于基准业务文件和整改版。基准记录 4 个失败项，涉及 3 个方法。按名称和 ID 指定新频道时，首条分别应为 53、56，实际为 55、58；不活跃频道的激活通知调用 3 次；超大整数在访问数据库前未被拦截。整改后 28 项全部通过。T 186–214 还验证已有首消息再次转发不改写首条。

根因在 S 2055–2098 的 check_message。按名称或 ID 解析时，zerver/models/streams.py 的 get_realm_stream（309–310）、get_stream_by_id_in_realm（339–340）各自重新查库。S 931–934 的 build_message_send_dict 保存不同 ORM 实例。do_send_messages（S 1520–1529）根据实例中的旧值更改并保存 first_message_id 和 is_recently_active，后一实例仍认为频道为空或不活跃。

F 54–89 先把调用者直接提供的 Stream 转回 ID，避免信任跨组织或过期对象。首条经原始组织范围查询及权限校验，后续使用 zerver/lib/addressee.py 158–168 的 for_stream 复用这一实例。每条仍过 check_message，保留频道发言、话题创建等检查（S 2087–2118）。T 462–465 覆盖跨组织对象。

仅复用对象无法协调并发批次。F 90–99 在空频道或未激活时，于发送前按组织加 PostgreSQL FOR NO KEY UPDATE 行锁并重新读取两个字段。后来的批次可看见先提交批次的更新，代价是热点频道可能等锁。普通已激活且有历史的频道不增加这次锁查询。

额外 WSL 临时实验在一次性测试库中将已有频道元数据置空并标为不活跃，用两个线程、独立数据库连接在刷新前用 Barrier 同步。两批各两条得到 [33,34] 和 [35,36]，最终首条 33，激活通知一次。该实验只模拟空频道的元数据状态，未模拟真正无历史时的所有业务行为。真实新频道另由 T 186–214 验证。未覆盖普通发送与转发竞争。普通发送仍可能持有旧对象，通用路径不在本次范围内。

### 02 首次多人私聊的访客事件 · 未复现重复，不改业务代码

T 215–252 建立受限用户可见性，创建不自动订阅默认频道的真实 Guest。先断言有两名用户需要对该访客变为可见，再验证这两人各出现一次 realm_user/add，三条普通消息事件按返回 ID 完整出现。最初使用默认订阅的测试未产生预期事件，原因是共享频道已经建立可见性。修正前置条件后，基准和整改版都通过。

S 1950–2005 的 get_recipients_for_user_creation_events 除了查历史消息还检查共享订阅。check_message（S 2121–2147）首次计算可见性后就解析私聊组。zerver/models/recipients.py 143–177 的 set_up_new_direct_message_groups 已写入所有成员的 Subscription。下一次调用 zerver/lib/users.py 873–938 的 bulk_get_subscribers_of_target_user_subscriptions 能读到这些记录。因此重复计算不必然导致重复事件。S 1460–1469 和 zerver/actions/create_user.py 399–490 按目标用户分发。没有扩大访客权限或过滤正常事件。跨请求同时首次建组仍需另测。

### 03 回滚及事件 · 已补充真实数据库测试

- T 253–299 在 do_send_messages 入口、do_claim_attachments、do_widget_post_save_actions 分别抛错。注入时检查新建 1 个 DirectMessageGroup、1 个 Recipient、3 个 Subscription，以及各阶段新增的 Message/UserMessage 数为 0/0、3/0、3/9。异常后检查恢复到原数量且无提交回调。切入点见 S 1230–1238、1301–1306。
- T 300–334 先实际执行发送，查询确认频道首条、活跃状态、自动关注 UserTopic 均已改变，再让发送结果少一项。F 100–103 的严格配对抛出 ValueError，外层事务回滚全部变更。另见 T 136–152 第二条事件注册时失败。
- T 335–348 检查上层回滚。zerver/transaction_tests/test_message_forward.py 的 ForwardCommitTest.test_outer_transaction 使用独立的 ZulipTransactionTestCase 验证真实最外层提交及回滚。回滚不投递，提交前不投递，提交后收到两条消息事件。首版测试遗留新 Client，已改为仅清理该测试新建的客户端，测试框架的全表主键检查通过。

F 38 起的 atomic 覆盖校验、组创建、发送及映射。S 1208–1230 的内层 atomic 无独立保存点。zerver/tornado/django_api.py 274–291 用 on_commit 延迟通知。测试在 process_notification 处捕获事件，未进行真实外部队列故障演练。提交后通知失败不能回滚数据库，缓存、日志、网络和数据库不具备跨系统原子性。

### 04 开发环境 · 已跑通

依据 docs/development/setup-recommended.md 109–165 和 setup-advanced.md 10–56，使用已有 PolarDev（WSL 2、Ubuntu 24.04、systemd）内独立 Linux 工作副本。另一 Ubuntu 此前挂载失败，本轮保持停止状态。未注销发行版、删除虚拟磁盘或使用原有业务库。初检无 PostgreSQL 集群，配置后 PostgreSQL 16、Redis、RabbitMQ、Memcached 均处于运行状态。

官方 tools/provision 完成系统及 Node 依赖阶段后，直接从 files.pythonhosted.org 下载很慢，停止本次卡住的同步进程。在独立临时目录替换锁文件副本的包下载主机为清华镜像，保留版本、哈希、Git 修订号，uv sync --frozen --no-managed-python 安装到测试副本的 .venv。继续执行官方 tools/lib/provision_inner.py 完成数据库迁移和初始化，输出环境配置成功。仓库的 uv.lock 未修改。测试副本位于 ~/zulip-review-211，后续先同步代码再激活 .venv。三份 Python 文件的 SHA-256 已与 Windows 工作区核对一致。主机 D 盘检查时仍有约 42 GB 可用。

## 最终测试记录

|命令或检查|实际结果|
|---|---|
|./tools/test-backend zerver.tests.test_message_forward|28 个方法通过，4.468 秒|
|./tools/test-backend --coverage zerver.tests.test_message_forward|同一组 28 个通过，8.044 秒。coverage report --rcfile=tools/coveragerc 对 F 报告 47 条语句、0 缺失、100% 语句覆盖率|
|./tools/test-backend zerver.transaction_tests.test_message_forward|独立事务测试 1 个通过，0.220 秒|
|Ruff check、Ruff format --check、mypy|本阶段 3 个 Python 文件全部通过。首次 mypy 指出的可空 recipient_id 与混合列表推断均已处理|
|额外性能和并发实验|WSL 临时脚本各 1 项通过，未纳入提交的 29 个测试方法，数据见下文及 P1-01|

测试使用真实 PostgreSQL、Django ORM 和 Zulip 渲染器。部分用例通过 mock 注入异常、抓取通知或模拟不连续 ID。未运行全仓测试，也未测浏览器、外部投递和分支覆盖率。覆盖率复跑不重复计数。

## 六项 P2

### 01 SQL 查询 · 实测随批量增长

用临时 ZulipTestCase 先准备 100 条短数字私聊，发送者为 hamlet，目标为 cordelia 或只订阅这两人的频道。两类目标先各转发一条预热会话。每个规模用 zerver/lib/test_helpers.py 217–268 的 queries_captured 默认设置清缓存、排除 SAVEPOINT，只统计 forward_messages。另独立重复调用，用 tracemalloc 测 Python 分配峰值，避免 SQL 采集开销混入内存。每格一次测量，非吞吐量或时延评测。

|消息数|单聊 SQL|频道 SQL|每种目标新增 UserMessage|单聊峰值（字节）|频道峰值（字节）|
|---:|---:|---:|---:|---:|---:|
|1|13|14|2|171074|160017|
|10|49|59|20|470483|451281|
|50|209|259|100|1810617|1722242|
|100|410|510|200|3275577|3277920|

F 61–88 循环调用 zerver/lib/message.py 399–462 的 access_message，逐条读取源并判权。S 2010–2233 的 check_message 重复做目标检查和渲染准备，S 359–681 的 get_recipient_info 重复计算订阅及通知对象，S 1331–1359 还可能逐条查询话题策略。表中是总数，未将每条 SQL 归因到单个函数。本阶段未合并权限查询或承诺优化比例。

### 02 内存 · 大群仍有放大风险

M 条消息、每条 N 名接收者时，F 保留 M 个请求及其用户集合。S 973–1049、1266–1301 和 1425–1557 还会生成个人标志、轻量状态行和事件数据。在常规全员写入情形，状态行数约 M×N，用户相关内存可达 O(M×N)，另需正文、渲染结果与事务回调空间。长期不活跃等情况会改变行数。上表只测 N=2，未测大群、进程 RSS、数据库内存或外部队列。

### 03 附件 · 误拒绝成立，保留保守策略

F 16–35 的子串规则会挡住仅讨论 user_uploads/ 目录的文字，T 466–469 固定了这个已知限制。暂不放宽，避免让旧消息或异常格式绕过检查。T 388–402 真实上传文件并通过私聊关联，使用 zerver/lib/attachments.py 111 起的 validate_attachment_request 检查前后权限。原接收者仍可访问，目标用户仍无权限，附件仍只关联原消息。T 470 起模拟意外渲染出附件路径，验证 F 73–83 拒绝发送。后续若细化规则，应先覆盖编码、历史链接和不同存储后端。

### 04 已读状态 · 与现有规则一致

T 403–436 实测 website 发件人已读、API 发件人未读、普通接收者未读、屏蔽发送者的用户已读。源消息收藏及已读位保持，新消息不继承源状态。长期不活跃且无通知需求的频道用户对普通和转发消息均未创建状态行。依据为 zerver/models/clients.py 20–47 的 default_read_by_sender、S 1266–1275 的屏蔽集合和 S 1017–1049 的状态计算。不能将缺行直接等同已读。

### 05 特殊提及 · 有效对照通过

T 437–461 使用真实用户、创建的用户组和已有话题参与者，组合三或五个反引号围栏。先断言普通发送确实设置用户、用户组、频道或话题对应标志，再验证转发保留字面内容且不再设置对应标志。组成员映射见 S 852–863，围栏见 zerver/lib/markdown/fenced_code.py 164–178。正常消息通知、提醒词仍适用。

### 06 输入与权限边界 · 补齐校验与测试

zerver/models/messages.py 26 的源主键使用 AutoField。F 46–52 现在拒绝布尔值及正 32 位整数范围外的 ID，避免超大整数进入 ORM。T 349–387 检查恰好 100 条、引用后超长、特殊系统消息、中间消息不可见、禁止发起新私聊、禁止新话题。权限分支见 S 1903–1947、2104–2118。结果短缺见 P1-03。

## 复审建议与阶段判断

建议云端优先复核 F 的 forward_messages 目标复用与锁范围、S 的 get_recipients_for_user_creation_events 和 do_send_messages、T 的访客前置条件及回滚注入、事务测试的清理逻辑。性能及并发临时脚本未随仓库发布，若要长期比较应固化为独立基准。

本地判断已具备进入 Phase 2.2 设计评审的条件，待独立复审后再决定实施。源消息和权限未全程锁定，校验后可能被编辑或撤权。普通发送并发竞争、跨请求访客事件、附件误拒绝、大群性能及提交后通知失败仍需跟踪。当前无批次幂等保护，重复调用会重复发送。未开发新 API、前端或幂等框架。
