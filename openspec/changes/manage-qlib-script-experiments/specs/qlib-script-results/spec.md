## ADDED Requirements

### Requirement: 只配置 train_data_dir 即可发现实验

系统 SHALL 从服务配置的 train_data_dir 自身及直接实验子目录发现既有结果入口，自动读取其声明的本地实验库和产物位置。系统 MUST 不要求重复配置训练源码、环境、因子目录或 mlruns_root。

#### Scenario: 发现多个实验子目录
- **WHEN** train_data_dir 下有多个带既有 workflow YAML 和日志的实验目录
- **THEN** 系统分别核验并登记每个实验，跳过大缓存，不把根目录当成单次输出

#### Scenario: 不扫描深层目录和无关历史库
- **WHEN** 孙级目录另有实验，或历史mlruns中有未被已发现目录引用的其他Run
- **THEN** 系统不将其作为新实验发现；身份不足时报告待关联，不通过全库扫描补齐

#### Scenario: 完整结果位于其他本地目录
- **WHEN** 输出配置引用 train_data_dir 之外的本地 mlruns
- **THEN** 系统核验并读取该引用，不要求用户再添加一项训练服务配置

#### Scenario: 只有缓存或引用暂不可用
- **WHEN** 仅发现缓存，或配置引用的结果尚不可读
- **THEN** 系统保留可读来源并显示 pending/missing，不把缓存当完整结果

### Requirement: 依赖既有输出数据而非训练实现

系统 SHALL 使用既有配置、日志、实验元数据及用户约定的QRUN_RESULT单行终态作为数据协议；系统 MUST 不要求额外结果文件、回调或其他stdout规范化，也不得执行结果文件中的命令。

#### Scenario: 混合原生日志
- **WHEN** 日志混合 train、Qlib、qrun 输出
- **THEN** 系统只取可核验身份线索，指标从实际结果读取，原始日志仍可查看

### Requirement: 主 Run 关联可核验

系统 MUST 优先用有效QRUN_RESULT的非空run_id核验主结果；无终态的旧日志或终态run_id为空时，才使用明确主实验身份等证据降级关联。错误/冲突终态不得被降级证据掩盖，不能按全库最新记录或最后一个recorder猜测。

#### Scenario: 终态明确指定主Run
- **WHEN** 有效QRUN_RESULT提供run_id
- **THEN** 系统在配置指向的结果源核验该ID；未找到时报告结果缺失，不换绑其他Run

#### Scenario: 日志有多个窗口 recorder
- **WHEN** 日志存在多个窗口和主实验记录
- **THEN** 主回测与窗口分别关联，不能将窗口当完整结果

#### Scenario: 多候选或失败日志
- **WHEN** 无主完成证据且存在多个候选，或日志只到某个窗口
- **THEN** 系统报告 ambiguous 或主结果缺失，不自动选择最近 Run

### Requirement: 复用已有 RD-Agent 展示

系统 SHALL 将外部实验转换为现有指标、配置、回测和文件展示的数据模型，复用既有组件及共享函数。系统 MUST 不另建结果看板或伪造研发假设与决策。

#### Scenario: 没有研发消息
- **WHEN** 实验来自 train 且没有 research.tasks 或 LLM 决策
- **THEN** 现有结果区域仍可初始化，Successful Hypotheses 筛选不将其全部隐藏

#### Scenario: 原生 trace 回归
- **WHEN** 用户查看原有 RD-Agent 自动研发 trace
- **THEN** 原数据源、研发过程和结果展示继续可用

### Requirement: 保留指标、窗口和产物语义

系统 MUST 保持收益、成本、风险指标的真实含义，缺失值不补零；窗口清单和本地 artifact_uri SHALL 按需读取，列表不得加载缓存或模型。

#### Scenario: 风险指标与缺失补充文件
- **WHEN** 源结果含 information_ratio 而某些可选工件不可读
- **THEN** 系统不把 IR 标为夏普，核心结果继续显示，只标明受影响的缺项

#### Scenario: 窗口快照仍可用
- **WHEN** 原窗口 Run 缺失但主 Run 内有可读取的窗口快照
- **THEN** 系统保留快照文件及原始身份来源，主 Run 无 params.pkl 不被误判为训练失败

### Requirement: 发现与刷新保持幂等和只读

系统 MUST 按规范化source_uri、experiment_id、run_id去重，在源文件变化后重新核验；执行终态与数据完整性分开。刷新只采集结果，不能启动训练或改写源实验。

#### Scenario: 分析失败但已有回测
- **WHEN** QRUN_RESULT报告failed及已有主Run ID，且回测报表和指标可读
- **THEN** 页面同时展示入口失败及可用回测，不因失败记录丢弃已生成数据

#### Scenario: 重复发现或报表正在写入
- **WHEN** 重复扫描同一结果，或发现元数据完成但报表未完整落盘
- **THEN** 系统更新同一身份；报表未完整时不 ready，后续刷新可补齐

#### Scenario: 训练侧复用目录产生新Run
- **WHEN** 同一输出目录被外部训练更新为另一个 Run
- **THEN** 系统识别新身份，不把旧指标混入新实验，也不重命名或删除训练侧数据

#### Scenario: 外部源操作边界
- **WHEN** 用户查看外部发现的结果
- **THEN** 系统不提供原生 trace 的源数据删除或进程停止动作
