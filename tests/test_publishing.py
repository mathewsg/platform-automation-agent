"""Test GitHub publication recovery without a repository or network connection.

MemoryGitHub implements only the Git/object/PR operations used by Publisher.
Its lost-response mode preserves the remote mutation before raising, allowing
tests to distinguish real recovery from simply repeating a failed operation.
The archive test separately checks retryable, credential-safe stream errors.
"""

import base64
import hashlib
import json
import unittest
from unittest.mock import MagicMock, Mock, patch

import requests

from agent.errors import IntegrationError, RejectedRequest
from agent.github import GitHub, Publisher


def response(value, status=200):
    """Return consumed JSON so closing a fake response never requires a socket."""
    result = requests.Response()
    result.status_code = status
    result._content = json.dumps(value).encode()
    result._content_consumed = True
    return result


class MemoryGitHub:
    """Track synthetic Git objects, branch refs, and PRs in isolated dictionaries."""

    def __init__(self):
        self.branches = {"main": "base"}
        self.commits = {"base": {"message": "Initial", "tree": {"sha": "empty"}}}
        self.trees = {"empty": []}
        self.blobs = {}
        self.pulls = []
        self.counter = 0
        self.fail_after_ref = False
        self.ref_updates = 0

    def get(self, repository, path="", **kwargs):
        """Serve the object-shaped read endpoints needed for publication guards."""
        if not path:
            return {"default_branch": "main"}
        if path.startswith("/git/ref/heads/"):
            return {"object": {"sha": self.branches[path.removeprefix("/git/ref/heads/")]}}
        if path.startswith("/git/commits/"):
            return self.commits[path.removeprefix("/git/commits/")]
        if path.startswith("/git/trees/"):
            sha = path.removeprefix("/git/trees/")
            return {"truncated": False, "tree": self.trees[sha]}
        if path.startswith("/git/blobs/"):
            return {
                "encoding": "base64",
                "content": base64.b64encode(self.blobs[path.removeprefix("/git/blobs/")]).decode(),
            }
        raise AssertionError(path)

    def seed_files(self, files):
        self.trees["seed"] = []
        for path, content in files.items():
            data = content.encode()
            sha = hashlib.sha1(data).hexdigest()
            self.blobs[sha] = data
            self.trees["seed"].append({"path": path, "mode": "100644", "type": "blob", "sha": sha})
        self.commits["base"]["tree"] = {"sha": "seed"}

    def request(self, method, repository, path, **kwargs):
        """Dispatch the small API surface and preserve observable write effects.

        Unsupported calls fail the test, exposing accidental expansion of the
        publisher's responsibilities rather than returning success-shaped data.
        """
        body = kwargs.get("json", {})
        if method == "GET" and path.startswith("/git/ref/heads/"):
            branch = path.removeprefix("/git/ref/heads/")
            if branch in self.branches:
                return response({"object": {"sha": self.branches[branch]}})
            return response({}, 404)
        if method == "GET" and path == "/pulls":
            head = kwargs["params"]["head"].split(":", 1)[1]
            state = kwargs["params"]["state"]
            return response([
                pull for pull in self.pulls
                if pull["head"]["ref"] == head and (state == "all" or pull["state"] == state)
            ])
        if method == "POST" and path == "/git/refs":
            self.branches[body["ref"].removeprefix("refs/heads/")] = body["sha"]
            return response({}, 201)
        if method == "POST" and path == "/git/trees":
            self.counter += 1
            tree_id = f"tree{self.counter}"
            entries = {item["path"]: dict(item) for item in self.trees[body["base_tree"]]}
            for entry in body["tree"]:
                if "sha" in entry and entry["sha"] is None:
                    del entries[entry["path"]]
                    continue
                data = entry["content"].encode()
                sha = hashlib.sha1(data).hexdigest()
                self.blobs[sha] = data
                entries[entry["path"]] = {
                    "path": entry["path"], "mode": entry["mode"], "type": entry["type"], "sha": sha
                }
            self.trees[tree_id] = list(entries.values())
            return response({"sha": tree_id}, 201)
        if method == "POST" and path == "/git/commits":
            sha = f"commit{self.counter}"
            self.commits[sha] = {
                "message": body["message"], "tree": {"sha": body["tree"]},
                "parents": [{"sha": value} for value in body["parents"]],
            }
            return response({"sha": sha}, 201)
        if method == "PATCH" and path.startswith("/git/refs/heads/"):
            self.assert_non_forced(body)
            self.branches[path.removeprefix("/git/refs/heads/")] = body["sha"]
            self.ref_updates += 1
            # The ref already moved: a retry must reconcile, not assume rollback.
            if self.fail_after_ref:
                self.fail_after_ref = False
                raise IntegrationError("Response lost after ref update.", retryable=True)
            return response({})
        if method == "POST" and path == "/pulls":
            pull = {
                "number": len(self.pulls) + 1, "state": "open",
                "head": {"ref": body["head"]}, "base": {"ref": body["base"]},
                "body": body["body"], "html_url": "https://github.com/example/workloads/pull/1",
            }
            self.pulls.append(pull)
            return response(pull, 201)
        if method == "PATCH" and path.startswith("/pulls/"):
            self.pulls[int(path.rsplit("/", 1)[1]) - 1].update(body)
            return response({})
        raise AssertionError((method, path))

    @staticmethod
    def assert_non_forced(body):
        """Make any attempted force push a test failure at the API boundary."""
        if body.get("force") is not False:
            raise AssertionError("The publisher must never force-push.")


class PublishingTests(unittest.TestCase):
    """Cover retry identity, human-edit protection, PR reuse, and authorization."""

    def setUp(self):
        """Wire the real Publisher to fake GitHub and an in-memory checkpoint row."""
        self.github = MemoryGitHub()
        self.publisher = Publisher(self.github, frozenset({"example/workloads"}))
        self.record = {}
        self.arguments = {
            "task_id": 42, "fingerprint": "a" * 64, "repository": "example/workloads",
            "directory": "stacks/dev", "base_branch": None, "operation": "create",
            "files": {
                "main.tf": 'terraform {\n  required_version = ">= 1.5"\n}\n',
                "variables.tf": 'variable "name" {\n  type = string\n}\n',
                "terraform.tfvars": 'name = "demo"\n',
            },
            "previous": self.record, "checkpoint": self.record.update,
        }

    def publish(self, **arguments):
        arguments = {**self.arguments, **arguments}
        files = arguments.pop("files")
        snapshot = self.publisher.prepare(**arguments)
        return self.publisher.publish(
            task_id=arguments["task_id"], fingerprint=arguments["fingerprint"],
            snapshot=snapshot, files=files, previous=self.record, checkpoint=self.record.update,
        )

    def legacy_publication(self):
        """Seed an open task PR and the ownership proof from the JSON renderer."""
        content = b'{"module": {}}\n'
        blob = hashlib.sha1(content).hexdigest()
        self.github.blobs[blob] = content
        self.github.trees["legacy-tree"] = [{
            "path": "stacks/dev/agent-task-42.tf.json",
            "mode": "100644", "type": "blob", "sha": blob,
        }]
        self.github.commits["legacy-head"] = {
            "message": "Legacy JSON generation", "tree": {"sha": "legacy-tree"},
        }
        branch = "automation/ado-42-legacy"
        self.github.branches[branch] = "legacy-head"
        self.github.pulls.append({
            "number": 1, "state": "open", "head": {"ref": branch}, "base": {"ref": "main"},
            "body": "<!-- platform-automation-agent work-item:42 -->",
            "html_url": "https://github.com/example/workloads/pull/1",
        })
        self.record.update({
            "Repository": "example/workloads", "Directory": "stacks/dev",
            "Branch": branch, "Head": "legacy-head",
            "ContentHash": hashlib.sha256(content).hexdigest(),
        })
        return branch

    def test_ref_update_response_loss_recovers_without_duplicate_commits_or_prs(self):
        """Prove PendingCommit can recover an acknowledged-unknown Git mutation."""
        self.github.fail_after_ref = True
        with self.assertRaises(IntegrationError):
            self.publish()
        first = self.publish()
        second = self.publish()
        self.assertEqual(first, second)
        self.assertEqual(self.github.ref_updates, 1)
        self.assertEqual(len(self.github.pulls), 1)
        self.assertEqual(self.github.branches["main"], "base")
        tree = self.github.trees[self.github.commits[first.head]["tree"]["sha"]]
        self.assertEqual({entry["path"] for entry in tree}, {
            "stacks/dev/main.tf", "stacks/dev/variables.tf", "stacks/dev/terraform.tfvars",
        })
        for entry in tree:
            self.assertEqual(
                self.github.blobs[entry["sha"]], self.arguments["files"][entry["path"].split("/")[-1]].encode()
            )

    def test_legacy_json_is_replaced_by_hcl_in_the_existing_pr(self):
        branch = self.legacy_publication()
        result = self.publish()
        tree = self.github.trees[self.github.commits[result.head]["tree"]["sha"]]
        self.assertEqual(result.branch, branch)
        self.assertEqual(len(self.github.pulls), 1)
        self.assertEqual({entry["path"] for entry in tree}, {
            "stacks/dev/main.tf", "stacks/dev/variables.tf", "stacks/dev/terraform.tfvars",
        })
        for entry in tree:
            self.assertEqual(
                self.github.blobs[entry["sha"]], self.arguments["files"][entry["path"].split("/")[-1]].encode()
            )

    def test_legacy_migration_recovers_a_lost_ref_update_without_duplicate_writes(self):
        self.legacy_publication()
        self.github.fail_after_ref = True
        with self.assertRaises(IntegrationError):
            self.publish()
        result = self.publish()
        self.assertEqual(self.publish(), result)
        self.assertEqual(self.github.ref_updates, 1)
        self.assertEqual(len(self.github.pulls), 1)

    def test_changed_legacy_json_is_not_deleted(self):
        branch = self.legacy_publication()
        self.record["ContentHash"] = "unrecognized-content"
        with self.assertRaisesRegex(RejectedRequest, "changed outside this agent"):
            self.publish()
        self.assertEqual(self.github.branches[branch], "legacy-head")
        self.assertEqual(self.github.ref_updates, 0)

    def test_migration_does_not_replace_an_existing_hcl_file(self):
        branch = self.legacy_publication()
        existing = dict(self.github.trees["legacy-tree"][0])
        existing["path"] = "stacks/dev/agent-task-42.tf"
        self.github.trees["legacy-tree"].append(existing)
        with self.assertRaises(RejectedRequest):
            self.publish()
        self.assertEqual(self.github.branches[branch], "legacy-head")
        self.assertEqual(self.github.ref_updates, 0)

    def test_legacy_migration_requires_matching_repository_ownership(self):
        self.legacy_publication()
        self.github.branches["main"] = "legacy-head"
        self.github.pulls[0]["state"] = "closed"
        self.record["Repository"] = "other/workloads"
        with self.assertRaisesRegex(RejectedRequest, "not owned"):
            self.publish()
        self.assertEqual(self.github.ref_updates, 0)

    def test_human_branch_changes_are_not_overwritten(self):
        first = self.publish()
        self.github.commits["human"] = {
            "message": "Human edit", "tree": self.github.commits[first.head]["tree"]
        }
        self.github.branches[first.branch] = "human"
        with self.assertRaisesRegex(RejectedRequest, "human changes"):
            self.publish()
        self.assertEqual(self.github.branches[first.branch], "human")
        self.assertEqual(self.github.ref_updates, 1)

    def test_changed_request_reuses_open_pr_and_updates_its_fingerprint(self):
        first = self.publish()
        updated = {
            **self.arguments, "fingerprint": "b" * 64,
            "files": {
                **self.arguments["files"], "main.tf": 'terraform {\n  required_version = ">= 1.6"\n}\n',
            },
        }
        second = self.publish(**updated)
        self.assertEqual(first.branch, second.branch)
        self.assertEqual(len(self.github.pulls), 1)
        self.assertIn("b" * 64, self.github.pulls[0]["body"])

    def test_unauthorized_destination_causes_no_git_writes(self):
        with self.assertRaisesRegex(RejectedRequest, "allowlist"):
            self.publish(repository="other/repository")
        self.assertEqual(self.github.ref_updates, 0)
        self.assertEqual(self.github.pulls, [])

    def test_root_publication_has_no_dot_prefix_and_preserves_nested_stacks(self):
        self.github.seed_files({
            "README.md": "untouched",
            "stacks/other/main.tf": 'resource "terraform_data" "existing" {}',
            ".ignored.tf": "Terraform ignores this file.",
            "~ignored.auto.tfvars": "Terraform ignores this file too.",
        })
        result = self.publish(directory=".")
        files = {
            entry["path"]: self.github.blobs[entry["sha"]]
            for entry in self.github.trees[self.github.commits[result.head]["tree"]["sha"]]
        }
        self.assertEqual(set(files), {
            "main.tf", "variables.tf", "terraform.tfvars", "README.md", "stacks/other/main.tf",
            ".ignored.tf", "~ignored.auto.tfvars",
        })
        self.assertEqual(files["README.md"], b"untouched")
        self.assertEqual(files["stacks/other/main.tf"], b'resource "terraform_data" "existing" {}')

    def test_create_does_not_replace_handwritten_root_terraform(self):
        self.github.seed_files({"main.tf": "# Hand-written file\n"})
        with self.assertRaisesRegex(RejectedRequest, "operation update"):
            self.publish(directory=".")
        self.assertEqual(self.github.branches, {"main": "base"})

    def test_handwritten_update_is_atomic_and_recovers_lost_response(self):
        self.github.seed_files({
            "main.tf": "# Hand-written module; keep byte-for-byte\n",
            "terraform.tfvars": 'name = "old"\n',
            "unrelated.tf": "# Preserve all other blocks\n",
        })
        arguments = {
            "directory": ".", "operation": "update",
            "files": {"terraform.tfvars": 'name = "new"\n'},
        }
        self.github.fail_after_ref = True
        with self.assertRaises(IntegrationError):
            self.publish(**arguments)
        result = self.publish(**arguments)
        self.assertEqual(self.publish(**arguments), result)
        files = {
            entry["path"]: self.github.blobs[entry["sha"]]
            for entry in self.github.trees[self.github.commits[result.head]["tree"]["sha"]]
        }
        self.assertEqual(files["main.tf"], b"# Hand-written module; keep byte-for-byte\n")
        self.assertEqual(files["unrelated.tf"], b"# Preserve all other blocks\n")
        self.assertEqual(files["terraform.tfvars"], b'name = "new"\n')
        self.assertEqual(self.github.ref_updates, 1)
        self.assertEqual(len(self.github.pulls), 1)

    def test_concurrent_base_change_after_inspection_prevents_publication(self):
        arguments = {key: value for key, value in self.arguments.items() if key != "files"}
        snapshot = self.publisher.prepare(**arguments)
        self.github.commits["human"] = {
            "message": "Concurrent human commit", "tree": {"sha": "empty"},
        }
        self.github.branches["main"] = "human"
        with self.assertRaisesRegex(RejectedRequest, "changed while composing"):
            self.publisher.publish(
                task_id=42, fingerprint=self.arguments["fingerprint"], snapshot=snapshot,
                files=self.arguments["files"], previous=self.record, checkpoint=self.record.update,
            )
        self.assertEqual(self.github.branches, {"main": "human"})
        self.assertEqual(self.github.ref_updates, 0)

    def test_changed_companion_file_is_not_overwritten_on_regeneration(self):
        result = self.publish()
        tree = self.github.trees[self.github.commits[result.head]["tree"]["sha"]]
        self.github.blobs["changed-variables"] = b"# Edited outside the agent\n"
        for entry in tree:
            if entry["path"].endswith("/variables.tf"):
                entry["sha"] = "changed-variables"
        with self.assertRaisesRegex(RejectedRequest, "changed outside this agent"):
            self.publish(fingerprint="b" * 64)
        self.assertEqual(self.github.ref_updates, 1)


class ArchiveDownloadTests(unittest.TestCase):
    """Keep transient download failures useful without leaking signed URL details."""

    def test_interrupted_stream_is_retryable_without_exposing_its_url(self):
        github = GitHub.__new__(GitHub)
        stream = MagicMock()
        stream.__enter__.return_value = stream
        stream.iter_content.side_effect = requests.exceptions.ChunkedEncodingError(
            "https://example.invalid/?token=test-only-token"
        )
        github.request = Mock(return_value=stream)
        with self.assertRaises(IntegrationError) as raised:
            github.archive("example/modules", "a" * 40)
        self.assertTrue(raised.exception.retryable)
        self.assertNotIn("test-only-token", str(raised.exception))


class BranchResolutionTests(unittest.TestCase):
    """Require a full immutable commit from the requested GitHub branch reference."""

    def test_branch_head_lookup_returns_a_full_sha(self):
        github = GitHub(Mock(), "test-only-reader-token", write=False)
        with patch.object(
            github, "get", return_value={"object": {"type": "commit", "sha": "A" * 40}}
        ) as get:
            self.assertEqual(github.branch_commit("example/modules", "main"), "a" * 40)
        get.assert_called_once_with("example/modules", "/git/ref/heads/main")

    def test_non_commit_or_malformed_reference_fails_without_a_fallback(self):
        github = GitHub(Mock(), "test-only-reader-token", write=False)
        for reference in (
            {"object": {"type": "tag", "sha": "a" * 40}},
            {"object": {"type": "commit", "sha": "main"}},
            {"message": "No reference"},
        ):
            with self.subTest(reference=reference), patch.object(github, "get", return_value=reference):
                with self.assertRaises(IntegrationError):
                    github.branch_commit("example/modules", "main")


class TokenAuthenticationTests(unittest.TestCase):
    """Check direct bearer authentication without App JWT/token exchange."""

    def test_reader_and_publisher_share_the_configured_token_without_app_exchange(self):
        http = Mock()
        http.request.side_effect = [response({}), response({}, 201)]
        reader = GitHub(http, "test-only-shared-token", write=False)
        publisher = GitHub(http, "test-only-shared-token", write=True)
        reader.request("GET", "example/modules", "/git/ref/heads/main").close()
        publisher.request(
            "POST", "example/workloads", "/git/refs", accepted=(201,),
            json={"ref": "refs/heads/automation/test", "sha": "a" * 40},
        ).close()
        self.assertEqual(http.request.call_count, 2)
        read_call, write_call = http.request.call_args_list
        self.assertEqual(read_call.args[1], "https://api.github.com/repos/example/modules/git/ref/heads/main")
        self.assertEqual(read_call.kwargs["headers"]["Authorization"], "Bearer test-only-shared-token")
        self.assertEqual(write_call.args[1], "https://api.github.com/repos/example/workloads/git/refs")
        self.assertEqual(write_call.kwargs["headers"]["Authorization"], "Bearer test-only-shared-token")

    def test_reader_cannot_mutate_repositories_even_with_a_token(self):
        http = Mock()
        reader = GitHub(http, "test-only-reader-token", write=False)
        with self.assertRaisesRegex(IntegrationError, "module-reader client cannot modify"):
            reader.request("POST", "example/modules", "/git/refs")
        http.request.assert_not_called()

    def test_rejected_token_does_not_fall_back_to_another_credential(self):
        http = Mock()
        http.request.side_effect = IntegrationError("GitHub returned HTTP 401.")
        reader = GitHub(http, "test-only-expired-token", write=False)
        with self.assertRaisesRegex(IntegrationError, "HTTP 401"):
            reader.get("example/modules")
        http.request.assert_called_once()


if __name__ == "__main__":
    unittest.main()
