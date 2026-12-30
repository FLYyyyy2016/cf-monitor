#!/usr/bin/env bash
# 一条龙：建池 -> 存活快筛 -> 采集 -> 风控 -> 生成 ADD.txt / ADD-12.txt
# 全程只读 Clash Verge + 起临时 mihomo 实例；不改任何配置（改配置要显式跑 06_apply.py --write）。
#
# 可调环境变量：
#   POOL_ARGS   : 传给 01_pool.py 的参数，默认 "--extra candidates/extra-ips.txt"（67 个候选大池）
#   SCREEN_CONC : 02 快筛并发，默认 8
#   RISK_ROUNDS : 04 风控轮数，默认 2（每轮 22 请求；只对 03 的 A/B 级跑）
#   ZERO_ONLY=0 : 设 1 则 ADD.txt 也只留风控 0% 的
set -euo pipefail
cd "$(dirname "$0")"

POOL_ARGS="${POOL_ARGS---extra candidates/extra-ips.txt}"
SCREEN_CONC="${SCREEN_CONC:-8}"
RISK_ROUNDS="${RISK_ROUNDS:-2}"
ZERO_ONLY="${ZERO_ONLY:-0}"

echo "===== 01 建立候选池 ====="
./01_pool.py $POOL_ARGS
echo
echo "===== 02 存活快筛（trace + 3 次新连接 google204，成功 >=2/3 才算活，约 1~2 分钟） ====="
./02_screen.py --conc "$SCREEN_CONC"
echo
echo "===== 03 采集测量（出口/送中/可用率 5 采样/速度 2 轮/分级，只测活着的） ====="
./03_measure.py --in work/pool-alive.json
echo
echo "===== 04 突发风控（只测 03 的 A/B 级，默认 2 轮 = 44 请求/IP） ====="
./04_risk.py --in work/pool-alive.json --rounds "$RISK_ROUNDS" --only-grades A,B
echo
echo "===== 05 生成 ADD.txt + ADD-12.txt（风控 0%% 的一小份） ====="
if [ "$ZERO_ONLY" = "1" ]; then
  ./05_add.py --zero-only
else
  ./05_add.py
fi
./05_add.py --zero-only --out work/ADD-12.txt
echo

PANEL_ENV="${PANEL_ENV:-$HOME/.config/cf-monitor/edgetunnel.env}"
PANEL_UPDATE="${PANEL_UPDATE:-auto}"   # auto=有凭据就写 / 1=强制写 / 0=跳过
if [ "$PANEL_UPDATE" = "0" ]; then
  echo "===== 08 写回面板：已禁用（PANEL_UPDATE=0） ====="
elif [ -f "$PANEL_ENV" ] || [ "$PANEL_UPDATE" = "1" ]; then
  echo "===== 08 写回面板优选 IP（/admin/ADD.txt） ====="
  ./08_panel.py --add work/ADD-12.txt
else
  echo "===== 08 写回面板：跳过（无 $PANEL_ENV，PANEL_UPDATE=1 可强制） ====="
fi
echo
echo "完成后：面板优选 IP 已由 08_panel.py 写好（订阅 180s 自动更新）；"
echo "想在 Clash Verge 立刻生效，点一下该订阅卡片重载即可。"
echo "注意：本订阅 allow_auto_update=true / update_interval=180，本地 profile 写回"
echo "（06_apply.py --write）最多 3 分钟就会被订阅刷新覆盖。"
echo "日常体检：./07_check.py"
