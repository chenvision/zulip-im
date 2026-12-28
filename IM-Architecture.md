# zulip-im 第一阶段 · 消息发送机制与批量转发评估

分析基线为本地 zulip 的 main，HEAD 为 32b2ed58181fcde5bfa717df19e9901de32a4e71。行号以此版本为准。本文仅做静态分析，没有实现接口、运行压测或认定已读缺陷。

**结论**　可以复用现有发送流水线做非连续多选、一次请求逐条转发。Web 现有多选引用把内容拼成一份草稿，公开发送入口一次只构造一条消息，内部已有多条写入能力。三者分别见 web/src/compose_reply.ts 的 quote_multiple_messages（725–788）、zerver/actions/message_send.py 的 check_send_message（1735–1777）和 do_send_messages（1208–1230、1598–1609）。

## 1. 本地工作与引用约定

写入前 git status --short --branch 仅显示 main...origin/main，git rev-list --left-right --count HEAD...origin/main 为 0 0。未发现暂存、未暂存、普通未跟踪文件或相对本地远端跟踪分支的独有提交。未联网刷新远端，未判断已合入历史的作者归属，也未清理忽略文件。原目录无同名文档。

下文路径相对仓库根目录。为便于定位，S、R、I、Q 后的数字均为下列文件的源码行号，图中节点对应相邻正文的同名函数或模型。

|代号|源码路径|
|---|---|
|S|zerver/actions/message_send.py|
|R|zerver/models/recipients.py|
|I|zerver/lib/idempotency.py|
|Q|zerver/tornado/event_queue.py|

## 2. 从发送到收到事件

~~~mermaid
flowchart TD
  A["Web send_message 或 API POST messages"] --> B[send_message_backend]
  B --> C[check_send_message]
  C --> D{run_idempotently}
  D -->|命中缓存| E[返回已有结果或错误]
  D -->|需要验证| F["validate → Addressee.legacy_build → check_message"]
  F -->|单聊或多人私聊| G["recipient_for_user_profiles → DirectMessageGroup"]
  F -->|频道| H["access_stream_for_send_message → Stream.recipient"]
  G --> J[build_message_send_dict]
  H --> J
  J --> K["get_recipient_info → render_incoming_message"]
  K --> L["提及校验 → SendMessageRequest"]
  L -->|有键| M["run_with_lock 再查缓存"]
  M -->|已完成| E
  M -->|未完成| N[do_send_messages]
  L -->|无键| N
  N --> O["Message.bulk_create → create_user_messages → bulk_insert_ums"]
  O --> P["逐条注册 send_event_on_commit"]
  P -->|外层提交后| T["按端口发布通知"]
  T --> U["process_notification → process_message_event"]
  U --> V["accepts_event → add_event → 长轮询"]
  P --> W["SentMessageResult 列表 → API 返回单条结果"]
~~~

图中返回和通知是两条逻辑路径，箭头不代表 HTTP 响应和客户端收事件的先后。

1. **入口**　web/src/transmit.ts 的 send_message（14–47）跟踪 local_id，POST 到 /json/messages。zproject/urls.py 的 messages 路由（421–423）把 POST 交给 zerver/views/message_send.py 的 send_message_backend（40–101）。该函数把 direct、channel 归一到 private、stream，按类型解析 to。私聊的多个 ID 指向同一会话。解析逻辑另见 S 1612–1669 的 extract_stream_indicator、extract_private_recipients。
2. **请求封装**　send_message_backend（同文件 116–160）确定 read_by_sender 默认值，取幂等记录，传入当前用户、local_id 和 queue_id，最后返回消息 ID 等。S 1735–1777 的 check_send_message 分开定义 validate 和 send。前者通过 Addressee.legacy_build 构建目的地并调用 check_message，后者用单元素列表调用 do_send_messages，取结果第 0 项。是否执行由 I 149–183 的 run_idempotently 决定。
3. **共同准备**　S 2010–2054、2153–2204 的 check_message 规范化正文、确定组织，按下表解析目标，构造尚未写入的 Message，处理可选组件，再调用 build_message_send_dict。S 779–849、865–970 先计算收件集合，再渲染 Markdown，整理实际提及、通知与机器人信息。回到 check_message（S 2205–2233）检查频道全体、话题全体及用户组提及权限。

|场景|如何确定目标与权限|如何分发|
|---|---|---|
|单聊 A → B|S 2121–2147 的 check_message 检查接收者可见性。zerver/lib/recipient_users.py 的 check_sender_can_access_recipients（117–122）、recipient_for_user_profiles（93–115）、validate_recipient_user_profiles（63–92）及 get_recipient_from_user_profiles（16–59）校验用户、合并发送者并去重，普通单聊得到集合 A、B。|S 1903–1947 的 check_can_send_direct_message 区分私聊权限和发起新会话权限。S 551–604 的 get_recipient_info 优先用已知成员 ID，否则从 R 64–77 的 get_direct_message_group_user_ids 取成员。|
|多人私聊 A → B、C|同一入口得到集合 A、B、C。R 137–142 的 get_direct_message_group_hash 对 ID 去重排序，R 178–247 的 get_or_create_direct_message_group 和 bulk_get_or_create_direct_message_groups 查找或创建组。|R 143–177 的 set_up_new_direct_message_groups 建立组对应的 Recipient 和成员 Subscription。S 2121–2147、551–604 沿用私聊权限与成员路径，一条消息发到该组，不拆成两封单聊。|
|频道与话题|S 2055–2118 的 check_message 按名称或 ID 找频道，用 stream.recipient_id 构造收件目标。zerver/lib/streams.py 的 access_stream_for_send_message（649–700）检查发言权限组、代发、归档和跨组织限制。S 2104–2118 另查新话题与空话题策略。|S 384–415、470–549 的 get_recipient_info 通过 get_subscriptions_for_send_message 等取得订阅和通知信息。话题参与者影响话题提及等计算，不能把话题参与者当作全频道收件人。|

**收件集合为什么有好几份**　S 359–415、551–681 的 get_recipient_info 把可能被提及的人也纳入查询，再按实际成员范围筛选，分别维护活跃用户、可创建 UserMessage 的用户、长期不活跃用户、机器人和推送/邮件候选。S 1425–1469 的 do_send_messages 用活跃 ID 与已有 flags 的用户 ID 并集准备事件。因此统计用户状态行数不能直接代表实时客户端数。

## 3. 数据模型与已读状态

~~~mermaid
erDiagram
  UserProfile ||--o{ Message : sends
  Recipient ||--o{ Message : addresses
  UserProfile ||--o{ Subscription : holds
  Recipient ||--o{ Subscription : includes
  UserProfile ||--o{ UserMessage : owns
  Message ||--o{ UserMessage : carries
  Stream |o--o| Recipient : channel_target
  DirectMessageGroup |o--o| Recipient : dm_target
  Recipient {
    int id PK
    int type
    int type_id
  }
  Message {
    int id PK
    int sender_id FK
    int recipient_id FK
    string subject
    string content
    string rendered_content
  }
  Subscription {
    int user_profile_id FK
    int recipient_id FK
    boolean active
  }
  UserMessage {
    int user_profile_id FK
    int message_id FK
    int flags
  }
~~~

- **会话目标**　R 15–49 的 Recipient 以 (type, type_id) 唯一定位目标。type 为 2 时指 Stream，为 3 时指 DirectMessageGroup。图中两条目标关系互斥，type_id 是整数，并非两条数据库外键。反向定位见 zerver/models/streams.py 的 Stream（33–51）及 R 104–134 的 DirectMessageGroup。
- **成员关系**　zerver/models/streams.py 的 Subscription（368–395、427）按 (user_profile, recipient) 唯一，区分订阅是否有效、用户是否活跃。它回答谁属于这个目标。
- **消息正文**　zerver/models/messages.py 的 AbstractMessage（25–31、84–116）和 Message（167）保存发送者、目标、话题、原文和渲染结果。结合 S 1230、1266–1301 的 do_send_messages，一条群消息只写一份正文。
- **个人状态**　同文件 AbstractUserMessage（456–480、520）和 UserMessage（574–575）按 (user_profile, message) 唯一。read、mentioned 等位标记属于具体用户。转发产生新 Message ID，应重新计算状态。
- **已读排查顺序**　先看 S 1771–1776 的 send 是否传入发送者 ID，再看 S 1266–1274 的 do_send_messages 如何合并屏蔽发送者的用户。S 973–1049 的 create_user_messages 按私聊、通配提及等设置基础标志，再根据 mark_as_read_user_ids 或 limit_unread_user_ids 设置 read。长期不活跃、无需相关通知且 flags 为零的频道用户可能跳过写行。缺行不能直接解释成已读或未读。

## 4. 写入、事务与顺序

### do_send_messages 的批量边界

|阶段|行为和影响|定位|
|---|---|---|
|准备写入|atomic(savepoint=False) 包住发送函数，已有外层事务时不另设保存点。过滤 None 后对剩余请求的 Message 调 bulk_create。|S 1208–1230，do_send_messages|
|生成状态|处理附件和预览，逐条调用 create_user_messages，收集轻量行与事件使用的 flags，再统一调用 bulk_insert_ums。|S 1232–1301，do_send_messages；S 973–1049，create_user_messages|
|写状态表|空列表直接返回，否则按 message_id 排序，借助 execute_values 写入用户、消息、flags 三列，冲突跳过。排序用于统一外键锁顺序、降低死锁风险。|zerver/lib/user_message.py 52–83，bulk_insert_ums|
|组装结果|处理组件、消息字典、话题可见性、频道元数据，逐条安排事件、链接预览和机器人任务，再构造 SentMessageResult 列表。|S 1303–1355、1425–1609，do_send_messages|

**三个容易混淆的顺序**　S 1221–1230、1598–1609 的 do_send_messages 按过滤后的请求遍历并收集结果。zerver/lib/user_message.py 64–83 的 bulk_insert_ums 排的是状态行锁顺序。Q 218–228 的 add_event 推入各客户端自己的队列。这三处都没有提供跨并发请求的全局到达顺序保证。若输入含 None，不能按原始下标直接配对。建议显式返回序号、源 ID 和新 ID，不假定新 ID 连续。

### 重试到底能否避免重复消息

- **无键**　I 46–72 的 get_or_create_idempotent_request 在缺少 Idempotency-Key 时返回 None。I 166–170 的 run_idempotently 直接执行验证与发送。两次独立成功的重试可能各自创建 Message。即使状态写入有 ON CONFLICT DO NOTHING，新消息 ID 不同，仍不会触发同一用户同一消息的唯一冲突（zerver/models/messages.py 520、574–575，AbstractUserMessage、UserMessage）。
- **有键**　I 46–72 接受规范 UUID 或带双引号的 UUID。zerver/models/idempotent_requests.py 10–34 的 IdempotentRequest 按组织、用户、键约束唯一，未把正文或目的地作为唯一条件。该模型第 25 行定义的保留期为 24 小时，不宜假定永久去重。I 75–87、149–183 的 get_cached_result 和 run_idempotently 优先重放成功结果或已缓存错误。
- **并发**　缓存未命中时先 validate，再进入 I 116–146 的 run_with_lock。durable 事务内以 nowait、no_key 获取请求行锁，锁冲突转为 IdempotencyKeyInUseError，拿锁后复查缓存，再执行发送并保存结果。I 90–113、177–183 的 cache_error 和 run_idempotently 另行处理可缓存的客户端错误，不把 5xx 当作此类结果。已有并发与回滚用例见 zerver/transaction_tests/test_idempotency.py 的 test_concurrent_request_gets_conflict_error（127）、test_failing_concurrent_request_waits_for_result（142）、test_failed_work_is_rolled_back_and_cached（165）。
- **边界**　S 1754–1777 的 validate 在上述锁事务之前，R 178–247 的私聊组查建可能已发生。发送事务回滚不能据此推断所有准备工作都被撤销。S 1553–1557 与 Q 1342–1345 的 local_id 用于发送端事件关联，和 I 46–72 的请求幂等键作用不同。

## 5. 从提交到实时分发

1. S 1425–1557 的 do_send_messages 构建 InternalMessageEvent 和用户数据，附上可选 local_id、sender_queue_id。zerver/tornado/django_api.py 的 send_event_on_commit（274–291）用 transaction.on_commit 注册回调。外层回滚不会触发该回调，提交成功也不等于接收端已经收到。
2. 同文件 _send_event_dict_rollback_unsafe（242–263）按组织的 Tornado 端口划分用户，调用 queue_json_publish_rollback_unsafe，并提供 send_notification_http（179–205）作为回调。zerver/lib/queue.py 的 queue_json_publish_rollback_unsafe（469–478）在启用 RabbitMQ 时发布到队列，消费入口见 Q 1851–1866 的 get_wrapped_process_notification。未启用时才调用传入的处理器。zerver/tornado/views.py 的 notify（52–56）注明该 HTTP 注入入口用于 Puppeteer 全栈测试。
3. Q 1790–1796 的 process_notification 把 message 交给 process_message_event（Q 1139–1354）。后者构建含个人 flags 的事件，为发送端补 local_message_id，执行 accepts_event 及镜像回环过滤，再调用 add_event（Q 218–228）入队并尝试结束等待中的请求。
4. zerver/tornado/views.py 的 get_events_backend（149–159、277–285）传入 last_event_id 等参数调用 Q 798 起的 fetch_events。该游标用于队列取事件，不能当作消息 ID 或发送去重键。写入、事件入队、客户端已读是三个独立观察点，分别见 S 1230、Q 218–228、S 1018–1024。

## 6. 现有转发和可复用代码

|已有能力|源码定位|对新功能的意义|
|---|---|---|
|选取范围|web/src/compose_reply.ts 的 get_highlighted_message_ids（211–230）从浏览器选区提取首尾 ID，调用 rows.get_ids_in_range。web/src/message_actions_popover.ts 的 quote_from_menu（50–79）传递选中 ID。|可复用 ID 数组和菜单入口。范围选择不能自然表达只要第 2、5、9 条。|
|单条转发|web/src/compose_reply.ts 的 quote_messages（590–617）、quote_single_message（618–686）、setup_compose_to_forward_single_message（346–364）准备编辑框和引用内容。|可复用目标选择交互与引用样式。|
|多条引用|同文件 build_and_process_quote_assets_for_messages（687–724）和 quote_multiple_messages（725–788）处理素材，逐项调用 generate_replace_content（531–568），第 774 行用两个换行拼接后替换占位内容。|本路径生成一份可编辑草稿。结合 web/src/transmit.ts 的 send_message（32–47）和 S 1771–1777 的 send，不能直接得到每条源消息独立的新 ID。|
|内部批量写入|zerver/lib/onboarding.py 的 send_initial_direct_messages_to_user（76、187）及 send_initial_realm_messages（327、555）调用 do_send_messages。S 2386–2425 的 internal_prep_private_messages 预取活跃用户和多组私聊。|可参考预取和组批，内部系统消息准备逻辑不应代替外部用户权限校验。|

## 7. 第二阶段建议方案（未实现）

**建议首版限定为一个目标、一次提交、每条独立成消息，整批成功或失败。** 例如选中 2、5、9，预期写入三条新正文，返回三组对应关系。若第 5 条无权读取，预期本批新增正文为零。以下均为设计和验收建议。

1. **多选**　用独立 ID 集合保存勾选结果，取消后移除。提交时明确采用列表显示顺序，冻结有序数组，拒绝空批、重复 ID 和超限输入。复用 web/src/compose_reply.ts 211–230、590–617 的选取与分派接口，避开 quote_multiple_messages 第 774 行的合并逻辑。
2. **源权限**　服务端逐条调用 zerver/lib/message.py 的 access_message（399–462，is_modifying_message=False）。该函数取源记录并调用 has_message_access（598 起），缺失或无权时统一报错。不要信任客户端提交的作者、正文或只按 UserMessage 是否存在判断。若要求转发时源文未发生变更，在事务内复验版本或评估 lock_message 参数（412–442），并固定加锁顺序。
3. **目标权限与内容**　以当前用户为发送者，对每条构造带来源说明的引用正文，经 S 2010–2233 的 check_message 校验。保留私聊、频道和提及检查，禁止通过跳过校验或冒用原作者实现转发。首版建议限制为纯文本引用，检查提及不会重新通知、私有附件不会被意外共享。依据为 S 821–849 的 build_message_send_dict、S 1232–1263 的 do_send_messages 及 zerver/lib/streams.py 674–700 的 access_stream_for_send_message。
4. **组批**　沿用 S 1754–1777 的 validate/send 分层，先得到完整请求数组，任何一条失败都停止。一次调用 S 1208–1230 的 do_send_messages，不传 None。按原发送端 read_by_sender 规则传用户 ID，不能把源消息的 flags 复制给目标用户（S 1266–1301、1771–1776）。需要部分成功时应另定逐项事务、结果和重试协议。
5. **重试**　参考 I 116–183 的 run_with_lock、run_idempotently，在批次层处理一次幂等，设计可序列化的批量结果和操作类型隔离，校验有序源 ID、目标与选项的请求指纹。同键不同参数应拒绝。不要给每条复用同一个请求键，也不要把 durable 事务循环嵌入外层事务。缓存结果只需 ID 映射，不回显源文。
6. **性能和验收**　先测 1、10、50 条分别转入小群和大频道，记录 SQL 次数、状态行数、提交耗时及事件到达延迟。S 1017–1049 的 create_user_messages 对每条遍历候选用户，S 1531–1540 的 do_send_messages 仍有逐消息处理，批量 INSERT 不会消除这些成本。逐条 access_message（zerver/lib/message.py 429–462）也可能增加查询次数，先量化再决定是否预取。

|建议验证场景|预期观察|源码依据|
|---|---|---|
|非连续三条、目标为单聊／多人私聊／频道|每种目标各测一次，返回三个对应 ID，未选内容不出现|S check_message 2055–2156，do_send_messages 1598–1609|
|源消息不可见、已删除或目标禁言|整批无新增正文、状态和发送事件|zerver/lib/message.py access_message 442–462；S check_message 2087–2147；zerver/tornado/django_api.py send_event_on_commit 274–291|
|并发同键、响应丢失后重试|至多一批成功写入，完成后按键重放结果，竞争时允许冲突|I run_with_lock 116–146；zerver/transaction_tests/test_idempotency.py 127–165|
|发送者、普通收件人、屏蔽发送者的用户、长期不活跃用户|分别检查新消息 flags、状态行是否存在与事件载荷，保留源消息原状态|S create_user_messages 1017–1049、do_send_messages 1266–1301；Q process_message_event 1338–1354|

以上场景尚未执行。只有复现具体偏差后，才能将其列为已读缺陷或优化成果。
