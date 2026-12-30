# CF 优选 IP 工具链（cf-ip-opt 复刻版）

把原 `~/cf-ip-opt/` 那套人工流程固化成脚本：**从 Clash Verge 的 CF(edgetunnel) 订阅取候选 IP → 逐 IP 实测(出口/送中/丢包/速度) → 突发风控压测 → 生成带标签的优选列表 → 自动写回 EdgeTunnel 云端面板（订阅源真更新）**。

> ⚠️ 安全约定
> - 全程**只读** Clash Verge 配置；只有 `06_apply.py --write` 会改本地文件（先备份）。
> - 云端面板只有 `08_panel.py` 会写（写前把旧 `/admin/ADD.txt` 备份到 `work/panel-ADD.bak.<ts>.txt`，写后回读+订阅源校验）。
> - 探测节点使用的是**临时 mihomo 实例**（独立 `-d` 目录 + 独立高位端口 23xxx），**不经过 7897**、不切节点、不共享控制器。
> - `07_check.py` 默认**轻量模式**（3 个小请求），发请求前会**交互确认**；突发风控必须显式 `--risk` 且再确认一次。**在跑任何探测前先问用户**，避免和别的东西抢风控/带宽。

## 文件

| 文件 | 作用 |
|---|---|
| `common.py` | 公共库：订阅定位/解析、vless 模板提取、临时 mihomo 实例、探测原语 |
| `01_pool.py` | 建立候选池：从 Clash Verge 的 CF 订阅抽 vless 模板 + 候选 IP → `work/pool.json` |
| `02_screen.py` | **存活快筛**：每 IP 1 次 trace + `--samples 3` 次新连接 google204（成功 ≥2/3 才算 ok，否则 flaky/dead）→ `work/screen.json` + `work/pool-alive.json` |
| `03_measure.py` | 逐 IP 测：**新连接可用率**（`--avail-n 6`、间隔 1s、5s 超时，等价 Clash Verge 单次测速）/ 出口国 / 送中率 / 失败数 / 速度 / 延迟 → `work/measurements.json` + A/B/C/D 分级（可用率 0 直接 D 并跳过后面的重活） |
| `04_risk.py` | 突发风控：10 并发搜索 + 6 gemini + 6 首页 × 轮数 → `work/risk.json` / `work/risk_final.json` |
| `05_add.py` | 合并上面结果 → `work/ADD.txt`（面板格式 `ip:443#风控x%-国-速度M`）+ `work/pick.txt`；`--zero-only` 只留风控 0%、`--min-avail 80`（默认）剔除可用率不足的、`--top N`、`--out` 改输出 |
| `06_apply.py` | 把 `ADD.txt` 的标签写回本地 profile（默认 dry-run，`--write` 才落盘） |
| `07_check.py` | 当前节点体检（live 节点 + CF 选中节点），默认轻量 + 交互确认 |
| `08_panel.py` | **写回云端面板**：登录 `/login` → 读旧 `/admin/ADD.txt`（备份到 `work/panel-ADD.bak.*`）→ POST 新列表 → 回读校验 → 拉 `/sub?token=..&clash` 校验节点名。`--add <文件>` 指定内容（默认 `work/ADD-12.txt`），`--dry` 只看 diff |
| `run_all.sh` | 01→02→03→04→05→08 一条龙（优选+回写一次完成） |
| `candidates/extra-ips.txt` | 从旧 `~/cf-ip-opt/mihomo.yaml` 提取的 **67 个候选 IP**（含订阅里没有的 46 个）；`./01_pool.py --extra candidates/extra-ips.txt` 可恢复完整大池 |
| `work/history-20261222/` | 旧目录的历史数据快照（measurements / risk_final / ADD / ADD3 / m.log） |
| `work/` | 运行产物（pool / measurements / risk / ADD / 临时 test.yaml 日志） |

## 踩过的坑（2026-12-29）

1. **探针配置必须和真实订阅一致（ECH）**：真实 vless 节点带
   `ech-opts: {enable: true, query-server-name: cloudflare-ech.com}`。
   老版 `gen_test_config` 不带 ECH、且 `dns: enable: false`，于是把
   `141.101.90.121`(ES) / `141.101.90.107`(NL) 误判成可用 —— 真实配置下它们
   4/4 失败（`tls: server selected unadvertised ALPN proto`），关 ECH 才通。
   现在 `vless_template()` 会把 ech/alpn 带进模板，`gen_test_config()` 在 ECH 开启时
   同时写 `dns:`（DoH 查 HTTPS RR，含 `nameserver-policy`）。
2. **只测 1 次可用性＝没测**：`104.21.85.140` 曾经「1 次成功」被选进 ADD-12 第 2 位，
   实际新连接 1/4 成功（`dial tcp ...:443: i/o timeout`）。
   现在 `02` 3 次采样、`03` 6 次采样（间隔 1s），可用率 <80% 一律不进 `ADD*.txt`。
3. **IP 层会自己抖**：同一批 IP 隔几分钟就在 open/timeout 之间反复（本地 TCP `/dev/tcp` 直连
   就能看到）。所以 Clash Verge 界面「一堆 Timeout」往往是这种抖动，不是我们测错；
   `work/screen.json` / `measurements.json` 里的 `avail`(x/6)、`availrate` 才是真依据。
   要看当前真实状态用 `./07_check.py` 或 live 核心的 delay API（和界面同一个接口）。
4. **风控要跑 2 轮**：`04_risk.py` 1 轮只有 22 个请求，噪声大；`run_all.sh` 默认
   `RISK_ROUNDS=2`（44 请求/IP），且只测 03 的 A/B 级（`--only-grades A,B`）。

## 标准流程（更新节点时）

```bash
cd ~/code/tool/network
./01_pool.py --extra candidates/extra-ips.txt   # 1. 67 个候选 IP 大池
./02_screen.py --conc 6                         # 2. 存活快筛（3 次采样 ≥2/3 才算活）
./03_measure.py --in work/pool-alive.json       # 3. 逐 IP 实测（可用率 6 采样 + 出口/送中/速度）
./04_risk.py --in work/pool-alive.json --rounds 2 --only-grades A,B  # 4. 风控突发（44 请求/IP）
./05_add.py                                     # 5. work/ADD.txt（全量 53 行）
./05_add.py --zero-only --out work/ADD-12.txt   #    或风控 0% 的小份（12 行，面板首选）
./08_panel.py --add work/ADD-12.txt             # 6. 写回面板 /admin/ADD.txt（本地点订阅卡片立即生效）
```

Or 直接 `./run_all.sh`（等价于上面 1~5 + 08，可用 `RISK_ROUNDS=2 SCREEN_CONC=12 ZERO_ONLY=1 PANEL_UPDATE=0` 调）。
`PANEL_UPDATE`：`auto`（默认，有凭据文件就写）/ `1`（强制）/ `0`（跳过写面板）。

⚠️ **本地 profile 写回的坑**：`profiles.yaml` 里这个订阅是 `type: remote` +
`update_interval: 180` + `allow_auto_update: true` —— 注意 `update_interval` 单位是
**分钟**（同文件里别的订阅是 1440=1 天），所以是 **3 小时**自动拉一次，不是 180 秒
（之前这里写成 180s，2026-12-29 实测日志确认是分钟级）。
云端面板 `08_panel.py` 写完 / 订阅源已变，但本地要立刻生效得在 Clash Verge 里
点一下该订阅卡片 / 「订阅→更新」（或跑 `06_apply.py --write` 临时补丁）。
要真正生效必须改云端面板的优选 IP 列表 —— 用 `./08_panel.py`（见下）；
`06_apply.py` 现在只适合临时应急 / 或先关掉自动刷新。

## 云端面板写回（08_panel.py）

面板 = `PANEL_URL`（订阅里的 `https://<xxx>.pages.dev`）。凭据**不进仓库**，放
`~/.config/cf-monitor/edgetunnel.env`（600，见 `config.example.env`），两个变量：

```bash
PANEL_URL=https://your-edgetunnel.pages.dev
PANEL_PASSWORD=<管理员密码>
```

（也可用 `PANEL_ENV` 指定其它文件路径，或用同名环境变量覆盖；`08_panel.py` 启动时自动读取。）

面板接口要点（改版时按这个找）：

- `POST /login`，`Content-Type: application/x-www-form-urlencoded`，body `password=<pwd>`
  → 成功返回 `{"success":true}` 并 `Set-Cookie: auth=...`（有效期 1 天）。
- 优选 IP 列表：`GET /admin/ADD.txt` 读、`POST /admin/ADD.txt` 写（body 直接是**裸文本**，
  每行 `ip:443#标签`，`Content-Type: text/plain`）。
- 面板需处于「自定义 IP」模式：`GET /admin/config.json` 里
  `优选订阅生成.local == true` 且 `本地IP库.随机IP == false`（当前就是）。
- 订阅源：`GET /sub?token=<config.json 的 优选订阅生成.TOKEN>&clash`（面板改完立刻能拉到新节点）。

用法：

```bash
./08_panel.py --dry                 # 只打印 diff，不动面板
./08_panel.py --add work/ADD-12.txt # 写入并回读 + 订阅源校验（默认就是这个文件）
```

已有**完整一键流程**：`./run_all.sh` 跑完 01~05 后自动调 `08_panel.py` 把
`work/ADD-12.txt` 写进面板，无需人工粘贴。

只想快速测少数 IP（省流量/省时间）：

```bash
./03_measure.py --ips 162.159.138.218 104.21.85.140 --ng 10 --ntrace 4
./04_risk.py --ips 162.159.138.218 104.21.85.140 --rounds 1
```

候选 IP 扩展（把新 IP 加进池子，不依赖订阅）：

```bash
./01_pool.py --extra /path/to/ips.txt   # 每行「IP」或「IP:443#标签」，自动去重
# 想恢复旧的大候选池（67 个 IP）：
./01_pool.py --extra candidates/extra-ips.txt
```

## 体检当前节点

```bash
./07_check.py --dry        # 只看会发什么请求（零流量）
./07_check.py              # 交互确认后：轻量体检 live 节点 + CF 选中节点
./07_check.py --risk       # 再加 10 搜索 + 6 gemini 突发风控（需确认）
./07_check.py --speed      # 再加一次下载测速
./07_check.py --yes        # 跳过确认（明确允许时）
./07_check.py --no-cf      # 只测 live 节点； --cf-only 只测 CF 选中节点
```

判定：`挂了 ❌`（出口 DEAD / google 204 失败）｜`劣化 ⚠️`（突发风控 > 0 或延迟 > 4s 或速度 < 0.3MB/s）｜`健康 ✅`。

## 数据格式

`work/measurements.json`（沿用旧字段）：
```json
{"ip":"162.159.138.218","exitcc":"GB","exitcnt":"12/12","hk":0,"hkn":20,
 "hkrate":0.0,"ci":"[911-2072]","dead":0,"ng":20,"speed":0.23,"g":"A"}
```
`ci` = 出口探测请求耗时区间（ms）；`speed` = MB/s。

分级规则（`03_measure.grade`）：
- `D` 出口 HK
- `A` 送中率 0% 且 dead=0
- `B` 送中率 ≤ 25% 且 dead ≤ 1
- `C` 其余

`work/risk_final.json`：`[[ip, "总RISK/44", "搜索RISK/20", 百分比], ...]`

`work/ADD.txt`：`{ip}:443#风控{pct}%-{出口国}-{速度}M`，按 风控% ↑ / 速度 ↓ 排序，末行 `备用-直连域名`。
`work/ADD-12.txt`：同上但只有风控 0% 的（无末行备用）。`work/screen.json`：快筛结果 `{ip:{status,cc,ms,g204}}`。

## 已知坑

- `speed.cloudflare.com` 走 CF worker 会被拒（不是节点坏），所以测速用 `cachefly.cachefly.net` / `proof.ovh.net`；测速只认 HTTP 200。
- CF 节点有的**裸 TLS 直连探测会超时**，但 mihomo 完整握手（含 ECH / client-fingerprint）能通 —— 别用裸 `curl --resolve` 判死活。
- CF worker 线路带宽本来就低（约 0.3~1 MB/s），和直连订阅线路（2~3 MB/s）不可比；「不好用」多半是带宽而不是 IP 挂了。
- `04_risk.py` 每 IP 每轮 22 个请求（2 轮=44）。全量 21 个 IP ≈ 900 个 google 请求，**跑之前先和用户确认**。

## 分层心跳监控平台（路线 A，2026-12-29 新增）

完整设计、源码借鉴、踩坑记录与 `systemd --user` 后台常驻/自动更新方案见 **`DESIGN.md`**。
Unit 文件在 `systemd/`（`cf-monitor.service`、`cf-publish.{service,timer}`、`cf-seed.{service,timer}`）。

完全匿名（**零 Google 账号、零 Cookie Jar**，避免触发主账号风控），融合了
`sinspired/CloudflareBestIP` 与 `beck-8/subs-check` 的匿名探测逻辑，并加上
**`JP > SG > US` 优先级 + 冷/温/热/冷却分层心跳 + 晚高峰权重 + `colo` 漂移 + 人工反馈闭环**。

| 文件 | 作用 |
|---|---|
| `probes.py` | 100% 匿名探测：`gstatic 204`、`cf trace`（含 `colo`）、`policies.google.com/terms`（Google 官方国家）、`gemini.google.com`（`/sorry/` 解耦 + 双正则 + `edHLke`/`XgpeRd` flag）、`youtube.com/premium?hl=en`（送中+5 正则）、`x.com` 真实首页、多源非 CF 出口 IP、`scamalytics.com` 欺诈分 |
| `monitor_db.py` | SQLite 时序库 `work/monitor.db`：EWMA 衰减可用率、晚高峰（19:30–23:30 CST）可用率、`colo` 漂移、双指标评分（`JP > SG > US`）、分层状态机（冷/温/热/冷却 + 迟滞）、`releases` 发布快照 |
| `seed_pool.py` | 从当前订阅 + `candidates/extra-ips.txt` + `free-nodes/bestcf`（JP/SG/US/entryip/cfyes/wetest/CIDR 分散抽样）扩充冷池 |
| `monitor.py` | 分层心跳调度器：`status`（看板）、`scan --quick`（快速首轮海选→L1→L2）、`daemon`（低烈度常驻监控，L2 严禁并发） |
| `mark.py` | 人工反馈闭环：`bad <ip> --reason gemini|antigravity|dead`、`good`、`pin`、`clear`、`list` |
| `publish.py` | 按 `JP > SG > US` + 跨 `/24` 多样性挑选 `WEB` / `AI` 双池（重叠标 `ALL-`），默认 dry-run，`--push` 调 `08_panel.py` 写面板并记录快照支持 `--rollback` |

快速使用：

```bash
./seed_pool.py --cidr-sample 60     # 1. 扩充冷池到 work/monitor.db（约 260+ IP）
./monitor.py scan --quick           # 2. 快速首轮 L0 -> 二次确认 -> L1(YT/X/colo) -> L2(Google/Gemini)
./monitor.py status                 # 3. 查看 Top 日常/AI 节点与失败原因
./publish.py                        # 4. 预览 ALL-/AI-/WEB- 双组列表
./publish.py --push                 # 5. 推送到 EdgeTunnel 面板并保存回滚快照

# 常驻低烈度轮询（不碰 7897，独立高位端口）
./monitor.py daemon --cycle 60

# 人工反馈（遇到真实风控立刻标黑）
./mark.py bad 1.2.3.4 --reason gemini --hours 48 --note "弹验证"
./mark.py pin 5.6.7.8 --note "JP 主力稳定"
./publish.py --rollback --push      # 一键回滚上一次发布
```

Clash Verge 建议在同一份订阅里加两条正则分组（避免主账号风控：**AI 组固定地区且不要高频切换**）：

- 日常 / YouTube / X 组（`url-test` / `fallback`）：`filter: "^(ALL|WEB)-"`
- AI / Gemini / 反重力 组（`select` / 高阈值 `fallback`）：`filter: "^(ALL|AI)-"`

## Omarchy 顶栏插件（`omarchy-plugin/`）

仓库附带一个基于 Quickshell 的 [Omarchy](https://omarchy.org) 顶栏插件（展示 AI/WEB 合格数、池分布、24h 可用率趋势、失败 Top、IP 库搜索/筛选/人工标注与发布快照历史）。

### 安装

```bash
mkdir -p ~/.config/omarchy/plugins
cp -r omarchy-plugin ~/.config/omarchy/plugins/io.github.flyyyyy2016.cf-monitor
# 如项目不在 ~/cf-monitor，可配置环境变量 CF_MONITOR_DIR=/path/to/cf-monitor
omarchy plugin validate ~/.config/omarchy/plugins/io.github.flyyyyy2016.cf-monitor
omarchy bar put io.github.flyyyyy2016.cf-monitor --section right --before omarchy.network
```

### 卸载

```bash
omarchy plugin remove io.github.flyyyyy2016.cf-monitor
```

## 开源致谢与免责声明

- **核心定位**：本项目是一个本地化的 Cloudflare Anycast 入口 IP 匿名分层监控、评分与管理工具，**不依赖 Cloudflare API**，也不强制绑定任何管理面板（`08_panel.py` 仅作为可选的 EdgeTunnel 导出适配器；不启用时也可直接导出本地 `work/ADD*.txt`）。
- **外部依赖**：`python3`（标准库 + SQLite）、`mihomo` 内核、`curl`；Omarchy 插件可选依赖 `wl-copy`、`systemd`。
- **思路借鉴与致谢**：
  - [sinspired/CloudflareBestIP](https://github.com/sinspired/CloudflareBestIP)（匿名 Google/Gemini/X 探测思路）
  - [beck-8/subs-check](https://github.com/beck-8/subs-check)（YouTube/Gemini 检测正则与风控分思路）
  - [free-nodes/bestcf](https://github.com/free-nodes/bestcf)（冷池候选 IP 种子源）
- **免责声明**：本项目不包含任何代理节点、订阅或密钥，仅供自托管网络质量测速、延迟优化与学习研究使用。请遵守当地法律法规及目标服务条款。
- **License**：[MIT](LICENSE)
