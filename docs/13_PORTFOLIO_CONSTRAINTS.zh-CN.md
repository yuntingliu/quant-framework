# 组合约束架构

[English](13_PORTFOLIO_CONSTRAINTS.md) | 简体中文

本文说明行业、基准偏离和风险预算三类约束在 AlphaLab 里怎样流转：每一步由哪个模块负责，一次回测怎样使用它们，运行结果记录了什么，以及目前有哪些限制。规则本身（约束对象、按时点取数、计算口径、容差、错误码）以 [Strategy SDK 合约 §14](02_STRATEGY_SDK_V1_CONTRACT.md#14-portfolio-contract) 为准，本文只链接、不重复。在策略里使用约束的写法见 [SDK 指南](06_ALPHALAB_SDK_GUIDE.md)。

本功能对应 issue #19。

## 一段话概述

**规则集**（`PortfolioConstraintSet`）声明分组权重、基准偏离和风险预算三类限制。规则来自两个**层**：项目设置（策略代码改不了）和策略自己的 `PortfolioDecision`。策略读取带日期的**约束数据**（`PortfolioConstraintData`：决策日当天已知的行业分类和基准权重），可以把规则和数据交给 `optimize_portfolio`。优化器要么返回满足全部规则的权重，要么抛出结构化的 `PortfolioOptimizationError`，其中附带调整建议，但从不自行执行。之后，系统用自己拼的数据，按两层规则检查**目标**权重；确定下单数量后，再检查一遍**计划**持仓。会让违规加重的计划不入账。每条检查都记录数据版本和规则指纹，因此可以独立复核。

## 模块边界

```text
RQ 数据配方           CONSTRAINT_CLASSIFICATIONS, INDEX_WEIGHTS
    |                 -> rq.daily_factors（行业代码）, rq.index_components（权重）
    v
运行时数据仓
    |
    v
engine._prepare_data  加载策略声明的数据，加上项目规则需要的数据
    |
    +--> 策略工作进程（子进程）
    |        ConstraintInputs --> PortfolioContext.constraint_data()
    |        策略代码 --> optimize_portfolio(constraints, constraint_data)
    |        PortfolioDecision --> 目标检查（两层规则）
    |
    +--> 事件引擎（主进程）
             ConstraintInputs（同一批表）--> 确定下单数量 --> 计划检查
             入账，或者走引擎原有的拒单路径拦下
             运行诊断：检查记录、汇总、数据版本核对
                 |
                 v
apps/api              摘要、events?kind=constraints、任务失败明细
    |
    v
桌面端                验证工作台的标签页、策略预览面板
```

依赖方向是单向的：`alphalab/sdk/v1` 定义对象和计算，不从 `alphalab/strategy` 导入任何东西；系统核心导入 SDK。优化器的最终检查和系统的两次检查，调用的是同一个 `evaluate_constraints`。

### 谁负责什么

| 职责 | 归属 | 入口 |
| --- | --- | --- |
| 规则对象、校验、指纹 | SDK | [`sdk/v1/constraints.py`](../alphalab/sdk/v1/constraints.py): `PortfolioConstraintSet`, `GroupWeightConstraint`, `BenchmarkDeviationConstraint`, `RiskBudgetConstraint`, `RiskModelSpec` |
| 带日期的约束数据、`data_version` | SDK | [`sdk/v1/constraints.py`](../alphalab/sdk/v1/constraints.py): `PortfolioConstraintData`, `constraint_data_from_frames` |
| 风险模型窗口和协方差 | SDK | [`sdk/v1/constraints.py`](../alphalab/sdk/v1/constraints.py): `estimate_risk_model`, `returns_from_bars` |
| 分组权重、偏离、风险贡献、逐条检查 | SDK | [`sdk/v1/constraint_math.py`](../alphalab/sdk/v1/constraint_math.py): `evaluate_constraints` |
| 有大小上限的检查记录 | SDK | [`sdk/v1/constraints.py`](../alphalab/sdk/v1/constraints.py): `ConstraintCheck`, `constraint_check_record`, `binding_checks` |
| 带约束的优化和冲突诊断 | SDK | [`sdk/v1/research.py`](../alphalab/sdk/v1/research.py): `optimize_portfolio`, `PortfolioOptimizationError` |
| 策略读取约束数据 | SDK | [`sdk/v1/model.py`](../alphalab/sdk/v1/model.py): `PortfolioContext.constraint_data`, `PortfolioDecision` |
| 项目规则、所需数据、系统输入 | 核心 | [`strategy/portfolio_constraints.py`](../alphalab/strategy/portfolio_constraints.py): `project_constraint_set`, `constraint_requirements`, `ConstraintInputs` |
| 工作进程里的目标检查 | 核心 | [`strategy/sdk_runtime.py`](../alphalab/strategy/sdk_runtime.py): `_validate_decision` |
| 计划检查、拦单、运行汇总 | 核心 | [`strategy/engine.py`](../alphalab/strategy/engine.py): `_execute_target`, `_portfolio_constraint_record` |
| 同步行业分类和指数权重 | 数据 | [`dataio/recipes.py`](../alphalab/dataio/recipes.py), [`dataio/rq_frames.py`](../alphalab/dataio/rq_frames.py): `normalize_rq_instrument_industry`, `normalize_rq_index_components` |
| 回测时锁定的数据集 | API | [`services/strategy_service.py`](../apps/api/services/strategy_service.py): `_runtime_datasets_for_backtest` |
| 回测任务的失败明细 | API | [`services/backtest_job_service.py`](../apps/api/services/backtest_job_service.py): `_error_details` |
| 摘要和约束记录分页 | API | [`services/result_service.py`](../apps/api/services/result_service.py): `build_backtest_summary`, `get_backtest_event_page` |
| 展示 | 桌面端 | [`components/shared/PortfolioConstraints.tsx`](../apps/desktop/src/components/shared/PortfolioConstraints.tsx), [`lib/portfolioConstraints.ts`](../apps/desktop/src/lib/portfolioConstraints.ts) |

要记住的分工：**SDK 决定规则是什么意思，系统核心决定什么能入账。** 策略可以随意计算、优化、声明规则，但目标能不能被接受、计划能不能入账，只由系统用自己拼的数据检查后决定。

## 关键概念

### 规则集和层

`PortfolioConstraintSet` 包含约束列表、`schema_version` 和 `tolerance`；`constraint_set_sha256` 是它规范化 JSON 的指纹。规则集本身不带日期，所以同一套项目规则适用于整段回测。

| 层 | 存放位置 | 谁能修改 |
| --- | --- | --- |
| `project` | `project.settings["portfolio_constraints"]`，随运行设置一起冻结 | 项目所有者，策略代码不能改 |
| `strategy` | `PortfolioDecision.constraints` | 策略，每次决策都可以声明 |

所有规则都是硬约束。两层分别检查，策略只能在项目允许的范围内收得更紧。优先关系见合约 §14.2 和 §14.6。

### 约束数据和 `data_version`

`PortfolioConstraintData` 对应一个 `as_of` 日期，包含每套行业分类在该日或之前最新的一份快照，以及每个基准在该日或之前最新的一份带权重快照（即最近一个有成分股带权重的日期；那一天的每只成分股都必须有权重）。`data_version` 是这些内容（包括 `as_of`）的 SHA-256。决策里如果写明了 `constraint_data_version`，必须和系统为该日期构建的数据一致。

行业分类以数据商的数字代码存放在 `rq.daily_factors` 里，字段名形如 `<来源>:<级别>`，例如 `citics_2019:1`（代码 `"62"` 是计算机）。框架不提供代码到名称的对照表，可读名称由策略自己定义常量。基准权重来自 `rq.index_weights`，RQData 每月发布一次，因此 `max_staleness_days` 建议不少于 35。研究数据配方按每个快照日期当天的成分股请求行业分类，所以回补历史日期时，后来调出指数的成分股也有分类。

### 风险模型

`RiskBudgetConstraint` 指定一个 `RiskModelSpec`（`lookback`、`minimum_observations`、估计方法）。窗口按日期选取，截止在决策日；然后在窗口内统计完整的交易日数，缺数据的交易日不会用更早的交易日补上。优化器和系统调用同一个 `estimate_risk_model`，传入同一份没有删过行的收益，所以两边看到的协方差完全相同。收益率每个交易日只能有一行：先把时间戳化成日期，再检查是否重复。

没有风险持仓的组合不需要协方差。它的风险预算检查记为 `not_evaluated`，原因是 `NO_RISKY_HOLDINGS`，既不让目标检查失败，也不拦计划：全现金目标、清仓、第一笔没有成交的计划都能通过。

### 检查和检查记录

一条 `ConstraintCheck` 是一条规则在一个对象（一个分组或一只证券）上的结果：层、规则 id、类型、环节、实际值、上下限、容差、松弛量、状态（`pass`、`fail`、`improved`、`not_evaluated`）和两个指纹。`constraint_check_record` 把检查列表压进字节上限：没通过的检查全部保留，通过的检查每条规则每个环节只留松弛量最小的五条，并统计省略了多少条；如果必须保留的部分本身就放不下，直接报错，绝不丢掉失败的证据。`binding_checks` 列出离边界不超过 `BINDING_SLACK` 的通过检查。

## 一次回测从头到尾

1. **加载。** `run_strategy_backtest` 把策略的 `DATA_REQUIREMENTS` 和项目规则的 `constraint_requirements` 合并，所以即使策略什么都没声明，项目规则需要的行业分类和基准也会被加载。API 锁定的是同一批数据集。对于不在股票池里的基准成分股，也会加载它们的行业分类字段，所以按行业统计基准权重时能算上全部成分股。
2. **决策。** 在工作进程里，`PortfolioContext.constraint_data()` 从 `ConstraintInputs` 取出决策日的数据，其中的 `returns_through` 由引擎设定：开盘决策（以及开盘成交后的回调）取前一天，收盘决策取决策日当天。优化器和核心的两次检查都把风险窗口截止到这一天，所以开盘决策不会受当天收盘价影响。策略可以调用 `optimize_portfolio(..., constraints=..., constraint_data=...)`。最小方差、风险平价、最大夏普把规则直接加进 SLSQP；等权和 HRP 先算出不带约束的目标，再投影到满足规则的、离目标最近的权重。优化器随后用 `evaluate_constraints` 复查结果，没通过就拒绝返回。
3. **目标检查。** `_validate_decision` 用工作进程的 `ConstraintInputs`，按两层规则检查决策权重。不通过则以 `SdkRuntimeError` 结束运行，`details` 里带有完整的检查记录。
4. **确定下单数量。** 引擎照常处理交易状态、容量、现金和成本。
5. **计划检查。** `_execute_target` 用引擎自己的 `ConstraintInputs` 检查可执行的持仓，占比以确定下单数量时用的下单前净值为分母；开盘执行时当天收盘价还不知道，所以风险窗口截止到前一个交易日。交易前和交易后两个组合按同一组分组比较：分组取自交易前后任一边持有的证券，只有一边持有的行业在另一边按零权重计。所有检查都通过，或者每条违规的检查都严格更接近边界（`improved`），计划就通过。否则计划不入账：持仓、现金和成本价保持原样，相关证券记入 `portfolio_constraint` 拒单原因，换手率和成本记为零，策略收到的是 `rejection` 事件而不是 `fill`。回测继续进行。被拦下的计划和入账的计划保留同样完整的证据，它的数据版本同样会被核对。
6. **回调。** `fill` 和 `rejection` 回调在执行之后运行，和开盘、收盘事件一样被记录；回调返回的新目标会经过目标检查，并保留检查证据。
7. **记录。** `_portfolio_constraint_record` 汇总检查记录，为每个不同的 `data_version` 重建一次数据，并报告版本不一致的日期。

## 失败类型和出现位置

| 失败 | 由谁抛出 | 代码 | 后果 |
| --- | --- | --- | --- |
| 规则无效 | 规则对象 | `CONSTRAINT_SPEC_INVALID` | 项目规则：预览或回测在加载数据前失败；策略规则：在做决策时失败 |
| 数据缺失、来自未来、过期、重复或不合法 | 约束数据 | `CONSTRAINT_DATA_*`、`UNCLASSIFIED_SECURITY` | 失败；不会被当成优化问题 |
| 优化器参数无效或历史不够 | 优化器 | `INVALID_INPUT`、`INSUFFICIENT_HISTORY` | 策略抛出异常；运行失败并带明细 |
| 协方差不可用 | 优化器 | `COVARIANCE_INVALID` | 同上 |
| 规则互相冲突 | 优化器 | `CONSTRAINTS_INFEASIBLE` | 同上，附冲突的规则和调整方案 |
| 求解器没有收敛 | 优化器 | `SOLVER_FAILED` | 同上，附求解器状态 |
| 求解结果没通过自身检查 | 优化器 | `SOLUTION_VIOLATES` | 同上；权重被丢弃 |
| 目标权重违反规则 | 核心（工作进程） | `PORTFOLIO_CONSTRAINT_VIOLATION` | 运行失败，附没通过的检查 |
| 计划会让违规加重 | 核心（引擎） | 警告 `PORTFOLIO_CONSTRAINT_BLOCKS` | 计划不入账；运行继续 |
| 重建的数据与记录的版本不一致 | 核心（引擎） | 警告 `PORTFOLIO_CONSTRAINT_DATA_MISMATCH` | 在汇总里报告 |

调整方案来自一个线性规划：按每条限制自己的单位，计算线性限制（单票上限、分组上下限、基准偏离、换手率）各要放宽多少。方案 1 是总放宽量最小的方案；对方案 1 里放宽的每一条限制，再各算一个"保持这一条不动"的最小放宽方案，总共最多四个方案。这些方案只是建议。风险预算是非线性的，不参与这项诊断：有风险预算时，每条建议的 `sufficient` 为 false，错误信息会说明这些方案只解决线性限制之间的冲突。带风险预算的求解失败时，错误会把它列为可能的原因。有一种风险预算冲突可以在求解前精确判断：如果一条风险预算的对象覆盖了全部候选证券，且"对象个数 × 上限 < 1"，它就不可能满足（所有风险贡献加起来等于 1），优化器会建议把上限提高到至少 `1/n`。

## 运行记录了什么

| 记录 | 位置 | 内容 |
| --- | --- | --- |
| 目标检查记录 | 每个决策事件的 `portfolio_constraints` | 环节、`as_of`、`data_version`、`returns_through`、两个指纹、截断后的检查、卡在边界的限制、未分类证券、风险模型窗口 |
| 计划检查记录 | 每条执行记录的 `portfolio_constraints`、`plan_blocked` | 计划检查的同类信息 |
| 计数器 | 执行记录和摘要 | `portfolio_constraint_rejection_count` |
| 运行汇总 | `run_diagnostics.portfolio_constraints` | 规则指纹、按状态统计的检查数、计划通过/改善/被拦的次数、被拦日期、卡在边界的限制、未分类证券、协方差修复次数、`data_versions`、`data_version_mismatches` |
| 失败 | 回测任务的 `error_code`、`error_details`；预览接口 HTTP 422 的 `detail.details` | 结构化的违规或优化器错误 |

运行记录的是数据版本，而不是数据副本。要复核一次运行：用 `constraint_data_from_frames` 从同一个运行时数据仓重建检查日期（`as_of`）的数据，确认 `data_version` 一致，再调用 `evaluate_constraints`。如果数据仓之后更新过，版本号会对不上，这个差异是可见的；还原当时的原始数据由 issue #15 的研究数据快照负责。

API 在 `GET /api/backtests/{id}/summary` 提供汇总，在 `GET /api/backtests/{id}/events?kind=constraints` 分页提供检查记录，两个环节按发生顺序混排；加 `order=desc` 则从最新的开始分页。指纹属于公开的审计标识，不做脱敏。

## 信任边界

**计划检查才是硬性保障。** 目标检查在策略的子进程里运行，和策略代码在一起；它能尽早给出可读的失败信息，但挡不住刻意篡改自身进程的代码。计划检查在引擎进程里、用引擎自己构建的数据运行，任何东西不经过它都进不了账。

**策略提供的数据从不被采信。** 决策可以写明 `constraint_data_version`，但系统用自己的数据检查，版本不一致就拒绝。策略附在决策上的优化器诊断信息，从不用于检查。

**调整建议从不自动执行。** 优化器和系统都不会放宽规则、删掉规则或更换优化方法。改限制是用户的决定。

## 当前限制

- **项目规则没有编辑界面，校验也比较晚。** 项目规则通过项目设置写入（项目 API 或 Agent），保存时原样存储，到预览或回测开始时才解析。
- **大股票池上的风险预算较慢。** 每条风险预算都是一条非线性的 SLSQP 约束；300 只证券各带一条风险上限时，一次优化约需一分钟。
- **求解结果受 scipy 版本影响。** 最大夏普加上较紧的分组风险上限，在 scipy 1.15 下可能返回 `SOLVER_FAILED`，在 1.18 下能收敛。错误是结构化的，不会返回权重。
- **边界类型以合约定义为限。** 基准偏离是对称的，风险预算只有上限，没有软约束，也没有用户自定义分组；见合约 §14.8。
- **没有行业分类的回退模式。** 合约 §14.4 中可选的 `CURRENT_CLASSIFICATION_SNAPSHOT` 模式没有实现；缺少带日期的分类时，按声明的 `missing_policy` 失败或归入未分类组。
- **数据只有版本，没有冻结。** 数据仓更新后复现运行，需要 issue #15。
- **开盘时策略读到的历史包含当天。** SDK context 按 `date <= as_of` 过滤行情，所以在 `session_open` 中调用 `context.history(...)` 会返回当天的收盘价。这个问题在 #19 之前就存在，影响所有开盘调度的策略。约束的风险窗口不受影响：优化器和核心都截止到 `returns_through`。
- **没有风险服务视图。** 风险服务目前还不在本代码库中，可以读取上文的 JSON API。

## 新增一类约束

1. 在 `constraints.py` 里定义一个带 `kind` 的冻结 dataclass，在约束类型映射里注册，使 `PortfolioConstraintSet.from_dict` 能识别它；如果需要数据，扩展 `classifications` 或 `benchmarks`。
2. 在 `evaluate_constraints`（`constraint_math.py`）里实现它的取值和检查。这是所有环节共用的定义。
3. 在 `research.py` 里加上它的求解不等式；如果它是线性的，再在冲突诊断里加一行可放宽的约束。
4. 如果需要新的数据，扩展 `constraint_data_from_frames`、`constraint_requirements` 和数据配方。
5. 更新合约 §14，并在 `tests/strategy/test_sdk_research.py`（覆盖每种优化方法）和 `tests/strategy/test_portfolio_constraint_math.py` 里补充用例。

系统检查、运行记录、API 和桌面端都不用改：它们按通用方式处理检查。

## 测试

| 范围 | 测试 |
| --- | --- |
| 对象、数据、计算 | `tests/strategy/test_portfolio_constraint_data.py`、`test_portfolio_constraint_inputs.py`、`test_portfolio_constraint_math.py`、`test_portfolio_constraint_check_record.py` |
| 优化器 | `tests/strategy/test_sdk_research.py`；不加约束时结果不变，见 `test_optimizer_upstream_parity.py` |
| 系统检查和拦单 | `tests/strategy/test_portfolio_constraint_verification.py`、`test_portfolio_decision_constraints.py` |
| 完整回测 | `tests/strategy/test_portfolio_constraint_backtest.py` |
| 评审发现的边界情况（PR #61） | `tests/strategy/test_portfolio_constraint_edge_cases.py`、`tests/dataio/test_constraint_data_sync.py` |
| API | `tests/api/test_portfolio_constraint_results.py` |
| 桌面端 | `apps/desktop/tests/portfolioConstraints.test.ts` |

## 延伸阅读

- [Strategy SDK 合约 §14](02_STRATEGY_SDK_V1_CONTRACT.md#14-portfolio-contract)：规范性规则。
- [SDK 指南](06_ALPHALAB_SDK_GUIDE.md)：在策略里使用约束和优化器，以及同步所需数据。
- [架构](01_ARCHITECTURE.md)：策略工作进程和事件引擎在 AlphaLab 中的位置。
