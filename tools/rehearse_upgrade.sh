#!/usr/bin/env bash
set -euo pipefail
[[ ${RUNNER_ENVIRONMENT:-} == github-hosted && $(ip -o link show | wc -l) == 1 ]]
[[ -d $HOME/app/.git && ! -e $HOME/baseline ]]
export CI=true TZ=UTC UV_OFFLINE=1 npm_config_offline=true NEXT_TELEMETRY_DISABLED=1
export PYTHON_KEYRING_BACKEND=keyring.backends.null.Keyring
TRADING_MAX_NODE_BINARY="$(command -v node)"
export TRADING_MAX_NODE_BINARY
target=$1
track=$2
cd "$HOME/app"
source_sha=$(git rev-parse HEAD)
target_sha=$(git rev-parse "refs/tags/$target^{commit}")
printf '### %s · %s → %s (%s)\n' "$track" "$source_sha" "$target" "$target_sha" >> "$GITHUB_STEP_SUMMARY"

npm --prefix apps/web run build
.venv/bin/trading-max onboard --non-interactive --skip-service --no-browser --skip-build --state-root "$HOME/blank"
.venv/bin/trading-max doctor --state-root "$HOME/blank"
.venv/bin/python - "$track" <<'PY'
import sys
from pathlib import Path
from tools import ci_preview

if sys.argv[1] == "fresh":
    ci_preview.FIXTURE.update(
        start_date="2026-01-01",
        deposit_date="2026-01-05",
        fills=[{"date": "2026-03-16", "fraction": 1}],
    )
ci_preview.build(Path.home() / "seed")
PY
printf '\nBlank setup and synthetic snapshot ready in %ss.\n' "$SECONDS" >> "$GITHUB_STEP_SUMMARY"
git remote remove origin
cd "$HOME"
mv app baseline

check_export() {
  .venv/bin/python deploy/local/workspace.py export --state-root "$TRADING_MAX_STATE_ROOT" --output "$1"
  jq -e '(.accounts | length == 2 and all(.[]; (.total_value_gbp | tonumber) > 0)) and
    (.daily_values | length > 1) and (.transactions | length > 0)' "$1/portfolio.json"
}

rehearse() (
  local scenario=$1 sessions=$2
  local trial
  local -a upgrade=(deploy/local/upgrade.sh)
  trial=$(mktemp -d "$HOME/trial-XXXXXX")
  export TRADING_MAX_STATE_ROOT="$trial/state"
  export TRADING_MAX_BACKUP_ROOT="$trial/backups"
  if [[ $scenario == paths ]]; then
    export TRADING_MAX_STATE_ROOT="$trial/账户 records" TRADING_MAX_BACKUP_ROOT="$trial/backup copies"
  fi
  cp -a baseline app
  cp -a seed "$TRADING_MAX_STATE_ROOT"
  cd app
  .venv/bin/trading-max setup
  local bootstrap="$TRADING_MAX_STATE_ROOT/secrets/trading_max.env"
  cat >> "$bootstrap" <<EOF
TRADING_MAX_WEB_SESSIONS=$sessions
TRADING_MAX_REQUIRE_DEVICE_SESSIONS=$sessions
TRADING_MAX_SECTOR_MONITOR_ENABLED=false
EOF
  case $scenario in
    legacy)
      sed -i 's/^TRADING_MAX_STATE_ROOT=/TRADING_MAX_DATA_ROOT=/' "$bootstrap"
      [[ $(grep -E '^TRADING_MAX_(STATE|DATA)_ROOT=' "$bootstrap") == "TRADING_MAX_DATA_ROOT=$TRADING_MAX_STATE_ROOT" ]]
      git show "refs/tags/$target:deploy/local/upgrade.sh" > "$trial/upgrade.sh"
      export TRADING_MAX_APP_ROOT="$PWD"
      upgrade=(env -u TRADING_MAX_STATE_ROOT /bin/bash "$trial/upgrade.sh" --state-root "$TRADING_MAX_STATE_ROOT")
      ;;
    ports)
      sed -i '/^TRADING_MAX_API_PORT=/s/8421/8791/; /^PORTFOLIO_BACKEND_URL=/s/8421/8791/; /^TRADING_MAX_ALLOWED_ORIGINS=/s/3413/3791/g' "$bootstrap"
      echo 'TRADING_MAX_WEB_PORT=3791' >> "$bootstrap"
      ;;
  esac
  check_export "$trial/before"
  local journal="$TRADING_MAX_STATE_ROOT/runtime/upgrade-journal.json"
  printf "Starting %s with sessions=%s\n" "$scenario" "$sessions"
  if [[ $scenario == recovery ]]; then
    local started=$SECONDS
    if npm_config_cache="$trial/empty" deploy/local/upgrade.sh --trust-local-tag "$target"; then
      exit 1
    fi
    [[ $(git rev-parse HEAD) == "$source_sha" ]]
    jq -e '.phase == "rolled_back" and (.last_error | startswith("build failed"))' "$journal"
    local elapsed=$((SECONDS-started))
    check_export "$trial/restored"
    cmp "$trial/before/portfolio.json" "$trial/restored/portfolio.json"
    printf '\n- Rollback · %s · %ss\n' "$(jq -r .transaction_id "$journal")" "$elapsed" >> "$GITHUB_STEP_SUMMARY"
    (( elapsed <= 300 ))
  fi
  local started_upgrade=$SECONDS
  "${upgrade[@]}" --trust-local-tag "$target"
  [[ $(git rev-parse HEAD) == "$target_sha" ]]
  if [[ $scenario == legacy ]]; then
    [[ $(grep -E '^TRADING_MAX_(STATE|DATA)_ROOT=' "$bootstrap") == "TRADING_MAX_STATE_ROOT=$TRADING_MAX_STATE_ROOT" ]]
  fi
  jq -e --arg old "$source_sha" --arg new "$target_sha" '
    .phase == "completed" and .mode == "foreground" and .transaction_id and
    .previous_commit == $old and .target_commit == $new' "$journal"
  for key in online_backup_dir backup_dir; do
    local backup
    backup=$(jq -er ".$key" "$journal")
    cmp "$TRADING_MAX_STATE_ROOT/latest.json" "$backup/latest.json"
    test -s "$TRADING_MAX_BACKUP_ROOT/.${backup##*/}.manifest.json"
  done
  check_export "$trial/after"
  cmp "$trial/before/portfolio.json" "$trial/after/portfolio.json"
  printf '\n- Passed · %s · sessions=%s · %s · %ss\n' "$scenario" "$sessions" "$(jq -er .transaction_id "$journal")" "$((SECONDS-started_upgrade))" >> "$GITHUB_STEP_SUMMARY"
  cd "$HOME"
  rm -rf app "$trial"
)

if [[ $3 == true ]]; then
  for scenario in recovery standard legacy ports paths; do
    for sessions in 0 1; do rehearse "$scenario" "$sessions"; done
  done
else
  rehearse recovery 0
fi
