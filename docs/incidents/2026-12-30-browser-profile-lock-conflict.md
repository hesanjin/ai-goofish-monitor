# 2026-12-30 闲鱼监控任务因浏览器 Profile 锁冲突被守卫误停 —— 复盘与改进方案

> 日期：2026-12-30（服务器时间 CST / Asia/Shanghai）
> 部署：`cecil@192.168.1.12`（`cecil-lenovo-g480`）· `~/dockerApp/ai-goofish-hot-arbitrage`
> 分支/提交：`feat/arbitrage-workbench` @ `7aa5763`（容器镜像 `ai-goofish-hot-arbitrage-app:latest`）
> 影响范围：3 个 `[行情采样]` 定时任务被守卫全部停用（DB `enabled=0`），容器于 22:00:48 被守卫重启一次
> 风控结论：**未触发闲鱼风控**；为本地浏览器单例锁（`SingletonLock`）冲突导致的启动失败，被守卫按 `abnormal` 规则误停

---

## 0. 一句话结论

`[行情采样] iphone se3 64g` 在启动 Chromium 时与正在运行的 `[行情采样] 索尼 zv-e10` 撞了同一个共享浏览器 profile（`/app/data/browser-profile`），报 `ProcessSingleton / SingletonLock: File exists (17)`，**尚未向闲鱼发出任何请求**；守卫脚本把这条「本次尝试失败」日志归为 `abnormal`，按现有逻辑停用了全部任务并冷却 24 小时。

---

## 1. 事件概要

| 项目 | 内容 |
|---|---|
| 失败任务 | `[行情采样] iphone se3 64g`（task id 0，cron `5 9,21 30,31 12 *`，登录态 `state/yaoyao.json`） |
| 并发任务 | `[行情采样] 索尼 zv-e10`（id 3，cron `29 9,21 30,31 12 *`）当时正在运行 |
| 第三个任务 | `[行情采样] switch oled`（id 2，cron `17 9,21 30,31 12 *`）本轮先跑完，正常 |
| 失败时间 | 2026-12-30 21:52:05 CST（Chrome exitCode=21） |
| 守卫判定 | 2026-12-30 22:00:47 CST，`kind=abnormal`，`guard_disabled=1`，`consec=1` |
| 处置 | 3 个任务 `enabled=0`；22:00:48 守卫 `docker restart` 容器；24h 冷却（自动恢复时间 2026-12-31 22:00:47 CST） |
| 当前状态（撰写时） | 容器 Up（8001→8000，HTTP 200）；3 个任务均为停用状态；未改代码 |
| 关键环境变量 | `BROWSER_PROFILE_DIR=/app/data/browser-profile`、`SCHEDULE_JITTER_SEC=3600`、`SLOW_MODE_FACTOR=2`、`RUN_HEADLESS=true` |

---

## 2. 时间线（服务器时间 CST）

| 时间 | 事件 |
|---|---|
| 09:49–09:54 | 白天轮次正常：`索尼 zv-e10`、`switch oled`、`iphone se3 64g` 均正常完成；iphone 本轮 09:53:17 开始、09:54:36 成功（第 1 页 29 条 + 第 2 页 30 条）。守卫 10:00 `新运行=2 正常=2`、10:30 `新运行=1 正常=1` |
| 21:45:02–21:46:17 | `switch oled` 正常跑完（30+30 条） |
| 21:51:2x–21:52:24 | `索尼 zv-e10` 正常跑完（30+30 条，last_success 21:52:29） |
| **21:52:05** | `iphone se3 64g` 当日第二次运行启动 Chromium 失败：`BrowserType.launch_persistent_context: Failed to create a ProcessSingleton ... SingletonLock: File exists (17)`；日志记录 `[FailureGuard] 失败计数 1/3，暂不通知` |
| 22:00:47 | 守卫定时检查：`[switch_oled_2] 本轮正常`、`[zv-e10_3] 本轮正常`，随后判定 `⚠️ 运行异常结束,已全部暂停` |
| 22:00:48 | 守卫 `docker restart ai-goofish-hot-arbitrage-app`（容器 StartedAt 22:00:48） |
| 22:00:49 | 守卫状态：`enabled任务数=3 新运行=3 正常=2 空=0 consec=1 guard_disabled=1 kind=abnormal` |
| 22:30:47 | 下一次定时检查：`enabled任务数=0 ... consec=1 guard_disabled=1 kind=abnormal` |

---

## 3. 证据

### 3.1 失败日志（`logs/iphone_se3_64g_0.log`）

```
本次尝试失败: Error: BrowserType.launch_persistent_context: Failed to create a ProcessSingleton
for your profile directory. This usually means that the profile is already in use by another
instance of Chromium.
  - [pid=3302][err] ... Failed to create /app/data/browser-profile/SingletonLock: File exists (17)
  - [pid=3302] <process did exit: exitCode=21, signal=null>
[FailureGuard] 任务 '[行情采样] iphone se3 64g' 失败计数 1/3，暂不通知。
```

- 该轮日志块里**没有** `步骤 0 - 模拟真实用户访问首页`、没有目标 URL、没有任何导航/搜索请求 → Chromium 没启动起来就退出，对闲鱼 **0 请求**。
- 与 `zv-e10_3.log` 对照：`zv-e10` 于 21:52:24 才结束，`iphone` 在 21:52:05 尝试启动 → 同一 profile 被占用，锁冲突成立。

### 3.2 失败保护状态（`logs/task-failure-guard.json`）

- `[行情采样] iphone se3 64g`：`consecutive_failures=1`、`last_failure_at=2026-12-30T21:52:05.761618+08:00`、`last_failure_reason="Error: BrowserType.launch_persistent_context: Failed to create a ProcessSingleton ..."`、`last_success_at=2026-12-30T09:54:36.490772+08:00`
- 其余任务 `consecutive_failures=0`；`account:yaoyao.json` 也正常。

### 3.3 守卫状态（`risk-guard.state`）

```
consec=1
disabled_at=1798639247        # = 2026-12-30 22:00:47 CST
guard_disabled=1
kind=abnormal
announce_ok=0
empty_streak=0
```

### 3.4 风控关键词排查

对全部任务日志、容器日志、守卫 journal 搜索以下关键词，**均无命中**：
`x5sec`、`RGV587`、`FAIL_SYS_USER_VALIDATE`、`baxia-dialog`、`滑块`、`验证码`、`captcha`、`punish`、`风控`、`账号异常`、`登录失效`、`Login required`、`请登录`、`安全验证`。

`empty_streak=0`，日志也解析到了正常商品数量（29/30、30/30），不存在「搜索结果为空」误判。

---

## 4. 根因分析

### 4.1 直接原因：共享浏览器 profile 的单例锁冲突

- 所有任务共用 `BROWSER_PROFILE_DIR=/app/data/browser-profile`（固定浏览器身份，见 `src/scraper.py:352-399`）。
- Chromium 的 `launch_persistent_context` 会在 profile 目录创建 `SingletonLock`；已有 Chrome 使用同一目录时，第二个实例会以 `exitCode=21` 中止，不发起任何网络请求。
- 21:52:05 时 `索尼 zv-e10` 仍在使用该 profile（21:52:24 结束），`iphone se3 64g` 启动撞锁。

### 4.2 为什么两个任务会重叠：12 分钟错峰 + 1 小时随机 jitter

- 三个采样任务的 cron 按 12 分钟错峰（`arbitrage_service.py:1155` `build_staggered_sampling_cron`，注释写明「词间错开 ≥12 分钟，杜绝并发启动」），本次库里三条 cron 为：
  - `iphone se3 64g`：`5 9,21 30,31 12 *`
  - `switch oled`：`17 9,21 30,31 12 *`
  - `索尼 zv-e10`：`29 9,21 30,31 12 *`
- 但调度器对每个任务都额外加随机 jitter：`SCHEDULE_JITTER_SEC=3600`（`src/services/scheduler_service.py:84-97`），APScheduler 3.11.3 的 `CronTrigger._apply_jitter` 为 `next_fire_time + random.uniform(0, jitter)`，即每个任务独立在 cron 基础上延后 **0–60 分钟**。
- 实际触发时刻（均落在各自的 1 小时随机窗口里，恰好重叠）：
  - `switch oled`：21:17 基准 → 21:45 触发（+28 分钟）
  - `索尼 zv-e10`：21:29 基准 → 21:51 触发（+22 分钟）
  - `iphone se3 64g`：21:05 基准 → 21:52 触发（+47 分钟）
- 单轮运行仅约 1–1.5 分钟；如果 jitter 很小（≤几分钟）或为 0，12 分钟的错峰足够不重叠，但 60 分钟 jitter 会抵消错峰设计。

### 4.3 为什么没有防住并发：普通 cron 路径没有跨任务锁

- `ProcessService.start_task`（`src/services/process_service.py:133`）只检查 **同一个 task_id** 是否仍在跑（`is_running`，第 65 行），不同任务之间没有任何全局互斥。
- 现有 `SAMPLE_START_LOCK`（`src/services/arbitrage_hot_planner.py:50`、`749` 与 `src/api/routes/arbitrage.py:716`）只覆盖：
  - 手动 `POST /api/arbitrage/sample-once` 单次采样；
  - 每日随机热销计划器 `execute_planned_sample`（含冲突顺延）。
- 这三个 `[行情采样]` 任务是通过 `SchedulerService.reload_jobs` 注册的普通 cron 任务，走 `SchedulerService._run_task → ProcessService.start_task`（`src/services/scheduler_service.py:99-100, 213-216`），**不经过 `SAMPLE_START_LOCK`，也不做「已有任意任务在运行则顺延」检查**。

### 4.4 为什么会被全部停用：守卫把局部失败归类为 `abnormal`

守卫 `risk-guard.sh` 每个任务取最后一段（自 `已加入执行队列` 起）做判定（第 170–189 行）：

1. 若块内没有 `正常结束，本次运行共处理了|因异常而终止`，且有正在运行的爬虫进程 → 跳过等待；否则 `abnormal`；
2. 含 `已暂停重试` → `neutral`；
3. 含登录失效关键词 → `login`；
4. 含真风控关键词（`RGV587|FAIL_SYS_USER_VALIDATE|baxia-dialog|...`）→ `risk`；
5. **含 `本次尝试失败|因异常而终止` → `abnormal`**（第 183–184 行）；
6. 含 `未找到商品列表` → `empty`；
7. 其余 → `ok`。

本次 iphone 日志块里虽然也有 `任务 ... 正常结束`（`spider_v2.py` 捕获启动异常后正常退出），但同时包含 `本次尝试失败`，因此按第 5 条被判为 `abnormal`。

`abnormal` 分支（第 232–236 行）会：
- `set_all_tasks 0`（3 个任务全部停用）；
- `restart_app`（`docker restart` 容器）；
- `disabled_at=now`、`guard_disabled=1`、`kind=abnormal`；
- 24 小时冷却（`COOLDOWN_SEC=$((24*3600))`，第 11 行；恢复判断见第 140 行），到期后恢复全部任务并重启容器。

所以：**从现有脚本实现看，这次停用是符合代码逻辑的（必然发生）；但从「只对真风控信号暂停」的设计目标看，是保守误停**。

---

## 5. 对三个问题的回答

### 5.1 这个锁冲突导致的停用，是否符合预期？

- **按当前守卫脚本的行为：符合预期，且必然触发。** 任何包含 `本次尝试失败` 的日志块都会被归为 `abnormal`，进而全部任务停用、重启容器、24h 冷却。
- **按设计意图：属于保守误停，不合理。** 这是本地浏览器资源锁冲突，不是风控、不是登录失效、也不是网络失败；不需要停掉全部任务 24 小时。更合理的处理是归为 `local_lock`：只顺延/重试这一轮，不全局停用，也不计入风控熔断。

### 5.2 如果没有停运，是否会有风控风险？

- **本次不会。** 失败发生在 Chromium 启动阶段（`src/scraper.py:399` `launch_persistent_context`），日志中没有 `步骤 0`、没有导航/搜索请求 → 对闲鱼 0 请求；另外两个任务均正常完成且无任何风控/验证信号。
- **保持启用也不会立刻补跑。** 用同一套 `build_cron_trigger` 计算，下一次触发在次日 09:05–10:05 窗口（每个任务各自加 0–60 分钟 jitter），不会在 22:00 暂停时刻立即重跑；请求节奏仍是 3 个任务每天早/晚各一次、每次 2 页、`SLOW_MODE_FACTOR=2`。
- **真正的风险是并发未修**：下一轮仍可能撞锁失败（无风控风险，但浪费一轮数据）；同一任务连续失败 3 次会被 `FailureGuard` 暂停 24h。
- **时间窗提醒**：三个任务当前 cron 只在 12/30–31 生效（下一次匹配要 2027-12-30）。等守卫 24h 自动恢复（2026-12-31 22:00:47 CST）会错过 12/31 21:05 的最后窗口（jitter 上限 22:05，但恢复后从 22:00:47 起算已过基准点）。若要保留这两天的采样，应在 12/31 09:05 前手动恢复；恢复前应先修并发。

### 5.3 如何避免锁冲突？

按优先级：

1. **全局串行化（推荐）**：所有任务启动入口（普通 cron、手动 API、hot planner）统一经过一把跨任务锁——在锁内检查 `ProcessService.processes` 是否有任意存活进程；忙则把当前 job 顺延 2–5 分钟重试或 API 返回 409，或做全局 FIFO 等当前任务退出再启动。锁必须覆盖「检查 + spawn」的完整临界区，避免 `await` 间隙竞态。涉及 `src/services/process_service.py:133`、`src/services/scheduler_service.py:99-100,213-216`。
2. **立刻可做的配置收紧**：把 `SCHEDULE_JITTER_SEC` 设为 `0`（或几分钟），让 12 分钟 cron 错峰真正生效（单轮实测约 1–1.5 分钟）。若要保留随机性，应按「无重叠的时间槽」分配随机时刻，而不是每个任务独立加 1 小时 jitter。
3. **启动容错**：在 `src/scraper.py` 的 `_launch_persistent_identity` 捕获 `ProcessSingleton` / `SingletonLock` 错误。先判断锁持有者是否仍存活：活着就有界等待其他任务结束后重试；确认为 stale（持有 PID 已不存在）才清理 `SingletonLock` 等锁文件，绝不能删活锁。
4. **守卫修正**：`risk-guard.sh` 对 `ProcessSingleton|SingletonLock` 单独分类为 `local_lock`，只跳过/顺延该轮，不 `set_all_tasks 0`、不进入 24h 冷却；保留 `risk`/`login` 的全局熔断语义（第 181–184、220–236 行）。这样守卫才真正回归「只对真风控/登录失效暂停」。
5. **不推荐默认采用**：给每个任务分配独立 profile 目录（`BROWSER_PROFILE_DIR=/app/data/browser-profile/<task_id>`）虽能避开锁，但破坏固定设备身份连续性、重复占磁盘，且可能增加风控暴露面；只有在确实需要并发采样时才考虑。

**验收 / 测试建议**：
- 并发启动两个任务 → 第二个被顺延或拒绝，实际只有一个 spider 进程在跑；
- 构造含 `SingletonLock` 的日志块喂给守卫 `GUARD_DRY=1` → 不触发全局停用；
- 模拟 stale lock（PID 不存在）→ 清理并重试成功；活锁（PID 存活）→ 等待重试，不误删；
- 恢复任务后观察一个完整早晚窗口，确认无重叠、无 `abnormal`。

---

## 6. 当前状态与操作提醒（截至 2026-12-30 22:33 CST）

- 容器 `ai-goofish-hot-arbitrage-app` Up（`0.0.0.0:8001→8000`，`GET /` 200）。
- 三个任务均 `enabled=0`（守卫停用），`risk-guard.state` 为 `guard_disabled=1 kind=abnormal disabled_at=1798639247`。
- 守卫将在 `disabled_at + 24h = 2026-12-31 22:00:47 CST` 自动恢复；但如 §5.2 所述，这三个任务的 cron 到 12/31 21:05 后就无本月窗口，等自动恢复基本会空过。
- 如需恢复：建议先应用 §5.3 的 1+3+4（或至少第 1/2 项），再做「清 guard 状态 + 将 3 个任务 `enabled=1` + 重启容器」，并在 12/31 09:05 窗口前确认调度器下一次触发时间。**不要只清状态就恢复**，否则明早窗口可能再次撞锁。

---

## 7. 相关代码位置索引

| 位置 | 作用 |
|---|---|
| `risk-guard.sh:170-189` | 逐任务日志块分类（`abnormal` 判定在第 183–184 行） |
| `risk-guard.sh:220-236` | `risk` / `login` / `abnormal` 处置分支（`set_all_tasks 0` + `restart_app` + 24h 冷却） |
| `risk-guard.sh:11,140` | `COOLDOWN_SEC=24h` 与到期恢复判断 |
| `src/services/process_service.py:65,133` | `is_running` 仅按 task_id 检查；`start_task` 无跨任务锁 |
| `src/services/scheduler_service.py:84-97` | `SCHEDULE_JITTER_SEC` 随机延迟（默认 14400，本环境 3600） |
| `src/core/cron_utils.py:38-63` | `CronTrigger` 构造与 `jitter` 应用 |
| `src/scraper.py:352-399` | 固定 profile 目录 `_persistent_profile_dir` / `_launch_persistent_identity`（`launch_persistent_context` 在第 399 行） |
| `src/services/arbitrage_service.py:1155-1172` | 12 分钟错峰采样 cron 生成 |
| `src/services/arbitrage_hot_planner.py:50,749` | `SAMPLE_START_LOCK`（仅覆盖 hot planner） |
| `src/api/routes/arbitrage.py:716,739-745` | 手动 `sample-once` 的并发检查（仅覆盖该接口） |

---

## 8. 后续待办

- [ ] 统一跨任务启动锁（cron + 手动 + hot planner）
- [ ] 将 `SCHEDULE_JITTER_SEC` 调小/归零，或改为无重叠随机时间槽
- [ ] `_launch_persistent_identity` 增加锁冲突等待重试与 stale lock 清理
- [ ] `risk-guard.sh` 区分 `local_lock`，不因浏览器锁冲突全局停用 24h
- [ ] 补充并发/守卫分类的测试用例
- [ ] 修复后恢复 3 个采样任务并观察一个完整窗口

---

## 9. 附：本次核查命令（只读）

```bash
# 1) 守卫状态与定时器
ssh cecil@192.168.1.12 'cat ~/dockerApp/ai-goofish-hot-arbitrage/risk-guard.state'
ssh cecil@192.168.1.12 'journalctl --user -u goofish-hot-arbitrage-risk-guard.service --since "2026-12-30 20:00" --no-pager'

# 2) 失败任务日志与失败保护状态
ssh cecil@192.168.1.12 'tail -60 ~/dockerApp/ai-goofish-hot-arbitrage/logs/iphone_se3_64g_0.log'
ssh cecil@192.168.1.12 'cat ~/dockerApp/ai-goofish-hot-arbitrage/logs/task-failure-guard.json'

# 3) 风控关键词排查（无命中）
ssh cecil@192.168.1.12 'grep -rniE "x5sec|FAIL_SYS|RGV587|滑块|验证码|captcha|punish|风控|登录失效" ~/dockerApp/ai-goofish-hot-arbitrage/logs/*.log'

# 4) 任务启用状态
ssh cecil@192.168.1.12 'docker exec ai-goofish-hot-arbitrage-app python3 -c "import sqlite3; c=sqlite3.connect(\"/app/data/app.sqlite3\"); print(c.execute(\"select id,task_name,enabled,cron from tasks\").fetchall())"'
```
