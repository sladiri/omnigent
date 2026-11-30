#!/bin/bash
# Experiment D groundwork: the installed br's ready, dependency, claim and close semantics, in a throwaway tracker.
# Usage: bash beads_semantics.sh   (prints one "CHECK name: result" line per observation)
set -uo pipefail
dir=$(mktemp -d) && trap 'rm -rf -- "$dir"' EXIT
cd "$dir" && git init -q
br() { command br --db "$dir/.beads/beads.db" --json "$@"; }
id() { python3 -c 'import json,sys; d=json.load(sys.stdin); d=d[0] if isinstance(d,list) else d; print(d.get("id") or d["issue"]["id"])'; }
ids() { python3 -c 'import json,sys; d=json.load(sys.stdin); d=d if isinstance(d,list) else d.get("issues", d.get("data", [])); print(" ".join(sorted(i["id"] for i in d)))'; }
check() { echo "CHECK $1: $2"; }

command br init --prefix orx --db "$dir/.beads/beads.db" >/dev/null 2>&1 || command br init --prefix orx >/dev/null
check version "$(command br --version)"
epic=$(br create "run goal" -t epic -l orch,orch-run:r1 | id)
a=$(br create "task A" -t task -l orch,orch-run:r1 --parent "$epic" | id)
b=$(br create "task B" -t task -l orch,orch-run:r1 --parent "$epic" | id)
c=$(br create "task C (needs A and B)" -t task -l orch,orch-run:r1 --parent "$epic" | id)
u=$(br create "unrelated" -t task | id)
br dep add "$c" "$a" >/dev/null; br dep add "$c" "$b" >/dev/null
check ids "epic=$epic a=$a b=$b c=$c unrelated=$u"
check "create json keys" "$(br show "$a" | python3 -c 'import json,sys; d=json.load(sys.stdin); d=d[0] if isinstance(d,list) else d; print(sorted(d)[:25])')"
check "ready (all)" "$(br ready | ids)"
check "ready --label orch-run:r1" "$(br ready --label orch-run:r1 | ids)"
check "ready --epic" "$(br ready --epic "$epic" 2>&1 | ids 2>/dev/null || echo unsupported)"

br update "$a" --claim --actor worker-1 >/dev/null; check "claim A by worker-1" "exit=$? assignee=$(br show "$a" | python3 -c 'import json,sys; d=json.load(sys.stdin); d=d[0] if isinstance(d,list) else d; print(d.get("assignee"), d.get("status"))')"
out=$(br update "$a" --claim --actor worker-2 2>&1); rc=$?
check "second claim of A by worker-2" "exit=$rc assignee=$(br show "$a" | python3 -c 'import json,sys; d=json.load(sys.stdin); d=d[0] if isinstance(d,list) else d; print(d.get("assignee"), d.get("status"))') msg=${out:0:160}"
check "ready after claim" "$(br ready --label orch-run:r1 | ids)"
out=$(br close "$c" 2>&1); check "close C while blocked" "exit=$? ${out:0:160}"
br update "$c" --status open >/dev/null 2>&1
br close "$a" >/dev/null; check "ready after close A" "$(br ready --label orch-run:r1 | ids)"
br close "$b" >/dev/null; check "ready after close B" "$(br ready --label orch-run:r1 | ids)"
out=$(br dep add "$a" "$c" 2>&1); check "cycle A->C" "exit=$? ${out:0:160}"
out=$(br comments add "$c" --message "handoff: ref://artifact/1" 2>&1); check "comment" "exit=$? ${out:0:120}"
out=$(br update "" --status closed 2>&1); check "update with empty id" "exit=$? ${out:0:160}"
check "unrelated untouched" "$(br show "$u" | python3 -c 'import json,sys; d=json.load(sys.stdin); d=d[0] if isinstance(d,list) else d; print(d.get("status"), d.get("assignee"))')"
