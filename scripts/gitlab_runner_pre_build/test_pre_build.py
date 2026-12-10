import base64
import json
import os
import pathlib
import subprocess
import sys
import time
import urllib.parse
import urllib.error
import pytest
from pytest_lazyfixture import lazy_fixture

from .pre_build import (
    _gitlab_token_to_credentials,
    _durable_assume_role_request,
    _token_to_sts_request,
    _default_duration,
)

PRE_BUILD = pathlib.Path(__file__).resolve().parent / "pre_build.py"


@pytest.fixture()
def ci_rebuild_env(mocker):
    mocker.patch(
        "os.environ",
        {
            "PR_BINARY_MIRROR_ROLE_ARN": "arn:aws:iam::123456789012:role/PRBinaryMirrorRole",
            "PROTECTED_BINARY_MIRROR_ROLE_ARN": "arn:aws:iam::123456789012:role/ProtectedBinaryMirrorRole",
            "PR_BINARY_MIRROR_BUCKET_ARN": "arn:aws:s3:::pr-binary-mirror",
            "PROTECTED_BINARY_MIRROR_BUCKET_ARN": "arn:aws:s3:::protected-binary-mirror",
            "CI_JOB_NAME": "Build Spec pkg@1.8.3 /5vs72jukadmkatqdmh5adspx4kvf7jnp Spack Stack Name",
            "CI_JOB_ID": "11274",
            "CI_COMMIT_SHORT_SHA": "486b4e605",
            "CI_PROJECT_NAME": "spack",
            "CI_COMMIT_REF_NAME": "some_feature",
            "SPACK_JOB_SPEC_PKG_NAME": "pkg",
            "SPACK_JOB_SPEC_PKG_VERSION": "1.1.1",
            "SPACK_JOB_SPEC_DAG_HASH": "5vs72jukadmkatqdmh5adspx4kvf7jnp",
        },
    )


@pytest.fixture()
def ci_reindex_env(mocker):
    mocker.patch(
        "os.environ",
        {
            "PR_BINARY_MIRROR_ROLE_ARN": "arn:aws:iam::123456789012:role/PRBinaryMirrorRole",
            "PROTECTED_BINARY_MIRROR_ROLE_ARN": "arn:aws:iam::123456789012:role/ProtectedBinaryMirrorRole",
            "PR_BINARY_MIRROR_BUCKET_ARN": "arn:aws:s3:::pr-binary-mirror",
            "PROTECTED_BINARY_MIRROR_BUCKET_ARN": "arn:aws:s3:::protected-binary-mirror",
            "CI_JOB_NAME": "rebuild-index",
            "CI_JOB_ID": "11274",
            "CI_COMMIT_SHORT_SHA": "486b4e605",
            "CI_PROJECT_NAME": "spack",
            "CI_COMMIT_REF_NAME": "some_feature",
        },
    )


@pytest.fixture()
def ci_generate_env(mocker):
    mocker.patch(
        "os.environ",
        {
            "PR_BINARY_MIRROR_ROLE_ARN": "arn:aws:iam::123456789012:role/PRBinaryMirrorRole",
            "PROTECTED_BINARY_MIRROR_ROLE_ARN": "arn:aws:iam::123456789012:role/ProtectedBinaryMirrorRole",
            "PR_BINARY_MIRROR_BUCKET_ARN": "arn:aws:s3:::pr-binary-mirror",
            "PROTECTED_BINARY_MIRROR_BUCKET_ARN": "arn:aws:s3:::protected-binary-mirror",
            "CI_JOB_NAME": "stack-generate",
            "CI_JOB_ID": "11274",
            "CI_COMMIT_SHORT_SHA": "486b4e605",
            "CI_PROJECT_NAME": "spack",
            "CI_COMMIT_REF_NAME": "some_feature",
        },
    )


@pytest.fixture()
def ci_sign_env(mocker):
    mocker.patch(
        "os.environ",
        {
            "PR_BINARY_MIRROR_ROLE_ARN": "arn:aws:iam::123456789012:role/PRBinaryMirrorRole",
            "PROTECTED_BINARY_MIRROR_ROLE_ARN": "arn:aws:iam::123456789012:role/ProtectedBinaryMirrorRole",
            "PR_BINARY_MIRROR_BUCKET_ARN": "arn:aws:s3:::pr-binary-mirror",
            "PROTECTED_BINARY_MIRROR_BUCKET_ARN": "arn:aws:s3:::protected-binary-mirror",
            "CI_JOB_NAME": "sign-pkgs",
            "CI_JOB_ID": "11274",
            "CI_COMMIT_SHORT_SHA": "486b4e605",
            "CI_PROJECT_NAME": "spack",
            "CI_COMMIT_REF_NAME": "some_feature",
        },
    )


class MockResponse:
    def __init__(self, code):
        self.code = code

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def getcode(self):
        return self.code

    def read(self):
        return b'{"AssumeRoleWithWebIdentityResponse":{"AssumeRoleWithWebIdentityResult":{"Credentials":{}}}}'


@pytest.fixture
def pr_jwt():
    return _make_jwt(
        {
            "project_path": "spack/packages",
            "namespace_path": "spack",
            "ref": "some_feature",
            "sub": "project_path:spack/packages:ref_type:branch:ref:pr1234",
            "aud": "pr_binary_mirror",
            "iat": 1516239022,
            "iss": "https://gitlab.spack.io",
        }
    )


@pytest.fixture
def protected_jwt():
    return _make_jwt(
        {
            "project_path": "spack/packages",
            "namespace_path": "spack",
            "ref": "some_feature",
            "sub": "project_path:spack/packages:ref_type:branch:ref:develop",
            "aud": "protected_binary_mirror",
            "iat": 1516239022,
            "iss": "https://gitlab.spack.io",
        }
    )


@pytest.fixture
def invalid_audience_jwt():
    return _make_jwt(
        {
            "project_path": "spack/packages",
            "namespace_path": "spack",
            "ref": "some_feature",
            "sub": "project_path:spack/packages:ref_type:branch:ref:develop",
            "aud": "unknown_audience",
            "iat": 1516239022,
            "iss": "https://gitlab.spack.io",
        }
    )


@pytest.mark.parametrize(
    "duration, expected",
    [(None, 43200), ("", 43200), ("3600", 3600), ("900", 900), ("43200", 43200)],
)
def test_credentials_duration(
    duration, expected, monkeypatch, ci_rebuild_env, protected_jwt
):
    if duration is None:
        monkeypatch.delenv("SPACK_CI_CREDENTIALS_DURATION", raising=False)
    else:
        monkeypatch.setenv("SPACK_CI_CREDENTIALS_DURATION", duration)

    token = protected_jwt.split(".")[1]
    token += "=" * ((4 - len(token) % 4) % 4)
    token = json.loads(base64.urlsafe_b64decode(token))
    request = _token_to_sts_request(protected_jwt, token)

    assert request["DurationSeconds"] == expected


@pytest.mark.parametrize("duration, expected", [(None, 3600), ("7200", 7200)])
def test_deferred_duration(
    duration, expected, monkeypatch, ci_rebuild_env, protected_jwt
):
    if duration is None:
        monkeypatch.delenv("SPACK_CI_CREDENTIALS_DURATION", raising=False)
    else:
        monkeypatch.setenv("SPACK_CI_CREDENTIALS_DURATION", duration)

    token = protected_jwt.split(".")[1]
    token += "=" * ((4 - len(token) % 4) % 4)
    token = json.loads(base64.urlsafe_b64decode(token))
    request = _token_to_sts_request(protected_jwt, token, 3600)

    assert request["DurationSeconds"] == expected


@pytest.mark.parametrize("duration", ["899", "43201", "one hour"])
def test_credentials_duration_invalid(duration, monkeypatch):
    monkeypatch.setenv(
        "PROTECTED_BINARY_MIRROR_ROLE_ARN", "arn:aws:iam::123456789012:role/R"
    )
    monkeypatch.setenv("CI_JOB_ID", "11274")
    monkeypatch.setenv("CI_COMMIT_SHORT_SHA", "486b4e605")
    monkeypatch.setenv("SPACK_CI_CREDENTIALS_DURATION", duration)

    with pytest.raises(ValueError):
        _token_to_sts_request("jwt", {"aud": "protected_binary_mirror"})


def _make_jwt(payload):
    # JWTs use unpadded URL-safe base64; the signature isn't checked here
    encoded = (
        base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    )
    return f"header.{encoded}.signature"


def test_gitlab_token_expired():
    jwt = _make_jwt({"aud": "protected_binary_mirror", "exp": int(time.time()) - 60})

    with pytest.raises(ValueError, match="expired"):
        _gitlab_token_to_credentials(jwt)


def test_gitlab_token_urlsafe_payload():
    jwt = _make_jwt(
        {"sub": "project_path:spack/packages:ref_type:branch:ref:pr-1>?", "aud": "x"}
    )
    assert "-" in jwt or "_" in jwt

    # decoding succeeds, so the audience check is what rejects it
    with pytest.raises(ValueError, match="Unknown audience"):
        _gitlab_token_to_credentials(jwt)


def test_gitlab_token_requires_valid_audience(invalid_audience_jwt):
    with pytest.raises(ValueError):
        _gitlab_token_to_credentials(invalid_audience_jwt)


@pytest.mark.parametrize(
    "jwt, access_type, expected_role_arn",
    [
        (
            lazy_fixture("pr_jwt"),
            "pr",
            "arn:aws:iam::123456789012:role/PRBinaryMirrorRole",
        ),
        (
            lazy_fixture("protected_jwt"),
            "protected",
            "arn:aws:iam::123456789012:role/ProtectedBinaryMirrorRole",
        ),
    ],
)
def test_gitlab_token_to_build_credentials_rebuild(
    jwt, access_type, expected_role_arn, ci_rebuild_env, mocker
):
    mocker.patch("urllib.request.urlopen", return_value=MockResponse(200))
    request = mocker.patch("urllib.request.Request")

    _gitlab_token_to_credentials(jwt)

    assert request.call_count == 1
    qs = urllib.parse.parse_qs(request.call_args_list[0].args[0].split("?")[1])
    assert qs["RoleArn"][0] == expected_role_arn
    assert "Policy" in qs

    bucket_prefix = os.environ[f"{access_type.upper()}_BINARY_MIRROR_BUCKET_ARN"]
    mirror_prefix = "packages/some_feature" if access_type == "pr" else "some_feature"
    for policy in json.loads(qs["Policy"][0])["Statement"]:
        if "s3:PutObject" in policy["Action"]:
            assert len(policy["Resource"]) == 4
            for resource in policy["Resource"]:
                assert resource.startswith(bucket_prefix)
                assert "index.manifest.json" not in resource
            assert any(
                resource.endswith(
                    "pkg-1.1.1-5vs72jukadmkatqdmh5adspx4kvf7jnp.spec.manifest.json"
                )
                for resource in policy["Resource"]
            ), ", ".join(policy["Resource"])
        elif "s3:Get*" in policy["Action"]:
            assert all(action in ("s3:Get*", "s3:List*") for action in policy["Action"])
        elif policy["Action"] == "s3:ListBucket":
            for resource in policy["Condition"]["StringLike"]["s3:prefix"]:
                assert resource.startswith(mirror_prefix)
        else:
            assert False, "Unexpected policy"


@pytest.mark.parametrize(
    "jwt, access_type, expected_role_arn",
    [
        (
            lazy_fixture("pr_jwt"),
            "pr",
            "arn:aws:iam::123456789012:role/PRBinaryMirrorRole",
        ),
        (
            lazy_fixture("protected_jwt"),
            "protected",
            "arn:aws:iam::123456789012:role/ProtectedBinaryMirrorRole",
        ),
    ],
)
def test_gitlab_token_to_build_credentials_reindex(
    jwt, access_type, expected_role_arn, ci_reindex_env, mocker
):
    mocker.patch("urllib.request.urlopen", return_value=MockResponse(200))
    request = mocker.patch("urllib.request.Request")

    _gitlab_token_to_credentials(jwt)

    assert request.call_count == 1
    qs = urllib.parse.parse_qs(request.call_args_list[0].args[0].split("?")[1])
    assert qs["RoleArn"][0] == expected_role_arn
    assert "Policy" in qs

    bucket_prefix = os.environ[f"{access_type.upper()}_BINARY_MIRROR_BUCKET_ARN"]
    mirror_prefix = "packages/some_feature" if access_type == "pr" else "some_feature"
    for policy in json.loads(qs["Policy"][0])["Statement"]:
        if "s3:PutObject" in policy["Action"]:
            assert len(policy["Resource"]) == 4
            for resource in policy["Resource"]:
                assert resource.startswith(bucket_prefix)
            assert any(
                resource.endswith("index.manifest.json")
                for resource in policy["Resource"]
            )
        elif "s3:Get*" in policy["Action"]:
            assert all(action in ("s3:Get*", "s3:List*") for action in policy["Action"])
        elif policy["Action"] == "s3:ListBucket":
            for resource in policy["Condition"]["StringLike"]["s3:prefix"]:
                assert resource.startswith(mirror_prefix)
        else:
            assert False, "Unexpected policy"


@pytest.mark.parametrize(
    "jwt, access_type, expected_role_arn",
    [
        (
            lazy_fixture("pr_jwt"),
            "pr",
            "arn:aws:iam::123456789012:role/PRBinaryMirrorRole",
        ),
        (
            lazy_fixture("protected_jwt"),
            "protected",
            "arn:aws:iam::123456789012:role/ProtectedBinaryMirrorRole",
        ),
    ],
)
def test_gitlab_token_to_build_credentials_generate(
    jwt, access_type, expected_role_arn, ci_generate_env, mocker
):
    mocker.patch("urllib.request.urlopen", return_value=MockResponse(200))
    request = mocker.patch("urllib.request.Request")

    _gitlab_token_to_credentials(jwt)

    assert request.call_count == 1
    qs = urllib.parse.parse_qs(request.call_args_list[0].args[0].split("?")[1])
    assert qs["RoleArn"][0] == expected_role_arn
    assert "Policy" in qs

    bucket_prefix = os.environ[f"{access_type.upper()}_BINARY_MIRROR_BUCKET_ARN"]
    mirror_prefix = "packages/some_feature" if access_type == "pr" else "some_feature"
    for policy in json.loads(qs["Policy"][0])["Statement"]:
        if "s3:PutObject" in policy["Action"]:
            assert len(policy["Resource"]) == 3
            for resource in policy["Resource"]:
                assert resource.startswith(bucket_prefix)
        elif "s3:Get*" in policy["Action"]:
            assert all(action in ("s3:Get*", "s3:List*") for action in policy["Action"])
        elif policy["Action"] == "s3:ListBucket":
            for resource in policy["Condition"]["StringLike"]["s3:prefix"]:
                assert resource.startswith(mirror_prefix)
        else:
            assert False, "Unexpected policy"


@pytest.mark.parametrize(
    "jwt, access_type, expected_role_arn",
    [
        (
            lazy_fixture("protected_jwt"),
            "protected",
            "arn:aws:iam::123456789012:role/ProtectedBinaryMirrorRole",
        ),
    ],
)
def test_gitlab_token_to_build_credentials_sign(
    jwt, access_type, expected_role_arn, ci_sign_env, mocker
):
    mocker.patch("urllib.request.urlopen", return_value=MockResponse(200))
    request = mocker.patch("urllib.request.Request")

    _gitlab_token_to_credentials(jwt)

    assert request.call_count == 1
    qs = urllib.parse.parse_qs(request.call_args_list[0].args[0].split("?")[1])
    assert qs["RoleArn"][0] == expected_role_arn
    assert "Policy" in qs

    bucket_arn = os.environ[f"{access_type.upper()}_BINARY_MIRROR_BUCKET_ARN"]
    mirror_prefix = "packages/some_feature" if access_type == "pr" else "some_feature"
    statements = json.loads(qs["Policy"][0])["Statement"]

    write_statements = [s for s in statements if "s3:PutObject" in s["Action"]]
    assert len(write_statements) == 1
    # signing rewrites every spec manifest and pushes keys, but never touches the index
    assert set(write_statements[0]["Resource"]) == {
        f"{bucket_arn}/{mirror_prefix}/blobs/*",
        f"{bucket_arn}/{mirror_prefix}/v3/layout.json",
        f"{bucket_arn}/{mirror_prefix}/v3/manifests/key/*",
        f"{bucket_arn}/{mirror_prefix}/v3/manifests/spec/*",
    }


@pytest.mark.parametrize(
    ("flaky_exception"),
    [
        urllib.error.HTTPError("someurl", 400, "Internal Server Error", None, None),
        urllib.error.URLError("a timeout"),
    ],
    ids=["HTTPError", "URLError"],
)
def test_assume_role_request_eventually_succeeds(mocker, flaky_exception):
    def flaky_urlopen(*args, **kwargs):
        if not flaky_urlopen.has_failed:
            flaky_urlopen.has_failed = True
            raise flaky_exception
        else:
            return MockResponse(200)

    flaky_urlopen.has_failed = False

    mocker.patch("urllib.request.urlopen", side_effect=flaky_urlopen)
    mocker.patch("urllib.request.Request")
    mocker.patch("time.sleep", side_effect=lambda x: None)

    _durable_assume_role_request({})


def test_assume_role_request_fails(mocker):
    def failing_urlopen(*args, **kwargs):
        raise urllib.error.HTTPError(
            "someurl", 400, "Internal Server Error", None, None
        )

    mocker.patch("urllib.request.urlopen", side_effect=failing_urlopen)
    mocker.patch("urllib.request.Request")
    mocker.patch("time.sleep", side_effect=lambda x: None)

    with pytest.raises(Exception, match="Failed to assume role"):
        _durable_assume_role_request({})


def test_assume_role_request_doesnt_retry_true_errors(mocker):
    def failing_urlopen(*args, **kwargs):
        raise urllib.error.HTTPError("someurl", 403, "Forbidden", None, None)

    mocker.patch("urllib.request.urlopen", side_effect=failing_urlopen)
    mocker.patch("urllib.request.Request")
    sleep = mocker.spy(time, "sleep")

    with pytest.raises(Exception):
        _durable_assume_role_request({})

    assert sleep.call_count == 0


def _run_pre_build(env, *args):
    return subprocess.run(
        [sys.executable, "-I", str(PRE_BUILD), *args],
        env={"PATH": os.environ.get("PATH", ""), **env},
        capture_output=True,
        text=True,
    )


# expired tokens fail before any network call, showing whether credentials were attempted
EXPIRED = _make_jwt({"aud": "protected_binary_mirror", "exp": int(time.time()) - 60})


@pytest.mark.parametrize("value, expected", [("1", 3600), ("", 43200), (None, 43200)])
def test_default_duration(value, expected, monkeypatch):
    if value is None:
        monkeypatch.delenv("SPACK_CI_DEFER_CREDENTIALS", raising=False)
    else:
        monkeypatch.setenv("SPACK_CI_DEFER_CREDENTIALS", value)
    assert _default_duration() == expected


@pytest.mark.parametrize("value", ["1", "true", "TRUE", "yes"])
def test_deferred_skips_credentials(value):
    result = _run_pre_build(
        {"GITLAB_OIDC_TOKEN": EXPIRED, "SPACK_CI_DEFER_CREDENTIALS": value}
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == ""
    assert "skipping credentials" in result.stderr


def test_no_defer_gets_credentials_when_deferred():
    result = _run_pre_build(
        {"GITLAB_OIDC_TOKEN": EXPIRED, "SPACK_CI_DEFER_CREDENTIALS": "1"}, "--no-defer"
    )
    assert result.returncode != 0
    assert "expired" in result.stderr


@pytest.mark.parametrize("value", ["", "0", "false", "no"])
def test_not_deferred_gets_credentials(value):
    result = _run_pre_build(
        {"GITLAB_OIDC_TOKEN": EXPIRED, "SPACK_CI_DEFER_CREDENTIALS": value}
    )
    assert result.returncode != 0
    assert "expired" in result.stderr
