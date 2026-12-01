#!/usr/bin/env bash
set -euo pipefail
root=$(cd "$(dirname "$0")/../.." && pwd)
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
export TEST_TMP="$tmp" ENV_VARIABLE=prod ECS_DEPLOY_TIMEOUT_SECONDS=2 ECS_DEPLOY_POLL_SECONDS=1
source "$root/tests/deploy/fake_aws_prod.sh"
cd "$root"
for SCENARIO in success migration_failure start_failure wait_failure; do
    export SCENARIO
    reset_prod_fixture
    status=0
    command bash scripts/deploy_aws_prod.sh >"$tmp/output" 2>&1 || status=$?
    if [[ $SCENARIO == success ]]; then
        [[ $status == 0 ]] && grep -q '^update 1theorycouk-shared-prod-back 1theorycouk-shared-prod-back:9' "$tmp/calls" ||
            { cat "$tmp/output"; exit 1; }
        # Web also gets GOOGLE_CLIENT_IDS restored when the live value is empty.
        jq -e '.containerDefinitions[0].environment[] | select(.name == "GOOGLE_CLIENT_IDS" and (.value | length) > 0)' \
            "$tmp/registered/1theorycouk-shared-prod-back.json" >/dev/null || { cat "$tmp/output"; exit 1; }
    else
        [[ $status != 0 ]] && ! grep -q '^update ' "$tmp/calls" || { cat "$tmp/output"; exit 1; }
    fi
done
printf 'Prod migration deployment checks passed.\n'
