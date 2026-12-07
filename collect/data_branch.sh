#!/usr/bin/env bash
# usage: data_branch.sh checkout | push "<message>"
# Clones the public `data` branch into ./data (creates it as an orphan on first run) and pushes with rebase retries.
# Conflicts on generated files resolve to this run's copy, then the digest is rebuilt from all status files.
set -euo pipefail
REMOTE="https://x-access-token:${GITHUB_TOKEN}@github.com/${GITHUB_REPOSITORY}.git"
case "$1" in
  checkout)
    if git clone -q --depth 50 --branch data "$REMOTE" data 2>/dev/null; then echo "data branch cloned";
    else mkdir -p data && cd data && git init -q -b data && git remote add origin "$REMOTE" && echo "data branch new (orphan)"; fi ;;
  push)
    cd data
    git config user.name "a7-feeds-bot"; git config user.email "41898282+github-actions[bot]@users.noreply.github.com"
    git add -A
    if git diff --cached --quiet; then echo "no data changes"; exit 0; fi
    git commit -q -m "$2"
    for i in 1 2 3 4 5 6; do
      if git push -q origin HEAD:data; then echo "pushed data ($(git rev-parse --short HEAD))"; exit 0; fi
      echo "push rejected, rebasing (try $i)"; sleep $((i * 4))
      git fetch -q origin data
      if ! git rebase -q -X theirs origin/data; then git rebase --abort || true; git reset -q --soft origin/data; git commit -q -m "$2 (squashed)" || true; fi
      (cd .. && python collect/collect.py --digest-only --data data) && git add -A && (git diff --cached --quiet || git commit -q -m "rebuild digest")
    done
    echo "push failed after retries"; exit 1 ;;
esac
