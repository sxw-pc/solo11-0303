# 异构工池公平派工台

面向媒体渲染及批处理平台的工池值班员。在异构节点上，渲染与编码任务竞争 CPU、内存和加速卡。值班台决定是否接纳任务，哪个工人可领取一段执行时间，何时可中断有检查点的作业，以及失败后如何续跑及结算。

## 运行

Python 3.11+ 与标准库 SQLite。在项目根目录运行。

```sh
python -B -m fairpool --db studio.sqlite demo
python -B -m fairpool --db studio.sqlite audit
python -B -m unittest discover -s tests -v
```

| 命令组 | 操作与可观察决定 | 持久对象 |
| --- | --- | --- |
| `admission` | `pool` / `lane` 配置工池与信用权重，`certify` 换发工人凭据，`submit` 判断有无合法执行形状 | 工池、租户通道、工人凭据、队列任务 |
| `dispatch` | `tick` 发放一轮信用，`warrant` 录入可用授权，`claim` 决定授予、延期或抢占后授予 | 轮次、时钟、余额、授权、分配依据 |
| `execution` | `checkpoint` 持久化继续点，`ack` 完成结算，`reap` 回收过期执行权 | 租约、检查点、结算、结果 |

可在空库依次 `run fixtures/admission.json`、`run fixtures/dispatch.json` 和 `run fixtures/execution.json`。`<组> inspect` 查看业务状态。`<组> <操作> --id <收据> --input <JSON 文件>` 提交一个操作，JSON 内容取 fixture 的 `args`。`run` 接受含 `id`、`op`、`args` 的命令数组。命令分别原子落库，预期业务拒绝可保留在运行批次中。相同收据可安全重试，状态变化后应使用新收据重新裁定。`audit` 在新库中从收据逐条复算，比较每个结果及全部业务表。

## 合成条与返工交付

`composite.build` 只读取 `execution.ack` 已写入 `results` 的作业输出，按层用 `pixel = (top*coverage + bottom*(16-coverage)) // 16`（色值与覆盖均为 0..16）从底向上合成；ack 之前同一请求会被 `unknown or unavailable record` 拒绝。

在只有历史压平色值的渲染条上改顶层、并露出被遮底片时，`composite` 另提供一条可签发的返工交付链（全部命令同样走收据原子落库与 `audit` 复算）：

| 操作 | 作用与可观察决定 | 持久对象 |
| --- | --- | --- |
| `composite.recheck` / `composite.cut` | 按历史格 `(history, 旧顶色, 旧覆盖)` 枚举全部成立底色；裁片分析给出新顶色下每个候选底色的像素。候选输出唯一即 `determinate`（可证裁片），否则返回 `pending` 候选集（如顶色 11 时为 `[9,10]`） | 无（纯复核，仍留收据） |
| `composite.register_order` | 登记返工委托：历史条 `history`、旧顶配方 `recipe`（每格 `{top,coverage}`，也接受 `pixels/alpha` 层载荷或并行数组）、初始改单 `directive`（改顶色或 `remove` 去顶层）、指定补渲作业 `render_job` 与已授权交付边界 `boundaries`（`cut` 可证裁片 / `whole` 整条一次） | `rework_orders` |
| `composite.elect_boundary` | 值班员选择首个对客户生效的交付边界（先交裁片或等齐整条） | `boundary_choices` |
| `composite.revise` | 合法登记勘误/修订单（如第一格顶色 12→11），生成不可变指令版本；已交付格标记 `already_delivered`，修订只作用于未交付部分 | `rework_revisions` |
| `composite.preview` | 只预览不签发，返回当前指令在已有证据下的 `determinate`/`pending` 逐格评估 | `rework_previews` |
| `composite.bind_bottom` | 显式绑定补渲底片作业；`deliver`/`release` 也会在首次取证时惰性绑定 | `bottom_bindings` |
| `composite.deliver` / `composite.release` | 签发带编号、校验和与签发依据的交付收据。证据双闸门：引用作业必须是本单登记的补渲作业（同色但来自其他作业一律拒绝），且其实际完工像素按旧配方复算必须等于历史条（如 B 像素 `[8,10]` 复算出 `[12,2]`）；存在待定像素时拒绝签发 | `delivery_receipts` |
| `composite.read_delivery` | 按交付号回读原像素与签发依据，重算校验和与依据数学，进程重开同库后仍然有效 | 读 `delivery_receipts` |
| `composite.order_status` | 汇总逐格状态，区分 `delivered`（已交）、`preview_only`（仅有预览）、`pending_render`（待补渲）与 `ready`，并给出按已交收据合并的 `customer_strip` | 聚合视图 |

验收情景：历史条 `[12,2]`，第一格旧顶 16/覆盖 8（成立底色仅 8、9），初始指令把第一格顶色改 12、第二格去顶层。先签第一格交付 `L=[10]`（两种底色都得 10），再登记顶色→11 的修订单并用 `execution.ack` 接纳补渲作业 B 的实际像素 `[8,10]`；重开库回读 `L` 仍为 10 且依据有效。路线 A 凭 B 复算 `[12,2]` 放行第二格 10，本单对客结果为 `[10,10]`（修订不溯及已交 L）；路线 B 只预览未交付，则在修订版指令与 B 完工后用一张整条收据给出 `[9,10]`。`tests/test_rework.py` 完整编码了两条路线、重启回读、异作业同色拒绝与状态区分。

## 派工与执行口径

- 单位成本为 `max(cpu, ceil(ram / 4), accelerator * 4)`。领取先预扣 `单位成本 × 切片长度`。有排队工作的租户每轮增加其权重额度，闲置通道清掉正余额但保留债务。等待可在工池上限内借用信用。已能获准的候选用优先级与等待时间排序，余额和稳定标识作平局裁决。
- 凭据限定工池、能力标签、三维容量和代次。派工会检查正在运行的全部作业。保障持续运行授权允许等待。紧急移交授权允许选择有新检查点、可恢复且优先级较低的作业，枚举能同时腾出各维度资源的组合，优先减少未保存工作，再比较受影响作业数和优先级。抢占、旧租约结算和新租约写入同一事务。
- 单节点最多 12 个并发租约，切片上限 32 个逻辑刻度。`ack` 可在到期刻度完成。`reap` 从下一刻度起回收，只收费到租约实际截止点。工池时间不能倒退，回收后派工轮必须追上已观察时间。检查点记录代次与合成产物标识，下次执行返回继续点。失败的非恢复作业从零起跑。

演示中的 `titles` 在持续保障授权下延期，在紧急移交授权下接手向量。被中断的 `tiles` 从 `tile-1` 继续，下一切片超时后从 `tile-3` 继续。两次旧工作者回执均被拒绝。此处的产物是标识符和结果 JSON，信任边界是本地合成输入，程序不会启动实际任务或认证真实工人。
