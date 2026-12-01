#!/usr/bin/env bash
# Stateful stand-in for aws, git and docker, shared by the Prod deployment tests.
# Source it after setting TEST_TMP, then call reset_prod_fixture before each scenario.
# SCENARIO selects a failure; every write is appended to $TEST_TMP/calls in order.

fake_repository=971450397487.dkr.ecr.eu-west-2.amazonaws.com/1theorycouk-shared-prod-back
fake_arn=arn:aws:ecs:eu-west-2:971450397487:task-definition
fake_services='1theorycouk-shared-prod-back uk-video-prod-generalworker uk-video-prod-videoworker uk-video-prod-beat'

reset_prod_fixture() {
    local service
    rm -rf "$TEST_TMP"/calls "$TEST_TMP"/live "$TEST_TMP"/registered
    mkdir -p "$TEST_TMP/live" "$TEST_TMP/registered"
    : > "$TEST_TMP/calls"
    for service in $fake_services; do
        printf '%s/%s:1\n' "$fake_arn" "$service" > "$TEST_TMP/live/$service"
    done
}

# An active task definition as ECS describes it, read-only fields included.
fake_task_definition() {
    local family=$1 container=${1#uk-video-prod-} image
    image="$fake_repository@sha256:1111111111111111111111111111111111111111111111111111111111111111"
    if [[ $SCENARIO == foreign_image && $family == uk-video-prod-beat ]]; then
        image=971450397487.dkr.ecr.eu-west-2.amazonaws.com/some-other-app:1
    fi
    jq -n --arg family "$family" --arg container "$container" --arg image "$image" --arg arn "$fake_arn/$family:1" '{
        taskDefinition: {
            family: $family, cpu: "512", memory: "1024", networkMode: "awsvpc",
            requiresCompatibilities: ["FARGATE"], taskRoleArn: "task-role", executionRoleArn: "execution-role",
            ephemeralStorage: {sizeInGiB: 50}, volumes: [], placementConstraints: [],
            containerDefinitions: [{
                name: $container, image: $image, command: ["celery", $container], stopTimeout: 120,
                environment: [{name: "GOOGLE_CLIENT_IDS", value: ""}, {name: "VIDEO_TASK_QUEUE", value: "video"}],
                secrets: [
                    {name: "DATABASE_URL", valueFrom: "runtime:DATABASE_URL::"},
                    {name: "WEB_PUSH_VAPID_PUBLIC_KEY", valueFrom: "push:WEB_PUSH_VAPID_PUBLIC_KEY::"},
                    {name: "WEB_PUSH_VAPID_PRIVATE_KEY", valueFrom: "push:WEB_PUSH_VAPID_PRIVATE_KEY::"},
                    {name: "WEB_PUSH_VAPID_SUBJECT", valueFrom: "push:WEB_PUSH_VAPID_SUBJECT::"}
                ]
            }],
            taskDefinitionArn: $arn, revision: 1, status: "ACTIVE", requiresAttributes: [],
            compatibilities: ["FARGATE"], registeredAt: "then", registeredBy: "someone"
        },
        tags: [{key: "project", value: "1theorycouk"}]
    }'
}

fake_desired_count() {
    case "$SCENARIO:$1" in
        two_beats:uk-video-prod-beat) printf '2\n' ;;
        stopped_worker:uk-video-prod-videoworker) printf '0\n' ;;
        *) printf '1\n' ;;
    esac
}

fake_service() {
    local service=$1 minimum=100 maximum=200
    if [[ $service == uk-video-prod-beat && $SCENARIO != overlapping_beat ]]; then
        minimum=0
        maximum=100
    fi
    if [[ $SCENARIO == missing_worker && $service == uk-video-prod-generalworker ]]; then
        printf 'null\n'
        return
    fi
    jq -n --arg task "$(cat "$TEST_TMP/live/$service")" --argjson desired "$(fake_desired_count "$service")" \
        --argjson minimum "$minimum" --argjson maximum "$maximum" '{
        status: "ACTIVE", taskDefinition: $task, desiredCount: $desired,
        deploymentConfiguration: {minimumHealthyPercent: $minimum, maximumPercent: $maximum},
        capacityProviderStrategy: [{capacityProvider: "FARGATE_SPOT", weight: 1}],
        networkConfiguration: {awsvpcConfiguration: {subnets: ["subnet-test"], securityGroups: ["sg-test"]}}
    }'
}

# What wait_ecs_prod.sh asks for: one completed deployment of whatever is live.
fake_rollout_state() {
    local task desired
    task=$(cat "$TEST_TMP/live/$1")
    desired=$(fake_desired_count "$1")
    jq -n --arg task "$task" --argjson desired "$desired" '{
        taskDefinition: $task, desiredCount: $desired, runningCount: $desired, pendingCount: 0,
        deployments: [{taskDefinition: $task, status: "PRIMARY", rolloutState: "COMPLETED"}], events: []
    }'
}

aws() {
    local operation="$1 $2" service='' query='' task='' input='' family code
    local args=("$@") index
    for ((index = 0; index < ${#args[@]}; index++)); do
        case "${args[index]}" in
            --services | --service) service=${args[index + 1]} ;;
            --query) query=${args[index + 1]} ;;
            --task-definition) task=${args[index + 1]} ;;
            --cli-input-json) input=${args[index + 1]#file://} ;;
        esac
    done
    case "$operation" in
        'sts get-caller-identity') printf '971450397487\n' ;;
        'ecr get-login-password') printf 'fixture\n' ;;
        'ecs describe-services')
            case "$query" in
                'services[0].taskDefinition') cat "$TEST_TMP/live/$service" ;;
                'services[0]') fake_service "$service" ;;
                *)
                    printf 'poll %s\n' "$service" >> "$TEST_TMP/calls"
                    # Someone replaces the already stable general worker while beat is rolling.
                    if [[ $SCENARIO == replaced_later && $service == uk-video-prod-beat ]]; then
                        printf '%s/uk-video-prod-generalworker:50\n' "$fake_arn" > "$TEST_TMP/live/uk-video-prod-generalworker"
                    fi
                    fake_rollout_state "$service" ;;
            esac ;;
        'ecs describe-task-definition')
            family=${task##*/}
            fake_task_definition "${family%:*}" ;;
        'ecs register-task-definition')
            family=$(jq -er .family "$input")
            cp "$input" "$TEST_TMP/registered/$family.json"
            printf 'register %s\n' "$family" >> "$TEST_TMP/calls"
            printf '%s/%s:9\n' "$fake_arn" "$family" ;;
        'ecs run-task')
            jq -e '.networkConfiguration.awsvpcConfiguration.subnets == ["subnet-test"]
                and (.capacityProviderStrategy | length) > 0
                and (.taskDefinition | endswith("/1theorycouk-shared-prod-back:9"))
                and .overrides.containerOverrides[0].command == ["python","manage.py","migrate","--noinput"]' "$input" >/dev/null || return 1
            printf 'migrate\n' >> "$TEST_TMP/calls"
            if [[ $SCENARIO == start_failure ]]; then
                printf '%s\n' '{"failures":[{"reason":"failure"}],"tasks":[]}'
            else
                printf '%s\n' '{"failures":[],"tasks":[{"taskArn":"arn:task"}]}'
            fi ;;
        'ecs wait')
            if [[ $SCENARIO == changed_during_migration ]]; then
                printf '%s/uk-video-prod-videoworker:50\n' "$fake_arn" > "$TEST_TMP/live/uk-video-prod-videoworker"
            fi
            [[ $SCENARIO != wait_failure ]] ;;
        'ecs describe-tasks')
            if [[ $SCENARIO == migration_failure ]]; then code=1; else code=0; fi
            printf '{"failures":[],"tasks":[{"lastStatus":"STOPPED","containers":[{"name":"1theorycouk-shared-prod-back","exitCode":%s}]}]}\n' "$code" ;;
        'ecs update-service')
            printf 'update %s %s\n' "$service" "${task##*/}" >> "$TEST_TMP/calls"
            if [[ $SCENARIO == web_update_failure && $service == 1theorycouk-shared-prod-back ]]; then return 1; fi
            # The deployment circuit breaker puts the previous revision back.
            if [[ $SCENARIO == rolled_back && $service == uk-video-prod-videoworker ]]; then return 0; fi
            # A manual change to web arrives while the first worker is rolling.
            if [[ $SCENARIO == changed_during_rollout && $service == uk-video-prod-generalworker ]]; then
                printf '%s/1theorycouk-shared-prod-back:50\n' "$fake_arn" > "$TEST_TMP/live/1theorycouk-shared-prod-back"
            fi
            printf '%s\n' "$task" > "$TEST_TMP/live/$service" ;;
        *) printf 'Unexpected AWS call: %s\n' "$operation" >&2; return 1 ;;
    esac
}
git() { if [[ $1 == rev-parse ]]; then printf 'abc1234\n'; else command git "$@"; fi; }
docker() {
    if [[ $1 == login ]]; then cat >/dev/null; fi
    if [[ $1 == push ]]; then printf 'push %s\n' "${2##*:}" >> "$TEST_TMP/calls"; fi
}
export fake_repository fake_arn fake_services
export -f aws git docker fake_task_definition fake_desired_count fake_service fake_rollout_state
