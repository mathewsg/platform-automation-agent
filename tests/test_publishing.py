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
from unittest.mock import MagicMock, Mock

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
            "directory": "stacks/dev", "base_branch": None, "content": '{"module": {}}\n',
            "previous": self.record, "checkpoint": self.record.update,
        }

    def test_ref_update_response_loss_recovers_without_duplicate_commits_or_prs(self):
        """Prove PendingCommit can recover an acknowledged-unknown Git mutation."""
        self.github.fail_after_ref = True
        with self.assertRaises(IntegrationError):
            self.publisher.publish(**self.arguments)
        first = self.publisher.publish(**self.arguments)
        second = self.publisher.publish(**self.arguments)
        self.assertEqual(first, second)
        self.assertEqual(self.github.ref_updates, 1)
        self.assertEqual(len(self.github.pulls), 1)
        self.assertEqual(self.github.branches["main"], "base")

    def test_human_branch_changes_are_not_overwritten(self):
        first = self.publisher.publish(**self.arguments)
        self.github.commits["human"] = {
            "message": "Human edit", "tree": self.github.commits[first.head]["tree"]
        }
        self.github.branches[first.branch] = "human"
        with self.assertRaisesRegex(RejectedRequest, "human changes"):
            self.publisher.publish(**self.arguments)
        self.assertEqual(self.github.branches[first.branch], "human")
        self.assertEqual(self.github.ref_updates, 1)

    def test_changed_request_reuses_open_pr_and_updates_its_fingerprint(self):
        first = self.publisher.publish(**self.arguments)
        updated = {
            **self.arguments, "fingerprint": "b" * 64,
            "content": '{"module": {"changed": {}}}\n',
        }
        second = self.publisher.publish(**updated)
        self.assertEqual(first.branch, second.branch)
        self.assertEqual(len(self.github.pulls), 1)
        self.assertIn("b" * 64, self.github.pulls[0]["body"])

    def test_unauthorized_destination_causes_no_git_writes(self):
        with self.assertRaisesRegex(RejectedRequest, "allowlist"):
            self.publisher.publish(**{**self.arguments, "repository": "other/repository"})
        self.assertEqual(self.github.ref_updates, 0)
        self.assertEqual(self.github.pulls, [])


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


if __name__ == "__main__":
    unittest.main()
