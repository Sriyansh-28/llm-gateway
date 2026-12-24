#!/usr/bin/env bash
# Every check, with the slow tests split over three databases so they can run at the same time.
# Needs scripts/pg.py start, and the databases gateway2_test and gateway3_test.
cd "$(dirname "$0")/.." || exit 1
url="postgresql://postgres@127.0.0.1:55432"
opts="options=-csynchronous_commit%3Doff"
slow=(tests/test_reliability.py tests/test_budgets.py tests/test_proxy.py)
rest=(); for f in tests/test_*.py; do [[ " ${slow[*]} " == *" $f "* ]] || rest+=("$f"); done
pids=()
run() { "$@" </dev/null & pids+=($!); }
run ruff format --check .
run ruff check .
run mypy
TEST_DATABASE_URL="$url/gateway_test?$opts" run pytest -q --tb=short tests/test_reliability.py
TEST_DATABASE_URL="$url/gateway2_test?$opts" run pytest -q --tb=short tests/test_budgets.py
TEST_DATABASE_URL="$url/gateway3_test?$opts" run pytest -q --tb=short tests/test_proxy.py "${rest[@]}"
status=0; for pid in "${pids[@]}"; do wait "$pid" || status=1; done
[ $status = 0 ] && echo "ALL CHECKS PASSED" || echo "SOMETHING FAILED"
exit $status
