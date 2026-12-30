## ADDED Requirements

### Requirement: 服务配置与任务参数分离

本功能的 RD-Agent 服务配置 MUST 只要求 train_data_dir。train 自身配置由训练侧管理，页面覆盖值、基础命令和调用记录 MUST 属于任务数据，不得变成服务训练配置。

#### Scenario: 服务只配置输出根目录
- **WHEN** 本功能仅配置 train_data_dir=/data/tmp
- **THEN** 系统可以发现已有实验，不要求 Python、Qlib 根目录、factor_root 或 mlruns_root

#### Scenario: 创建不同参数的任务
- **WHEN** 两次调用使用不同时间区间或模型参数
- **THEN** 覆盖项各自保存在任务中，服务配置保持不变

### Requirement: 页面支持脚本全部参数覆盖

系统 SHALL 支持从页面提供 train 脚本接受的全部参数，至少通过高级参数入口完整透传。系统 MUST 不以 RD-Agent 维护的业务参数白名单限制未建表单或新增加的脚本选项。

#### Scenario: 覆盖常用训练参数
- **WHEN** 用户设置 train/valid/fit/test、LightGBM 参数和 rolling-exp-name
- **THEN** 每个启用覆盖项按实际选项传给 train，未启用项不传，实验名不被擅自改写

#### Scenario: 覆盖尚无专用控件的参数
- **WHEN** 脚本支持某个新参数但页面尚无专用表单
- **THEN** 用户仍能通过高级参数指定该选项及其值，无需修改服务配置

#### Scenario: 原样保留表达式和开关
- **WHEN** 输入含 label-expr、逗号字符串、0、空字符串、负向布尔开关或有序重复参数
- **THEN** 系统按参数边界及顺序传递，不进行 shell 展开，不将未覆盖和 false/0 混淆

### Requirement: 默认值及业务校验归训练侧

系统 MUST 使用 train 现有的配置加载、默认值和参数校验规则，不复制第二套训练配置或校验逻辑。页面覆盖 SHALL 追加到基础参数后，由 train 决定实际优先级。

#### Scenario: 没有覆盖某个参数
- **WHEN** 用户未覆盖 num_threads 或其他参数
- **THEN** RD-Agent 不自动填入默认值，实际值由 train 自身配置与执行决定

#### Scenario: 训练参数不合法
- **WHEN** train 拒绝不合法或不支持的参数
- **THEN** 系统保存调用退出码和原始错误日志，不擅自修改参数后重试

### Requirement: 黑盒调用现有训练入口

系统 SHALL 调用已集成的固定train入口，任务请求只提供脚本参数覆盖。系统 MUST 不提供完整命令粘贴、任意入口替换或命令模板选择，也不管理Qlib内部执行、训练环境、因子副本或模型配置。

#### Scenario: 固定入口与参数编辑分离
- **WHEN** 用户在页面创建训练任务
- **THEN** 系统使用已绑定入口，只接受参数覆盖；页面不提供可执行文件、脚本路径或完整命令编辑

#### Scenario: 调用外部训练
- **WHEN** 用户提交已有训练动作和页面覆盖项
- **THEN** 通用执行器启动完整argv，请求和可得退出码沿用RD-Agent自身任务机制；进度只读train已有日志，不自行组装qrun、冻结因子或新增训练日志副本

#### Scenario: 显式覆盖输出位置
- **WHEN** 页面提供脚本支持的 out-dir 覆盖
- **THEN** 显式值优先于 train_data_dir 提供的默认值，任务关联其实际输出位置，不修改服务配置

### Requirement: 调用与结果状态独立

系统 MUST 独立记录执行终态、数据完整性和管理归属。有效QRUN_RESULT可用于恢复托管或外部入口报告状态；托管真实退出码若可得则交叉核验，冲突不得隐藏。

#### Scenario: 调用失败但结果可读
- **WHEN** 外部入口非零退出但已有回测结果
- **THEN** 系统显示 failed 并保留可用结果

#### Scenario: 未托管实验带结构化终态
- **WHEN** 仅从train_data_dir发现实验且已有有效QRUN_RESULT
- **THEN** 系统恢复其报告终态和退出码，归属仍为external，不提供停止操作

#### Scenario: 旧外部实验没有终态
- **WHEN** 外部实验只有普通日志且没有可信退出证据
- **THEN** 执行状态为unknown，保持进度和数据展示，不伪造成功

### Requirement: 通用调用生命周期可恢复

系统 SHALL 持久保存自身托管调用的进程身份、既有日志引用与状态，并只停止核验通过的进程组。系统 MUST 不复制训练日志、不根据训练内部窗口实现作进程控制，也不自动重跑未知状态任务。

#### Scenario: Web 重启
- **WHEN** Web 重启且托管调用仍由有效监督进程管理
- **THEN** 页面重新读取train日志恢复进度和有效QRUN_RESULT终态，利用可得任务记录核验跟踪；终态行不推导原始请求、进程存活或控制权属

#### Scenario: 停止或PID复用
- **WHEN** 用户请求停止托管调用
- **THEN** 系统核验进程身份后终止自身管理的进程组，身份不符时不发信号，退出后再标记 cancelled
