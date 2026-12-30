## Review Status

- 日期：2026-10-28；主代理自审，未使用独立审查代理。
- 状态：用户review后已实施M1/M2；只读真实数据、页面及轻量进程链路已验证，未启动新的模型训练。
- 本次核心纠正：此前将训练环境管理混入实验接入，是不必要的职责扩张。已删除执行 profile、因子冻结、训练默认值和服务端业务参数配置。

## Confirmed Boundary

1. 本功能的服务配置只需要 train_data_dir，结果位置由已有文件自动发现。
2. train 保持自身配置文件、默认值、参数校验、环境及 Qlib 内部执行。
3. 页面必须支持 train 全部参数覆盖；覆盖项属于单次任务，不属于服务配置。
4. RD-Agent绑定固定train入口，页面仅编辑参数，不支持完整命令粘贴；读取输出并复用现有结果展示。
5. 进度直接读取train已有日志；服务重启后重新解析，不新增日志副本、控制目录或进度JSON作为前提。
6. 用户负责在rolling.log末尾追加QRUN_RESULT单行JSON；RD-Agent消费状态、失败阶段、退出码和主Run ID，字段已按训练侧现有RunResult输出器对齐，兼容旧稿failed_stage。

## Findings and Resolutions

| 编号 | 自审问题 | 本稿处理 |
| --- | --- | --- |
| R1 | 原D4要求 Python/Qlib/factor/mlruns 执行 profile，超出用户边界 | 仅保留 train_data_dir 服务配置，既有训练入口与任务调用分开 |
| R2 | 因子快照与训练默认值复制会形成另一套训练管理 | 删除，使用训练侧已有配置及输出证据 |
| R3 | 只做结果接入又会丢失此前“页面创建训练”的目标 | 保留通用黑盒调用及全量页面参数覆盖 |
| R4 | 页面全量支持被误解为服务配置全量配置 | 三类配置分开，覆盖项保存于任务存储 |
| R5 | 只做固定表单会漏掉新增/少用参数 | 高级参数提供全部脚本选项透传，不设业务白名单 |
| R6 | 未覆盖与false/0/空值混淆会改写train默认行为 | 显式启用覆盖，按参数边界原样传递 |
| R7 | 自动追加实验名或改线程会破坏用户覆盖 | 原样传递 rolling-exp-name，不擅自填训练默认值 |
| R8 | 服务train_data_dir被误认为所有产物必须位于其中 | 自动追踪已有文件声明的本地结果引用 |
| R9 | 显式out-dir覆盖与默认发现根目录冲突 | 任务记录实际输出位置，无需改服务配置 |
| R10 | 单靠train_data_dir不能推断执行入口 | 用户已确认绑定固定train入口，页面只改参数，不从输出中执行命令 |
| R11 | 日志最后的 recorder 可能只是窗口 | 主实验身份与元数据核验，歧义不猜 |
| R12 | 现有页面依赖研发消息/筛选 | 直接结果初始化，来源类型适配，不伪造假设 |
| R13 | 混淆IR、夏普、收益和成本口径 | 保留真实字段含义，只复用明确的共享算法 |
| R14 | 文件存在/FINISHED不等同调用成功 | 优先使用有效QRUN_RESULT终态；管理归属与执行/数据状态分开 |
| R15 | 文档校验误当功能验收 | tasks按实际证据勾选；validation区分实现验证与真实训练待办 |
| R16 | 进度只保存在Web内存或管道，重启丢失 | D9直接重放train已有rolling.log/qrun.log，无需预先登记或额外文件 |
| R17 | 样例从9/9倒序到1/9，编号不等于完成比例 | 按唯一完成Run集合计数，窗口训练与回测/分析分开 |
| R18 | 重放、多日志和并行交错会误计进度 | 事件幂等、来源/代次/游标核验，无归属输出不猜窗口 |
| R19 | 恢复旧日志被误认为进程仍存活 | 最后观测进度、新鲜度与实际调用状态分开显示 |
| R20 | 新增日志/控制目录违背用户复用现有文件的偏好 | 撤销新增落盘设计，训练目录保持只读，托管信息沿用RD-Agent任务机制 |
| R21 | 旧rolling日志不能证明父命令完整终态 | 旧日志保持未知；新版由用户在完整入口结束后追加QRUN_RESULT补足终态，不要求补录所有分析输出 |
| R22 | 终态声明失败会误丢弃已生成回测 | failed与result ready独立，失败记录仍可保留主Run |
| R23 | 半行、错误JSON、重复或冲突记录导致误判 | 仅完整合法记录生效；重复幂等，错误/冲突显式呈现，按日志代次隔离 |
| R24 | 外部实验无进程控制权被误认为无法恢复成功/失败 | management_mode与execution_state分开，有效日志终态可独立恢复 |
| R25 | 日志报告与实际退出码不一致被静默覆盖 | 保留双方证据并显示冲突，不隐藏实际错误 |

## Resolved Design Choices

- O1已确认：绑定固定train入口，页面不编辑入口，不增加训练服务profile。
- O2已确认：不支持完整命令粘贴，使用常用控件＋高级参数覆盖。
- O3已确认：只扫描train_data_dir本身和直接实验子目录；只跟随明确结果引用，不扫描整个历史mlruns。

## Interface Alignment

- 已只读核对 `/home/projects/qlib/tools/qrun/_run_result.py`：实际字段为status、stage、exit_code、run_id、experiment_id，状态含success/failed/interrupted；额外mode/log_path/error保留。兼容旧稿failed_stage。
- 直接运行现有输出器到临时日志，成功0、分析失败1、无Run配置失败1、中断130均被生产解析器接受；未修改训练仓库或向历史日志补终态。
- 页面任务示例已对齐实际有序overrides请求，共43项，与用户示例一致，out-dir=/data/tmp，不添加num-threads。

## Implementation Review

- 原有RDAgentTask面向研发消息与内存进程；固定脚本使用独立会话的argv监督适配，任务存储沿用trace_folder，避免绑定LLM场景。训练目录仍只读，失败诊断限16 KiB，不复制日志。
- 修复目录复用时旧任务归属/退出码串到新结果的问题：结束任务必须匹配观测日志身份；无效终态不能被进程0退出静默变成成功。
- 配置半写、元数据身份不匹配、可选产物晚写、指标文件更新均有回归用例；可选文件异常不隐藏核心回测。
- 指标直接读取明确指向的文件存储，不启动MLflow客户端或全库扫描；收益/IR/回撤标签维持真实口径。
- 固定入口、单次托管调用限制和外层解释器绑定已写入服务说明，不增加服务执行profile。
- 用户反馈后的补查修复了两项展示缺陷：图表可用性判断未处理数据点数组、产物版本循环覆盖实验名称。验证补充到实际canvas和悬浮值，不再只核对接口指标及回测曲线；证据见validation.md。

## Validation Evidence

- 后端36项新增测试、30项既有服务回归；最终命令与结果见validation.md。
- 真实样例只读接入与浏览器联调：6个来源、17个原始指标＋5个派生统计、9个窗口、108个产物；曲线渲染、配置下载、参数预览、刷新均通过，无页面异常或训练API失败。
- 实际HTTP夹具：创建任务后终止Web，监督器继续运行并在原日志写终态；以空任务目录重建Web后，仅凭train_data_dir恢复failed/ready、1个完成窗口和退出码3，归属external。
- 前端生产构建、Black/isort、基础Python静态检查及OpenSpec严格校验通过；不宣称全仓库ALL lint通过。
- M3正常模型训练未执行，保留活动变更和未完成项，不归档为完整训练验收。

## References

- 工程 schema：openspec/config.yaml，schema为spec-driven。
- 展示契约：rdagent/log/ui/storage.py、web/src/views/PlaygroundPage.vue、ResultPage.vue、components/feedback.vue。
- 实际样例：/data/tmp/rolling_csi300_120_d12_300_005/。
- 官方 OpenSpec 文档：https://github.com/Fission-AI/OpenSpec/blob/main/docs/concepts.md 。
