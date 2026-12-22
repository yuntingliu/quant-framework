# Issue #13 米筐历史行情验收

本项目的米筐验收只读取历史行情。它会新建独立的本地运行目录，保存已启用的更新计划、任务记录和 Parquet 分区。每次运行的结果都保留在自己的目录中。

## 在 Windows 上运行

1. 连接北大校园网或能访问校内服务的校方 VPN。
2. 打开本项目根目录，双击 **Run-Issue13-RiceQuant.cmd**。
3. 出现密码提示后，输入课程提供的米筐密码。窗口会显示你输入的字符，核对大小写后按回车。启动器默认使用课程的校内端点和用户名。若已配置 `RQ_HOST`、`RQ_USER`、`RQ_PASSWORD` 环境变量，将使用已有配置。
4. 等待窗口打印 `验收状态：passed`，按窗口显示的路径打开 `result.json`。如果显示失败，查看其中的 `stage` 和 `error`。首次安装依赖还需要能访问 Python 包索引。

默认标的是沪深 300 ETF（510300.SH），时间为 2025-01-02 至 2025-01-03。需要覆盖更多交易日时，在项目目录的 PowerShell 执行下列命令。耗时和请求量随交易日数量增加。

```powershell
.\Run-Issue13-RiceQuant.cmd --symbol 510300.SH --start 2025-01-02 --end 2025-01-10
```

## 一次通过代表哪些检查成功

- 连接校内端点并使用 `rqdatac.init` 登录。用米筐交易日历取得日期，另行查询该 ETF 的不复权收盘价作为对照。
- 保存内置 ETF 配方及其版本。验证新建的暂停计划不会创建任务，然后显式启用。
- 将调度器时钟依次设在每个历史交易日的上海时间 16:00，连续触发两次。实际行情、标的快照和停牌数据均通过米筐接口取得。
- 确认每个交易日只有一个成功任务，读取本地日线，把每一天的 `raw_close` 与独立查询的收盘价逐日核对。
- 重新打开任务管理器并触发同一日期，核对任务历史、任务数和 Parquet 文件的 SHA-256 校验值。

输出位于 `build/issue13-live/<本次运行编号>/`。其中 `result.json` 记录验收状态、逐日任务、价格对照与分区校验值，`runtime/` 保存数据库和实际数据。若网络不通，脚本会在连接阶段停止，此时没有可供验收的真实行情。

## 离线复查

可先复查调度、取消、断网恢复和分区一致性。下列命令最后一组用测试替身运行与在线验收相同的任务、子进程和存储流程，测试价格只用于验证程序。

```powershell
.\.venv\Scripts\python.exe -m pip install -e ".[app,dev,rq]"
.\.venv\Scripts\python.exe -m pytest tests/dataio/test_sync_plans.py tests/dataio/test_runtime_sync.py tests/dataio/test_data_recipes.py tests/dataio/test_ricequant_plan_verification.py -q
```

调度机制、API 与性能基准见[数据运行手册](04_DATA_OPERATIONS.md#trading-day-update-plans-issue-13)。
