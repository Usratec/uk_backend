#!/usr/bin/env bash
set -euo pipefail
set +x
umask 077

if [[ "${ENV_VARIABLE:-}" != "prod" ]]; then
    printf 'This deployment script only accepts ENV_VARIABLE=prod.\n' >&2
    exit 1
fi

region=eu-west-2
cluster=shared-spot-prod
service=1theorycouk-shared-prod-back
account=971450397487
registry="$account.dkr.ecr.eu-west-2.amazonaws.com"
repository="$registry/$service"
# The workers run the backend image, so every release must move them together with web.
# This is also the rollout order: queue consumers before web, so that no new job reaches
# old code, and beat last for the same reason. Beat is a producer too.
workers_before_web=(uk-video-prod-generalworker uk-video-prod-videoworker)
workers_after_web=(uk-video-prod-beat)
workers=("${workers_before_web[@]}" "${workers_after_web[@]}")
rollout_order=("${workers_before_web[@]}" "$service" "${workers_after_web[@]}")
commit=$(git rev-parse --short HEAD)
image="$repository:$commit-prod"

# Prod is a different account from dev and stage; fail before building if the
# job is bound to the wrong credential.
resolved=$(aws sts get-caller-identity --region "$region" --query Account --output text)
if [[ "$resolved" != "$account" ]]; then
    printf 'Refusing to deploy: credentials resolve to %s, expected %s.\n' "$resolved" "$account" >&2
    exit 1
fi

describe_service() {
    aws ecs describe-services --region "$region" --cluster "$cluster" --services "$1" \
        --query 'services[0]' --output json
}
live_revision() {
    aws ecs describe-services --region "$region" --cluster "$cluster" --services "$1" \
        --query 'services[0].taskDefinition' --output text
}

# Refuse before publishing anything if a worker cannot be released safely. A stopped
# worker would pass unnoticed, and beat must never have two copies, not even while
# deploying: ECS has to stop the old task before it starts the new one.
for worker in "${workers[@]}"; do
    worker_state=$(describe_service "$worker")
    if ! jq -e '.status == "ACTIVE" and .desiredCount > 0' <<< "$worker_state" >/dev/null; then
        printf 'ECS service %s is missing, inactive or scaled to zero.\n' "$worker" >&2
        exit 1
    fi
    if [[ "$worker" == uk-video-prod-beat ]] && ! jq -e '
        .desiredCount == 1 and .deploymentConfiguration.minimumHealthyPercent == 0
        and .deploymentConfiguration.maximumPercent == 100
    ' <<< "$worker_state" >/dev/null; then
        printf '%s must run one task and deploy with 0%% minimum, 100%% maximum.\n' "$worker" >&2
        exit 1
    fi
done

docker build --platform linux/amd64 --file Dockerfile --tag "$image" .
aws ecr get-login-password --region "$region" |
    docker login --username AWS --password-stdin "$registry"
docker push "$image"

# Terraform's task definition pins :prod, so keep that tag on the current build;
# otherwise the next terraform apply rolls the service back to a stale image.
docker tag "$image" "$repository:prod"
docker push "$repository:prod"

deploy_tmp_dir=$(mktemp -d -t uk-backend-prod.XXXXXX)
switched=()
finish() {
    local status=$? index target
    if (( status != 0 && ${#switched[@]} > 0 )); then
        {
            printf 'Services already switched may now differ from the rest. Check them in ECS.\n'
            printf 'Retry the release, or restore the previous revisions in this order\n'
            printf '(database migrations stay applied):\n'
            for (( index = ${#switched[@]} - 1; index >= 0; index-- )); do
                target=${switched[index]}
                printf 'aws ecs update-service --region %s --cluster %s --service %s --task-definition %s\n' \
                    "$region" "$cluster" "$target" "$(cat "$deploy_tmp_dir/$target.previous")"
            done
        } >&2
    fi
    rm -rf "$deploy_tmp_dir"
}
trap finish EXIT

current_revision=$(live_revision "$service")
printf '%s\n' "$current_revision" > "$deploy_tmp_dir/$service.previous"
aws ecs describe-task-definition --region "$region" --task-definition "$current_revision" \
    --include TAGS --output json > "$deploy_tmp_dir/current.json"

# Keep the deployed environment and task roles in private files, never in shell traces or argv.
# Always upsert GOOGLE_CLIENT_IDS to match terraform/1theorycouk prod so a prior empty or
# wrong value cannot be copied forward when this job only swaps the image.
google_client_ids='932236057244-n2ovo2i53a176klup4q60hu2ke7p3usn.apps.googleusercontent.com'
jq --arg image "$image" --arg container "$service" --arg google_client_ids "$google_client_ids" '
    .taskDefinition + (if ((.tags // []) | length) > 0 then {tags: .tags} else {} end)
    | .containerDefinitions |= map(
        if .name == $container then
            .image = $image
            | .environment = (
                ((.environment // []) | map(select(.name != "GOOGLE_CLIENT_IDS")))
                + [{name: "GOOGLE_CLIENT_IDS", value: $google_client_ids}]
              )
        else . end
      )
    | del(.taskDefinitionArn, .revision, .status, .requiresAttributes, .compatibilities,
          .registeredAt, .registeredBy, .deregisteredAt)
' "$deploy_tmp_dir/current.json" > "$deploy_tmp_dir/$service.json"

# Clone each worker from its live revision, not from the latest one in the family
# (Terraform registers baselines with an old image). Only the image changes, so the
# environment and secret references, including WEB_PUSH_VAPID_*, are carried over.
for worker in "${workers[@]}"; do
    worker_revision=$(live_revision "$worker")
    printf '%s\n' "$worker_revision" > "$deploy_tmp_dir/$worker.previous"
    aws ecs describe-task-definition --region "$region" --task-definition "$worker_revision" \
        --include TAGS --output json > "$deploy_tmp_dir/$worker.current.json"
    jq --arg image "$image" --arg repository "$repository" --arg container "${worker#uk-video-prod-}" '
        def backend: .name == $container and (.image | split("@")[0] | split(":")[0]) == $repository;
        .taskDefinition + (if ((.tags // []) | length) > 0 then {tags: .tags} else {} end)
        | select(([.containerDefinitions[] | select(backend)] | length) == 1)
        | .containerDefinitions |= map(if backend then .image = $image else . end)
        | del(.taskDefinitionArn, .revision, .status, .requiresAttributes, .compatibilities,
              .registeredAt, .registeredBy, .deregisteredAt)
    ' "$deploy_tmp_dir/$worker.current.json" > "$deploy_tmp_dir/$worker.json"
    if [[ ! -s "$deploy_tmp_dir/$worker.json" ]]; then
        printf '%s does not run the backend image in its expected container.\n' "$worker" >&2
        exit 1
    fi
done

# Register every revision before migrating, so a rejected one stops the release
# while the database and all services are still untouched.
for target in "$service" "${workers[@]}"; do
    aws ecs register-task-definition --region "$region" \
        --cli-input-json "file://$deploy_tmp_dir/$target.json" \
        --query 'taskDefinition.taskDefinitionArn' --output text > "$deploy_tmp_dir/$target.new"
done
new_revision=$(cat "$deploy_tmp_dir/$service.new")

# Migrate once with the new image and the service's networking before rolling the web
# service. Prod's task command is gunicorn only (unlike stage's render-start.sh), so without
# this step schema changes never apply. Fail the release if migrate does not exit 0.
describe_service "$service" > "$deploy_tmp_dir/service.json"
jq -e --arg cluster "$cluster" --arg task "$new_revision" --arg container "$service" '
    select(. != null and .status == "ACTIVE") |
    {cluster:$cluster, taskDefinition:$task, count:1,
     overrides:{containerOverrides:[{name:$container, command:["python","manage.py","migrate","--noinput"]}]}}
    + (if .networkConfiguration.awsvpcConfiguration then {networkConfiguration:.networkConfiguration} else {} end)
    + (if (.capacityProviderStrategy // [] | length) > 0 then {capacityProviderStrategy:.capacityProviderStrategy}
       elif .launchType then {launchType:.launchType} else {} end)
    + (if .platformVersion then {platformVersion:.platformVersion} else {} end)
' "$deploy_tmp_dir/service.json" > "$deploy_tmp_dir/run.json"
aws ecs run-task --region "$region" --cli-input-json "file://$deploy_tmp_dir/run.json" \
    --output json > "$deploy_tmp_dir/run-result.json"
task_arn=$(jq -er 'select((.failures // [] | length) == 0 and (.tasks | length) == 1) | .tasks[0].taskArn | select(type == "string" and length > 0)' "$deploy_tmp_dir/run-result.json") || {
    printf 'Could not start the Prod migration task.\n' >&2
    exit 1
}
printf 'Waiting for Prod migration task %s.\n' "$task_arn"
aws ecs wait tasks-stopped --region "$region" --cluster "$cluster" --tasks "$task_arn"
aws ecs describe-tasks --region "$region" --cluster "$cluster" --tasks "$task_arn" \
    --output json > "$deploy_tmp_dir/task-result.json"
if ! jq -e --arg container "$service" '
    (.failures // [] | length) == 0 and (.tasks | length) == 1
    and .tasks[0].lastStatus == "STOPPED"
    and ([.tasks[0].containers[] | select(.name == $container and .exitCode == 0)] | length) == 1
' "$deploy_tmp_dir/task-result.json" >/dev/null; then
    jq -r '.tasks[]? | "Migration task failed: \(.stoppedReason // "unknown reason")", (.containers[]? | select(.exitCode != 0) | "Container \(.name): exit=\(.exitCode // "unknown"), reason=\(.reason // "unknown")")' "$deploy_tmp_dir/task-result.json" >&2
    exit 1
fi
printf 'Prod migrations completed successfully.\n'

require_revision() {
    if [[ "$(live_revision "$1")" != "$(cat "$deploy_tmp_dir/$1.$2")" ]]; then
        printf 'ECS service %s changed or rolled back during the release. %s\n' "$1" "$3" >&2
        exit 1
    fi
}

# Check every service before switching any, and each one again just before its turn:
# the earlier rollouts take minutes.
for target in "${rollout_order[@]}"; do
    require_revision "$target" previous 'Retry from its current revision.'
done

for target in "${rollout_order[@]}"; do
    require_revision "$target" previous 'Retry from its current revision.'
    target_revision=$(cat "$deploy_tmp_dir/$target.new")
    # Recorded first: a failed or interrupted call may still have changed the service.
    switched+=("$target")
    aws ecs update-service --region "$region" --cluster "$cluster" --service "$target" \
        --task-definition "$target_revision" \
        --query 'service.{name:serviceName,taskDefinition:taskDefinition}' --output json
    bash scripts/wait_ecs_prod.sh "$target_revision" "$target"
done

for target in "${rollout_order[@]}"; do
    require_revision "$target" new 'Not reporting success.'
done
printf 'Prod backend and workers deployed from %s: %s\n' "$image" "$new_revision"
