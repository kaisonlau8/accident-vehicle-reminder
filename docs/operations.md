# 运维手册

本文档用于日常启动、核查与排查 **猛士售后智能管理 · 事故车维修超期提醒系统**（本地端口 `:9000`）。

## 架构与上游依赖

本系统**不再内置本地 DMS 浏览器或保活脚本**（旧 `./login.sh`、`keepalive_browser.py` 与前端「模式切换 / 手动触发 / 清理缓存」页面均已下线），全部上游数据由平台核心中台自动托管：

- **DMS 数据同步控制台（`:9003` / `MHERO_DMS_DATA_DIR`）**：每日 `09:50`、`16:50` 自动采集并发布近 30 天事故维修工单 `accident_repair_orders.json`。
- **猛士联络人（`:9015` / `MHERO_CONTACTS_EXPORT_PATH`）**：提供 110 家标准特约店、6 大售后区域、督导与售后负责人主数据；本系统 `/contacts` 为纯只读视图，任何门店联系人修改均在「猛士联络人」中台完成。
- **门店与用户分群（`:9016`）**：提供门店映射归一、人/车/店专属档案直链穿透。
- **HeroClaw 通知控制台（`:9017` / `MHERO_HEROCLAW_URL`）**：统一发送带交互按钮的飞书卡片、附件与飞书待办，并记录发送日志。

## 日常启动与健康检查

### 1. 启动 Web 控制台

```bash
./run.sh --console
```

默认监听 `http://127.0.0.1:9000`（生产环境由进程管理器托管，建议配置 `ACCIDENT_DISABLE_INTERNAL_SCHEDULER=1` 并由独立定时任务 `scripts/cron.py` 统一触发，避免多实例双发）。

### 2. 接口健康检查

```bash
curl -s http://127.0.0.1:9000/healthz
curl -s http://127.0.0.1:9000/api/status
```

确认：
- `/healthz` 返回 `"ok": true` 且 `store_count > 0`；
- `/api/status` 中 `dms_hub.ready` 为 `true` 且 `snapshot_date` 为当日北京时间。

## 自动定时任务

所有触发时刻均以北京时间 `Asia/Shanghai`（UTC+8）为准：

| 时间 | 执行项 |
|------|--------|
| **00:00** | 自动同步门店联系人快照与区域缓存 |
| **09:50** | 上游 DMS 数据同步控制台（`:9003`）自动采集当日上午事故维修工单 |
| **10:00** | 执行早班任务：生成快照 → 推送三级超期提醒卡片与飞书待办 → 关闭已完工车辆待办 → 推送门店/区域日报 |
| **16:50** | 上游 DMS 数据同步控制台（`:9003`）自动采集当日下午事故维修工单 |
| **17:00** | 执行晚班任务：生成并推送门店日报、区域日报、全国汇总日报与 7/10 天完工率 KPI 报表 |

## CLI 运维与安全测试

所有手动补跑或冒烟测试均通过 CLI 执行（前端不提供手动触发按钮）：

```bash
# 使用最新快照仅向单个测试手机号试跑（严禁不带 --test-phone 执行测试）
./run.sh --test --skip-crawl --test-phone <11位手机号>

# 手动补跑 10:00 早班预警与日报
./run.sh --morning

# 手动补跑 17:00 晚班全量报表
./run.sh --evening
```

## 全国收件人运行态管理

- 管理入口：`/notifications`（通知管理页，仅 `admin` 可增删改，`readonly_admin` 只读；列表仅展示姓名与匹配状态，不展示手机号）。
- 存储优先级：`ACCIDENT_NATIONAL_RECIPIENTS_PATH` → `config/stores.local.json`（已 `.gitignore`）→ `config/stores.json`（默认模板）。
- 生产环境建议配置 `ACCIDENT_NATIONAL_RECIPIENTS_PATH` 指向独立数据目录，确保运维更新全国收件人不会污染代码仓库 `git status`。

## 数据文件核查

```text
data/repair_orders/repair_orders_YYYY-MM-DD.json   # 标准化事故车工单快照
data/reports/                                      # 门店/区域/全国 Excel 报表
data/followup/alert_history.json                   # 超期告警历史与飞书待办 task_guid
data/followup/followup_log.jsonl                   # 发送与待办闭环审计日志（手机号自动脱敏）
data/heroclaw_notify_rules.json                    # 通知管理自定义规则与变更记录
```

## 常见问题排查

### 1. 仪表盘提示工单数据“待更新”或快照日期滞后

上游数据由 **DMS 数据同步控制台（`:9003`）** 统一采集发布，请按顺序排查：
1. 检查 `http://127.0.0.1:9003/healthz` 或 DMS 数据同步控制台的最近同步状态与会话登录态；
2. 确认环境变量 `MHERO_DMS_DATA_DIR` 指向中台数据目录且 `accident_repair_orders.json` 时间戳为当日。

### 2. 门店联系人需要增改或发现缺失

本系统 `/contacts` 为纯只读视图（所有 `/api/contacts/store` 写请求均返回 `403`）。请前往 **猛士联络人（`:9015` 或 `https://<your-hostname>/contacts/`）** 维护门店督导与售后负责人，本系统会自动热读生效。

### 3. 工单数量或 KPI 与预期不一致

核对口径：
- DMS 数据中台固定筛选“业务类型 = 事故维修”，范围为北京时间近 30 天；
- “已作废”工单在导入阶段直接排除，不进入在修统计与 KPI 分母；
- 维修中状态仅包含：待派工、接车、维修中，其余均计为维修完成；
- 7 天 / 10 天完工率公式：

```text
30天内事故工单7天完工率 = 7天内完工事故车辆数 / 全部事故工单数 * 100%
30天内事故工单10天完工率 = 10天内完工事故车辆数 / 全部事故工单数 * 100%
```

### 4. 通知未送达或需核查推送记录

- 在 `/notifications` 核对规则开关、三级超期阈值、发送方式（通知 / 待办 / 通知+待办）及全国收件人匹配状态；
- 在 **HeroClaw 通知控制台（`:9017`）** 查看投递日志与错误详情。

## 发布前检查

```bash
python3 -m py_compile scripts/*.py
python3 -m pytest -q tests
git status --short
```
