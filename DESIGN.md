# CF 优选 IP 分层心跳监控与自动更新平台（DESIGN）

本文档记录路线 A 的完整设计决策、源码借鉴、实测踩坑以及**后台持续监控与安全自动更新方案**。

---

## 1. 目标与安全红线

- **目标**：在大备选池（260+ IP，跨 190+ `/24` 网段）中，用**低烈度长周期匿名轮询**选出两类节点（可重叠，各 5–10 个）：
  - `WEB`（日常网页 / YouTube / X）
  - `AI`（Gemini / 反重力）
  - 地区优先级：**`JP > SG > US`**（延迟更低 + Google 账号归属 JP）
- **绝对红线（保护主账号风控）**：
  - 自动化轮询阶段 **100% 匿名**：无登录态、无 Cookie Jar、无 OAuth Token。
  - **禁止**把主账号或主账号 Cookie 放进探针去遍历几十个 IP（短时间跨国/跨机房登录是典型的盗号/滥用风控特征）。
  - AI 策略组在 Clash Verge 里用 `select` 或高阈值 `fallback`，**固定地区、低频切换**；不要用 `load-balance` 或高频 `url-test`。
  - 真实使用中遇到风控用 `./mark.py bad <ip> --reason gemini|antigravity` 回标（最准且零额外风险）。

---

## 2. 源码借鉴（已实际读码）

| 开源项目 | 实际借鉴并移植到 `probes.py` 的策略 |
|---|---|
| `sinspired/CloudflareBestIP` | `policies.google.com/terms`（无 Cookie Jar 查 Google 官方认定国家）；`gemini.google.com` 将 `/sorry/` 人机验证与地区封锁解耦 + 功能 flag（`edHLke`/`XgpeRd`）；`x.com` 真实首页检测（不轻信 `/cdn-cgi/trace`）；多源非 CF 出口 IP 轮询降级 |
| `beck-8/subs-check` | `gemini.google.com` 兼容正则；`youtube.com/premium?hl=en` 送中（`www.google.cn`）+ 5 条降级正则；`scamalytics.com` 匿名 IP 欺诈分；乱序派发防并发投毒 |
| `free-nodes/bestcf` | 冷池种子源（`gslege/{JP,SG,US}.txt`、`entryip/50.txt`、`cfyes/ipv4.txt`、`wetest/ipv4.txt`、`CIDR/low-blocking.txt`、`CIDR/low-latency.txt`） |

> 备注：实查 `sinspired/CloudflareBestIP` 仓库源码中并无 `ewma`，EWMA 时间衰减可用率是在 `monitor_db.py` 中自研实现的。

---

## 3. 架构与分层心跳

```text
seed_pool.py (bestcf + extra-ips + 当前订阅 -> 266 IP / 198 /24)
        │
        ▼
monitor.py daemon (systemd --user 常驻, 独立临时 mihomo 23500+ 端口, 不碰 7897)
  - 模板强制与真实订阅一致（含 ech-opts + DoH DNS + client-fingerprint）
  - 冷池(cold)     : 每 45 min 抽测 15 个 L0 (gstatic 204, 5s)
  - 温池(warm)     : L0 每 12 min / L1 每 30 min / L2 每 2 h
  - 热池(active)   : L0 每 5 min  / L1 每 15 min / L2 每 90 min (串行单发, 严禁并发)
  - 冷却(cooldown) : 连续失败进入, 3-6h 后自动回 cold 复检
        │
        ▼
work/monitor.db (SQLite WAL)
  - ips      : 状态机、最新探测画像、人工标签(pinned/good/bad_*)
  - samples  : 14 天时序样本 (含 is_peak: 19:30-23:30 CST 晚高峰标记)
  - releases : 每次写面板的快照与 prev_content，支持一键回滚
        │
   ┌────┴─────────────┐
   ▼                  ▼
mark.py            publish.py --auto --push (cf-publish.timer 每 2h 触发一次检查)
(人工反馈闭环)       ├─ 冷启动保护 / 最低 AI & WEB 数量
                    ├─ 6h 常规防抖（线上健康数 <4 时紧急绕过）
                    ├─ IP 集合无变化跳过不写
                    ├─ 跨 /24 多样性约束（每段默认最多 2 个）
                    └─ 调用 08_panel.py 写 EdgeTunnel /admin/ADD.txt + 存回滚快照
```

### 双指标评分（`monitor_db.py`）
- **地区权重（已放开限制）**：所有非封禁区都能上榜，仅保留温和偏好 `JP(1.00) > SG(0.95) > TW/KR(0.92) > US(0.90) > 其它非封禁区(0.80–0.85)`；`CN/HK/MO/RU/...` 仍严格归零剔除。`publish.py` 按综合分 + 跨 `/24` 多样性直接挑选，不再按国家硬分层。
- **日常分 `web_score`**：`0.35*24h衰减可用率 + 0.22*晚高峰可用率 + 0.15*延迟 + 0.13*(YT+X) + 0.10*地区 + 0.05*带宽`
- **AI 分 `ai_score`**：`0.30*Gemini状态(bot_detected解耦不判死) + 0.20*Google官方地区 + 0.20*可用率 + 0.18*地区 + 0.07*colo稳定度 + 0.05*IP欺诈分`；若 `gemini=blocked`（无 normal）或 `youtube=cn_redirect/blocked_region` 或人工标 `bad_gemini/bad_antigravity`，直接归零且排除出 `ai_ok`。

---

## 4. 2026-12-29 实测踩坑记录

1. **ECH/DNS 必须与真实订阅一致**：老版探测关闭 DNS 且不带 `ech-opts`，把真实配置下 4/4 `unadvertised ALPN` 失败的 `141.101.90.121`(ES) / `141.101.90.107`(NL) 误判为好节点。
2. **单次测速不可信**：`104.21.85.140` 曾单次通过排第 2，多次采样发现新连接大量 `i/o timeout`。
3. **CF `colo=SIN`（新加坡）出口全送中**：本轮实测 4 个 SIN 节点出口全为 WARP IPv6（`2a09:bac5:...`），Google 判定为 `HK/CN`，Gemini 全 `blocked/HK|CN`，YouTube 出现 `cn_redirect/CN`；反观 US（`SEA`/`SJC`/`LAX`）出干净 IPv4（如 `104.28.167.8`），四项全通。
4. **`free-nodes/bestcf` 的 `gslege/JP.txt` & `SG.txt` 全挂**：39/39 在真实 EdgeTunnel+ECH 配置下返回 `HTTP 502`（`108.162.198.x` / `162.159.0.x` / `108.162.192.x` / `172.64.32.x`）；`yutian`/`tiancheng3` 里的 JP IP 是 **ProxyIP 反代机**（AWS/GCP/Vultr），不是 CF Anycast 入口 IP。
5. **YouTube 正文 >512KB**：初版 `max_bytes=512KB` 导致漏匹配正向关键字，`unknown` 偏高；已扩至 `2MB` 并修正封禁地区仍返回 `ok_noregion` 的漏洞。
6. **Clash Verge `update_interval: 180` 单位是分钟（3 小时）**：面板改完订阅源立刻生效，但本地客户端要立刻换需手动点一下订阅卡片更新。

---

## 5. 后台持续监控与自动更新（`systemd --user`）

仓库 `systemd/` 目录已备好 3 组 unit（复用本机现有的 `systemd --user`）：

| Unit | 作用 | 默认频率 |
|---|---|---|
| `cf-monitor.service` | 常驻低烈度跑 `monitor.py daemon --cycle 60`（`MemoryMax=256M`, `Nice=10`, 崩溃 30s 自拉起） | 常驻 |
| `cf-publish.timer` / `.service` | 跑 `publish.py --auto --push --ai-n 10 --web-n 10 --max-per-24 2` | 每 2h 触发（内部 6h 防抖 + 紧急绕过） |
| `cf-seed.timer` / `.service` | 跑 `seed_pool.py --cidr-sample 40` 补充新冷池 IP | 每周日 04:30 |

### 启用 / 查看 / 停止

```bash
# 1. 复制模板到 ~/.config/systemd/user/ 并按实际目录修改路径，然后重载
mkdir -p ~/.config/systemd/user
cp systemd/cf-monitor.service.example ~/.config/systemd/user/cf-monitor.service
cp systemd/cf-publish.service.example ~/.config/systemd/user/cf-publish.service
cp systemd/cf-seed.service.example    ~/.config/systemd/user/cf-seed.service
cp systemd/cf-publish.timer systemd/cf-seed.timer ~/.config/systemd/user/
systemctl --user daemon-reload

# 2. 先只启监控攒数据（推荐观察 12-24h 再开自动发布）
systemctl --user enable --now cf-monitor.service cf-seed.timer

# 3. 确认样本稳定后，启用自动安全发布（会写 EdgeTunnel 面板，带回滚快照）
systemctl --user enable --now cf-publish.timer

# 4. （可选）机器重启或注销后仍保持后台运行
sudo loginctl enable-linger "$USER"

# 日常运维命令
systemctl --user status cf-monitor cf-publish.timer
journalctl --user -u cf-monitor -f
journalctl --user -u cf-publish --no-pager -n 40
./monitor.py status
./publish.py --history
./publish.py --rollback --push   # 一键回滚上一次面板发布
```

### 安全护栏（`publish.py --auto`）
1. **成熟样本门槛**：只选 `n_l0 >= 2` 的节点；AI < 5 或 WEB < 5 直接跳过不覆盖。
2. **6h 防抖**：距上次发布 < 6h 且上次名单健康数 ≥ 4 时跳过；若跌破 4 个（大面积失效）则打破冷却立即紧急发布。
3. **diff 去重**：新旧 IP 集合完全一致时不白写面板。
4. **快照回滚**：每次 `--push` 前由 `08_panel.py` 备份到 `work/panel-ADD.bak.*.txt` 并同步存进 `releases` 表。

---

### 2026-12-30 运行 21h 后的调优
1. **停用 `Scamalytics` 欺诈分查询**：154/154 个样本全为 `6/100`（CF 出口集中于 `104.28.*` 段），零区分度；`daemon` 现传 `with_risk=False`（保留出口 IP 记录）。
2. **`active` 低频补测下载速度**：每轮最多 1 个 `active` 节点（24h 刷新一次，`C.SPEED_URLS[0]`, 12s 超时），补齐 `WEB` 带宽排序数据。
3. **收紧 `active` 池**：`warm -> active` 晋升门槛从连续成功 4 次提到 6 次，且已知送中（`last_google_cc` 命中封禁表）或 `last_gemini_status == 'blocked'` 的节点平滑留在/降回 `warm`（`L1`/`L2` 优先轮询 `active`）；首次清理将 54 个节点从 `active` 降回 `warm`（`active`: 157 → 103）。

## 6. 后续演进：真正获得 JP 出口

因为从本机网络看 Cloudflare Anycast 默认不落 JP（`NRT`/`KIX`），且 `SIN` 当前全送中：
- **短期**：继续用本平台自动优选 `US` 干净段（`SEA`/`SJC`/`LAX`，`ALL-`/`AI-`/`WEB-` 分组），足够稳定过 Gemini/YouTube/X。
- **中期（推荐，想对齐 JP Pro 账号）**：验证 `free-nodes/bestcf` 的 `yutian`/`tiancheng3` 里的 JP ProxyIP，或直接利用 EdgeTunnel 原生支持的 **`反代/SOCKS5` 白名单**，只把 Google / Gemini / Antigravity 指向固定 JP 落地（日常/YouTube/X 继续白嫖 CF 优选）。
