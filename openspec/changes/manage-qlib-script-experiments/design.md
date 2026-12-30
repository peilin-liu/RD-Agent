## Context

本稿按用户最新边界修订：RD-Agent 接入训练动作和结果数据；train 负责自身配置、业务参数和 Qlib 内部执行。不能把训练侧配置搬到 RD-Agent 服务配置中。

只读核查的样例：`/data/tmp/rolling_csi300_120_d12_300_005/` 包含 `rolling_workflow_config.yaml`、`rolling.log` 和缓存。配置指向 `file:/home/projects/qlib/mlruns`；日志可核验主实验 `384237303960272475`、主 Run `06f6763ca5ba495e8a6406b8f4488e94`；该结果有17个指标、9个窗口及报表。数字仅为样例基线。

当前 train 支持命令行覆盖自身配置，当前滚动输出规则为 `<out-dir>/<rolling-exp-name>/`。这是结果格式/调用接口的事实，不意味着 RD-Agent 接管该实现。

用户新增的明确约定：由训练侧在rolling.log末尾写一条固定前缀QRUN_RESULT的JSON，包含状态、失败阶段、退出码和Run ID。RD-Agent按D10消费该终态，不新增文件；旧日志继续兼容。

## Goals / Non-Goals

### Goals

- 本功能的服务配置只需要 train_data_dir；从已有文件自动找到实验及完整结果。
- 页面能覆盖 train 支持的全部选项，值属于单次任务数据，实际解释和校验由 train 完成。
- 绑定固定train入口，页面仅覆盖脚本参数，不支持完整命令粘贴，跟踪调用日志与退出状态。
- 训练进度直接从train已有目录日志恢复；服务重启后重新扫描实验、配置、历史日志和可观测进度，再独立核验可获得的实际运行状态。
- 使用 RD-Agent 原有结果组件展示外部实验，准确保留身份、口径和缺失信息。

### Non-Goals

- 不配置或管理训练侧的 Python、Qlib 根目录、因子目录、mlruns_root、模型默认值、数据处理器及随机性规则。
- 不复制因子/行情、不改写训练配置、不在 RD-Agent 内执行另一套训练流程。
- 不要求其他stdout日志结构化或新增结果文件；终态只使用用户约定的QRUN_RESULT行。
- 不另建收益/回撤/夏普看板，不伪造研发假设和 LLM 决策。
- 不自动调参、推广模型、交易、清理或覆盖外部实验。
- 不提供完整命令粘贴或任意执行入口选择，不递归发现深层目录，也不扫描整个历史mlruns。

## Decisions

### D1. 三类配置严格分开

| 类别 | 归属 | RD-Agent 行为 |
| --- | --- | --- |
| 服务数据源配置 | RD-Agent 服务 | 本功能只配置 `train_data_dir` |
| train 自身配置 | 训练侧 | 保持训练侧现有加载方式，不复制或设定其默认值 |
| 页面覆盖值 | 单次任务 | 保存请求并透传脚本参数，不写入服务配置 |

服务配置示例见 `examples/service-source.yaml`：

```yaml
train_data_dir: /data/tmp
```

固定绑定已集成的train训练动作，本场景目标是用户提供的train_run.py入口。固定动作由集成确定，运行环境由训练侧负责，不新增Python、cwd、factor_root等服务执行profile。页面不能提供或替换可执行文件、脚本路径或基础命令；单次任务仅提交脚本参数覆盖。train_data_dir负责发现数据，不从输出文件推断或执行命令。

### D2. 页面覆盖全部脚本参数

页面采用常用参数分组＋高级参数入口：

- 常用组包括 train/valid/fit/test 时间区间、LightGBM 参数、滚动参数和实验名。
- 高级参数允许提供任意脚本支持的选项名、值、开关及有序重复项，不以 RD-Agent 手写的业务白名单限制能力。
- 尚未制作控件或脚本新增加的参数也能通过高级入口传递；不要求先改服务配置或发布新的训练默认值。
- 覆盖项有明确“启用/未覆盖”状态。未覆盖时不传参，由 train 保持自身配置；空字符串、0、false 和未覆盖不能混淆。
- 页面可展示读取到的历史生效配置作为参考，但不能把它默认为当前训练侧配置或自动提交为新任务覆盖值。

内部调用请求保存有序overrides，与已绑定入口的固定基础argv合成为实际参数列表。页面没有完整命令粘贴或任意基础argv输入。`label-expr`保持单个参数值，逗号字符串原样传递；布尔项使用脚本实际支持的正/负形式，例如`--no-lock-thread-rand`。不经shell展开，也不将所有false机械转换为任意`--no-*`选项。

最终优先级由 train 的现有接口实现：页面覆盖参数追加在基础调用参数之后；train 决定 CLI、其配置文件和默认值之间的合并与校验。RD-Agent 不再维护第二套参数默认值、互斥或交易日校验。

`--config`、`--factor-dir`、`--python`、`--qlib-root`、`--mlruns-dir` 等如果由用户在页面提供，也是单次任务的普通脚本选项；RD-Agent 不因此增加对应服务配置或管理其含义。

`train_data_dir` 同时可为创建调用提供默认 `--out-dir`。如果页面明确覆盖 `--out-dir`，显式值优先；任务索引保存该实际输出位置，即使位于默认发现根目录之外也能按本次请求接入，无需修改服务配置。`rolling-exp-name` 原样传递，不擅自追加任务ID或改名。任务ID与实验名分开记录；页面可提示已发现的同名来源，覆盖规则仍由训练侧负责。

完整页面覆盖样例见 `examples/csi300-overrides.yaml`。它是任务请求示例，不能由服务启动时作为训练默认配置加载。

### D3. 只配置 train_data_dir，自动发现结果引用

读取链路：

```text
train_data_dir / 实验目录
  ├─ 既有 workflow YAML：参数快照、结果库 URI
  └─ 既有日志：窗口进度、QRUN_RESULT终态及主Run身份
             ↓
  从文件声明的本地位置读取 mlruns / artifacts
             ↓
  ExperimentResult → 现有 RD-Agent 结果组件
```

第一版扫描 train_data_dir 自身及直接实验子目录中的既有 `rolling_workflow_config.yaml` / `workflow_config.yaml`、`rolling.log` / `qrun.log`，跳过大缓存；托管调用也登记本次显式输出位置。源根目录可同时包含多个训练实验，不能把整个根目录当作一次训练输出。

此为已确认的扫描边界，不递归到孙级实验目录，不为补充发现而遍历整个历史mlruns。读取已发现实验所声明的精确结果URI、Run元数据、窗口清单和产物属于关联读取，不是额外的历史库扫描；身份不足时从已有日志或清单补足，仍无法唯一定位则报告待关联/缺失，不以全库搜索补齐。

mlruns_root、模型/预测/回测文件位置从输出数据读取和核验，不要求用户重复配置。train_data_dir 不是“所有产物必须实际存于该目录”的约束：样例的完整结果就在输出配置引用的其他本地目录。引用不存在或不可读时显示具体缺项，不能要求补齐训练内部 profile。

保持只读，使用本地文件式数据引用。规范化路径、记录实际来源，并验证读取文件确属所关联 Run；不将输出中的命令文本当作执行入口。Run artifacts 不在默认位置时兼容其本地 artifact_uri。

列表/发现只读文本元数据，不加载 AlphaDivi 缓存、dataset 或模型。指标/报表按需读取，模型文件按需列举和下载。当前实现直接读取明确指向的本地 MLflow 文件存储，按最高 step、timestamp、value 选择指标值，不初始化 MLflow 客户端或扫描全库。

训练目录保持只读；本方案不在其中新增日志副本、控制目录或恢复记录。扫描已有配置和日志即可恢复实验数据与进度，具体来源和能力边界见 D9。托管请求/退出码属于RD-Agent自身任务记录，不是从训练目录恢复进度的前提。

### D4. 主 Run 及窗口按数据身份关联

1. 读取输出配置得到实际结果库 URI；目录名和页面 rolling-exp-name 只是候选线索。
2. 有完整有效的QRUN_RESULT时，优先使用其非空run_id定位主Run，再结合结果URI及元数据核验experiment_id、run_id和名称；明确ID缺失或不匹配时不能换绑其他最新Run。
3. 旧日志没有QRUN_RESULT或其run_id为空时，才利用明确集成完成行等已有身份证据定位；候选不唯一就显示ambiguous。存在错误或冲突终态时不得用普通日志掩盖协议问题。
4. 按需读取主 Run 指标、report、resolved_config 和 rolling_manifest；窗口按清单身份/快照关联。
5. 主 Run 没有 params.pkl 可以是正常集成结果；模型位于窗口。原窗口 Run 缺失但已有快照可读时保留可用数据。

发现入口以规范化输出目录生成稳定 source ID，当前结果身份为 source_uri + experiment_id + run_id；结果版本包含 Run 身份、指标文件、报表和终态。训练侧复用目录或重跑产生新 Run 时识别新身份；不更改实验名、不重写训练侧文件。旧源文件被覆盖/删除时标注缺失，不从其他 Run 补值。已结束的托管任务还需匹配其观测日志的文件身份、mtime及大小，目录复用不能继承旧控制归属或退出码。

日志进度只作可降级显示，不解析打印出来的指标表作为真实结果。文件仍在写入时允许重试，处理尾行不完整、日志截断和覆盖。

### D5. 黑盒调用只管理调用边界

调用形式为：

```text
<固定绑定的train入口> [固定基础参数] [启用的页面覆盖参数]
```

这是接口示意，不是新增的固定训练执行profile。通用执行器只接收完整argv、启动进程、记录调用及既有日志引用和可得真实退出码；不为本功能复制输出日志，也不进入train解释模型参数、组装qrun、设置线程或修正因子。

任务存储保留提交的覆盖项、实际argv、固定动作身份和可获得的输出引用；任务请求不能更换入口或提交完整命令。追溯训练配置时展示训练侧已有快照，不复制因子或读取训练源码来制造另一套事实来源。

对于由 RD-Agent 启动的调用，使用通用监督机制和进程组来跟踪、停止自身管理的调用；进度读取统一指向train本来写入的rolling.log / qrun.log。已有通用输出处理应独立于Web请求，避免页面断开或Web重启影响训练，但不为进度恢复新增一套stdout/stderr落盘方案。外部发现的实验不提供进程停止或自动重启。

当前固定绑定为 RD-Agent 同级的 `qlib/tools/qrun/train_run.py`；外层使用服务当前 Python，工作目录为同级 qlib 根目录。训练自身的解释器仍由 train 配置/页面 `--python` 覆盖决定。任务监督器以独立会话运行，记录放在既有 trace_folder 下的 `.qlib-script-tasks`，训练输出目录不增加任何文件。该路径只承载请求、进程身份、取消标记、实际退出码及最多16 KiB失败诊断，不复制训练日志。同一服务一次执行一个托管调用；脚本内部的 parallel 继续由训练侧决定。

### D6. 调用状态与数据状态分开

```text
management_mode: managed / external
execution_state: unknown / pending / running / succeeded / failed / cancelled / interrupted
result_state: pending / partial / ready / missing / ambiguous / error
```

管理归属与执行状态分开。外部发现只限制停止等操作，不妨碍从有效QRUN_RESULT恢复成功或失败终态。有效终态以D10为首选报告依据；同时存在监督进程真实退出码时进行核对，冲突明确显示，不能静默覆盖。

没有QRUN_RESULT且没有可信退出记录的旧日志仅展示最后观测进度，execution_state为unknown；不根据FINISHED、文件存在或普通成功日志伪造父命令成功。调用失败但有可用回测时，失败状态与结果ready可以同时存在。

ready 至少需要准确关联主 Run、核心指标可读、非空回测 report 可解析；可选 positions、IC 序列或清单缺失不阻止其他数据展示。重新采集仅更新索引，不启动训练。

调用请求等沿用RD-Agent自身任务机制。Web重启后，仅凭train_data_dir扫描即可恢复实验、配置、日志和最后观测进度；存在有效QRUN_RESULT时还能恢复其终态、失败阶段、退出码和Run ID，无需原任务登记。原始argv、覆盖启用状态及控制进程的权属仍不能由终态行推导；缺失终态时保持旧日志的未知边界，不自动重跑。停止只针对身份核验通过的托管进程组。

### D7. 复用现有结果和指标语义

将数据适配为已有 `feedback.metric`、`feedback.return_chart`、`feedback.config` 对应内容，复用 ResultPage、feedback 和 report_figure。直接初始化外部结果，不依赖虚构 research.tasks 或 LLM 决策。

现有 Successful Hypotheses 筛选对外部结果按来源处理，不能把它们全部过滤。研发过程区域不适用，源文件不能通过 trace 清理操作删除。窗口也不能伪装成完整训练实验的 LLM loop。

原始指标名、含/不含成本、超额/绝对收益及单位保持真实含义。IR 不能当作夏普，源码注释中的 ARR/abs(MDD) 也不能当夏普算法。缺失指标只在已有明确共享算法和输入完整时计算，否则显示缺失，不补零。

### D8. 服务/API边界

新增独立结果服务和通用调用适配；实现 API：

| 接口 | 用途 |
| --- | --- |
| `POST /api/qlib-script/discover` | 以已配置 train_data_dir 发现实验 |
| `GET /api/qlib-script/experiments` | 读取发现索引和现有展示模型 |
| `GET /api/qlib-script/experiments/<id>` | 指标、配置、回测、窗口和来源 |
| `POST /api/qlib-script/tasks` | 仅接收页面参数覆盖，调用固定绑定入口 |
| `GET /api/qlib-script/tasks` | 托管调用记录 |
| `POST /api/qlib-script/tasks/preview` | 返回固定入口及实际argv，不执行 |
| `GET /api/qlib-script/tasks/<id>` | 调用状态、日志入口和结果关联 |
| `GET /api/qlib-script/experiments/<id>/logs` | 按来源、字节游标和大小限制读取目录日志 |
| `GET /api/qlib-script/experiments/<id>/log/download` | 下载原始训练日志 |
| `GET /api/qlib-script/experiments/<id>/history?run_id=...` | 明确窗口Run的指标历史 |
| `GET /api/qlib-script/experiments/<id>/progress` | 最近观测阶段、完成窗口数、时间及证据来源 |
| `POST /api/qlib-script/tasks/<id>/stop` | 停止自身管理的调用 |
| `POST /api/qlib-script/experiments/<id>/refresh` | 重新采集，不重训 |
| `GET /api/qlib-script/experiments/<id>/artifacts` | 适配已有文件展示/下载 |
| `GET /api/qlib-script/experiments/<id>/artifact?path=...` | 下载已注册产物，拒绝目录越界 |

O1已确定使用固定入口；具体调用机制作为实现细节，不提供入口编辑或命令模板功能，也不引入训练环境profile。前端沿用现有Playground / RESULT，实现数据源初始化和参数编辑，不新增结果看板。

### D9. 只读既有实验目录恢复进度

直接使用train的既有输出文件，并在同一个rolling.log中读取用户约定的QRUN_RESULT行，不新增协议文件或日志副本：

```text
train_data_dir/<rolling-exp-name>/
  rolling_workflow_config.yaml       # 已有配置和结果引用
  rolling.log                        # 训练/回测进度，末尾QRUN_RESULT终态
  AlphaDivi.*.pkl                    # 已有缓存，跳过不读
```

非滚动模式兼容已有workflow_config.yaml和qrun.log。服务运行时增量读，重启后重新发现并重放同一日志；内存游标或已有缓存只是性能优化，全部丢失也能恢复已有文件能证明的进度。

**当前样例已经具有的信息：**

| 信息 | 既有文件证据 |
| --- | --- |
| 总窗口数与各窗口区间 | rolling.log中的窗口清单 |
| 窗口开始、完成、唯一Run ID | 训练窗口及训练完成行 |
| 已观测迭代与早停摘要 | 原生LightGBM日志；显示其观测含义 |
| 回测阶段内进度 | backtest loop的已处理数量/总数量 |
| 集成结果完成和产物路径 | 集成完成行、配置URI及模型包日志 |
| 完整回测与窗口产物 | 从配置/日志引用定位mlruns，再只读读取 |
| 新版完整调用终态、失败阶段、退出码和主Run ID | 用户在rolling.log末尾写入的QRUN_RESULT行；历史基线未要求存在 |

**旧日志与新终态的边界：**历史rolling.log只覆盖rolling执行体，不保证包含后续analyze控制台及父命令退出码，普通“集成结果已写入”不能证明整个父命令成功。新增QRUN_RESULT应由训练侧在整个入口的最终结果确定后追加（包括后续分析），从而使这些终态字段可从同一日志恢复。无该行的旧日志保持未知边界；QRUN_RESULT不要求补齐完整分析过程日志、原始请求或进程控制权属。

**计数与显示规则：**

- 窗口标签9/9、8/9、…、1/9是标识，不是完成数量。以唯一窗口/Run的完成事件集合统计，重复读取只计一次。
- 并行时保留可确认的活动窗口集合；无PID/Run归属的迭代行只显示为最近训练输出，不猜属于哪个窗口。
- 已知总量时显示“窗口训练x/n”或日志已有的“回测i/n”；二者不是整个命令的完成百分比。未知上限和早停耗时不编造剩余时间。
- 只显示有日志证据的阶段。最佳迭代摘要不当作当前轮次倒退；缓冲输出的出现时间也不等于其实际执行时间。
- 显示最后观测时间和新鲜度；日志静默不能单独证明失败、成功或当前存活。

**增量读取与重启：**

1. 服务只配置train_data_dir，扫描已有实验目录和日志，不要求任何额外控制目录、状态文件或首次登记。
2. 默认可以从头按有界批次解析；已有可靠游标时核验文件身份和检查点后续读。解析缓存不是数据来源。
3. 保留未写完的UTF-8/末行边界，兼容回测进度的回车刷新；重放按唯一事件幂等，不丢行或重复计数。
4. 日志截断、替换、轮转或同名实验重写后识别新代次，重新核验实验身份，不混合新旧执行。
5. 重建配置、Run线索、窗口记录、进度和日志视图，并解析有效QRUN_RESULT恢复终态；可得任务/进程记录用于交叉核验和控制权属。恢复数据不触发重跑。

训练侧已覆盖或删除的旧日志无法凭空恢复；可用结果继续从实际Run读取，不能用其他Run填补历史。

### D10. QRUN_RESULT单行终态约定

已只读核对训练侧 `tools/qrun/_run_result.py` 的实际输出，采用其 `stage`、`experiment_id` 和 `interrupted` 状态；兼容讨论稿中的 `failed_stage` 字段。

```text
QRUN_RESULT {"status":"success","stage":"complete","exit_code":0,"run_id":"06f6763ca5ba495e8a6406b8f4488e94","experiment_id":"384237303960272475"}
```

| 字段 | 类型与含义 |
| --- | --- |
| status | `success`、`failed`或`interrupted`，表示整个train入口的最终报告状态 |
| stage | 训练侧给出的非空阶段字符串，成功通常为complete；失败/中断时用于展示失败阶段，不规定训练内部阶段枚举 |
| exit_code | JSON整数（不接受布尔值），表示整个入口的最终退出码；success为0，failed/interrupted为非0 |
| run_id | 主结果Run的非空字符串或null，不是最后一个窗口Run；主Run尚未生成时允许null，失败但已有主Run时保留其ID |
| experiment_id | 可选字符串/整数或null；有值时直接核验，无值时从日志中该Run的明确recorder记录获取，不搜索全库 |

额外的mode、log_path、error等字段保留。旧稿仅有failed_stage时，成功要求null、失败要求非空字符串；统一输出failed_stage用于页面显示。

失败示例（主回测已生成，后续分析失败）：

```text
QRUN_RESULT {"status":"failed","stage":"analyze","exit_code":1,"run_id":"06f6763ca5ba495e8a6406b8f4488e94","experiment_id":"384237303960272475","error":"分析失败"}
```

主Run生成之前失败时run_id为null。成功但run_id为空时仍可恢复调用成功，但结果需由明确证据关联或标记缺失，不能猜最新Run。

**写入方边界：**训练侧在同一次调用结果确定后向已有rolling.log追加一次完整记录并刷新；一行以`QRUN_RESULT`开头，后跟空格和标准JSON对象，再以换行结束。其他原生日志维持原样。可控失败也输出failed记录；强杀、断电或尚未建立日志等情况允许无记录，读取方不能推断终态。此条由用户在训练侧实现，本轮不修改训练仓库。

**读取与校验：**

1. 仅识别完整行的精确前缀边界；正文中提到QRUN_RESULT、形似前缀的其他词或未结束的末行不当作终态。半行等待后续增量，完整但JSON错误则显示协议错误。
2. JSON必须为对象并含status、exit_code、run_id及stage（或兼容failed_stage），校验类型和状态/退出码/阶段的一致性；拒绝重复键及非标准数值，允许额外字段，未知阶段字符串不拒绝。普通日志不参与终态JSON解析。
3. 有效QRUN_RESULT的run_id优先关联实际主Run；数据位置仍从已有配置获得，不新增mlruns_root配置。Run未找到时保留终态报告并显示结果缺失，不能替换ID。
4. 同一日志代次的相同记录重复读取幂等；存在互相冲突的完整终态则标明冲突，不能无条件取最后一条或退回普通成功日志。日志重写后按新代次重新核验，不能沿用旧终态。
5. success映射succeeded，failed/interrupted映射对应状态并显示阶段和exit_code；终态与result_state独立，failed仍可展示已生成的回测。
6. 若同时有监督进程观察到的最终退出码，与日志记录不一致时展示两份证据和冲突，不把错误隐藏成成功。只有有效日志记录时可以恢复其报告终态，但不据此获得进程控制权。
7. 没有记录的旧日志保留进度、身份及结果读取能力；格式错误/缺字段/矛盾记录不作为成功证据。服务重启从同一文件重放终态，无需额外状态文件。

协议样例见examples/qrun-result-success.log及examples/qrun-result-failed.log，仅为文档夹具，不是新增运行产物。

## Delivery Plan

1. M1：只配置train_data_dir，发现现有样例并通过已有页面展示；重放已有日志恢复进度，验证无缓存、无额外文件的服务重启恢复；无训练执行。
2. M2：页面常用覆盖控件＋高级全量参数透传，接入已有训练动作，继续读取train本来生成的日志；用轻量夹具验证参数传递和调用生命周期。
3. M3：通过一次正常外部/页面训练产生的新结果验证发现与关联；训练配置、资源选择仍归训练侧及用户，RD-Agent 不生成自己的小规模训练配方。

## Risks / Trade-offs

- 结果文件格式是接入依赖，训练实现不是；格式变化时修改读取适配器，不能反向修改训练逻辑。
- 日志身份不明确则报告歧义，不能为了“自动接入”选择错误 Run。
- 服务只配置 train_data_dir 不代表结果必须都在其中；显式本地引用应自动跟踪，缺失时降级。
- 训练侧共享环境或文件变化由训练侧处理；RD-Agent 保存其可得证据，不承诺自行重现整个训练环境。
- 现有页面隐式依赖研发消息，M1 必须做真实组件接入验证，不能只检查接口 JSON。
- 日志事件可能倒序、交错、重复或缺少归属：按已确认身份累计并保留证据，不用窗口编号或mtime推断整体完成率。

## Resolved Questions

- O1：已确认绑定固定train入口；页面不编辑入口，服务不增加训练执行profile。
- O2：已确认不支持完整命令粘贴；常用表单＋有序高级参数编辑负责全部脚本参数覆盖。
- O3：已确认只发现train_data_dir本身和直接实验子目录；只跟随已发现实验的明确结果引用，不另行扫描整个历史mlruns。

## Open Questions

上述三项均已收敛，无遗留产品范围问题。QRUN_RESULT已按训练侧实际输出代码对齐；尚未启动真实训练，端到端运行证据见validation.md。
