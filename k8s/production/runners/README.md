# Gitlab runners

There are three types of runners with increasing levels of access to cluster secrets.

1. `public`
2. `protected`
3. `signing`

## Public & Protected runners

The `public` and `protected` runners provide multiple architectures and base OSs that run across a range of AWS nodes.

* Windows
  * `x86_64_v2`
* Linux
  * `x86_64_v2`
  * `x86_64_v3`
  * `x86_64_v4`
  * `neoverse_v1`

### Special Variables

* `CI_OIDC_REQUIRED`: available to be set for runners with the `service` tag.
  This variable can be used to skip OIDC configuration.
* `SPACK_CI_DEFER_CREDENTIALS`: set to `1`, `true` or `yes` to skip the AWS
  credentials `pre_build_script` normally exports, so the build never sees
  them. The job gets its own credentials after the build; see below.
* `SPACK_CI_CREDENTIALS_DURATION`: lifetime in seconds of the AWS credentials,
  from 900 to 43200. Defaults to 43200, or 3600 when `SPACK_CI_DEFER_CREDENTIALS` is set.

### Getting credentials after the build

`pre_build_script` runs `scripts/gitlab_runner_pre_build/pre_build.py` from
`main`, which skips the credentials when `SPACK_CI_DEFER_CREDENTIALS` is set.
`GITLAB_OIDC_TOKEN` is still unset before the build, and `after_script` gets it
back because it runs in a new shell. There, run
`pre_build.py --no-defer` and source its output (or parse it, keeping the
credentials in one process) before pushing.

For build jobs that do this, also set:

* `AFTER_SCRIPT_IGNORE_ERRORS: "false"`, so a failed push fails the job
  (GitLab Runner ignores `after_script` errors by default).
* `RUNNER_AFTER_SCRIPT_TIMEOUT` above its 5-minute default if pushes can take
  longer.

During the build, spack has no AWS credentials and reads the binary mirrors
anonymously, so those buckets must keep public `s3:GetObject`. Builds don't
list buckets; without public `s3:ListBucket`, missing objects return 403
instead of 404, which spack's read paths treat as "not found".

## Signing Runners

The `signing` runners only use the dedicated `x86_64_v3` Linux nodes from the `glr-notary` NodePool.
