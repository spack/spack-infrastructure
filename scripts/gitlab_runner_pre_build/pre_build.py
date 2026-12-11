"""
This script is responsible for taking the GITLAB_OIDC_TOKEN from the environment and
exchanging it for temporary AWS credentials. These credentials are then printed to stdout to be
sourced by the gitlab runner in its pre_build configuration option.

The temporary credentials are scoped down to the job's mirror prefix, and writes to the files
that kind of job pushes. The job type comes from CI_JOB_NAME and SPACK_JOB_SPEC_*, which the job
sets itself, so this guards against mistakes, not against a malicious job.

A job that sets SPACK_CI_DEFER_CREDENTIALS to 1, true or yes gets no credentials from the runner's pre_build step,
so its build never sees them. It runs this script with --no-defer once the build is done
(e.g. in after_script) to get short-lived credentials for pushing.
"""

import os
import re
import sys
import json
import base64
import time
import urllib.request
import urllib.parse
import urllib.error

TEMPORARY_CREDENTIALS_DURATION = 3600 * 12  # 12 hours, max allowed by AWS
MIN_CREDENTIALS_DURATION = 900  # min allowed by AWS
DEFERRED_CREDENTIALS_DURATION = 3600  # enough to push a build's binaries

VALID_NAME = re.compile(r"[a-z0-9][a-z0-9\-]*")
VALID_HASH = re.compile(r"[a-z0-9]{32}")
VALID_STACK = re.compile(r"[a-z0-9][a-z0-9_-]*")
# Spack's polite_filename(): the manifest name replaces other characters with "_"
IMPOLITE_CHARS = re.compile(r"[^A-Za-z0-9_+.-]")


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
    return os.environ.get("SPACK_CI_DEFER_CREDENTIALS", "").strip().lower() in (
        "1",
        "true",
        "yes",
    )


def _default_duration():
    return (
        DEFERRED_CREDENTIALS_DURATION if _deferred() else TEMPORARY_CREDENTIALS_DURATION
    )


def _expand_prefixes(prefixes, mirror_prefixes):
    return [
        prefix.format(prefix=mirror)
        for prefix in prefixes
        for mirror in mirror_prefixes
    ]


def _token_to_sts_request(
    raw_jwt, decoded_jwt, default_duration=TEMPORARY_CREDENTIALS_DURATION
):
    if decoded_jwt["aud"] not in ["pr_binary_mirror", "protected_binary_mirror"]:
        raise ValueError(f"Unknown audience '{decoded_jwt['aud']}' set on OIDC token.")

    arn_prefix = "PR" if decoded_jwt["aud"] == "pr_binary_mirror" else "PROTECTED"

    role_arn = os.environ[f"{arn_prefix}_BINARY_MIRROR_ROLE_ARN"]
    assume_role_kwargs = {
        "RoleArn": role_arn,
        "RoleSessionName": (
            f"GitLabRunner-{os.environ['CI_JOB_ID']}-{os.environ['CI_COMMIT_SHORT_SHA']}"
        ),
        "WebIdentityToken": raw_jwt,
        "DurationSeconds": _credentials_duration(default_duration),
    }

    bucket_arn = os.environ[f"{arn_prefix}_BINARY_MIRROR_BUCKET_ARN"]

    # Copy-only pipelines are not covered as they are no longer used.
    prefix_parts = [decoded_jwt["ref"]]
    if decoded_jwt["aud"] == "pr_binary_mirror":
        prefix_parts.insert(0, decoded_jwt["project_path"].rsplit("/", 1)[-1])
    mirror_prefix = "/".join(prefix_parts)

    # Some stacks (tutorial) still write to their own mirror prefix.
    # If a valid non-empty stack name is found we should also allow
    # the stack prefixed mirrors.
    stack = os.environ.get("SPACK_CI_STACK_NAME", "")
    if stack in ("", "None"):
        stack = None
    elif not VALID_STACK.fullmatch(stack):
        raise ValueError(f"Invalid SPACK_CI_STACK_NAME: {stack}")

    mirror_prefixes = [mirror_prefix]
    if stack is not None:
        mirror_prefixes.append("/".join([mirror_prefix, stack]))

    read_resources = [
        f"{bucket_arn}/{{prefix}}/v3/*",
        f"{bucket_arn}/{{prefix}}/blobs/*",
        f"{bucket_arn}/testing/{{prefix}}/v3/*",
        f"{bucket_arn}/testing/{{prefix}}/blobs/*",
    ]
    # Allow writing blobs.
    # Until the --no-push-keys option is added we also need to allow pushing keys as well.
    write_resources = {
        f"{bucket_arn}/{{prefix}}/blobs/*",
        f"{bucket_arn}/{{prefix}}/v3/manifests/key/*",
        f"{bucket_arn}/{{prefix}}/v3/layout.json",
        f"{bucket_arn}/testing/{{prefix}}/blobs/*",
        f"{bucket_arn}/testing/{{prefix}}/v3/manifests/key/*",
        f"{bucket_arn}/testing/{{prefix}}/v3/layout.json",
    }
    if "SPACK_JOB_SPEC_DAG_HASH" in os.environ:
        # If this job is associated with a spec allow writing the spec manifest
        spec_name = os.environ.get("SPACK_JOB_SPEC_PKG_NAME", "")
        spec_version = os.environ.get("SPACK_JOB_SPEC_PKG_VERSION", "")
        spec_hash = os.environ["SPACK_JOB_SPEC_DAG_HASH"]
        if not (
            VALID_NAME.fullmatch(spec_name)
            and spec_version
            and VALID_HASH.fullmatch(spec_hash)
        ):
            msg = "Detected invalid strings in SPACK_JOB_SPEC_* variables.\n"
            msg += f"      PKG_NAME: {spec_name}\n"
            msg += f"   PKG_VERSION: {spec_version}\n"
            msg += f"      DAG_HASH: {spec_hash}\n"
            raise ValueError(msg)

        # Match Spack's format_path("{name}-{version}-{hash}"); this also keeps
        # IAM wildcards and "/" out of the resource
        spec_manifest = IMPOLITE_CHARS.sub(
            "_", f"{spec_name}-{spec_version}-{spec_hash}"
        )
        spec_manifest += ".spec.manifest.json"
        write_resources.update(
            {
                f"{bucket_arn}/{{prefix}}/v3/manifests/spec/{spec_name}/{spec_manifest}",
                f"{bucket_arn}/testing/{{prefix}}/v3/manifests/spec/{spec_name}/{spec_manifest}",
            }
        )
    elif "rebuild-index" == os.environ.get("CI_JOB_NAME", ""):
        index = "index.manifest.json"
        write_resources.update(
            {
                f"{bucket_arn}/{{prefix}}/v3/manifests/index/{index}",
                f"{bucket_arn}/testing/{{prefix}}/v3/manifests/index/{index}",
            }
        )
        if stack is not None:
            # Include the view manifest only for the top level mirror
            write_resources.update(
                {
                    f"{bucket_arn}/{mirror_prefix}/v3/manifests/index/{stack}/{index}",
                    f"{bucket_arn}/testing/{mirror_prefix}/v3/manifests/index/{stack}/{index}",
                }
            )
    elif "sign-pkgs" == os.environ.get("CI_JOB_NAME", ""):
        # Signing may write any spec manifest that lacks a release signature
        write_resources.update(
            {
                f"{bucket_arn}/{{prefix}}/v3/manifests/spec/*",
                f"{bucket_arn}/testing/{{prefix}}/v3/manifests/spec/*",
            }
        )

    assume_role_kwargs["Policy"] = json.dumps(
        {
            "Statement": [
                {
                    "Effect": "Allow",
                    # restrict write actions
                    "Action": [
                        "s3:PutObject",
                        "s3:DeleteObject",
                        "s3:AbortMultipartUpload",
                    ],
                    "Resource": sorted(
                        _expand_prefixes(write_resources, mirror_prefixes)
                    ),
                },
                {
                    "Effect": "Allow",
                    "Action": [
                        "s3:List*",
                        "s3:Get*",
                    ],
                    "Resource": _expand_prefixes(read_resources, mirror_prefixes),
                },
                {
                    # ListBucket applies to the bucket itself, so scope it with s3:prefix instead
                    "Effect": "Allow",
                    "Action": "s3:ListBucket",
                    "Resource": bucket_arn,
                    "Condition": {
                        "StringLike": {
                            "s3:prefix": _expand_prefixes(
                                [
                                    "{prefix}",
                                    "{prefix}/",
                                    "{prefix}/v3/*",
                                    "{prefix}/blobs/*",
                                    "testing/{prefix}",
                                    "testing/{prefix}/",
                                    "testing/{prefix}/v3/*",
                                    "testing/{prefix}/blobs/*",
                                ],
                                mirror_prefixes,
                            )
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
            should_retry = (
                type(e) is urllib.error.URLError
                or isinstance(e, urllib.error.HTTPError)
                and e.code == 400
            )

            if not should_retry:
                raise e

            fail_reason = (
                "HTTP 400"
                if isinstance(e, urllib.error.HTTPError) and e.code == 400
                else e.reason
            )
            attempts += 1
            print(
                f"Assume role request failed ({fail_reason}), retrying ({attempts}/{max_attempts})",
                file=sys.stderr,
            )
            time.sleep(2 ** (1 + attempts))

    raise Exception(f"Failed to assume role after {max_attempts} attempts")


def _gitlab_token_to_credentials(
    gitlab_token, default_duration=TEMPORARY_CREDENTIALS_DURATION
):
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
        print(
            "SPACK_CI_DEFER_CREDENTIALS is set, skipping credentials", file=sys.stderr
        )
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
