# plugins/calendar: 通用多日历集成插件（L1 + L2 + 护栏式 L3）

为 `curia` 提供可选、后端可插拔的多日历感知与提醒联动能力，重点支持**多个 Google Calendar**（同账号多 `calendar_id` + 多 Google 账号独立 OAuth token）以及 `ics` / `lark` / `command` 统一多源聚合；未软链启用时对主程序零侵入、零开销，且 **100% 向后兼容**旧版单日历配置。

## 能力分层

| 层级 | 状态 | 说明 |
|---|---|---|
| **L1（已落地）** | 默认启用 | 多日历只读聚合查询（`today` / `range` / `ooo` / `freebusy` / `search` / `check`），按时间排序并标注来源日历名，支持 `--calendar <名>` 筛选与单源故障隔离；设/改 `secretary` 提醒时提示冲突；后台 watchdog 定期扫描未来 7–14 天休假，仅将撞休假的 `target=secretary` 提醒按原编号（`remind --move`）顺延至复工首个工作日同一时间并告知一行，给 worker 的后台定时任务不受影响。 |
| **L2（已落地）** | 默认启用 | 每日首次对话（`first_sight`）与秘书启动简报（`session_start`）注入聚合后的「今日日程 + 未来两周休假」；同步注入秘书 prompt 片段（设提醒前看日程、只做日程×手头任务联动提醒、不重复日历 App 自带的普通会前弹窗）。 |
| **L3（护栏式写接口）** | **默认关闭** | `freebusy` 已提供多日历空档查找；`create` / `update` / `delete` 写日程接口默认关闭（`write.enabled: false`），支持 `--calendar <名>` 指定目标日历（未指定走 `default_calendar`），并具备三层护栏（单日历 `readonly` 保护 + 全局 `write.enabled` 开关 + 用户确认标记 `--confirmed-by-user`）。 |

## 挂载点（Hooks）

| Hook | 作用 |
|---|---|
| `commands` | 注册 `curia plugin calendar today|range|ooo|freebusy|search|check|list|add|remove|set-default|auth|create|update|delete` |
| `prompt` | 向 `secretary` 注入日程联动与免噪音规则（worker 不注入） |
| `remind_check` | 新建或 `--move` 改期 `secretary` 提醒后做只读冲突/休假提示 |
| `daily_context` | 在 `first_sight` 与 `session_start` 注入「今日日程 + 未来两周休假」 |
| `watchdog_tick` | 后台按 `sync_interval_minutes` 扫描休假并自动顺延撞休假的 `secretary` 提醒 |

## 统一事件模型与休假（OOO）判定

所有后端事件归一化为统一结构，包含来源日历字段 `calendar`（如 `personal`、`work`）与 `source`（后端类型），核心分类为 `kind ∈ {"ooo", "busy", "free"}`：
- 已取消（`status=cancelled`）或已拒绝（`rsvp=decline`）的事件归为 `free`，不触发冲突或顺延。
- **原生 OOO/请假字段优先**：识别 Google Calendar `eventType=outOfOffice`、通用 `event_type`（`outOfOffice` / `leave` / `holiday`）、ICS `X-MICROSOFT-CDO-BUSYSTATUS:OOF` / `CATEGORIES`、以及 Lark 请假系统生成的原生说明特征（无论全天还是半天时段）。
- **可配关键词兜底**：对全天事件（纯日期或 `00:00:00`–`23:59:xx` / 次日 `00:00:00`），按 `ooo_keywords` / `extra_ooo_keywords` 匹配，避免误伤标题偶然提到假期的普通短会。

## 启用与配置

### 1. 软链启用插件

```sh
mkdir -p ~/.curia/plugins
ln -s ~/.local/share/curia-plugins/plugins/calendar ~/.curia/plugins/calendar
```

### 2. 多日历配置示例（`~/.curia/calendar.json`）

#### 推荐：多个 Google Calendar（同时覆盖「多账号独立 token」+「同账号多 calendar_id」+ ICS 混排）

```json
{
  "default_calendar": "personal",
  "timezone": "Asia/Shanghai",
  "ooo_lookahead_days": 14,
  "sync_interval_minutes": 30,
  "auto_defer_secretary_reminders": true,
  "google_accounts": {
    "personal": {
      "credentials_file": "~/.curia/google-credentials.json",
      "token_file": "~/.curia/google-tokens/personal.json"
    },
    "work": {
      "credentials_file": "~/.curia/google-credentials.json",
      "token_file": "~/.curia/google-tokens/work.json"
    }
  },
  "calendars": {
    "personal": {
      "provider": "google",
      "account": "personal",
      "calendar_id": "primary"
    },
    "work": {
      "provider": "google",
      "account": "work",
      "calendar_id": "primary"
    },
    "team-releases": {
      "provider": "google",
      "account": "work",
      "calendar_id": "team-releases@group.calendar.google.com",
      "readonly": true
    },
    "holidays": {
      "provider": "ics",
      "ics": {
        "url": "https://calendar.example.com/holidays.ics"
      },
      "readonly": true
    }
  }
}
```

说明：
- **多 Google 账号互不串号**：`personal` 与 `work` 分别使用独立的 `token_file`（权限 `0600`），token 自动刷新只回写对应账号的文件；也可为不同账号配置各自的 `credentials_file`。
- **同账号多 `calendar_id`**：`work` 与 `team-releases` 共用 `"account": "work"` 的同一份 token，各自查询不同的 `calendar_id`。
- **单源故障隔离**：查询时默认聚合所有 `enabled: true` 的日历，按时间排序并在输出中以 `[日历名]` 标注来源；若某个日历拉取失败，仅向 stderr 输出告警，不影响其余日历展示。

#### 为各个 Google 账号完成 OAuth 授权（零外部依赖）

先在 Google Cloud Console 创建 Desktop App OAuth Client 并下载凭据至 `~/.curia/google-credentials.json`（权限 `0600`），然后分别授权：

```sh
# 默认仅申请只读 scope（calendar.readonly）
curia plugin calendar auth personal
curia plugin calendar auth work

# 如需为某个账号启用 L3 写日程能力，单独加 --write 申请 calendar.events
curia plugin calendar auth work --write
```

#### 向后兼容：旧版单日历配置（无需任何改动）

以下单日历配置均自动兼容（内部映射为名为 `default` 的单源，输出保持原样简洁）：

- **Lark**：`{"provider": "lark"}`
- **ICS**：`{"provider": "ics", "ics": {"path": "~/calendar.ics", "self_email": "me@example.com"}}`
- **Command**：`{"provider": "command", "command": {"events": ["/path/to/fetch-events.sh", "{start}", "{end}"]}}`
- **单 Google 日历**：`{"provider": "google", "google": {"calendar_id": "primary", "token_file": "~/.curia/google-tokens/default.json"}}`

### 3. 常用命令

```sh
# 管理日历源（若当前为旧单日历配置，add 会自动保留原配置为 default）
curia plugin calendar list
curia plugin calendar add work --provider google --account work --calendar-id primary --default
curia plugin calendar add team --provider google --account work --calendar-id team@group.calendar.google.com --readonly
curia plugin calendar add holidays --provider ics --path ~/holidays.ics --readonly
curia plugin calendar set-default personal
curia plugin calendar remove holidays

# 查询（默认聚合全部已启用日历，--calendar / -c 可指定单个或多个）
curia plugin calendar today
curia plugin calendar today --calendar work
curia plugin calendar range 2026-12-26 --days 7 -c personal -c team
curia plugin calendar ooo --days 14
curia plugin calendar freebusy 2026-12-26 --calendar work,personal
curia plugin calendar search "Review" --calendar work

# 连通性检查与休假顺延预览
curia plugin calendar check --dry-run
curia plugin calendar check

# L3 写日程（需 write.enabled: true、目标日历非 readonly、并带 --confirmed-by-user）
curia plugin calendar create --calendar work --title "Design Sync" --start "2026-12-28T14:00:00+08:00" --end "2026-12-28T15:00:00+08:00" --confirmed-by-user
curia plugin calendar update --calendar work --event-id EVT_ID --title "Design Sync (v2)" --confirmed-by-user
curia plugin calendar delete --calendar work --event-id EVT_ID --confirmed-by-user
```

### 4. 重启生效

```sh
curia --restart
```

## 完整配置项参考

| 字段 | 默认值 | 说明 |
|---|---|---|
| `calendars` | 多日历推荐 | 命名日历对象（`{"personal": {...}}`）或数组（`[{"name": "personal", ...}]`）；未设时兼容顶层 `provider` |
| `default_calendar` | 首个启用日历 | 写日程未指定 `--calendar` 时的默认目标日历 |
| `google_accounts` | `{}` | 可选 Google 账号别名表（`credentials_file`、`token_file` 等），供同账号多 `calendar_id` 复用 |
| `calendars.<name>.provider` | 必填 | `google` / `lark` / `ics` / `command` |
| `calendars.<name>.enabled` | `true` | 是否参与默认聚合查询 |
| `calendars.<name>.readonly` | `false` | 设为 `true` 时拒绝所有 `create`/`update`/`delete`（`ics` 天然只读） |
| `timezone` | 系统本地时区 | 可选 IANA 时区，如 `Asia/Shanghai`（支持单日历覆写） |
| `workdays` | `[1,2,3,4,5]` | 工作日（ISO 周一=1 .. 周日=7），用于复工日与空档计算 |
| `ooo_lookahead_days` | `14` | 扫描休假与顺延提醒的前瞻天数 |
| `sync_interval_minutes` | `30` | watchdog 后台同步间隔（分钟） |
| `cache_ttl_seconds` | `300` | 本地分日历只读缓存有效期（秒），供 `remind_check` 与 `daily_context` 复用 |
| `auto_defer_secretary_reminders` | `true` | 是否自动顺延撞休假的 `target=secretary` 提醒 |
| `conflict_window_minutes` | `0` | 设提醒冲突提示的前后缓冲分钟数 |
| `ooo_keywords` | 内置列表 | 覆写全天事件 OOO 关键词列表 |
| `extra_ooo_keywords` | `[]` | 在默认列表基础上追加 OOO 关键词 |
| `work_hours` | `"09:30-18:30"` | `freebusy` 查找空档的工作时段 |
| `write.enabled` | `false` | L3 写日程总开关（默认关闭） |
| `write.require_confirmation` | `true` | L3 写日程是否强制要求 `--confirmed-by-user` |

## L3 写日程护栏设计（默认关闭）

因为秘书执行 `curia plugin ...` 免工具确认弹窗，任何会对外产生副作用的写日程操作必须经过三层隔离：
1. **单日历只读保护**：`readonly: true` 的日历（如共享/订阅日历）以及 `ics` 后端永远拒绝写入/修改/删除；
2. **配置与凭证权限隔离**：`write.enabled` 默认 `false`；Google 授权默认仅申请 `calendar.readonly`，开通写能力需显式开启 `write.enabled: true` 并另行用 `auth <name> --write` 授权 `calendar.events`；
3. **用户确认护栏**：`write.require_confirmation` 默认 `true`，未传 `--confirmed-by-user` 时只输出含目标日历名、标题、起止时间与参会人的待确认摘要并拒绝执行。

## 测试

```sh
python3 -m unittest discover -s tests -v
```
