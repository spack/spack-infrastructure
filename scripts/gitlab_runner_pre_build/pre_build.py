"""
This script is responsible for taking the GITLAB_OIDC_TOKEN from the environment and
exchanging it for temporary AWS credentials. These credentials are then printed to stdout to be
sourced by the gitlab runner in its pre_build configuration option.

In the case of a PR build, the temporary credentials are scoped down to only allow access to the
S3 bucket prefix for the relevant PR.

A job that sets SPACK_CI_DEFER_CREDENTIALS to 1, true or yes gets no credentials from the runner's pre_build step,
so its build never sees them. It runs this script with --no-defer once the build is done
(e.g. in after_script) to get short-lived credentials for pushing.
"""
import os, sys, json, base64, time
import urllib.request, urllib.parse, urllib.error

TEMPORARY_CREDENTIALS_DURATION = 3600 * 12  # 12 hours, max allowed by AWS
MIN_CREDENTIALS_DURATION = 900  # min allowed by AWS
DEFERRED_CREDENTIALS_DURATION = 3600  # enough to push a build's binaries


def _credentials_duration(default=TEMPORARY_CREDENTIALS_DURATION):
    # an empty variable means unset
    duration = int(os.environ.get("SPACK_CI_CREDENTIALS_DURATION") or default)
    # STS answers a bad duration with HTTP 400, which would be retried; fail fast instead
    if not MIN_CREDENTIALS_DURATION <= duration <= TEMPORARY_CREDENTIALS_DURATION:
        raise ValueError(
            f"SPACK_CI_CREDENTIALS_DURATION must be between {MIN_CREDENTIALS_DURATION} "
            f"and {TEMPORARY_CREDENTIALS_DURATION} seconds, got {duration}"
        )
    return duration


def _deferred():
    return os.environ.get("SPACK_CI_DEFER_CREDENTIALS", "").strip().lower() in ("1", "true", "yes")


def _default_duration():
    return DEFERRED_CREDENTIALS_DURATION if _deferred() else TEMPORARY_CREDENTIALS_DURATION


def _token_to_sts_request(raw_jwt, decoded_jwt, default_duration=TEMPORARY_CREDENTIALS_DURATION):
    if decoded_jwt["aud"] not in ["pr_binary_mirror", "protected_binary_mirror"]:
        raise ValueError(f"Unknown audience '{decoded_jwt['aud']}' set on OIDC token.")

    assume_role_kwargs = {
        "RoleArn": os.environ[
            "PR_BINARY_MIRROR_ROLE_ARN"
            if decoded_jwt["aud"] == "pr_binary_mirror"
            else "PROTECTED_BINARY_MIRROR_ROLE_ARN"
        ],
        "RoleSessionName": (
            f'GitLabRunner-{os.environ["CI_JOB_ID"]}-{os.environ["CI_COMMIT_SHORT_SHA"]}'
        ),
        "WebIdentityToken": raw_jwt,
        "DurationSeconds": _credentials_duration(default_duration),
    }

    # if this is a PR build, narrow down the permissions to only allow access to the PR build prefix
    if decoded_jwt["aud"] == "pr_binary_mirror":
        assume_role_kwargs["Policy"] = json.dumps(
            {
                "Statement": [
                    {
                        "Effect": "Allow",
                        # allow every action the broader RoleArn allows
                        "Action": "*",
                        # scope the actions down the pr prefix
                        "Resource": [
                            f"{os.environ['PR_BINARY_MIRROR_BUCKET_ARN']}/{os.environ['CI_PROJECT_NAME']}/{os.environ['CI_COMMIT_REF_NAME']}/*",
                        ],
                    },
                    {
                        # ListBucket applies to the bucket itself, so scope it with s3:prefix instead
                        "Effect": "Allow",
                        "Action": "s3:ListBucket",
                        "Resource": os.environ["PR_BINARY_MIRROR_BUCKET_ARN"],
                        "Condition": {
                            "StringLike": {
                                "s3:prefix": [
                                    f"{os.environ['CI_PROJECT_NAME']}/{os.environ['CI_COMMIT_REF_NAME']}",
                                    f"{os.environ['CI_PROJECT_NAME']}/{os.environ['CI_COMMIT_REF_NAME']}/*",
                                ]
                            }
                        },
                    },
                ]
            }
        )

    return assume_role_kwargs


def _durable_assume_role_request(assume_role_kwargs):
    attempts = 0
    max_attempts = 6

    while attempts < max_attempts:
        try:
            req = urllib.request.Request(
                "https://sts.amazonaws.com/?Action=AssumeRoleWithWebIdentity&Version=2011-06-15&"
                + urllib.parse.urlencode(assume_role_kwargs),
                headers={"Accept": "application/json"},
            )

            with urllib.request.urlopen(req) as response:
                if response.getcode() == 200:
                    response = json.loads(response.read().decode("utf-8"))
                    return response
                else:
                    raise ValueError(
                        f"Unexpected response code from assume role request: {response.getcode()}"
                    )
        except urllib.error.URLError as e:
            should_retry = type(e) is urllib.error.URLError or isinstance(e, urllib.error.HTTPError) and e.code == 400

            if not should_retry:
                raise e

            fail_reason = "HTTP 400" if isinstance(e, urllib.error.HTTPError) and e.code == 400 else e.reason
            attempts += 1
            print(
                f"Assume role request failed ({fail_reason}), retrying ({attempts}/{max_attempts})",
                file=sys.stderr,
            )
            time.sleep(2 ** (1 + attempts))

    raise Exception(f"Failed to assume role after {max_attempts} attempts")


def _gitlab_token_to_credentials(gitlab_token, default_duration=TEMPORARY_CREDENTIALS_DURATION):
    token = gitlab_token.split(".")[1]
    token += "=" * ((4 - len(token) % 4) % 4)
    token = json.loads(base64.urlsafe_b64decode(token))

    # STS rejects an expired token with HTTP 400, which would be retried; fail fast instead
    if "exp" in token and token["exp"] <= time.time():
        raise ValueError(
            f"GITLAB_OIDC_TOKEN expired at {time.strftime('%Y-%m-%d %H:%M:%S UTC', time.gmtime(token['exp']))}"
        )

    assume_role_kwargs = _token_to_sts_request(gitlab_token, token, default_duration)

    print(
        f"Assuming role {assume_role_kwargs['RoleArn']} with session name {assume_role_kwargs['RoleSessionName']}... ",
        file=sys.stderr,
        end="",
    )

    response = _durable_assume_role_request(assume_role_kwargs)

    return response["AssumeRoleWithWebIdentityResponse"][
        "AssumeRoleWithWebIdentityResult"
    ]["Credentials"]


if __name__ == "__main__":
    no_defer = "--no-defer" in sys.argv[1:]
    if _deferred() and not no_defer:
        print("SPACK_CI_DEFER_CREDENTIALS is set, skipping credentials", file=sys.stderr)
        sys.exit(0)

    if not os.environ.get("GITLAB_OIDC_TOKEN"):
        print("GITLAB_OIDC_TOKEN not in the environment", file=sys.stderr)
        sys.exit(0)  # this isn't an error yet.

    response = _gitlab_token_to_credentials(
        os.environ["GITLAB_OIDC_TOKEN"], _default_duration()
    )

    set_env_cmd = "export "
    if sys.platform == "win32":
        set_env_cmd = "$Env:"
    # print credentials to stdout
    print(f'{set_env_cmd}AWS_ACCESS_KEY_ID="{response["AccessKeyId"]}"')
    print(f'{set_env_cmd}AWS_SECRET_ACCESS_KEY="{response["SecretAccessKey"]}"')
    print(f'{set_env_cmd}AWS_SESSION_TOKEN="{response["SessionToken"]}"')

    print("done.", file=sys.stderr)
