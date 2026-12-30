## Why

现有 train 脚本已经负责训练配置、参数解析、Qlib/qrun 执行及结果落盘。RD-Agent 需要调用这个外部入口，并把它生成的实验接入已有结果展示。

用户已进一步明确职责边界：本功能的 RD-Agent 服务配置只需要 `train_data_dir`；训练侧保留自己的配置文件；页面必须支持覆盖 train 脚本支持的所有参数，包括 train/valid/fit/test、LightGBM 参数及 rolling-exp-name。这些覆盖值属于每次任务的数据，不写入 RD-Agent 服务配置。

状态：用户已 review 并授权实施；M1/M2 已实现，验收证据及真实训练待办见 `validation.md`，自审见 `review.md`。

## What Changes

- 服务配置只增加 `train_data_dir`，用于发现已有实验；mlruns 和产物位置从输出文件自动解析，不要求额外配置 Qlib 根目录、解释器、因子目录或 mlruns_root。
- 增加页面参数覆盖能力：常用参数分组展示，全部脚本选项可通过高级参数入口透传，由 train 负责默认值、配置合并和业务校验。
- 绑定固定train训练入口，页面只提供参数覆盖，不接受完整命令粘贴或替换启动程序；覆盖值及调用记录属于任务数据，RD-Agent不管理训练环境、因子副本或模型默认值。
- 从既有输出配置、日志及其指向的mlruns读取结果；识别用户约定追加在rolling.log末尾的`QRUN_RESULT`单行JSON，恢复状态、失败阶段、退出码和主Run ID，无需新增结果文件或格式化其他日志。
- 直接使用 train_data_dir/<rolling-exp-name>/ 下 train 已有的配置和 rolling.log / qrun.log 恢复实验与可观测进度；不新增训练日志副本、控制目录或进度JSON作为接入前提。
- 发现范围明确为train_data_dir本身及直接实验子目录；mlruns只按配置/日志的明确引用读取，不递归发现深层实验或扫描整个历史实验库。
- 适配现有 RESULT、回测和文件展示，保留原始指标含义及数据来源。
- 先完成已有实验只读接入，再接入页面参数覆盖和黑盒调用，最后按文档验证。
- BREAKING：无；现有自动研发任务与原生 trace 保持兼容。

## Capabilities

### New Capabilities

- `qlib-script-tasks`：页面覆盖全部脚本参数并调用固定训练入口，跟踪本次调用的日志和状态。
- `qlib-script-results`：仅配置 train_data_dir 即可发现文件、关联实际结果，并复用 RD-Agent 现有展示。
- `qlib-script-progress`：从已有日志重建阶段、窗口完成数，并从QRUN_RESULT恢复调用终态，支持旧日志、增量读取、文件变化及重启恢复。

### Modified Capabilities

无既有正式 capability 需要修改；现有页面只增加数据源、参数覆盖及任务类型的适配。

## Impact

- 后端：新增结果读取与任务调用适配，注册到现有 Flask app。
- 服务配置：本功能仅引入train_data_dir；固定训练动作由集成绑定，页面参数覆盖与历史调用记录存放于任务存储。
- 训练侧：用户负责在已有rolling.log追加QRUN_RESULT；RD-Agent只消费该约定，保留训练侧配置与执行逻辑，不冻结因子或复制训练默认值。
- 展示：复用已有 ResultPage、feedback、指标映射和 qlib_report_figure，必要时抽取共享转换函数。
- 数据：训练目录和引用产物保持只读；请求/退出码等托管信息沿用RD-Agent自身任务记录机制。重启恢复实验数据与日志进度无需该机制预先登记，也不要求补充训练文件。
- 后续：自动调参、训练队列、生产预测、模型晋级和源实验删除不在本变更内。
