# Phase 2.1.2 并发复审与服务层基准

分支 feature/batch-message-forward，基准 3d70ffc25a19453c7f4cf802930bee509f1e64bb，开始时工作区干净。portfolio 指向 chenvision/zulip-im。沿用 PolarDev 的 ~/zulip-review-211、虚拟环境和 PostgreSQL 16 测试库。同步前三份相关 Python 文件哈希与上轮提交一致，WSL 中保留原测试备份和临时实验。未修改业务逻辑、历史报告或远端。

## 文件与复现

- zerver/transaction_tests/test_message_forward.py 的 ForwardCommitTest.run_race 为 test_two_batches 与 test_reproduce_known_mixed_send_metadata_race 提供独立频道和两条源消息。使用已有频道的权限配置创建新 Stream、Recipient 和一条 Subscription，先查证目标无消息且不活跃。
- zerver/tests/test_message_forward.py 的 assert_rejected 支持指定异常类型。test_restricted_destinations 断言 DirectMessageInitiationError，话题限制沿用通用 JsonableError 并检查原始权限函数被调用。两种场景均只解除相应限制，用同一批、同一目标成功转发，保留失败时行数及回调检查。
- zerver/tests/benchmark_message_forward.py 提供独立 ForwardBenchmark.test_measure。本报告为第四个文件。

在已同步的 Linux 仓库中激活 .venv 后执行以下命令。

~~~bash
./tools/test-backend zerver.tests.test_message_forward
./tools/test-backend zerver.transaction_tests.test_message_forward
./tools/test-backend --coverage --no-cov-cleanup zerver.tests.test_message_forward zerver.transaction_tests.test_message_forward
coverage report --rcfile=tools/coveragerc -m zerver/actions/message_forward.py
./tools/test-backend zerver/tests/benchmark_message_forward.py
~~~

## 并发结果与缺陷

两个线程使用独立数据库连接并核对 pg_backend_pid。包装 get_stream_by_id_in_realm，在真实读取两个旧实例后通过 Barrier 会合。双批次场景让第一批在 do_send_messages 前暂停，第二个连接使用 NOWAIT 实测行锁，要求 PostgreSQL 返回 LockNotAvailable。随后第一批提交，第二批继续。Event 和 Barrier 限时 10 秒，SQL statement_timeout 为 10 秒，Future.result 限时 30 秒并向主线程传播异常。检查自动提交恢复，finally 关闭线程连接，ExitStack 清理数据，ZulipTransactionTestCase 核对主键集合。未见死锁或残留。未穷举所有交错。

双批次共写入 4 条消息和 4 条个人状态，首条保持为第一批第一条，频道激活通知一次。保护位于 zerver/actions/message_forward.py 84–99 的批内复用和带锁刷新。WSL 临时负对照仅让 Stream 的非 NOWAIT no_key 加锁查询失效，保留刷新和探测，test_two_batches 如期因未抛 OperationalError 失败。

**混合竞争已复现，尚未修复。** 同时读空频道后，普通 check_send_message 持有旧实例等待两条转发提交，再写一条普通消息。三条 Message 和三条 UserMessage 都在，频道最终为活跃，但 first_message_id 指向第三条，激活通知函数调用两次。测试明确断言当前缺陷行为，测试通过表示复现成功。计数针对通知函数，不能推断终端收到两条通知。

根因是 zerver/actions/message_send.py 的 check_message 2055–2098 先取对象，do_send_messages 1520–1529 根据内存旧值执行 save(update_fields=...)。普通发送不参加转发专用的刷新协议。潜在影响包括普通发送之间或其他共享写入路径的竞争，这些组合未实测。

建议云端决定是否将保护下沉到 do_send_messages。候选方案为批量写入前按频道 ID 升序锁定需初始化或激活的行，重读状态并在同频道内共享，再按首条消息更新，只有实际状态变化时安排通知。需定义首条按分配顺序还是提交顺序，验证多频道锁顺序和普通发送开销。另一方案是条件 UPDATE 并按受影响行数决定通知，需要另行评估最小 ID 与先提交者的差异。修复时同步将混合测试改为断言第一条和一次通知。

## 性能实验

WSL 2、Ubuntu 24.04、Python 3.12、PostgreSQL 16。准备 100 条短数字私聊，固定取前 M 条。目标为单聊、2 人频道和 6 人频道，含发送者。每个目标先发一条初始化，保持暖缓存。每规模按 A 后 B 顺序，每组再预热一次并核对行数。每次测量置于相同外层事务内，测完回滚到相同数据起点。A 循环 M 次单元素 forward_messages，有 M 个内部保存点；B 一次转发 M 条，只有一个内部保存点。不计最外层提交、网络、HTTP 和提交后投递，不能外推到 M 次独立提交。

耗时取 3 次 perf_counter 中位数。SQL 用 queries_captured(keep_cache_warm=True) 单独采一次，排除保存点语句。tracemalloc 另采一次 Python 峰值，不含数据库和进程总内存。消息数 M 和个人状态数 U 为实际查询，核心写入行数为 M+U，不包含辅助表和更新。每格斜线左 A 右 B。

|目标|M|U|SQL A/B|毫秒 A/B|峰值字节 A/B|
|---|---:|---:|---:|---:|---:|
|单聊|1|2|7/7|9.21/10.53|162207/161831|
|单聊|10|20|70/43|96.23/74.36|428442/504092|
|单聊|50|100|350/203|375.60/343.49|1208427/1664493|
|单聊|100|200|700/404|849.73/650.27|2347152/3174789|
|2 人频道|1|2|8/8|13.07/11.16|162777/162821|
|2 人频道|10|20|80/53|110.33/84.08|377714/437850|
|2 人频道|50|100|400/253|541.32/443.27|1402821/1694940|
|2 人频道|100|200|800/504|1194.51/944.76|2366034/3481791|
|6 人频道|1|6|8/8|9.88/11.63|162631/162440|
|6 人频道|10|60|80/53|106.04/86.93|395142/454301|
|6 人频道|50|300|400/255|543.16/416.32|1519350/1906085|
|6 人频道|100|600|800/508|1171.64/854.84|2345966/3632022|

M≥10 时 B 的 SQL 和耗时中位数均较低，峰值内存均较高。6 人频道 100 条共 700 条核心记录，批量仍需 508 条 SQL。前一轮清缓存，本轮保持暖缓存，不能用两轮差值宣称优化。仅测小规模成员集合，固定顺序与 3 次采样限制了外推能力。未测大群、长正文、冷缓存与队列故障。

## 验证与阶段建议

后端 28/28 通过，事务 3/3 连续三轮通过（0.761、0.716、0.745 秒）。覆盖率合跑 31/31 通过，默认清理后另读数据为 0%，保留数据复跑 31/31，业务文件 47/47 语句覆盖，和 HTML 一致。基准 1/1 通过（67.320 秒）。三份本轮 Python 文件 Ruff check、format --check、mypy 通过。没有运行全仓测试。

建议暂缓 Phase 2.2 实施，先由云端确定公共发送路径修复范围、首消息语义与混合竞争的验收条件。本轮未进入下一阶段。
