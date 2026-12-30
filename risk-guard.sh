#!/bin/bash
# goofish-risk-guard v5 — 闲鱼监控守卫（多任务版）
# 只对真风控信号暂停：RGV587 / FAIL_SYS_USER_VALIDATE / baxia-dialog / 登录失效 / 未正常结束。
# 「搜索结果为空」不算风控（关键词没搜到或筛选太严），只统计不暂停。
# 每个任务一份日志 logs/<任务名>_<id>.log，以“已加入执行队列”计数；只评估基线之后的新运行。
# 暂停后 24 小时自动恢复；登录失效时在登录态文件更新后即恢复。
# 仅供离线测试使用的覆盖项(生产环境不设置): GUARD_LOGDIR GUARD_STATE GUARD_DRY GUARD_TASK_ENABLED GUARD_RUNNING
set -u
BASE=/home/cecil/dockerApp/ai-goofish-hot-arbitrage
CONTAINER=ai-goofish-hot-arbitrage-app
COOLDOWN_SEC=$((24*3600))
DRY=${GUARD_DRY:-0}
LOGDIR=${GUARD_LOGDIR:-$BASE/logs}
STATE=${GUARD_STATE:-$BASE/risk-guard.state}
DB=/app/data/app.sqlite3

feishu() {
    if [ "$DRY" = "1" ]; then echo "[dry] 飞书: $1"; return; fi
    local url payload
    url=$(grep "^WEBHOOK_URL=" "$BASE/.env" | cut -d= -f2- | tr -d '"' | sed 's/ #.*//')
    [ -z "$url" ] && return
    payload=$(python3 -c 'import json,sys; print(json.dumps({"msg_type":"text","content":{"text":sys.argv[1]}}, ensure_ascii=False))' "$1")
    curl -s -m 10 -X POST -H "Content-Type: application/json" -d "$payload" "$url" >/dev/null
}

db() {  # $1 = python 片段（用 c=sqlite3.connect(DB)）
    docker exec "$CONTAINER" python -c "import sqlite3;c=sqlite3.connect('$DB');$1"
}

set_all_tasks() {  # $1 = 0/1
    if [ "$DRY" = "1" ]; then echo "[dry] 全部任务 enabled=$1"; return; fi
    db "c.execute('UPDATE tasks SET enabled=$1');c.commit()" >/dev/null
}

restart_app() {
    if [ "$DRY" = "1" ]; then echo "[dry] 重启容器"; return; fi
    docker restart "$CONTAINER" >/dev/null
}

is_running() {
    # 返回正在运行的爬虫(spider_v2.py)进程数。
    # 这台机器上 `docker top` 看不到任何进程(输出为空)，必须扫容器内 /proc。
    if [ "$DRY" = "1" ]; then echo "${GUARD_RUNNING:-0}"; return; fi
    n=$(docker exec "$CONTAINER" python -c '
import os
n = 0
for pid in os.listdir("/proc"):
    if not pid.isdigit():
        continue
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            c = f.read().replace(b"\0", b" ").decode("utf-8", "ignore")
    except OSError:
        continue
    if pid == str(os.getpid()):
        continue  # 跳过扫描进程自身（它的 cmdline 里含关键字）
    if "spider_v2.py" in c:
        n += 1
print(n)
' 2>/dev/null)
    n=$(echo "$n" | tr -dc "0-9")
    echo "${n:-0}"
}

save_state() {
    {
        echo "consec=$consec"
        echo "disabled_at=$disabled_at"
        echo "guard_disabled=$guard_disabled"
        echo "kind=$kind"
        echo "announce_ok=$announce_ok"
        echo "empty_streak=$empty_streak"
        if [ "${#BASELINE[@]}" -gt 0 ]; then
            for f in "${!BASELINE[@]}"; do
                [ -n "${BASELINE[$f]:-}" ] && echo "BASELINE_LINE $f ${BASELINE[$f]}"
            done
        fi
    } > "$STATE"
}

# 载入状态
now=$(date +%s)
consec=0; disabled_at=0; guard_disabled=0; kind=""; announce_ok=0; empty_streak=0
declare -A BASELINE=()
if [ -f "$STATE" ]; then
    while IFS= read -r line; do
        if [[ "$line" == "BASELINE_LINE "* ]]; then
            # 从最后一个空格切分，兼容包含空格的日志路径及既有 state 文件格式
            rest="${line#BASELINE_LINE }"
            n="${rest##* }"
            p="${rest% *}"
            if [ -n "$p" ] && [[ "$n" =~ ^[0-9]+$ ]]; then
                BASELINE["$p"]=$n
            fi
        fi
    done < "$STATE"
    # 重新读入数值变量（上面的 export 对已定义变量不生效，这里显式赋值）
    eval "$(grep -E '^(consec|disabled_at|guard_disabled|announce_ok|empty_streak)=' "$STATE" || true)"
    eval "$(grep -E '^kind=' "$STATE" || true)"
fi
[ -n "${empty_streak:-}" ] || empty_streak=0

if [ "$DRY" = "1" ]; then
    task_enabled=${GUARD_TASK_ENABLED:-1}
else
    task_enabled=$(db "print(c.execute('SELECT count(*) FROM tasks WHERE enabled=1').fetchone()[0])" 2>/dev/null)
fi
[ -z "$task_enabled" ] && { echo "读取任务状态失败,退出"; exit 1; }
running=$(is_running)

# ---- 统计所有任务日志的运行次数（nullglob + 数组安全处理空格与空目录）----
shopt -s nullglob
LOG_FILES=()
for f in "$LOGDIR"/*_*.log; do
    [[ "$f" == *"/ai/"* || "$f" == *"task-failure"* ]] && continue
    LOG_FILES+=("$f")
done
shopt -u nullglob

total=0
declare -A STARTS=()
if [ "${#LOG_FILES[@]}" -gt 0 ]; then
    for f in "${LOG_FILES[@]}"; do
        n=$(grep -c "已加入执行队列" "$f" 2>/dev/null || true)
        n=${n:-0}
        STARTS["$f"]=$n
        total=$((total + n))
    done
fi

if [ "$total" -gt 0 ] && [ "${#BASELINE[@]}" -eq 0 ] && [ "${#STARTS[@]}" -gt 0 ]; then
    # 首次运行（或旧版状态文件）：把当前计数当基线，不评估历史
    for f in "${!STARTS[@]}"; do BASELINE["$f"]=${STARTS["$f"]}; done
    echo "初始化基线: $total 次历史运行"
fi

# ---- 1) 暂停中：冷却期满 / 登录态更新 → 恢复 ----
if [ "$task_enabled" = "0" ] && [ "$guard_disabled" = "1" ]; then
    resume=0; why=""
    if [ "$disabled_at" -gt 0 ] && [ $((now - disabled_at)) -ge "$COOLDOWN_SEC" ]; then
        resume=1; why="冷却期满"
    elif [ "$kind" = "login" ]; then
        newest=$(ls -t "$BASE"/state/*.json 2>/dev/null | head -1)
        if [ -n "$newest" ] && [ "$(stat -c %Y "$newest")" -gt "$disabled_at" ]; then
            resume=1; why="登录态已更新"
        fi
    fi
    if [ "$resume" = "1" ]; then
        set_all_tasks 1
        restart_app
        task_enabled=1; guard_disabled=0; consec=0; disabled_at=0; kind=""; announce_ok=1
        if [ "${#STARTS[@]}" -gt 0 ]; then
            for f in "${!STARTS[@]}"; do BASELINE["$f"]=${STARTS["$f"]}; done
        fi
        echo "✅ 已恢复任务($why)"
        feishu "✅ 闲鱼监控已恢复($why),将在今天 10:00 到 14:00 之间的随机时刻进行下一轮搜索。"
    fi
fi

# ---- 2) 评估基线之后的新运行（逐任务日志）----
new_runs=0; worst=""; worst_detail=""; empty_hits=0; ok_hits=0
if [ "${#LOG_FILES[@]}" -gt 0 ]; then
    for f in "${LOG_FILES[@]}"; do
        cur=${STARTS["$f"]:-0}; base=${BASELINE["$f"]:-0}
        [ "$cur" -lt "$base" ] && base=$cur     # 日志被轮转/重置
        if [ "$cur" -le "$base" ]; then BASELINE["$f"]=$cur; continue; fi
        new_runs=$((new_runs + cur - base))
        name=$(basename "$f" .log)
        start_ln=$(grep -n "已加入执行队列" "$f" | tail -1 | cut -d: -f1)
        if [ -z "$start_ln" ]; then BASELINE["$f"]=$cur; continue; fi
        block=$(tail -n +"$start_ln" "$f")
        detail=$(echo "$block" | grep -E "检测到|本次尝试失败|因异常而终止" | tail -1 | cut -c1-110 | tr -d '"\\')

        if ! echo "$block" | grep -qE "正常结束，本次运行共处理了|因异常而终止"; then
            if [ "$running" -gt 0 ]; then echo "[$name] 运行进行中,稍后再评估"; new_runs=$((new_runs - 1)); continue; fi
            v="abnormal"
        elif echo "$block" | grep -q "已暂停重试"; then
            v="neutral"
        elif echo "$block" | grep -qE "检测到登录失效|Login required"; then
            v="login"
        elif echo "$block" | grep -qE "检测到风控或验证触发|反爬虫验证|RGV587|FAIL_SYS_USER_VALIDATE|baxia-dialog|被挤爆"; then
            v="risk"
        elif echo "$block" | grep -qE "ProcessSingleton|SingletonLock"; then
            v="local_lock"
        elif echo "$block" | grep -qE "本次尝试失败|因异常而终止"; then
            v="abnormal"
        elif echo "$block" | grep -q "未找到商品列表"; then
            v="empty"
        else
            v="ok"
        fi
        BASELINE["$f"]=$cur
        case "$v" in
            risk|login|abnormal)
                # 严重程度：risk > login > abnormal，取最严重的一个
                case "$worst" in
                    "") worst=$v; worst_detail="[$name] ${detail:-无}" ;;
                    risk) ;;
                    login) [ "$v" = "risk" ] && { worst=$v; worst_detail="[$name] ${detail:-无}"; } ;;
                    abnormal) [ "$v" != "abnormal" ] && { worst=$v; worst_detail="[$name] ${detail:-无}"; } ;;
                esac ;;
            local_lock) echo "[$name] 本地浏览器Profile锁冲突(不算风控)" ;;
            empty) empty_hits=$((empty_hits + 1)); echo "[$name] 搜索结果为空(不算风控)" ;;
            ok) ok_hits=$((ok_hits + 1)); echo "[$name] 本轮正常" ;;
        esac
    done
fi

if [ "$new_runs" -gt 0 ] && [ -z "$worst" ]; then
    if [ "$empty_hits" -gt 0 ] && [ "$ok_hits" -eq 0 ]; then
        empty_streak=$((empty_streak + 1))
        if [ "$empty_streak" -eq 3 ]; then
            feishu "ℹ️ 闲鱼监控连续 3 轮所有任务都搜索为空：多半是关键词没搜到或筛选太严，不是风控。可以到 WebUI 调整关键词/价格看看。"
        fi
    else
        empty_streak=0
    fi
    if [ "$ok_hits" -gt 0 ] && [ "$announce_ok" = "1" ]; then
        announce_ok=0
        feishu "✅ 闲鱼监控恢复后的第一轮搜索正常完成。"
    fi
fi

case "$worst" in
    risk)
        consec=$((consec + 1)); set_all_tasks 0; restart_app
        disabled_at=$now; guard_disabled=1; kind="risk"
        echo "⛔ 检测到真风控信号,已全部暂停"
        feishu "⛔ 闲鱼监控检测到真风控信号(被要求人机验证/接口被拦),已立即暂停全部任务,24 小时后自动再试。期间请勿手动触发。日志: ${worst_detail}" ;;
    login)
        consec=$((consec + 1)); set_all_tasks 0; restart_app
        disabled_at=$now; guard_disabled=1; kind="login"
        echo "⚠️ 登录已失效,已全部暂停"
        feishu "⚠️ 闲鱼监控检测到登录已失效,已暂停。请用浏览器扩展重新导出登录态并在 WebUI 导入,导入后会自动恢复。日志: ${worst_detail}" ;;
    abnormal)
        consec=$((consec + 1)); set_all_tasks 0; restart_app
        disabled_at=$now; guard_disabled=1; kind="abnormal"
        echo "⚠️ 运行异常结束,已全部暂停"
        feishu "⚠️ 闲鱼监控运行异常结束,已暂停,24 小时后自动再试(可能是网络问题)。日志: ${worst_detail}" ;;
esac

save_state
echo "状态: enabled任务数=$task_enabled 新运行=$new_runs 正常=$ok_hits 空=$empty_hits consec=$consec guard_disabled=$guard_disabled kind=$kind"
