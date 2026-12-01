#!/usr/bin/env bash
set -euo pipefail
root=$(cd "$(dirname "$0")/../.." && pwd)
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
export TEST_TMP="$tmp" ENV_VARIABLE=prod ECS_DEPLOY_TIMEOUT_SECONDS=2 ECS_DEPLOY_POLL_SECONDS=1
source "$root/tests/deploy/fake_aws_prod.sh"
cd "$root"

run_deploy() {
    export SCENARIO=$1
    reset_prod_fixture
    status=0
    command bash scripts/deploy_aws_prod.sh >"$tmp/output" 2>&1 || status=$?
}
fail() {
    printf 'FAIL [%s]: %s\n--- output\n' "$SCENARIO" "$1" >&2
    cat "$tmp/output" >&2
    printf -- '--- calls\n' >&2
    cat "$tmp/calls" >&2
    exit 1
}
updates() { sed -n 's/^update //p' "$tmp/calls"; }

# A release puts the same image on web and all three workers.
run_deploy success
[[ $status == 0 ]] || fail 'release did not succeed'
for family in $fake_services; do
    [[ -f $tmp/registered/$family.json ]] || fail "no new revision for $family"
    jq -e --arg image "$fake_repository:abc1234-prod" \
        '.containerDefinitions[0].image == $image' "$tmp/registered/$family.json" >/dev/null ||
        fail "$family does not use the release image"
done

# Worker revisions are clones of the live ones: only the image differs, so
# environment, secrets (Web Push included), roles, sizes and tags survive.
for family in uk-video-prod-generalworker uk-video-prod-videoworker uk-video-prod-beat; do
    fake_task_definition "$family" | jq -S --arg image "$fake_repository:abc1234-prod" '
        .taskDefinition + {tags: .tags}
        | .containerDefinitions[0].image = $image
        | del(.taskDefinitionArn, .revision, .status, .requiresAttributes, .compatibilities,
              .registeredAt, .registeredBy)' >"$tmp/expected.json"
    jq -S . "$tmp/registered/$family.json" | diff "$tmp/expected.json" - >&2 ||
        fail "$family differs from its live revision in more than the image"
done

# Everything is registered before migrating; each rollout is verified before the
# next one starts; queue consumers go before web, and beat goes last.
cat >"$tmp/expected-order" <<'ORDER'
push abc1234-prod
push prod
register
register
register
register
migrate
update uk-video-prod-generalworker uk-video-prod-generalworker:9
poll uk-video-prod-generalworker
update uk-video-prod-videoworker uk-video-prod-videoworker:9
poll uk-video-prod-videoworker
update 1theorycouk-shared-prod-back 1theorycouk-shared-prod-back:9
poll 1theorycouk-shared-prod-back
update uk-video-prod-beat uk-video-prod-beat:9
poll uk-video-prod-beat
ORDER
sed 's/^register .*/register/' "$tmp/calls" | diff "$tmp/expected-order" - >&2 || fail 'unexpected release order'
grep -q 'Prod backend and workers deployed' "$tmp/output" || fail 'no success message'
printf 'PASS: same image, cloned workers, safe order\n'

# Unsafe or unexpected worker services stop the release before anything is published.
for scenario in two_beats overlapping_beat stopped_worker missing_worker; do
    run_deploy "$scenario"
    [[ $status != 0 ]] || fail 'release should have been refused'
    [[ ! -s $tmp/calls ]] || fail 'something was published before refusing'
done
printf 'PASS: beat and worker preflight\n'

# A worker that does not run the backend image blocks every registration.
run_deploy foreign_image
[[ $status != 0 ]] || fail 'release should have been refused'
! grep -qE '^(register|migrate|update)' "$tmp/calls" || fail 'ECS changed for an unexpected worker image'
printf 'PASS: foreign worker image\n'

# Neither a failed migration nor a concurrent change may switch any service.
for scenario in migration_failure start_failure wait_failure changed_during_migration; do
    run_deploy "$scenario"
    [[ $status != 0 ]] || fail 'release should have failed'
    [[ -z $(updates) ]] || fail 'a service was updated'
    ! grep -q 'Services already switched' "$tmp/output" || fail 'reported a switch that did not happen'
done
printf 'PASS: nothing switches after a failed migration or a concurrent change\n'

# A circuit-breaker rollback fails the release, stops it, and says how to undo.
run_deploy rolled_back
[[ $status != 0 ]] || fail 'a rolled back worker was reported as success'
[[ $(updates | awk '{print $1}' | tr '\n' ' ') == 'uk-video-prod-generalworker uk-video-prod-videoworker ' ]] ||
    fail 'release continued after a rollback'
grep -q 'rolled back' "$tmp/output" || fail 'rollback not reported'
for family in uk-video-prod-generalworker uk-video-prod-videoworker; do
    grep -qF -- "--service $family --task-definition $fake_arn/$family:1" "$tmp/output" ||
        fail "no recovery command for $family"
done
! grep -qF -- '--service uk-video-prod-beat --task-definition' "$tmp/output" || fail 'recovery lists an untouched service'
! grep -q 'deployed' "$tmp/output" || fail 'claimed success'
printf 'PASS: circuit-breaker rollback\n'

# A change made while an earlier service was rolling is not overwritten.
run_deploy changed_during_rollout
[[ $status != 0 ]] || fail 'release should have failed'
! updates | grep -q '^1theorycouk-shared-prod-back ' || fail 'overwrote a concurrent web change'
printf 'PASS: concurrent change during rollout\n'

# A service replaced after it became stable is caught by the final check.
run_deploy replaced_later
[[ $status != 0 ]] || fail 'a replaced worker was reported as success'
! grep -q 'deployed' "$tmp/output" || fail 'claimed success'
printf 'PASS: final revision check\n'

run_deploy web_update_failure
[[ $status != 0 ]] || fail 'release should have failed'
! updates | grep -q '^uk-video-prod-beat ' || fail 'beat was updated after web failed'
grep -q 'Services already switched' "$tmp/output" || fail 'partial release not reported'
printf 'PASS: web update failure\n'
printf 'Prod worker deployment checks passed.\n'
