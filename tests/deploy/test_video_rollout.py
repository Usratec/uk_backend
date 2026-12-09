import json
import re
import sys
from pathlib import Path
from typing import cast
from unittest.mock import Mock

import pytest
from django.conf import settings

from scripts import rollout_video_aws

IMAGE = "501588779980.dkr.ecr.eu-west-2.amazonaws.com/backend@sha256:" + "a" * 64

TEMPLATE = (Path(settings.BASE_DIR) / "infrastructure" / "video" / "stack.yaml").read_text()


def template_summary() -> list[dict]:
    _, _, below = TEMPLATE.partition("\nParameters:\n")
    assert below, "The video stack no longer declares any parameters."

    declared: list[dict] = []
    for line in below.splitlines():
        if re.match(r"[A-Za-z]", line):
            break
        name = re.fullmatch(r"  (?P<name>[A-Za-z0-9]+):", line)
        if name:
            declared.append({"ParameterKey": name["name"]})
        elif re.fullmatch(r"    Default: .*", line) and declared:
            declared[-1]["DefaultValue"] = line.partition(": ")[2]
    assert declared, "The parameters block could not be read."
    return declared


DEPLOYED_PARAMETERS = {
    "Environment": "dev",
    "Cluster": "cluster",
    "Subnets": "subnet-a,subnet-b",
    "SecurityGroups": "sg-a",
    "Image": "previous-image",
    "ExecutionRoleArn": "arn:aws:iam::501588779980:role/execution",
    "ExecutionRoleName": "execution",
    "WebTaskRoleName": "web-task",
    "RuntimeSecretArn": "arn:aws:secretsmanager:eu-west-2:501588779980:secret:runtime",
    "SigningSecretArn": "arn:aws:secretsmanager:eu-west-2:501588779980:secret:signing",
    "SigningPublicKey": "-----BEGIN PUBLIC KEY-----",
    "MediaDomain": "media.dev.example.test",
    "CookieDomain": ".dev.example.test",
    "CertificateArn": "arn:aws:acm:us-east-1:501588779980:certificate/abc",
    "HostedZoneId": "Z123456",
    "AllowedOrigins": "https://app.dev.example.test,capacitor://localhost,https://localhost",
    "AssignPublicIp": "DISABLED",
    "StartServices": "true",
    "CreateGeneralWorker": "false",
    "GeneralTaskRoleArn": "",
    "LegacyMediaBucketName": "",
    "WebServiceName": "web",
}


@pytest.fixture
def release(monkeypatch):
    cloudformation, ecs, sts = Mock(), Mock(), Mock()
    sts.get_caller_identity.return_value = {"Account": "501588779980"}
    outputs = {
        "VideoBucketName": "video",
        "CloudFrontDomain": "media.dev.example.test",
        "CloudFrontKeyPairId": "public-key",
        "SigningSecretArn": "private-key-secret-arn",
    }
    parameters = dict(DEPLOYED_PARAMETERS)
    cloudformation.get_template_summary.return_value = {"Parameters": template_summary()}
    cloudformation.describe_stacks.return_value = {
        "Stacks": [
            {
                "Parameters": [{"ParameterKey": key, "ParameterValue": value} for key, value in parameters.items()],
                "Outputs": [{"OutputKey": key, "OutputValue": value} for key, value in outputs.items()],
            }
        ]
    }
    ecs.describe_services.return_value = {
        "services": [
            {
                "taskDefinition": "old-revision",
                "networkConfiguration": {"awsvpcConfiguration": {"subnets": ["subnet"]}},
            }
        ]
    }
    ecs.describe_task_definition.return_value = {
        "taskDefinition": {"family": "web", "containerDefinitions": [{"name": "web", "image": "old"}]}
    }
    ecs.register_task_definition.return_value = {"taskDefinition": {"taskDefinitionArn": "new-revision"}}
    ecs.run_task.return_value = {"tasks": [{"taskArn": "migration-task"}]}
    ecs.describe_tasks.return_value = {"tasks": [{"containers": [{"name": "web", "exitCode": 0}]}]}
    session = Mock()
    session.client.side_effect = {"sts": sts, "cloudformation": cloudformation, "ecs": ecs}.__getitem__
    monkeypatch.setattr(rollout_video_aws.boto3, "Session", Mock(return_value=session))
    monkeypatch.setattr(rollout_video_aws, "wait_for_service", Mock())
    arguments = [
        "rollout",
        "--environment",
        "dev",
        "--stack",
        "video-dev",
        "--cluster",
        "cluster",
        "--web-service",
        "web",
        "--container",
        "web",
        "--image",
        IMAGE,
        "--api-host",
        "api.dev.example.test",
    ]
    monkeypatch.setattr(sys, "argv", arguments)
    return cloudformation, ecs, sts, arguments


def test_release_preview_performs_no_mutations(release):
    cloudformation, ecs, _, _ = release
    rollout_video_aws.main()
    cloudformation.update_stack.assert_not_called()
    ecs.register_task_definition.assert_not_called()
    ecs.run_task.assert_not_called()
    ecs.update_service.assert_not_called()


def test_failed_migration_stops_release_before_workers_or_web_change(release):
    cloudformation, ecs, _, arguments = release
    arguments.append("--apply")
    ecs.describe_tasks.return_value["tasks"][0]["containers"][0]["exitCode"] = 1
    with pytest.raises(RuntimeError, match="Migration did not finish"):
        rollout_video_aws.main()
    cloudformation.update_stack.assert_not_called()
    ecs.update_service.assert_not_called()


def test_release_updates_workers_and_web_to_one_digest(release):
    cloudformation, ecs, _, arguments = release
    arguments.append("--apply")
    rollout_video_aws.main()
    update = cloudformation.update_stack.call_args.kwargs
    assert {"ParameterKey": "Image", "ParameterValue": IMAGE} in update["Parameters"]
    ecs.update_service.assert_called_once_with(cluster="cluster", service="web", taskDefinition="new-revision")
    cast(Mock, rollout_video_aws.wait_for_service).assert_called_once_with(ecs, "cluster", "web", "new-revision")


def test_wrong_aws_account_is_rejected_before_resource_calls(release):
    cloudformation, ecs, sts, arguments = release
    arguments.append("--apply")
    sts.get_caller_identity.return_value = {"Account": "210608587736"}
    with pytest.raises(RuntimeError, match="outside the UK"):
        rollout_video_aws.main()
    cloudformation.describe_stacks.assert_not_called()
    ecs.describe_services.assert_not_called()


def test_service_from_another_environment_is_rejected(release):
    cloudformation, ecs, _, _ = release
    parameters = cloudformation.describe_stacks.return_value["Stacks"][0]["Parameters"]
    next(item for item in parameters if item["ParameterKey"] == "WebServiceName")["ParameterValue"] = "stage-web"
    with pytest.raises(RuntimeError, match="Web service does not match"):
        rollout_video_aws.main()
    ecs.describe_services.assert_not_called()


class TestParametersTheTemplateNoLongerDeclares:
    def test_the_update_leaves_out_a_parameter_the_template_has_dropped(self, release):
        cloudformation, _, _, arguments = release
        arguments.append("--apply")

        rollout_video_aws.main()

        sent = cloudformation.update_stack.call_args.kwargs["Parameters"]
        assert "CookieDomain" not in {item["ParameterKey"] for item in sent}

    def test_every_parameter_the_template_still_declares_is_carried_over(self, release):
        cloudformation, _, _, arguments = release
        arguments.append("--apply")

        rollout_video_aws.main()

        sent = {item["ParameterKey"] for item in cloudformation.update_stack.call_args.kwargs["Parameters"]}
        declared = {item["ParameterKey"] for item in template_summary()}
        assert sent == declared & set(DEPLOYED_PARAMETERS)
        assert len(sent) > 1

    def test_the_values_are_kept_rather_than_restated(self, release):
        cloudformation, _, _, arguments = release
        arguments.append("--apply")

        rollout_video_aws.main()

        sent = cloudformation.update_stack.call_args.kwargs["Parameters"]
        for item in sent:
            if item["ParameterKey"] == "Image":
                continue
            assert item["UsePreviousValue"] is True
            assert "ParameterValue" not in item
        assert {"ParameterKey": "Image", "ParameterValue": IMAGE} in sent

    def test_no_secret_value_is_restated_into_the_request(self, release):
        cloudformation, _, _, arguments = release
        arguments.append("--apply")

        rollout_video_aws.main()

        sent = str(cloudformation.update_stack.call_args.kwargs["Parameters"])
        assert DEPLOYED_PARAMETERS["SigningPublicKey"] not in sent
        assert DEPLOYED_PARAMETERS["RuntimeSecretArn"] not in sent

    def test_the_release_still_completes_with_a_stale_parameter_on_the_stack(self, release):
        cloudformation, ecs, _, arguments = release
        arguments.append("--apply")

        rollout_video_aws.main()

        cloudformation.update_stack.assert_called_once()
        ecs.update_service.assert_called_once_with(cluster="cluster", service="web", taskDefinition="new-revision")

    def test_the_template_sent_is_the_one_in_this_checkout(self, release):
        cloudformation, _, _, arguments = release
        arguments.append("--apply")

        rollout_video_aws.main()

        body = cloudformation.update_stack.call_args.kwargs["TemplateBody"]
        assert body == TEMPLATE
        assert "CookieDomain" not in body

    def test_a_stack_without_the_stale_parameter_is_unaffected(self, release):
        cloudformation, _, _, arguments = release
        arguments.append("--apply")
        parameters = cloudformation.describe_stacks.return_value["Stacks"][0]["Parameters"]
        parameters[:] = [item for item in parameters if item["ParameterKey"] != "CookieDomain"]

        rollout_video_aws.main()

        sent = {item["ParameterKey"] for item in cloudformation.update_stack.call_args.kwargs["Parameters"]}
        assert sent == {item["ParameterKey"] for item in template_summary()}

    def test_the_preview_names_what_the_release_will_stop_sending(self, release, capsys):
        rollout_video_aws.main()

        plan = json.loads(capsys.readouterr().out.splitlines()[0])
        assert plan["stack_parameters_removed"] == ["CookieDomain"]


class TestParametersTheStackHasNeverBeenGiven:
    def test_a_new_required_parameter_stops_the_release_before_anything_changes(self, release):
        cloudformation, ecs, _, arguments = release
        arguments.append("--apply")
        cloudformation.get_template_summary.return_value = {
            "Parameters": [*template_summary(), {"ParameterKey": "NewlyRequired"}]
        }

        with pytest.raises(RuntimeError, match="never been given: NewlyRequired"):
            rollout_video_aws.main()

        ecs.register_task_definition.assert_not_called()
        ecs.run_task.assert_not_called()
        cloudformation.update_stack.assert_not_called()

    def test_it_is_caught_by_the_read_only_preview_too(self, release):
        cloudformation, ecs, _, _ = release
        cloudformation.get_template_summary.return_value = {
            "Parameters": [*template_summary(), {"ParameterKey": "NewlyRequired"}]
        }

        with pytest.raises(RuntimeError, match="never been given"):
            rollout_video_aws.main()

        ecs.register_task_definition.assert_not_called()

    def test_a_new_parameter_with_a_default_needs_nothing_from_the_stack(self, release):
        cloudformation, _, _, arguments = release
        arguments.append("--apply")
        cloudformation.get_template_summary.return_value = {
            "Parameters": [*template_summary(), {"ParameterKey": "NewlyOptional", "DefaultValue": "off"}]
        }

        rollout_video_aws.main()

        sent = {item["ParameterKey"] for item in cloudformation.update_stack.call_args.kwargs["Parameters"]}
        assert "NewlyOptional" not in sent
        assert "CookieDomain" not in sent
