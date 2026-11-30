#!/bin/bash
# Boots the Worker in local workerd (no Cloudflare traffic) and checks /health answers.
cd "$(dirname "$0")/.."
# The alert routing contract against the live index.json first: a renamed field must block the push or deploy.
npx vitest run test/contract.test.ts > "${TMPDIR:-/tmp}/copybook-contract.log" 2>&1 || { tail -20 "${TMPDIR:-/tmp}/copybook-contract.log"; echo "contract: FAILED"; exit 1; }
echo "contract: ok"
WRANGLER_SEND_METRICS=false setsid timeout 90 npx wrangler dev --port 8799 --ip 127.0.0.1 > "${TMPDIR:-/tmp}/copybook-boot.log" 2>&1 &
PID=$!
for i in $(seq 1 60); do
  code=$(curl -s -o /dev/null -w "%{http_code}" http://127.0.0.1:8799/health 2>/dev/null)
  [ "$code" != "000" ] && break; sleep 1
done
# A boot time stamped while the script loaded reads 1970 (workerd's clock is 0 then): /status/ loses gene's restarts.
sleep 1; up=$(curl -s http://127.0.0.1:8799/health 2>/dev/null | grep -o '"api_up_since":"[^"]*"')
kill -- -$PID 2>/dev/null; sleep 1
grep -iE "Uncaught|Incorrect type|error" "${TMPDIR:-/tmp}/copybook-boot.log" | head -3
echo "boot: /health $code"
case "$up" in *1970-*) echo "boot: api_up_since reads 1970 (a boot time taken at module load)"; exit 1;; esac
[ "$code" != "000" ] && ! grep -q "Uncaught" "${TMPDIR:-/tmp}/copybook-boot.log"
