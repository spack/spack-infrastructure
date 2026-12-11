import os
from datetime import datetime, timezone
import subprocess
from unittest.mock import create_autospec, Mock, patch

import pytest

import github  # noqa: F401 (referenced by patch() string targets below)

py_github = Mock()
py_github.rate_limiting = (5000, 5000)

# Patch github.Github and github.Auth.Token so the SpackCIBridge constructor
# never makes real HTTP requests and doesn't require GITHUB_TOKEN to be set.
mock_github_instance = Mock()
mock_github_instance.get_repo.return_value = Mock()
mock_github_instance.rate_limiting = (5000, 5000)
patch("github.Github", return_value=mock_github_instance).start()
patch("github.Auth.Token", return_value=Mock()).start()

import SpackCIBridge  # noqa: E402


class AttrDict(dict):
    def __init__(self, iterable, **kwargs):
        super(AttrDict, self).__init__(iterable, **kwargs)
        for key, value in iterable.items():
            if isinstance(value, dict):
                self.__dict__[key] = AttrDict(value)
            else:
                self.__dict__[key] = value


def test_durable_subprocess_run(capfd):
    """Test that the durable subprocess run function works and performs retries when necessary."""

    # Create a fake subprocess.run method that will return a non-zero return code the first time it's called.
    actual_run_method = subprocess.run
    subprocess.run = create_autospec(subprocess.run)
    called = False

    def side_effect(*args, **kwargs):
        nonlocal called
        if not called:
            called = True
            raise subprocess.CalledProcessError(1, args[0], "Error occurred")
        else:
            return Mock(stdout=b"Success", returncode=0)
    subprocess.run.side_effect = side_effect

    # Call the durable subprocess run method.
    SpackCIBridge._durable_subprocess_run(["echo", "hello"])

    # Verify that the subprocess.run method was called twice.
    assert subprocess.run.call_count == 2

    # Restore the original subprocess.run method
    subprocess.run = actual_run_method


def test_list_github_prs(capfd):
    """Test the list_github_prs method."""
    dt = datetime.now(timezone.utc)
    github_pr_response = [
        AttrDict({
            "number": 1,
            "draft": False,
            "updated_at": dt,
            "head": {
                "ref": "improve_docs",
                "sha": "shafoo"
            },
            "base": {
                "ref": "main",
                "sha": "shabar"
            },
            "labels": {}
        }),
        AttrDict({
            "number": 2,
            "draft": False,
            "updated_at": dt,
            "head": {
                "ref": "fix_test",
                "sha": "shagah"
            },
            "base": {
                "ref": "main",
                "sha": "shafaz"
            },
            "labels": {}
        }),
        AttrDict({
            "number": 3,
            "draft": True,
            "updated_at": dt,
            "head": {
                "ref": "wip",
                "sha": "shafff"
            },
            "base": {
                "ref": "main",
                "sha": "shaggg"
            },
            "labels": {}
        }),
    ]
    gh_repo = Mock()
    gh_repo.get_pulls.return_value = github_pr_response
    bridge = SpackCIBridge.SpackCIBridge()
    bridge.py_gh_repo = gh_repo
    bridge.py_github = py_github
    bridge.main_branch = "main"

    import subprocess
    actual_run_method = subprocess.run

    subprocess.run = create_autospec(subprocess.run)
    subprocess.run.side_effect = [
        # 1st PR
        AttrDict({"stdout": b"Merge bbbbbbb into ccccccc"}),  # git log --pretty
        AttrDict({"stdout":  b""}),                           # git fetch
        AttrDict({"stdout":  b"shabar", "returncode": 0}),    # git merge-base
        AttrDict({"stdout":  b"shafoo"}),                     # git rev-parse
        AttrDict({"returncode": 0}),                          # git merge-base --is-ancestor
        AttrDict({"stdout":  b""}),                           # git checkout latest_tested
        AttrDict({"stdout":  b""}),                           # git checkout -b pr_string
        AttrDict({"stdout":  b""}),                           # git merge
        # 2nd PR
        AttrDict({"stdout": b"Merge shagah into ccccccc"}),
        AttrDict({"stdout":  b""}),
        AttrDict({"stdout":  b"shafaz", "returndcode": 0}),
        AttrDict({"stdout":  b"shagah"}),
        AttrDict({"returncode":  0}),
        AttrDict({"stdout":  b""}),
        AttrDict({"stdout":  b""}),
        AttrDict({"stdout":  b""}),
    ]

    retval = bridge.list_github_prs()
    subprocess.run = actual_run_method

    github_prs = retval[0]
    assert github_prs["pr_strings"] == ["pr1_improve_docs", "pr2_fix_test", "pr3_wip"]
    assert gh_repo.get_pulls.call_count == 1
    out, err = capfd.readouterr()
    expected = """Rate limit after get_pulls(): 5000
temporary_pr1_improve_docs's merge base IS an ancestor of latest_tested_main b'shabar' vs. None
Merge succeeded, ready to push pr1_improve_docs to GitLab for CI pipeline testing
Skip pushing pr2_fix_test because GitLab already has HEAD shagah
Skipping draft PR 3 (wip)
All Open PRs:
    pr1_improve_docs
    pr2_fix_test
    pr3_wip
Filtered Open PRs:
    pr1_improve_docs
Rate limit at the end of list_github_prs(): 5000
"""
    assert out == expected


def test_list_github_protected_branches(capfd):
    """Test the list_github_protected_branches method and verify that we do not
       push main_branch commits when it already has a pipeline running."""
    github_branches_response = [
        AttrDict({
            "name": "alpha",
            "protected": True
        }),
        AttrDict({
          "name": "develop",
          "protected": True
        }),
        AttrDict({
          "name": "feature",
          "protected": False
        }),
        AttrDict({
          "name": "main",
          "protected": True
        }),
        AttrDict({
          "name": "release",
          "protected": True
        }),
        AttrDict({
          "name": "wip",
          "protected": False
        }),
    ]
    gh_repo = Mock()
    gh_repo.get_branches.return_value = github_branches_response
    bridge = SpackCIBridge.SpackCIBridge(main_branch="develop")
    bridge.currently_running_sha = "aaaaaaaa"
    bridge.py_gh_repo = gh_repo
    protected_branches = bridge.list_github_protected_branches()
    assert protected_branches == ["alpha", "main", "release"]
    expected = "Skip pushing develop because it already has a pipeline running (aaaaaaaa)"
    out, err = capfd.readouterr()
    assert expected in out


def test_get_open_refspecs():
    """Test the get_open_refspecs and update_refspecs_for_protected_branches methods."""
    open_prs = {
        "pr_strings": ["pr1_this", "pr2_that"],
        "base_shas": ["shafoo", "shabar"],
        "head_shas": ["shabaz", "shagah"],
        "backlogged": [False, False]
    }
    bridge = SpackCIBridge.SpackCIBridge()
    open_refspecs = bridge.get_open_refspecs(open_prs)
    assert open_refspecs == [
        "pr1_this:pr1_this",
        "pr2_that:pr2_that"
    ]

    protected_branches = ["develop", "master"]
    fetch_refspecs = []
    bridge.update_refspecs_for_protected_branches(protected_branches, open_refspecs, fetch_refspecs)
    assert open_refspecs == [
        "pr1_this:pr1_this",
        "pr2_that:pr2_that",
        "refs/heads/develop:refs/heads/develop",
        "refs/heads/master:refs/heads/master",
    ]
    assert fetch_refspecs == [
        "+refs/heads/develop:refs/remotes/develop",
        "+refs/heads/master:refs/remotes/master"
    ]


def test_ssh_agent():
    """Test starting & stopping ssh-agent."""
    def check_pid(pid):
        """Local function to check if a PID is running or not."""
        try:
            os.kill(pid, 0)
        except OSError:
            return False
        else:
            return True

    # Read in our private key.
    # Don't worry, this key was just generated for testing.
    # It's not actually used for anything.
    key_file = open("test_key.base64", "r")
    ssh_key_base64 = key_file.read()
    key_file.close()

    # Start ssh-agent.
    bridge = SpackCIBridge.SpackCIBridge()
    bridge.setup_ssh(ssh_key_base64)

    assert "SSH_AGENT_PID" in os.environ
    pid = int(os.environ["SSH_AGENT_PID"])
    assert check_pid(pid)

    # Run our cleanup function to kill the ssh-agent.
    SpackCIBridge.SpackCIBridge.cleanup()

    # Make sure it's not running any more.
    # The loop/sleep is to give the process a little time to shut down.
    import time
    for i in range(10):
        if check_pid(pid):
            time.sleep(0.01)
    assert not check_pid(pid)

    # Prevent atexit from trying to kill it again.
    del os.environ["SSH_AGENT_PID"]


def test_get_pipeline_api_template():
    """Test that pipeline_api_template get constructed properly."""
    bridge = SpackCIBridge.SpackCIBridge(gitlab_host="https://gitlab.spack.io", gitlab_project="zack/my_test_proj")
    template = bridge.pipeline_api_template
    assert template[0:74] == "https://gitlab.spack.io/api/v4/projects/zack%2Fmy_test_proj/pipelines?ref="


def test_dedupe_pipelines():
    """Test the dedupe_pipelines method."""
    input = [
        {
            "id": 1,
            "sha": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            "ref": "pr1_readme",
            "status": "failed",
            "created_at": "2020-08-26T17:26:30.216Z",
            "updated_at": "2020-08-26T17:26:36.807Z",
            "web_url": "https://gitlab.spack.io/zack/my_test_proj/pipelines/1"
        },
        {
            "id": 2,
            "sha": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            "ref": "pr1_readme",
            "status": "passed",
            "created_at": "2020-08-27T17:27:30.216Z",
            "updated_at": "2020-08-27T17:27:36.807Z",
            "web_url": "https://gitlab.spack.io/zack/my_test_proj/pipelines/2"
        },
        {
            "id": 3,
            "sha": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
            "ref": "pr2_todo",
            "status": "failed",
            "created_at": "2020-08-26T17:26:30.216Z",
            "updated_at": "2020-08-26T17:26:36.807Z",
            "web_url": "https://gitlab.spack.io/zack/my_test_proj/pipelines/3"
        },
    ]
    expected = {
        "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa": {
            "id": 2,
            "sha": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            "ref": "pr1_readme",
            "status": "passed",
            "created_at": "2020-08-27T17:27:30.216Z",
            "updated_at": "2020-08-27T17:27:36.807Z",
            "web_url": "https://gitlab.spack.io/zack/my_test_proj/pipelines/2"
        },
        "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb": {
            "id": 3,
            "sha": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
            "ref": "pr2_todo",
            "status": "failed",
            "created_at": "2020-08-26T17:26:30.216Z",
            "updated_at": "2020-08-26T17:26:36.807Z",
            "web_url": "https://gitlab.spack.io/zack/my_test_proj/pipelines/3"
        },
    }
    bridge = SpackCIBridge.SpackCIBridge()
    assert bridge.dedupe_pipelines(input) == expected


def test_make_status_for_pipeline():
    """Test the make_status_for_pipeline method."""
    bridge = SpackCIBridge.SpackCIBridge()
    pipeline = {"web_url": "foo"}
    status = bridge.make_status_for_pipeline(pipeline)
    assert status == {}

    pipeline["status"] = "canceled"
    status = bridge.make_status_for_pipeline(pipeline)
    assert status == {}

    test_cases = [
        {
            "input": "created",
            "state": "pending",
            "description": "Pipeline has been created",
        },
        {
            "input": "waiting_for_resource",
            "state": "pending",
            "description": "Pipeline is waiting for resources",
        },
        {
            "input": "preparing",
            "state": "pending",
            "description": "Pipeline is preparing",
        },
        {
            "input": "pending",
            "state": "pending",
            "description": "Pipeline is pending",
        },
        {
            "input": "running",
            "state": "pending",
            "description": "Pipeline is running",
        },
        {
            "input": "manual",
            "state": "pending",
            "description": "Pipeline is running manually",
        },
        {
            "input": "scheduled",
            "state": "pending",
            "description": "Pipeline is scheduled",
        },
        {
            "input": "failed",
            "state": "error",
            "description": "Pipeline failed",
        },
        {
            "input": "skipped",
            "state": "failure",
            "description": "Pipeline was skipped",
        },
        {
            "input": "success",
            "state": "success",
            "description": "Pipeline succeeded",
        },
    ]
    for test_case in test_cases:
        pipeline["status"] = test_case["input"]
        status = bridge.make_status_for_pipeline(pipeline)
        assert status["state"] == test_case["state"]
        assert status["description"] == test_case["description"]


class FakeResponse:
    status: int
    data: bytes

    def __init__(self, *, data: bytes):
        self.data = data

    def json(self):
        self.status = 201 if self.data is not None else 404
        return self.data

    def close(self):
        pass


def test_post_pipeline_status(capfd):
    """Test the post_pipeline_status method."""
    open_prs = {
        "pr_strings": ["pr1_readme"],
        "base_shas": ["shafoo"],
        "head_shas": ["shabaz"],
        "backlogged": [False]
    }

    gh_commit = Mock()
    gh_commit.create_status.return_value = AttrDict({"state": "error"})
    gh_commit.get_combined_status.return_value = AttrDict({'statuses': []})
    gh_repo = Mock()
    gh_repo.get_commit.return_value = gh_commit
    session = Mock()
    session.get = Mock(
        return_value=FakeResponse(
            data=[
                {
                    "id": 1,
                    "sha": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                    "ref": "pr1_readme",
                    "status": "failed",
                    "created_at": "2020-08-26T17:26:30.216Z",
                    "updated_at": "2020-08-26T17:26:36.807Z",
                    "web_url": "https://gitlab.spack.io/zack/my_test_proj/pipelines/1",
                }
            ]
        )
    )

    bridge = SpackCIBridge.SpackCIBridge(gitlab_host="https://gitlab.spack.io",
                                         gitlab_project="zack/my_test_proj",
                                         github_project="zack/my_test_proj")
    bridge.py_gh_repo = gh_repo
    bridge.session = session
    os.environ["GITHUB_TOKEN"] = "my_github_token"

    bridge.post_pipeline_status(open_prs, [])
    assert bridge.session.get.call_count == 2
    assert gh_repo.get_commit.call_count == 1
    assert gh_commit.create_status.call_count == 1
    out, err = capfd.readouterr()
    expected_content = "  pr1_readme -> aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\n"
    assert expected_content in out
    del os.environ["GITHUB_TOKEN"]


def test_pipeline_status_backlogged_by_checks(capfd):
    """Test the post_pipeline_status method for a PR that is backlogged because of a required check."""

    """Helper function to parameterize the test"""
    def verify_backlogged_by_checks(capfd, checks_return_value):
        dt = datetime.now(timezone.utc)
        github_pr_response = [
            AttrDict({
                "number": 1,
                "draft": False,
                "updated_at": dt,
                "head": {
                    "ref": "improve_docs",
                    "sha": "shafoo"
                },
                "base": {
                    "sha": "shabar"
                },
                "labels": {}
            }),
        ]

        gh_commit = Mock()
        gh_commit.get_check_runs.return_value = checks_return_value
        gh_commit.create_status.return_value = AttrDict({"state": "pending"})
        gh_commit.get_combined_status.return_value = AttrDict({'statuses': []})

        gh_repo = Mock()
        gh_repo.get_pulls.return_value = github_pr_response
        gh_repo.get_commit.return_value = gh_commit

        bridge = SpackCIBridge.SpackCIBridge(gitlab_host="https://gitlab.spack.io",
                                             gitlab_project="zack/my_test_proj",
                                             github_project="zack/my_test_proj",
                                             prereq_checks=["style"])
        bridge.py_gh_repo = gh_repo
        bridge.currently_running_sha = None

        import subprocess
        actual_run_method = subprocess.run
        mock_run_return = Mock()
        mock_run_return.stdout = b"Merge shagah into ccccccc"

        subprocess.run = create_autospec(subprocess.run, return_value=mock_run_return)
        all_open_prs, open_prs = bridge.list_github_prs()
        subprocess.run = actual_run_method

        os.environ["GITHUB_TOKEN"] = "my_github_token"

        expected_desc = all_open_prs["backlogged"][0]
        assert expected_desc == "waiting for style check to succeed"

        bridge.post_pipeline_status(all_open_prs, [])
        assert gh_commit.create_status.call_count == 1
        gh_commit.create_status.assert_called_with(
            state="pending",
            context="ci/gitlab-ci",
            description=expected_desc,
            target_url="",
        )
        out, err = capfd.readouterr()
        expected_content = """Posting backlogged status to the following:
  pr1_improve_docs -> shafoo"""
        assert expected_content in out

        del os.environ["GITHUB_TOKEN"]

    # Verify backlogged status when the required check hasn't passed successfully.
    checks_return_value = [
        AttrDict({
            "name": "style",
            "status": "in_progress",
            "conclusion": None,
        })
    ]
    verify_backlogged_by_checks(capfd, checks_return_value)

    # Verify backlogged status when the required check is missing from the API's response.
    checks_api_response = []
    verify_backlogged_by_checks(capfd, checks_api_response)


def _bridge_with_missing_pr_ref(tmp_path, monkeypatch, head_sha=None):
    """Set up a "GitHub" remote with no refs/pull/1/head and a bridge whose PR 1 points at head_sha.
    By default head_sha is a real commit on the remote's feature branch."""
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)

    def git(*args, cwd):
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
                              cwd=cwd, check=True, capture_output=True).stdout.decode().strip()

    remote = tmp_path / "github.git"
    git("init", "--bare", "-b", "main", str(remote), cwd=tmp_path)
    seed = tmp_path / "seed"
    git("clone", str(remote), str(seed), cwd=tmp_path)
    git("commit", "--allow-empty", "-m", "init", cwd=seed)
    main_sha = git("rev-parse", "HEAD", cwd=seed)
    git("push", "origin", "HEAD:main", cwd=seed)
    git("commit", "--allow-empty", "-m", "pr change", cwd=seed)
    feature_sha = git("rev-parse", "HEAD", cwd=seed)
    git("push", "origin", "HEAD:refs/heads/feature", cwd=seed)

    work = tmp_path / "work"
    work.mkdir()
    git("init", cwd=work)
    git("config", "user.name", "t", cwd=work)
    git("config", "user.email", "t@t", cwd=work)
    git("remote", "add", "github", str(remote), cwd=work)
    git("fetch", "github", "main", cwd=work)
    monkeypatch.chdir(work)

    gh_repo = Mock()
    gh_repo.get_pulls.return_value = [AttrDict({
        "number": 1,
        "draft": False,
        "updated_at": datetime.now(timezone.utc),
        "head": {"ref": "no_head_ref", "sha": head_sha or feature_sha},
        "base": {"ref": "main", "sha": main_sha},
        "labels": {},
    })]
    bridge = SpackCIBridge.SpackCIBridge()
    bridge.py_gh_repo = gh_repo
    bridge.py_github = py_github
    bridge.main_branch = "main"
    bridge.latest_tested_main_commit = main_sha
    return bridge


def test_list_github_prs_fetches_head_sha_when_pr_ref_missing(tmp_path, monkeypatch, capfd):
    """A PR whose refs/pull/N/head is absent on GitHub is fetched by its head SHA and pushed."""
    bridge = _bridge_with_missing_pr_ref(tmp_path, monkeypatch)

    all_prs, filtered_prs = bridge.list_github_prs()

    assert all_prs["pr_strings"] == ["pr1_no_head_ref"]
    assert all_prs["backlogged"] == [False]
    assert filtered_prs["pr_strings"] == ["pr1_no_head_ref"]
    out, _ = capfd.readouterr()
    assert "GitHub has no refs/pull/1/head, fetching" in out
    assert "Merge succeeded, ready to push pr1_no_head_ref" in out


def test_list_github_prs_backlogs_when_head_sha_missing(tmp_path, monkeypatch, capfd):
    """A PR is backlogged when neither refs/pull/N/head nor its head SHA can be fetched."""
    missing_sha = "0123456789012345678901234567890123456789"
    bridge = _bridge_with_missing_pr_ref(tmp_path, monkeypatch, head_sha=missing_sha)

    all_prs, filtered_prs = bridge.list_github_prs()

    assert all_prs["pr_strings"] == ["pr1_no_head_ref"]
    assert all_prs["backlogged"] == ["GitLab CI couldn't fetch this PR's head commit from GitHub."]
    assert filtered_prs["pr_strings"] == []
    out, _ = capfd.readouterr()
    assert f"Skip pushing pr1_no_head_ref because fetching its HEAD {missing_sha} failed" in out


def test_durable_subprocess_run_fatal_stderr(tmp_path):
    """A failure whose stderr matches fatal_stderr is raised without retrying."""
    counter = tmp_path / "attempts"
    cmd = ["sh", "-c", f"echo x >> {counter}; echo \"fatal: couldn't find remote ref\" >&2; exit 128"]
    with pytest.raises(subprocess.CalledProcessError):
        SpackCIBridge._durable_subprocess_run(cmd, stderr=subprocess.PIPE, fatal_stderr="couldn't find remote ref")
    assert counter.read_text().count("x") == 1


def test_pipeline_status_backlogged_for_draft_PR(capfd):
    """Test the post_pipeline_status method for a PR that is backlogged because it is marked as a draft."""
    open_prs = {
        "pr_strings": ["pr1_readme"],
        "base_shas": ["shafoo"],
        "head_shas": ["shabaz"],
        "backlogged": ["draft"]
    }

    gh_commit = Mock()
    gh_commit.get_combined_status.return_value = AttrDict({'statuses': []})
    gh_commit.create_status.return_value = AttrDict({"state": "pending"})
    gh_repo = Mock()
    gh_repo.get_commit.return_value = gh_commit

    bridge = SpackCIBridge.SpackCIBridge(gitlab_host="https://gitlab.spack.io",
                                         gitlab_project="zack/my_test_proj",
                                         github_project="zack/my_test_proj",
                                         main_branch="develop")
    bridge.py_gh_repo = gh_repo
    os.environ["GITHUB_TOKEN"] = "my_github_token"

    expected_desc = "GitLab CI is disabled for draft PRs"

    bridge.post_pipeline_status(open_prs, [])
    assert gh_commit.create_status.call_count == 1
    gh_commit.create_status.assert_called_with(
        state="pending",
        context="ci/gitlab-ci",
        description=expected_desc,
        target_url=""
    )
    out, err = capfd.readouterr()
    expected_content = """Posting backlogged status to the following:
  pr1_readme -> shabaz"""
    assert expected_content in out
    del os.environ["GITHUB_TOKEN"]


def test_pipeline_status_not_posted_for_missing_label(capfd):
    """Test that post_pipeline_status posts no status when required_label is not found on the PR."""
    open_prs = {
        "pr_strings": ["pr1_readme"],
        "base_shas": ["shafoo"],
        "head_shas": ["shabaz"],
        "backlogged": ["missing_label"]
    }

    gh_commit = Mock()
    gh_commit.get_combined_status.return_value = AttrDict({'statuses': []})
    gh_commit.create_status.return_value = AttrDict({"state": "pending"})
    gh_repo = Mock()
    gh_repo.get_commit.return_value = gh_commit

    bridge = SpackCIBridge.SpackCIBridge(gitlab_host="https://gitlab.spack.io",
                                         gitlab_project="zack/my_test_proj",
                                         github_project="zack/my_test_proj",
                                         main_branch="develop")
    bridge.py_gh_repo = gh_repo
    os.environ["GITHUB_TOKEN"] = "my_github_token"

    bridge.post_pipeline_status(open_prs, [])
    assert gh_commit.create_status.call_count == 0
    out, err = capfd.readouterr()
    assert "Skip posting status for pr1_readme because required label is not present" in out
    del os.environ["GITHUB_TOKEN"]
