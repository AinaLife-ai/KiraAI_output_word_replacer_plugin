#!/bin/sh
# 全版本矩阵：插件自检 × 每个框架版本。任何 [SKIP] 都不算绿。
set -u
PLUGIN="${PLUGIN:-/var/minis/workspace/replacer}"
FAILED=""
TOTAL=0

for ver in "$@"; do
    ROOT="/var/minis/shared/$ver"
    if [ ! -f "$ROOT/core/__init__.py" ]; then
        echo "  [SKIP] $ver 缺少 core/"
        FAILED="$FAILED $ver(skip)"
        continue
    fi
    printf '%-22s' "$ver"
    ok=1
    summary=""
    for f in "$PLUGIN"/tests/test_replacer.py "$PLUGIN"/tests/test_exempt.py \
             "$PLUGIN"/tests/test_manage.py "$PLUGIN"/tests/test_lifecycle.py \
             "$PLUGIN"/tests/test_reload_sim.py "$PLUGIN"/tests/test_real_core.py \
             "$PLUGIN"/tests/fuzz_exempt.py "$PLUGIN"/tests/test_market_compat.py \
             "$PLUGIN"/tests/test_e2e_send.py \
             "$PLUGIN"/tests/test_acc_integration.py; do
        name=$(basename "$f" .py)
        out=$(cd "$PLUGIN" && PYTHONPATH="$ROOT:." timeout 300 python3 "$f" 2>&1)
        rc=$?
        line=$(printf '%s\n' "$out" | grep "总计" | tail -1)
        if [ -z "$line" ]; then
            # 没有「总计」行的脚本（模糊测试）只看返回码 + 自己的终局行
            line=$(printf '%s\n' "$out" | grep -E "^fuzz:" | tail -1)
            [ $rc -ne 0 ] && line="$line(rc=$rc)"
        fi
        if [ $rc -ne 0 ] || [ -z "$line" ] || printf "%s" "$line" | grep -qv "失败 0\|崩溃 0"; then
            ok=0
            echo ""
            echo "    ✗ $name (rc=$rc)"
            printf '%s\n' "$out" | tail -12
        fi
        summary="$summary $(printf '%s' "$line" | sed -n 's/.*通过 \([0-9]*\)，失败.*/\1/p')"
    done
    TOTAL=$((TOTAL + 1))
    if [ $ok -eq 1 ]; then
        echo "OK   断言:$summary"
    else
        echo "  FAIL"
        FAILED="$FAILED $ver"
    fi
done

echo
if [ -n "$FAILED" ]; then
    echo "失败版本:$FAILED"
    exit 1
fi
echo "全部 $TOTAL 个版本通过"
