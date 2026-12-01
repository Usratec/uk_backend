#!/usr/bin/env bash
set -euo pipefail
root=$(cd "$(dirname "$0")/../.." && pwd)
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
export ECS_DEPLOY_TIMEOUT_SECONDS=1 ECS_DEPLOY_POLL_SECONDS=1
arn=arn:aws:ecs:eu-west-2:971450397487:task-definition

aws() {
    local task="$arn/$FAKE_FAMILY:7"
    jq -n --arg task "$task" --arg live "${FAKE_LIVE:-$task}" --argjson desired "$FAKE_DESIRED" \
        --arg rollout "${FAKE_ROLLOUT:-COMPLETED}" '{
        taskDefinition: $live, desiredCount: $desired, runningCount: $desired, pendingCount: 0,
        deployments: [{taskDefinition: $task, status: "PRIMARY", rolloutState: $rollout,
                       rolloutStateReason: "fixture"}], events: []}'
}
export -f aws
export arn

# check <expected exit: 0 or 1> <name> <waiter arguments...>
check() {
    local expected=$1 name=$2 status=0
    shift 2
    command bash "$root/scripts/wait_ecs_prod.sh" "$@" >"$tmp/output" 2>&1 || status=1
    if [[ $status != "$expected" ]]; then
        printf 'FAIL: %s\n' "$name" >&2
        cat "$tmp/output" >&2
        exit 1
    fi
    printf 'PASS: %s\n' "$name"
}

export FAKE_FAMILY=1theorycouk-shared-prod-back FAKE_DESIRED=1
check 0 'web is the default service' "$arn/$FAKE_FAMILY:7"
for FAKE_FAMILY in uk-video-prod-generalworker uk-video-prod-videoworker uk-video-prod-beat; do
    check 0 "stable $FAKE_FAMILY" "$arn/$FAKE_FAMILY:7" "$FAKE_FAMILY"
    FAKE_DESIRED=0 check 1 "$FAKE_FAMILY scaled to zero" "$arn/$FAKE_FAMILY:7" "$FAKE_FAMILY"
    FAKE_LIVE="$arn/$FAKE_FAMILY:6" check 1 "$FAKE_FAMILY rolled back" "$arn/$FAKE_FAMILY:7" "$FAKE_FAMILY"
    FAKE_ROLLOUT=FAILED check 1 "$FAKE_FAMILY failed rollout" "$arn/$FAKE_FAMILY:7" "$FAKE_FAMILY"
done
FAKE_FAMILY=uk-video-prod-beat
FAKE_DESIRED=2 check 1 'two beat schedulers' "$arn/$FAKE_FAMILY:7" "$FAKE_FAMILY"
check 1 'revision of another family' "$arn/uk-video-prod-beat:7" uk-video-prod-videoworker
check 1 'unknown service' "$arn/uk-video-prod-other:7" uk-video-prod-other
check 1 'non-Prod account' arn:aws:ecs:eu-west-2:501588779980:task-definition/uk-video-prod-beat:7 uk-video-prod-beat
