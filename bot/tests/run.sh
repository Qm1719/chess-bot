#!/usr/bin/env bash
# All bot tests, side by side (about a minute). They use a fake server, never lichess.org.
cd "$(dirname "$0")/../.." || exit 1
log="$(mktemp -d)"
trap 'rm -rf "$log"' EXIT
names=(bot.tests.test_units)
while read -r t; do names+=("bot.tests.test_service.ServiceTest.$t"); done \
  < <(grep -oP '(?<=def )test_\w+' bot/tests/test_service.py)
pids=()
for n in "${names[@]}"; do timeout 170 python3 -m unittest "$n" > "$log/$n" 2>&1 & pids+=($!); done
bad=0
for i in "${!names[@]}"; do
  if wait "${pids[$i]}"; then echo "ok    ${names[$i]}"; else echo "FAIL  ${names[$i]}"; tail -40 "$log/${names[$i]}"; bad=1; fi
done
exit $bad
