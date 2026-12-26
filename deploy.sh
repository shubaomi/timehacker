#!/usr/bin/env bash

set -euo pipefail

# Use the original command and arguments; nested acceptance runs share the same transaction.
hr_ops="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/./ops" && pwd -P)"
if [[ "${1:-}" == --build-only ]]; then
  shift
  exec python3 -IB "$hr_ops/build_only.py" "$@"
fi
if (( $# )); then
  echo "Unexpected arguments. Use --build-only ACTION COMMIT or no arguments for full deployment." >&2
  exit 2
fi
if [[ "${PROD_DIR:-/data/prod/timehacker}" == /data/prod/timehacker && -z "${HR_RELEASE_ID:-}" ]]; then
  exec python3 -IB "$hr_ops/recovery.py" run "${BASH_SOURCE[0]}" "$@"
fi


SOURCE_DIR="/data/claude_project/timehacker"
PROD_DIR="/data/prod/timehacker"
APP_NAME="timehacker"
PORT="${PORT:-3008}"
ENV_FILE="$PROD_DIR/.env.production"
STAGING_DIR="$PROD_DIR/.standalone-next"
CURRENT_DIR="$PROD_DIR/standalone"
ROLLBACK_LINK="$PROD_DIR/.standalone-previous"
RELEASE_BACKUP="$PROD_DIR/backups/$(date -u +%Y%m%dT%H%M%SZ)"
CATALOG_CHANGED=0

cleanup() {
  rm -rf "$STAGING_DIR"
}

fail() {
  echo "ERROR: $*" >&2
  exit 1
}

require_command() {
  command -v "$1" >/dev/null 2>&1 || fail "$1 is required."
}

rollback() {
  if [[ -n "${HR_RELEASE_ID:-}" ]]; then exit 1; fi
  echo "Readiness checks failed. Restoring the previous runtime..." >&2
  pm2 logs "$APP_NAME" --lines 100 --nostream >&2 || true
  pm2 delete "$APP_NAME" >/dev/null 2>&1 || true
  if [[ "$CATALOG_CHANGED" == "1" ]]; then
    pnpm exec tsx scripts/release-database.ts restore-catalog "$RELEASE_BACKUP" || fail "Catalog rollback failed; retained backup at $RELEASE_BACKUP"
  fi
  rm -rf "$CURRENT_DIR"
  if [[ -d "$PREVIOUS_DIR" ]]; then
    mv "$PREVIOUS_DIR" "$CURRENT_DIR"
    local rollback_server
    rollback_server="$(find "$CURRENT_DIR" -path "*/node_modules/*" -prune -o -name server.js -type f -print | head -n 1)"
    if [[ -n "$rollback_server" ]]; then
      HOSTNAME=127.0.0.1 PORT="$PORT" NODE_ENV=production \
        pm2 start "$rollback_server" --name "$APP_NAME" --cwd "$(dirname "$rollback_server")" --update-env --time
      pm2 save
      echo "Previous runtime restored." >&2
    fi
  fi
  exit 1
}

[[ -f "$SOURCE_DIR/package.json" ]] || fail "Source project not found: $SOURCE_DIR"
[[ -f "$ENV_FILE" ]] || fail "Missing production environment file: $ENV_FILE"
[[ ! -f "$SOURCE_DIR/.env.local" ]] || fail ".env.local must not exist in the production source checkout."

for command_name in node pnpm pm2 curl find pg_dump pg_restore; do
  require_command "$command_name"
done

install -d -m 0755 "$PROD_DIR"
exec 8<"$PROD_DIR"
flock -n 8 || { echo "Deployment already running or flock unavailable" >&2; exit 1; }
# Only the canonical production tree may register or retire builds.
release_ticket=
if [[ "$PROD_DIR" == "/data/prod"/timehacker ]]; then
  release_guard="$SOURCE_DIR/ops/retain_releases.py"
  exec 7<"$(dirname "$release_guard")"
  flock -n 7 || { echo "Deployment guard busy" >&2; exit 1; }
  release_ticket="$(python3 -I "$release_guard" begin main)" || exit 1
  [[ -n "$release_ticket" ]] || exit 1
fi

PREVIOUS_DIR="$PROD_DIR/releases/${RELEASE_BACKUP##*/}"
mkdir -p "$PROD_DIR/releases"
[[ "$(realpath -e "$PROD_DIR/releases")" == "$PROD_DIR/releases" && ! -e "$PREVIOUS_DIR" && ! -L "$PREVIOUS_DIR" ]] || fail "Unsafe rollback destination"
[[ ! -L "$CURRENT_DIR" && ! -L "$STAGING_DIR" ]] || fail "Unexpected runtime symlink"
[[ ! -e "$ROLLBACK_LINK.next" && ! -L "$ROLLBACK_LINK.next" ]] || fail "Inspect unfinished rollback switch"
OLD_ROLLBACK=""
if [[ -L "$ROLLBACK_LINK" ]]; then
  OLD_ROLLBACK="$(readlink -e "$ROLLBACK_LINK")"
elif [[ -e "$ROLLBACK_LINK" ]]; then
  OLD_ROLLBACK="$ROLLBACK_LINK.legacy"
  [[ -d "$ROLLBACK_LINK" && ! -e "$OLD_ROLLBACK" && ! -L "$OLD_ROLLBACK" ]] || fail "Inspect legacy rollback before deploying"
fi

set -a
# shellcheck disable=SC1090
. "$ENV_FILE"
set +a

[[ -n "${DATABASE_URL:-}" ]] || fail "DATABASE_URL is not set in $ENV_FILE"

# The approved 100-level cognitive/spatial redesign is production-on. Setting
# the variable to 0 in the production environment and redeploying is the
# complete rollback path; core gameplay does not depend on this visual gate.
export NEXT_PUBLIC_TIME_HACKER_COGNITIVE_REDESIGN="${NEXT_PUBLIC_TIME_HACKER_COGNITIVE_REDESIGN:-1}"
export NEXT_PUBLIC_TIME_HACKER_REASONING_CAMPAIGN="${NEXT_PUBLIC_TIME_HACKER_REASONING_CAMPAIGN:-1}"

echo "[1/10] Installing locked dependencies"
cd "$SOURCE_DIR"
pnpm install --frozen-lockfile

echo "[2/10] Validating deployment files"
pnpm check:deploy

echo "[3/10] Running static and unit verification"
pnpm prisma:generate
pnpm prisma:validate
pnpm lint
pnpm typecheck
(
export NEXT_PUBLIC_TIME_HACKER_REASONING_CAMPAIGN=0
NODE_ENV=test pnpm test
)

echo "[4/10] Building the standalone production bundle"
pnpm build

echo "[5/10] Running safe production integration tests"
(
export NEXT_PUBLIC_TIME_HACKER_REASONING_CAMPAIGN=0
NODE_ENV=test pnpm test:integration:safe
)

echo "[6/10] Preparing the production staging runtime"
trap cleanup EXIT
rm -rf "$STAGING_DIR"
cp -a "$SOURCE_DIR/.next/standalone" "$STAGING_DIR"

STAGING_SERVER="$(find "$STAGING_DIR" -path "*/node_modules/*" -prune -o -name server.js -type f -print | head -n 1)"
[[ -n "$STAGING_SERVER" ]] || fail "Standalone server.js was not generated."
STAGING_SERVER_DIR="$(dirname "$STAGING_SERVER")"

install -d -m 0755 "$STAGING_SERVER_DIR/.next"
cp -a "$SOURCE_DIR/.next/static" "$STAGING_SERVER_DIR/.next/"
if [[ -d "$SOURCE_DIR/public" ]]; then
  cp -a "$SOURCE_DIR/public" "$STAGING_SERVER_DIR/"
fi

echo "[7/10] Applying the additive database migration"
pnpm exec tsx scripts/release-database.ts backup "$RELEASE_BACKUP"
git rev-parse HEAD > "$RELEASE_BACKUP/source-sha.txt"
pnpm db:migrate
if [[ "${RUN_ANALYTICS_CLEANUP:-0}" == "1" ]]; then
  pnpm analytics:cleanup
else
  echo "Skipping analytics cleanup (set RUN_ANALYTICS_CLEANUP=1 to opt in)."
fi

echo "[8/10] Synchronizing the catalog and activating the production runtime"
if [[ -n "${HR_RELEASE_ID:-}" ]]; then python3 -IB "$hr_ops/recovery.py" arm "$RELEASE_BACKUP"; fi
CATALOG_CHANGED=1
if ! pnpm db:sync-catalog || ! pnpm db:check; then
  if [[ -z "${HR_RELEASE_ID:-}" ]]; then pnpm exec tsx scripts/release-database.ts restore-catalog "$RELEASE_BACKUP"; fi
  fail "Catalog synchronization failed; previous runtime was not replaced."
fi

if [[ -d "$CURRENT_DIR" ]]; then
  mv "$CURRENT_DIR" "$PREVIOUS_DIR"
fi
mv "$STAGING_DIR" "$CURRENT_DIR"

SERVER_JS="$(find "$CURRENT_DIR" -path "*/node_modules/*" -prune -o -name server.js -type f -print | head -n 1)"
[[ -n "$SERVER_JS" ]] || rollback
SERVER_DIR="$(dirname "$SERVER_JS")"

echo "[9/10] Starting PM2 on 127.0.0.1:$PORT"
pm2 delete "$APP_NAME" >/dev/null 2>&1 || true
if ! HOSTNAME=127.0.0.1 PORT="$PORT" NODE_ENV=production \
  pm2 start "$SERVER_JS" --name "$APP_NAME" --cwd "$SERVER_DIR" --update-env --time; then
  rollback
fi

echo "[10/10] Waiting for the local readiness check"
ready=0
for _ in $(seq 1 30); do
  if curl --fail --silent --show-error --max-time 3 \
    "http://127.0.0.1:$PORT/" >/dev/null 2>&1; then
    ready=1
    break
  fi
  sleep 1
done

[[ "$ready" -eq 1 ]] || rollback

pm2 save
# Retain the last working runtime for an explicit post-release rollback.
trap - EXIT
if [[ -d "$PREVIOUS_DIR" ]]; then
  # Keep the previous rollback accessible throughout startup and all readiness checks.
  if [[ "$OLD_ROLLBACK" == "$ROLLBACK_LINK.legacy" && ! -L "$ROLLBACK_LINK" ]]; then
    mv -T "$ROLLBACK_LINK" "$OLD_ROLLBACK"
  fi
  ln -sT "$PREVIOUS_DIR" "$ROLLBACK_LINK.next"
  mv -Tf "$ROLLBACK_LINK.next" "$ROLLBACK_LINK"
  if [[ -n "$release_ticket" ]]; then
    python3 -I "$release_guard" finish "$release_ticket" "$PREVIOUS_DIR" || exit $?
  fi
elif [[ -n "$release_ticket" ]]; then
  python3 -I "$release_guard" verify-only "$release_ticket" || exit $?
fi

echo "Deployment complete."
echo "Local runtime: http://127.0.0.1:$PORT"
echo "Public URL: https://timehacker.hihongrun.com"
echo "Nginx was not modified or reloaded by this script."
echo "Verified backup: $RELEASE_BACKUP; previous runtime retained at $PREVIOUS_DIR"
