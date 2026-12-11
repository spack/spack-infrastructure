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


PR_BUCKET = "arn:aws:s3:::pr-binary-mirror"
PROTECTED_BUCKET = "arn:aws:s3:::protected-binary-mirror"
PR_ROLE = "arn:aws:iam::123456789012:role/PRBinaryMirrorRole"
PROTECTED_ROLE = "arn:aws:iam::123456789012:role/ProtectedBinaryMirrorRole"

TESTING_PREFIX = "testing"

# Run a test both without and with SPACK_CI_TESTING_PREFIX set
WITH_TESTING_PREFIX = pytest.mark.parametrize(
    "testing", [False, True], ids=["no-testing-prefix", "testing-prefix"]
)


def _with_testing_prefix(prefix, testing):
    """The mirror prefix a job's paths are expected under."""
    return f"{TESTING_PREFIX}/{prefix}" if testing else prefix


BUILD_JOB = {
    "CI_JOB_NAME": "pkg@1.1.1 /5vs72ju linux-ubuntu22.04-x86_64_v3 e4s",
    "SPACK_JOB_SPEC_PKG_NAME": "pkg",
    "SPACK_JOB_SPEC_PKG_VERSION": "1.1.1",
    "SPACK_JOB_SPEC_DAG_HASH": "5vs72jukadmkatqdmh5adspx4kvf7jnp",
}


@pytest.fixture()
def ci_env(monkeypatch):
    """The runner environment of a job; returns a setter for job variables."""
    for key, value in {
        "PR_BINARY_MIRROR_ROLE_ARN": PR_ROLE,
        "PROTECTED_BINARY_MIRROR_ROLE_ARN": PROTECTED_ROLE,
        "PR_BINARY_MIRROR_BUCKET_ARN": PR_BUCKET,
        "PROTECTED_BINARY_MIRROR_BUCKET_ARN": PROTECTED_BUCKET,
        "CI_JOB_ID": "11274",
        "CI_COMMIT_SHORT_SHA": "486b4e605",
        "CI_PROJECT_NAME": "spack-packages",
    }.items():
        monkeypatch.setenv(key, value)
    for key in [
        "CI_JOB_NAME",
        "SPACK_CI_CREDENTIALS_DURATION",
        "SPACK_CI_STACK_NAME",
        "SPACK_CI_TESTING_PREFIX",
        *BUILD_JOB,
    ]:
        monkeypatch.delenv(key, raising=False)

    def set_job(variables, testing=False):
        for key, value in variables.items():
            monkeypatch.setenv(key, value)
        if testing:
            monkeypatch.setenv("SPACK_CI_TESTING_PREFIX", TESTING_PREFIX)

    return set_job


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
            "project_path": "spack/spack-packages",
            "namespace_path": "spack",
            "ref": "some_feature",
            "sub": "project_path:spack/spack-packages:ref_type:branch:ref:pr1234",
            "aud": "pr_binary_mirror",
            "iat": 1516239022,
            "iss": "https://gitlab.spack.io",
        }
    )


@pytest.fixture
def protected_jwt():
    return _make_jwt(
        {
            "project_path": "spack/spack-packages",
            "namespace_path": "spack",
            "ref": "some_feature",
            "sub": "project_path:spack/spack-packages:ref_type:branch:ref:develop",
            "aud": "protected_binary_mirror",
            "iat": 1516239022,
            "iss": "https://gitlab.spack.io",
        }
    )


@pytest.fixture
def invalid_audience_jwt():
    return _make_jwt(
        {
            "project_path": "spack/spack-packages",
            "namespace_path": "spack",
            "ref": "some_feature",
            "sub": "project_path:spack/spack-packages:ref_type:branch:ref:develop",
            "aud": "unknown_audience",
            "iat": 1516239022,
            "iss": "https://gitlab.spack.io",
        }
    )


@pytest.mark.parametrize(
    "duration, expected",
    [(None, 43200), ("", 43200), ("3600", 3600), ("900", 900), ("43200", 43200)],
)
def test_credentials_duration(duration, expected, monkeypatch, ci_env, protected_jwt):
    if duration is None:
        monkeypatch.delenv("SPACK_CI_CREDENTIALS_DURATION", raising=False)
    else:
        monkeypatch.setenv("SPACK_CI_CREDENTIALS_DURATION", duration)

    request = _token_to_sts_request(protected_jwt, _decode(protected_jwt))

    assert request["DurationSeconds"] == expected


@pytest.mark.parametrize("duration, expected", [(None, 3600), ("7200", 7200)])
def test_deferred_duration(duration, expected, monkeypatch, ci_env, protected_jwt):
    if duration is None:
        monkeypatch.delenv("SPACK_CI_CREDENTIALS_DURATION", raising=False)
    else:
        monkeypatch.setenv("SPACK_CI_CREDENTIALS_DURATION", duration)

    request = _token_to_sts_request(protected_jwt, _decode(protected_jwt), 3600)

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
        {
            "sub": "project_path:spack/spack-packages:ref_type:branch:ref:pr-1>?",
            "aud": "x",
        }
    )
    assert "-" in jwt or "_" in jwt

    # decoding succeeds, so the audience check is what rejects it
    with pytest.raises(ValueError, match="Unknown audience"):
        _gitlab_token_to_credentials(jwt)


def test_gitlab_token_requires_valid_audience(invalid_audience_jwt):
    with pytest.raises(ValueError):
        _gitlab_token_to_credentials(invalid_audience_jwt)


def _decode(jwt):
    token = jwt.split(".")[1]
    token += "=" * ((4 - len(token) % 4) % 4)
    return json.loads(base64.urlsafe_b64decode(token))


# Actions each kind of statement must have; IAM ignores their order
STATEMENT_ACTIONS = {
    "write": ["s3:PutObject", "s3:DeleteObject", "s3:AbortMultipartUpload"],
    "list": ["s3:ListBucket"],
}


def _statements(policy):
    """Sort a session policy's statements by kind, failing on any we don't expect.

    Returns only the kinds present, so each test states which it expects.
    """
    found = {}
    for statement in json.loads(policy)["Statement"]:
        # IAM takes a single Action as a string or a list
        actions = statement["Action"]
        actions = [actions] if isinstance(actions, str) else actions

        if "s3:PutObject" in actions:
            kind = "write"
        elif actions == ["s3:ListBucket"]:
            kind = "list"
        else:
            pytest.fail(f"Unexpected statement: {statement}")

        assert kind not in found, f"More than one {kind} statement"
        assert statement["Effect"] == "Allow"
        # sorted() ignores order but still catches duplicates
        assert sorted(actions) == sorted(STATEMENT_ACTIONS[kind])
        found[kind] = statement
    return found


def _policy(jwt):
    return _statements(_token_to_sts_request(jwt, _decode(jwt))["Policy"])


MIRRORS = [
    (lazy_fixture("pr_jwt"), PR_BUCKET, "spack-packages/some_feature"),
    (lazy_fixture("protected_jwt"), PROTECTED_BUCKET, "some_feature"),
]

REINDEX_JOB = {"CI_JOB_NAME": "rebuild-index"}
SIGN_JOB = {"CI_JOB_NAME": "sign-pkgs"}
GENERATE_JOB = {"CI_JOB_NAME": "e4s-generate"}

# Only the tutorial stack still pushes to its own "<mirror>/<stack>" prefix;
# every other stack, like e4s, pushes to the top-level mirror only.
WITH_STACK = pytest.mark.parametrize("stack", ["e4s", "tutorial"])


def _mirror_prefixes(prefix, stack):
    """The mirror prefixes a job on this stack may use."""
    return [prefix, f"{prefix}/{stack}"] if stack == "tutorial" else [prefix]


def _expected_writes(bucket, prefix, stack, paths, top_level_only=()):
    """`paths` under every mirror prefix of the stack, plus `top_level_only` paths."""
    return sorted(
        [
            f"{bucket}/{mirror}/{path}"
            for mirror in _mirror_prefixes(prefix, stack)
            for path in paths
        ]
        + [f"{bucket}/{prefix}/{path}" for path in top_level_only]
    )


# Every job may write these
SHARED_WRITES = ["blobs/*", "v3/layout.json", "v3/manifests/key/*"]


def _assert_reads_limited_to_mirror(policy, bucket, prefix, stack):
    """Every job may list only its own mirror prefixes."""
    list_bucket = policy["list"]
    assert list_bucket["Resource"] == bucket
    list_prefixes = [f"{mirror}/*" for mirror in _mirror_prefixes(prefix, stack)]

    assert sorted(list_bucket["Condition"]["StringLike"]["s3:prefix"]) == sorted(
        list_prefixes
    )


# The write lists below are compared in order: pre_build.py sorts them so the
# policy text is stable.


@WITH_TESTING_PREFIX
@WITH_STACK
@pytest.mark.parametrize("jwt, bucket, prefix", MIRRORS, ids=["pr", "protected"])
def test_build_job_policy(jwt, bucket, prefix, stack, testing, ci_env):
    """A build job may push blobs, keys and its own spec manifest, nothing else."""
    ci_env({**BUILD_JOB, "SPACK_CI_STACK_NAME": stack}, testing)
    policy = _policy(jwt)
    prefix = _with_testing_prefix(prefix, testing)

    assert set(policy) == {"write", "list"}
    assert policy["write"]["Resource"] == _expected_writes(
        bucket,
        prefix,
        stack,
        SHARED_WRITES
        + [
            "v3/manifests/spec/pkg/"
            "pkg-1.1.1-5vs72jukadmkatqdmh5adspx4kvf7jnp.spec.manifest.json"
        ],
    )
    _assert_reads_limited_to_mirror(policy, bucket, prefix, stack)


@WITH_TESTING_PREFIX
@WITH_STACK
@pytest.mark.parametrize("jwt, bucket, prefix", MIRRORS, ids=["pr", "protected"])
def test_reindex_job_policy(jwt, bucket, prefix, stack, testing, ci_env):
    """The reindex job may push its stack's view index, but no spec manifests."""
    ci_env({**REINDEX_JOB, "SPACK_CI_STACK_NAME": stack}, testing)
    policy = _policy(jwt)
    prefix = _with_testing_prefix(prefix, testing)

    assert set(policy) == {"write", "list"}
    assert policy["write"]["Resource"] == _expected_writes(
        bucket,
        prefix,
        stack,
        SHARED_WRITES + ["v3/manifests/index/index.manifest.json"],
        # the stack's view index lives only in the top-level mirror
        top_level_only=[f"v3/manifests/index/{stack}/index.manifest.json"],
    )
    _assert_reads_limited_to_mirror(policy, bucket, prefix, stack)


@WITH_TESTING_PREFIX
@WITH_STACK
@pytest.mark.parametrize("jwt, bucket, prefix", MIRRORS, ids=["pr", "protected"])
def test_sign_job_policy(jwt, bucket, prefix, stack, testing, ci_env):
    """The signing job may write any spec manifest, but never the index."""
    ci_env({**SIGN_JOB, "SPACK_CI_STACK_NAME": stack}, testing)
    policy = _policy(jwt)
    prefix = _with_testing_prefix(prefix, testing)

    assert set(policy) == {"write", "list"}
    assert policy["write"]["Resource"] == _expected_writes(
        bucket, prefix, stack, SHARED_WRITES + ["v3/manifests/spec/*"]
    )
    _assert_reads_limited_to_mirror(policy, bucket, prefix, stack)


@WITH_TESTING_PREFIX
@WITH_STACK
@pytest.mark.parametrize("jwt, bucket, prefix", MIRRORS, ids=["pr", "protected"])
def test_generate_job_policy(jwt, bucket, prefix, stack, testing, ci_env):
    """Any other job, like generate, gets only the writes every job shares."""
    ci_env({**GENERATE_JOB, "SPACK_CI_STACK_NAME": stack}, testing)
    policy = _policy(jwt)
    prefix = _with_testing_prefix(prefix, testing)

    assert set(policy) == {"write", "list"}
    assert policy["write"]["Resource"] == _expected_writes(
        bucket, prefix, stack, SHARED_WRITES
    )
    _assert_reads_limited_to_mirror(policy, bucket, prefix, stack)


@WITH_TESTING_PREFIX
@pytest.mark.parametrize(
    "version, manifest",
    [
        # Spack's format_path() turns "=" into "_"
        ("git.abc123=1.2", "pkg-git.abc123_1.2-5vs72jukadmkatqdmh5adspx4kvf7jnp"),
        ("1.0+local", "pkg-1.0+local-5vs72jukadmkatqdmh5adspx4kvf7jnp"),
        # wildcards and separators can't widen the resource
        ("*/../*", "pkg-__..__-5vs72jukadmkatqdmh5adspx4kvf7jnp"),
    ],
)
def test_policy_spec_manifest_name_matches_spack(
    version, manifest, testing, ci_env, protected_jwt
):
    ci_env({**BUILD_JOB, "SPACK_JOB_SPEC_PKG_VERSION": version}, testing)
    write = _policy(protected_jwt)["write"]
    prefix = _with_testing_prefix("some_feature", testing)

    spec_writes = [r for r in write["Resource"] if "/v3/manifests/spec/" in r]
    assert spec_writes == [
        f"{PROTECTED_BUCKET}/{prefix}/v3/manifests/spec/pkg/{manifest}.spec.manifest.json",
    ]


@WITH_TESTING_PREFIX
@pytest.mark.parametrize(
    "stack",
    [
        "tutorial",
        "e4s",
        "build_systems",
        "e4s-neoverse-v2",
        # no view: the top-level index
        None,
        "None",
    ],
)
def test_policy_reindex_writes_stack_index(stack, testing, ci_env, protected_jwt):
    index = "index.manifest.json"

    ci_env({"CI_JOB_NAME": "rebuild-index"}, testing)
    if stack is not None:
        ci_env({"SPACK_CI_STACK_NAME": stack})
    write = _policy(protected_jwt)["write"]
    prefix = _with_testing_prefix("some_feature", testing)

    expected = [f"{PROTECTED_BUCKET}/{prefix}/v3/manifests/index/{index}"]
    if stack and stack != "None":
        # every stack gets its view index in the top-level mirror
        expected.append(
            f"{PROTECTED_BUCKET}/{prefix}/v3/manifests/index/{stack}/{index}"
        )
    if stack == "tutorial":
        # only the tutorial also indexes its own stack-prefixed mirror
        expected.append(
            f"{PROTECTED_BUCKET}/{prefix}/{stack}/v3/manifests/index/{index}"
        )

    index_writes = [r for r in write["Resource"] if "/v3/manifests/index/" in r]
    assert index_writes == sorted(expected)


@pytest.mark.parametrize("stack", ["*", "e4s/*", "../e4s", "E4S"])
def test_policy_rejects_invalid_stack(stack, ci_env, protected_jwt):
    ci_env({"CI_JOB_NAME": "rebuild-index", "SPACK_CI_STACK_NAME": stack})
    with pytest.raises(ValueError, match="SPACK_CI_STACK_NAME"):
        _policy(protected_jwt)


@pytest.mark.parametrize(
    "variables",
    [
        {"SPACK_JOB_SPEC_PKG_NAME": "pkg/*"},
        {"SPACK_JOB_SPEC_PKG_NAME": ""},
        {"SPACK_JOB_SPEC_PKG_VERSION": ""},
        {"SPACK_JOB_SPEC_DAG_HASH": "*"},
    ],
)
def test_policy_rejects_invalid_spec_variables(variables, ci_env, protected_jwt):
    ci_env({**BUILD_JOB, **variables})
    with pytest.raises(ValueError, match="invalid strings"):
        _policy(protected_jwt)


# STS rejects a session policy longer than this many characters with HTTP 400
MAX_SESSION_POLICY_LENGTH = 2048

# The longest values a real job is expected to have
LONGEST_PR_REF = "pr12345_" + "some-very-long-descriptive-feature-branch-name"
LONGEST_PROTECTED_REF = "releases/v1.10"
LONGEST_TESTING_PREFIX = "testing-pipeline-1234567"
LONGEST_BUILD_JOB = {
    "CI_JOB_NAME": "py-tensorflow-probability@0.24.0 /abcdefg e4s",
    "SPACK_JOB_SPEC_PKG_NAME": "py-tensorflow-probability",
    "SPACK_JOB_SPEC_PKG_VERSION": "git.0123456789abcdef0123456789abcdef01234567=0.24.0",
    "SPACK_JOB_SPEC_DAG_HASH": "5vs72jukadmkatqdmh5adspx4kvf7jnp",
}


@pytest.mark.parametrize(
    "aud, ref",
    [
        ("pr_binary_mirror", LONGEST_PR_REF),
        ("protected_binary_mirror", LONGEST_PROTECTED_REF),
    ],
    ids=["pr", "protected"],
)
@pytest.mark.parametrize(
    "job",
    [LONGEST_BUILD_JOB, {"CI_JOB_NAME": "rebuild-index"}, {"CI_JOB_NAME": "sign-pkgs"}],
    ids=["build", "rebuild-index", "sign-pkgs"],
)
# tutorial doubles the policy with its stack-prefixed mirror; e4s does not
@WITH_STACK
def test_policy_worst_case_length(aud, ref, job, stack, ci_env, monkeypatch):
    # Use the real bucket names, since every resource repeats the bucket ARN
    monkeypatch.setenv("PR_BINARY_MIRROR_BUCKET_ARN", "arn:aws:s3:::spack-binaries-prs")
    monkeypatch.setenv(
        "PROTECTED_BINARY_MIRROR_BUCKET_ARN", "arn:aws:s3:::spack-binaries"
    )
    ci_env(
        {
            **job,
            "SPACK_CI_STACK_NAME": stack,
            "SPACK_CI_TESTING_PREFIX": LONGEST_TESTING_PREFIX,
        }
    )
    jwt = _make_jwt(
        {
            "project_path": "spack/spack-packages",
            "namespace_path": "spack",
            "ref": ref,
            "aud": aud,
        }
    )

    policy = _token_to_sts_request(jwt, _decode(jwt))["Policy"]

    assert len(policy) <= MAX_SESSION_POLICY_LENGTH, (
        f"session policy is {len(policy)} characters, "
        f"STS allows {MAX_SESSION_POLICY_LENGTH}:\n{policy}"
    )


@pytest.mark.parametrize(
    "jwt, variable",
    [
        (lazy_fixture("pr_jwt"), "PR_BINARY_MIRROR_BUCKET_ARN"),
        (lazy_fixture("protected_jwt"), "PROTECTED_BINARY_MIRROR_BUCKET_ARN"),
    ],
    ids=["pr", "protected"],
)
def test_requires_bucket_arn(jwt, variable, ci_env, monkeypatch):
    monkeypatch.delenv(variable)
    ci_env(BUILD_JOB)
    with pytest.raises(KeyError, match=variable):
        _token_to_sts_request(jwt, _decode(jwt))


@pytest.mark.parametrize(
    "jwt, expected_role_arn",
    [
        (lazy_fixture("pr_jwt"), PR_ROLE),
        (lazy_fixture("protected_jwt"), PROTECTED_ROLE),
    ],
    ids=["pr", "protected"],
)
@pytest.mark.parametrize(
    "job",
    [BUILD_JOB, REINDEX_JOB, SIGN_JOB, GENERATE_JOB],
    ids=["build", "reindex", "sign", "generate"],
)
@WITH_TESTING_PREFIX
def test_gitlab_token_to_credentials(
    jwt, expected_role_arn, job, testing, ci_env, mocker
):
    # STS is the external boundary
    mocker.patch("urllib.request.urlopen", return_value=MockResponse(200))
    request = mocker.patch("urllib.request.Request")
    ci_env(job, testing)

    _gitlab_token_to_credentials(jwt)

    assert request.call_count == 1
    qs = urllib.parse.parse_qs(request.call_args_list[0].args[0].split("?")[1])
    assert qs["RoleArn"][0] == expected_role_arn
    # the policy STS receives is the one built for this job
    assert _statements(qs["Policy"][0]) == _policy(jwt)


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
