import copy

import pytest

from scripts.configure_video_web import configure

IMAGE = "501588779980.dkr.ecr.eu-west-2.amazonaws.com/backend@sha256:" + "a" * 64


def payload():
    return {
        "family": "web",
        "revision": 7,
        "taskDefinitionArn": "read-only-arn",
        "taskRoleArn": "keep-task-role",
        "executionRoleArn": "keep-execution-role",
        "containerDefinitions": [
            {
                "name": "web",
                "image": "old",
                "entryPoint": ["bash", "scripts/render-start.sh"],
                "environment": [
                    {"name": "DATABASE_URL", "value": "keep-database"},
                    {"name": "S3_BUCKET_NAME", "value": "keep-old-media"},
                    {"name": "CLOUDFRONT_PRIVATE_KEY", "value": "remove-plaintext"},
                ],
                "secrets": [
                    {"name": "POSTMARK_SERVER_TOKEN", "valueFrom": "keep-email-secret"},
                    {"name": "CLOUDFRONT_DOMAIN", "valueFrom": "remove-old-domain"},
                ],
                "healthCheck": {"command": ["CMD", "existing-probe"]},
            }
        ],
    }


def outputs():
    return {
        "VideoBucketName": "new-video",
        "CloudFrontDomain": "media.dev.example.test",
        "CloudFrontKeyPairId": "public-key-id",
        "SigningSecretArn": "private-key-secret-arn",
    }


def run(task=None, **kwargs):
    return configure(
        task or payload(),
        outputs(),
        container_name="web",
        region="eu-west-2",
        api_host=kwargs.get("api_host", "api.dev.example.test"),
        image=kwargs.get("image", IMAGE),
    )


def test_web_update_preserves_existing_media_database_roles_and_secrets():
    original = payload()
    result = run(copy.deepcopy(original))
    container = result["containerDefinitions"][0]
    environment = {item["name"]: item["value"] for item in container["environment"]}
    secrets = {item["name"]: item["valueFrom"] for item in container["secrets"]}
    assert environment["DATABASE_URL"] == "keep-database"
    assert environment["S3_BUCKET_NAME"] == "keep-old-media"
    assert environment["VIDEO_S3_BUCKET_NAME"] == "new-video"
    assert environment["RUN_WORKER_IN_WEB"] == "false"
    assert "CLOUDFRONT_PRIVATE_KEY" not in environment
    assert secrets == {
        "POSTMARK_SERVER_TOKEN": "keep-email-secret",
        "CLOUDFRONT_PRIVATE_KEY": "private-key-secret-arn",
    }
    assert result["taskRoleArn"] == original["taskRoleArn"]
    assert result["executionRoleArn"] == original["executionRoleArn"]
    assert container["healthCheck"] == original["containerDefinitions"][0]["healthCheck"]
    assert container["command"][0] == "gunicorn"
    assert "entryPoint" not in container
    assert "revision" not in result and "taskDefinitionArn" not in result


def test_mutable_image_and_missing_container_are_rejected():
    with pytest.raises(ValueError, match="immutable"):
        run(image="backend:latest")
    task = payload()
    task["containerDefinitions"][0]["name"] = "different"
    with pytest.raises(ValueError, match="existing web"):
        run(task)


def test_the_access_log_records_the_path_without_the_pass_in_the_query_string():
    command = run()["containerDefinitions"][0]["command"]

    assert "--access-logformat" in command
    log_format = command[command.index("--access-logformat") + 1]
    assert "%(U)s" in log_format
    assert "%(r)s" not in log_format
    assert "%(q)s" not in log_format


def test_no_cloudfront_cookie_setting_is_written_any_more():
    container = run()["containerDefinitions"][0]

    environment = {item["name"]: item["value"] for item in container["environment"]}
    assert not [name for name in environment if "COOKIE" in name]


def test_the_api_host_the_player_comes_back_to_is_set_when_it_is_missing():
    container = run()["containerDefinitions"][0]

    environment = {item["name"]: item["value"] for item in container["environment"]}
    assert environment["BACKEND_BASE_URL"] == "https://api.dev.example.test/"


def test_an_api_host_that_disagrees_with_the_existing_one_is_rejected():
    task = payload()
    task["containerDefinitions"][0]["environment"].append(
        {"name": "BACKEND_BASE_URL", "value": "https://api.somewhere-else.test/"}
    )

    with pytest.raises(ValueError, match="BACKEND_BASE_URL"):
        run(task)


def test_an_api_host_already_set_correctly_is_left_as_it_is():
    task = payload()
    task["containerDefinitions"][0]["environment"].append(
        {"name": "BACKEND_BASE_URL", "value": "https://api.dev.example.test"}
    )

    container = run(task)["containerDefinitions"][0]

    environment = {item["name"]: item["value"] for item in container["environment"]}
    assert environment["BACKEND_BASE_URL"] == "https://api.dev.example.test"
