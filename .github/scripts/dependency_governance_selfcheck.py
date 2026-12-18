from __future__ import annotations

import copy
import io
import json
import re
import unittest
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

from dependency_governance import (
    ACTION_LINE,
    Assessment,
    GovernanceError,
    GitHubApi,
    GitHubHttpError,
    PolicyBlock,
    MERGE_COLLISION_POLL_ATTEMPTS,
    PUBLISHED_PIP_CONSUMED_PULL_WORKFLOW_PATHS,
    classify_ecosystem,
    compare_versions,
    ensure_owner_review_and_approval,
    event_pull_number,
    has_exact_owner_approval,
    maybe_merge,
    observe_exact_merge_collision,
    parse_dependabot_metadata,
    parse_positive_integer,
    published_pip_provenance,
    native_required_pull_qualification,
    qualification_for_head,
    reconcile_independently,
    render_comment,
    should_bulk_reconcile,
    request_dependabot_refresh,
    request_exact_head_native_workflow_approvals,
    request_exact_head_qualification_dispatches,
    select_qualification_run,
    trusted_dispatch_identity_matches,
    validate_actions_semantic_change,
    validate_config,
    validate_pip_manual,
    validate_provenance,
    validate_signed_metadata,
    wait_for_exact_head_native_required_checks,
    wait_for_exact_head_qualification_dispatches,
    verify_scheduled_owner_readiness,
    workflow_identity_matches,
)

ROOT = Path(__file__).resolve().parents[2]
CONFIG = json.loads(
    (ROOT / ".github" / "dependency-governance.json").read_text(encoding="utf-8")
)


def canonical_fixture() -> tuple[str, str, dict, dict]:
    base_sha = "a" * 40
    head_sha = "b" * 40
    pull = {
        "number": 54,
        "state": "open",
        "draft": False,
        "created_at": "2026-09-01T12:00:00Z",
        "commits": 1,
        "changed_files": 1,
        "labels": [],
        "user": {"login": CONFIG["botLogin"], "id": CONFIG["botUserId"]},
        "base": {
            "ref": CONFIG["baseBranch"],
            "sha": base_sha,
            "repo": {"full_name": "o/r"},
        },
        "head": {
            "ref": "dependabot/github_actions/routine-actions",
            "sha": head_sha,
            "repo": {"full_name": "o/r"},
        },
    }
    commit = {
        "sha": head_sha,
        "author": {"login": CONFIG["botLogin"], "id": CONFIG["botUserId"]},
        "committer": {"login": CONFIG["trustedCommitterLogin"]},
        "commit": {
            "author": {
                "name": CONFIG["botLogin"],
                "email": CONFIG["botAuthorEmail"],
            },
            "committer": {
                "name": CONFIG["gitCommitterName"],
                "email": CONFIG["gitCommitterEmail"],
            },
            "verification": {
                "verified": True,
                "reason": "valid",
                "signature": "fixture-signature",
            },
            "message": (
                "deps(deps): bump actions/checkout\n\n---\nupdated-dependencies:\n"
                "- dependency-name: actions/checkout\n"
                "  dependency-version: '7.0.2'\n"
                "  dependency-type: direct:production\n"
                "  update-type: version-update:semver-patch\n"
                "...\n\n"
                + CONFIG["signedOffBy"]
            ),
        },
        "parents": [{"sha": base_sha}],
    }
    return base_sha, head_sha, pull, commit


class OwnerApi:
    def __init__(self, login: str = "portyu9", user_id: int = 35150859):
        self.identity = {"login": login, "id": user_id}
        self.comments: list[dict] = []
        self.reviews: list[dict] = []
        self.workflow_approvals: list[int] = []

    def get(self, path: str) -> dict:
        if path == "https://api.github.com/user":
            return self.identity
        raise AssertionError(path)

    def paginate(self, path: str, selector: str | None = None) -> list[dict]:
        if path.endswith("/comments"):
            return self.comments
        if path.endswith("/reviews"):
            return self.reviews
        raise AssertionError(path)

    def post(self, path: str, payload: dict) -> dict:
        if path.endswith("/comments"):
            item = {"id": len(self.comments) + 1, "body": payload["body"], "user": dict(self.identity)}
            self.comments.append(item)
            return item
        if path.endswith("/reviews"):
            item = {"id": len(self.reviews) + 1, "body": payload["body"], "user": dict(self.identity), "state": "APPROVED", "commit_id": payload["commit_id"]}
            self.reviews.append(item)
            return item
        match = re.fullmatch(r"/actions/runs/(\d+)/approve", path)
        if match:
            run_id = int(match.group(1))
            self.workflow_approvals.append(run_id)
            return {"approved": True, "runId": run_id}
        raise AssertionError(path)


class DependencyGovernanceTests(unittest.TestCase):
    def test_idle_scheduled_owner_readiness_fails_closed(self) -> None:
        valid = OwnerApi(CONFIG["ownerApprovalLogin"], CONFIG["ownerApprovalUserId"])
        self.assertEqual(
            verify_scheduled_owner_readiness("schedule", valid, CONFIG),
            {"checked": True, "identity": "verified"},
        )
        with self.assertRaisesRegex(GovernanceError, "DEPENDABOT_OWNER_TOKEN is required"):
            verify_scheduled_owner_readiness("schedule", None, CONFIG)
        wrong_id = OwnerApi(CONFIG["ownerApprovalLogin"], CONFIG["ownerApprovalUserId"] + 1)
        with self.assertRaisesRegex(GovernanceError, "configured repository owner identity"):
            verify_scheduled_owner_readiness("schedule", wrong_id, CONFIG)
        with (
            patch.object(valid, "get", side_effect=GovernanceError("expired owner token")),
            self.assertRaisesRegex(GovernanceError, "expired owner token"),
        ):
            verify_scheduled_owner_readiness("schedule", valid, CONFIG)

    def test_readiness_does_not_touch_owner_in_non_scheduled_events(self) -> None:
        class UnexpectedOwner:
            def get(self, path: str) -> dict:
                raise AssertionError(f"unexpected credential probe: {path}")
        for event in ("push", "pull_request", "workflow_run", "workflow_dispatch"):
            self.assertEqual(
                verify_scheduled_owner_readiness(event, UnexpectedOwner(), CONFIG),
                {"checked": False},
            )

    def test_config_is_fail_closed(self) -> None:
        self.assertEqual(validate_config(CONFIG), [])
        major = {
            **CONFIG,
            "allowedActionUpdateTypes": [
                *CONFIG["allowedActionUpdateTypes"],
                "version-update:semver-major",
            ],
        }
        self.assertTrue(validate_config(major))
        self.assertTrue(validate_config({**CONFIG, "manualReviewPaths": []}))
        self.assertTrue(validate_config({**CONFIG, "ownerApprovalRequired": False}))
        self.assertTrue(validate_config({**CONFIG, "ownerApprovalUserId": 0}))
        for invalid in (None, False, 0, 29, "30", 1441, 30.5):
            self.assertTrue(validate_config({**CONFIG, "nativeRefreshEscalationMinutes": invalid}))

    def test_positive_integer_parser(self) -> None:
        self.assertEqual(parse_positive_integer("54"), 54)
        for value in ("0", "-1", "1.5", "abc", "9007199254740992"):
            with self.assertRaises(GovernanceError):
                parse_positive_integer(value)

    def test_metadata_parser(self) -> None:
        _, _, _, commit = canonical_fixture()
        metadata = parse_dependabot_metadata(commit["commit"]["message"])
        self.assertEqual(metadata[0]["name"], "actions/checkout")
        self.assertEqual(metadata[0]["updateType"], "version-update:semver-patch")

    def test_signed_metadata_requires_dependency_records(self) -> None:
        _, _, _, commit = canonical_fixture()
        self.assertTrue(validate_signed_metadata(commit)["eligible"])
        self.assertFalse(
            validate_signed_metadata({"commit": {"message": CONFIG["signedOffBy"]}})[
                "eligible"
            ]
        )

    def test_provenance_accepts_only_canonical_untouched_dependabot_commit(self) -> None:
        base, _, pull, commit = canonical_fixture()
        result = validate_provenance(
            pull,
            [commit],
            base,
            CONFIG,
            now=datetime(2026, 9, 2, 12, tzinfo=timezone.utc),
        )
        self.assertTrue(result["eligible"], result["reasons"])

    def test_provenance_rejects_spoofed_bot_identity(self) -> None:
        base, _, pull, commit = canonical_fixture()
        commit = json.loads(json.dumps(commit))
        commit["author"]["id"] = 123
        commit["commit"]["author"]["email"] = "dependabot[bot]@example.invalid"
        result = validate_provenance(
            pull,
            [commit],
            base,
            CONFIG,
            now=datetime(2026, 9, 2, 12, tzinfo=timezone.utc),
        )
        self.assertFalse(result["eligible"])
        self.assertRegex("\n".join(result["reasons"]), r"numeric identity|author email")

    def test_provenance_rejects_non_github_materialization_and_invalid_signature(self) -> None:
        base, _, pull, commit = canonical_fixture()
        commit = json.loads(json.dumps(commit))
        commit["committer"]["login"] = "someone"
        commit["commit"]["verification"]["reason"] = "unknown_key"
        result = validate_provenance(
            pull,
            [commit],
            base,
            CONFIG,
            now=datetime(2026, 9, 2, 12, tzinfo=timezone.utc),
        )
        self.assertFalse(result["eligible"])
        self.assertRegex("\n".join(result["reasons"]), r"materialized|signature")

    def test_provenance_rejects_human_second_commit_and_stale_base(self) -> None:
        base, _, pull, commit = canonical_fixture()
        pull2 = json.loads(json.dumps(pull))
        pull2["commits"] = 2
        result = validate_provenance(
            pull2,
            [commit, {"sha": "c" * 40}],
            base,
            CONFIG,
            now=datetime(2026, 9, 2, 12, tzinfo=timezone.utc),
        )
        self.assertFalse(result["eligible"])
        stale = validate_provenance(
            pull,
            [commit],
            "d" * 40,
            CONFIG,
            now=datetime(2026, 9, 2, 12, tzinfo=timezone.utc),
        )
        self.assertFalse(stale["eligible"])

    def test_provenance_rejects_age_and_manual_review_label(self) -> None:
        base, _, pull, commit = canonical_fixture()
        old = json.loads(json.dumps(pull))
        old["created_at"] = "2026-08-01T12:00:00Z"
        labeled = json.loads(json.dumps(pull))
        labeled["labels"] = [{"name": "manual-review"}]
        now = datetime(2026, 9, 2, 12, tzinfo=timezone.utc)
        self.assertFalse(validate_provenance(old, [commit], base, CONFIG, now=now)["eligible"])
        self.assertFalse(
            validate_provenance(labeled, [commit], base, CONFIG, now=now)["eligible"]
        )

    def test_ecosystem_classification_is_exact(self) -> None:
        self.assertEqual(
            classify_ecosystem([{"filename": "requirements.txt"}], CONFIG), "pip"
        )
        self.assertEqual(
            classify_ecosystem([{"filename": ".github/workflows/ci.yml"}], CONFIG),
            "github-actions",
        )
        self.assertEqual(
            classify_ecosystem(
                [{"filename": "requirements.txt"}, {"filename": "README.md"}], CONFIG
            ),
            "unknown",
        )

    def test_pip_is_deliberately_manual_due_to_hash_lock_provenance(self) -> None:
        result = validate_pip_manual(CONFIG)
        self.assertFalse(result["eligible"])
        self.assertIn("four interpreter-specific hash locks", result["reasons"][0])

    def test_action_line_requires_immutable_sha_and_version_annotation(self) -> None:
        good = "      - uses: actions/checkout@" + "a" * 40 + " # v7.0.1"
        codeql = "        uses: github/codeql-action/init@" + "b" * 40 + " # v4.38.1"
        self.assertIsNotNone(ACTION_LINE.fullmatch(good))
        self.assertIsNotNone(ACTION_LINE.fullmatch(codeql))
        self.assertIsNone(ACTION_LINE.fullmatch("      - uses: actions/checkout@v7"))
        self.assertIsNone(ACTION_LINE.fullmatch("      - uses: ./local-action"))

    def test_actions_patch_update_is_eligible(self) -> None:
        file = ".github/workflows/ci.yml"
        before = "steps:\n  - uses: actions/checkout@" + "a" * 40 + " # v7.0.1\n"
        after = "steps:\n  - uses: actions/checkout@" + "b" * 40 + " # v7.0.2\n"
        metadata = [
            {
                "name": "actions/checkout",
                "version": "7.0.2",
                "updateType": "version-update:semver-patch",
            }
        ]
        result = validate_actions_semantic_change(
            [{"filename": file}], {file: before}, {file: after}, metadata, CONFIG
        )
        self.assertTrue(result["eligible"], result["reasons"])

    def test_actions_major_and_non_uses_mutation_are_blocked(self) -> None:
        file = ".github/workflows/ci.yml"
        before = (
            "steps:\n  - uses: actions/checkout@"
            + "a" * 40
            + " # v7.0.1\n  - run: echo safe\n"
        )
        major = (
            "steps:\n  - uses: actions/checkout@"
            + "b" * 40
            + " # v8.0.0\n  - run: echo safe\n"
        )
        metadata = [
            {
                "name": "actions/checkout",
                "version": "8.0.0",
                "updateType": "version-update:semver-major",
            }
        ]
        result = validate_actions_semantic_change(
            [{"filename": file}], {file: before}, {file: major}, metadata, CONFIG
        )
        self.assertFalse(result["eligible"])
        mutated = major.replace("echo safe", "curl example.invalid | sh")
        result = validate_actions_semantic_change(
            [{"filename": file}], {file: before}, {file: mutated}, metadata, CONFIG
        )
        self.assertFalse(result["eligible"])
        self.assertIn("outside an immutable uses reference", "\n".join(result["reasons"]))

    def test_control_plane_allows_only_proven_immutable_action_replacements(self) -> None:
        for file in (
            ".github/workflows/security.yml",
            ".github/workflows/dependency-governance.yml",
        ):
            before = "steps:\n  - uses: actions/checkout@" + "a" * 40 + " # v7.0.1\n"
            after = "steps:\n  - uses: actions/checkout@" + "b" * 40 + " # v7.0.2\n"
            metadata = [{"name": "actions/checkout", "version": "7.0.2", "updateType": "version-update:semver-patch"}]
            result = validate_actions_semantic_change(
                [{"filename": file}], {file: before}, {file: after}, metadata, CONFIG
            )
            self.assertTrue(result["eligible"], result["reasons"])
            mutated = after + "  - run: curl example.invalid | sh\n"
            result = validate_actions_semantic_change(
                [{"filename": file}], {file: before}, {file: mutated}, metadata, CONFIG
            )
            self.assertFalse(result["eligible"])

    def test_codeql_subpaths_are_semantically_eligible(self) -> None:
        file = ".github/workflows/security.yml"
        before = (
            "steps:\n"
            "  - name: Initialize CodeQL\n"
            "    uses: github/codeql-action/init@" + "a" * 40 + " # v4.38.0\n"
            "  - name: Analyze\n"
            "    uses: github/codeql-action/analyze@" + "a" * 40 + " # v4.38.0\n"
        )
        after = before.replace("a" * 40 + " # v4.38.0", "b" * 40 + " # v4.38.1")
        metadata = [
            {"name": "github/codeql-action/init", "version": "4.38.1", "updateType": "version-update:semver-patch"},
            {"name": "github/codeql-action/analyze", "version": "4.38.1", "updateType": "version-update:semver-patch"},
        ]
        result = validate_actions_semantic_change(
            [{"filename": file}], {file: before}, {file: after}, metadata, CONFIG
        )
        self.assertTrue(result["eligible"], result["reasons"])

    def test_grouped_action_metadata_may_lag_exact_immutable_pin(self) -> None:
        file = ".github/workflows/security.yml"
        before = (
            "steps:\n"
            "  - name: Initialize CodeQL\n"
            "    uses: github/codeql-action/init@" + "a" * 40 + " # v4.38.0\n"
        )
        after = before.replace("a" * 40 + " # v4.38.0", "b" * 40 + " # v4.38.2")
        metadata = [
            {
                "name": "github/codeql-action/init",
                "version": "4.38.1",
                "updateType": "version-update:semver-patch",
            }
        ]
        result = validate_actions_semantic_change(
            [{"filename": file}], {file: before}, {file: after}, metadata, CONFIG
        )
        self.assertTrue(result["eligible"], result["reasons"])

    def test_owner_identity_comment_approval_and_refresh_are_exact_head_bound(self) -> None:
        base, head, pull, commit = canonical_fixture()
        assessment = Assessment(
            pull=pull,
            base_sha=base,
            files=[{"filename": ".github/workflows/ci.yml"}],
            ecosystem="github-actions",
            provenance={"eligible": True, "reasons": [], "commit": commit},
            metadata={"eligible": True, "reasons": [], "metadata": []},
            semantic={"eligible": True, "reasons": [], "changes": []},
            qualification={"allSuccess": True, "anyFailed": False, "qualifications": []},
        )
        owner = OwnerApi(CONFIG["ownerApprovalLogin"], CONFIG["ownerApprovalUserId"])
        ensure_owner_review_and_approval(owner, assessment, CONFIG)
        self.assertEqual(len(owner.comments), 1)
        self.assertEqual(len(owner.reviews), 1)
        self.assertTrue(has_exact_owner_approval(owner, pull["number"], head, CONFIG))
        ensure_owner_review_and_approval(owner, assessment, CONFIG)
        self.assertEqual(len(owner.comments), 1)
        self.assertEqual(len(owner.reviews), 1)
        with self.assertRaises(GovernanceError):
            ensure_owner_review_and_approval(OwnerApi("github-actions[bot]", 41898282), assessment, CONFIG)
        stale = Assessment(
            pull=pull,
            base_sha="c" * 40,
            files=assessment.files,
            ecosystem=assessment.ecosystem,
            provenance={"eligible": False, "reasons": ["PR is not rebased directly on the current base branch head"], "commit": commit},
            metadata=assessment.metadata,
            semantic=assessment.semantic,
            qualification=assessment.qualification,
        )
        refresh_owner = OwnerApi(CONFIG["ownerApprovalLogin"], CONFIG["ownerApprovalUserId"])
        self.assertTrue(request_dependabot_refresh(refresh_owner, stale, CONFIG))
        self.assertIn("dependency-owner-refresh", refresh_owner.comments[0]["body"])
        self.assertNotIn("@dependabot", refresh_owner.comments[0]["body"])
        self.assertEqual(refresh_owner.comments[1]["body"], "@dependabot rebase")
        self.assertTrue(request_dependabot_refresh(refresh_owner, stale, CONFIG))
        self.assertEqual(len(refresh_owner.comments), 2)

        published = Assessment(
            pull=pull,
            base_sha="d" * 40,
            files=[
                {"filename": "requirements.txt"},
                {"filename": "requirements-lock/python-3.11.txt"},
                {"filename": "requirements-lock/python-3.12.txt"},
                {"filename": "requirements-lock/python-3.13.txt"},
                {"filename": "requirements-lock/python-3.14.txt"},
                {"filename": "requirements-lock/manifest.json"},
            ],
            ecosystem="pip",
            provenance={
                "eligible": False,
                "reasons": ["PR is not rebased directly on the current base branch head"],
                "commit": commit,
                "state": "dependabot-plus-trusted-lock-publisher",
            },
            metadata=assessment.metadata,
            semantic={"eligible": True, "reasons": [], "changes": []},
            qualification=assessment.qualification,
        )
        recreate_owner = OwnerApi(CONFIG["ownerApprovalLogin"], CONFIG["ownerApprovalUserId"])
        self.assertTrue(request_dependabot_refresh(recreate_owner, published, CONFIG))
        self.assertIn("trusted publisher", recreate_owner.comments[0]["body"])
        self.assertNotIn("@dependabot", recreate_owner.comments[0]["body"])
        self.assertEqual(recreate_owner.comments[1]["body"], "@dependabot recreate")
        self.assertTrue(request_dependabot_refresh(recreate_owner, published, CONFIG))
        self.assertEqual(len(recreate_owner.comments), 2)

    def test_owner_refresh_escalates_expired_native_rebase_once_without_bypassing_provenance(self) -> None:
        _, head, pull, commit = canonical_fixture()
        start = datetime(2026, 10, 4, 12, tzinfo=timezone.utc)
        stale = Assessment(
            pull=pull, base_sha="c" * 40,
            files=[{"filename": ".github/workflows/ci.yml"}],
            ecosystem="github-actions",
            provenance={"eligible": False, "reasons": [
                "PR is not rebased directly on the current base branch head"
            ], "commit": commit},
            metadata={"eligible": True, "reasons": [], "metadata": []},
            semantic={"eligible": True, "reasons": [], "changes": []},
            qualification=None,
        )
        lease = timedelta(minutes=CONFIG["nativeRefreshEscalationMinutes"])
        owner = OwnerApi(CONFIG["ownerApprovalLogin"], CONFIG["ownerApprovalUserId"])
        self.assertTrue(request_dependabot_refresh(owner, stale, CONFIG, observed_at=start))
        self.assertEqual(len(owner.comments), 2)
        self.assertTrue(owner.comments[0]["body"].startswith("<!-- dependency-owner-refresh"))
        self.assertEqual(owner.comments[1]["body"], "@dependabot rebase")
        owner.comments[1]["created_at"] = start.isoformat()
        request_dependabot_refresh(
            owner, stale, CONFIG, observed_at=start + lease - timedelta(microseconds=1)
        )
        self.assertEqual(len(owner.comments), 2)
        request_dependabot_refresh(owner, stale, CONFIG, observed_at=start + lease)
        self.assertEqual(len(owner.comments), 4)
        self.assertTrue(owner.comments[2]["body"].startswith("<!-- dependency-owner-refresh"))
        self.assertEqual(owner.comments[3]["body"], "@dependabot recreate")
        self.assertIn(head, owner.comments[2]["body"])
        request_dependabot_refresh(owner, stale, CONFIG, observed_at=start + timedelta(days=1))
        self.assertEqual(len(owner.comments), 4, "one recreate per exact source")

        for invalid_stamp in ("invalid", "2100-01-01T00:00:00Z"):
            unknown = OwnerApi()
            request_dependabot_refresh(unknown, stale, CONFIG, observed_at=start)
            unknown.comments[1]["created_at"] = invalid_stamp
            request_dependabot_refresh(unknown, stale, CONFIG, observed_at=start + lease)
            self.assertEqual(len(unknown.comments), 2)
        imposter = OwnerApi()
        imposter.comments.append({
            "body": owner.comments[0]["body"],
            "created_at": start.isoformat(),
            "user": {"login": "attacker", "id": 12},
        })
        request_dependabot_refresh(imposter, stale, CONFIG, observed_at=start + lease)
        self.assertEqual(imposter.comments[-1]["body"], "@dependabot rebase")
        self.assertEqual(len(imposter.comments), 3)

        stale.pull["head"]["sha"] = "d" * 40
        request_dependabot_refresh(owner, stale, CONFIG, observed_at=start + lease)
        self.assertEqual(len(owner.comments), 6)
        self.assertEqual(owner.comments[-1]["body"], "@dependabot rebase")
        with self.assertRaises(GovernanceError):
            request_dependabot_refresh(owner, stale, CONFIG, observed_at=datetime(2026, 10, 4, 12))
        blocked = copy.deepcopy(stale)
        blocked.provenance["reasons"].append("unverified bot metadata")
        self.assertFalse(request_dependabot_refresh(owner, blocked, CONFIG, observed_at=start))

    def test_refresh_recovers_marker_only_write_and_never_replays_executable_command(self) -> None:
        _, _, pull, commit = canonical_fixture()
        stale = Assessment(
            pull=pull,
            base_sha="c" * 40,
            files=[{"filename": ".github/workflows/ci.yml"}],
            ecosystem="github-actions",
            provenance={"eligible": False, "reasons": [
                "PR is not rebased directly on the current base branch head"
            ], "commit": commit},
            metadata={"eligible": True, "reasons": [], "metadata": []},
            semantic={"eligible": True, "reasons": [], "changes": []},
            qualification=None,
        )

        class FailCommandOnce(OwnerApi):
            fail_once = True

            def post(self, path: str, payload: dict) -> dict:
                if payload.get("body") == "@dependabot rebase" and self.fail_once:
                    self.fail_once = False
                    raise GovernanceError("temporary GitHub comment POST failure")
                return super().post(path, payload)

        owner = FailCommandOnce()
        with self.assertRaisesRegex(GovernanceError, "temporary GitHub comment"):
            request_dependabot_refresh(owner, stale, CONFIG)
        self.assertEqual(len(owner.comments), 1)
        self.assertIn("dependency-owner-refresh", owner.comments[0]["body"])
        request_dependabot_refresh(owner, stale, CONFIG)
        self.assertEqual([c["body"] for c in owner.comments[1:]], ["@dependabot rebase"])
        request_dependabot_refresh(owner, stale, CONFIG)
        self.assertEqual(len(owner.comments), 2)

        # Legacy inline commands were audited but never acknowledged by Dependabot.
        # One exact bare comment repairs them without another metadata marker.
        legacy = OwnerApi()
        legacy.comments.append({
            "id": 1,
            "body": "@dependabot rebase\\n\\n<!-- dependency-owner-refresh:v1:"
                    + pull["head"]["sha"] + ":" + stale.base_sha + ":rebase -->",
            "user": dict(legacy.identity),
        })
        request_dependabot_refresh(legacy, stale, CONFIG)
        self.assertEqual(legacy.comments[-1]["body"], "@dependabot rebase")
        self.assertEqual(len(legacy.comments), 2)

        # An unrelated old standalone command before this exact marker
        # must not suppress a new command for the current head.
        prior = OwnerApi()
        prior.post("/issues/54/comments", {"body": "@dependabot rebase"})
        request_dependabot_refresh(prior, stale, CONFIG)
        self.assertEqual(prior.comments[-1]["body"], "@dependabot rebase")
        self.assertEqual(len(prior.comments), 3)
        request_dependabot_refresh(prior, stale, CONFIG)
        self.assertEqual(len(prior.comments), 3)


    def _stale_refresh_fixture(self, published: bool = True) -> Assessment:
        _, _, pull, commit = canonical_fixture()
        return Assessment(
            pull=pull, base_sha="c" * 40, files=[{"filename": "requirements.txt"}],
            ecosystem="pip" if published else "github-actions",
            provenance={
                "eligible": False,
                "reasons": ["PR is not rebased directly on the current base branch head"],
                "commit": commit,
                "state": "dependabot-plus-trusted-lock-publisher" if published else "signed",
            },
            metadata={"eligible": True, "reasons": [], "metadata": []},
            semantic={"eligible": True, "reasons": [], "changes": []},
            qualification=None,
        )

    def test_published_refresh_retry_is_head_bound_bounded_and_reactions_are_not_progress(self) -> None:
        stale = self._stale_refresh_fixture()
        start = datetime(2026, 12, 18, 12, tzinfo=timezone.utc)
        lease = timedelta(minutes=CONFIG["nativeRefreshEscalationMinutes"])
        owner = OwnerApi()
        request_dependabot_refresh(owner, stale, CONFIG, observed_at=start)
        owner.comments[1]["created_at"] = start.isoformat()
        owner.comments[1]["reactions"] = {"+1": 1}
        advanced = copy.deepcopy(stale)
        object.__setattr__(advanced, "base_sha", "d" * 40)
        request_dependabot_refresh(owner, advanced, CONFIG, observed_at=start + lease - timedelta(microseconds=1))
        self.assertEqual(len(owner.comments), 2, "main advance must not create another receipt")
        request_dependabot_refresh(owner, advanced, CONFIG, observed_at=start + lease)
        self.assertEqual(len(owner.comments), 4)
        self.assertIn(":recreate-retry -->", owner.comments[2]["body"])
        self.assertNotIn("@dependabot", owner.comments[2]["body"])
        self.assertEqual(owner.comments[3]["body"], "@dependabot recreate")
        owner.comments[3]["created_at"] = (start + lease).isoformat()
        request_dependabot_refresh(owner, advanced, CONFIG, observed_at=start + 2 * lease - timedelta(microseconds=1))
        self.assertEqual(len(owner.comments), 4)
        with self.assertRaisesRegex(GovernanceError, "native refresh exhausted"):
            request_dependabot_refresh(owner, advanced, CONFIG, observed_at=start + 2 * lease)
        self.assertEqual(len(owner.comments), 4, "no unbounded recreate loop")
        advanced.pull["head"]["sha"] = "e" * 40
        request_dependabot_refresh(owner, advanced, CONFIG, observed_at=start + 2 * lease)
        self.assertEqual(len(owner.comments), 6, "new source starts its own lifecycle")

    def test_refresh_pairs_legacy_commands_to_distinct_receipts_across_main_advances(self) -> None:
        stale = self._stale_refresh_fixture()
        start = datetime(2026, 12, 18, 12, tzinfo=timezone.utc)
        lease = timedelta(minutes=CONFIG["nativeRefreshEscalationMinutes"])
        owner = OwnerApi()
        for index, base in enumerate(("c" * 40, "d" * 40)):
            owner.post("/issues/54/comments", {"body":
                "<!-- dependency-owner-refresh:v1:" + stale.pull["head"]["sha"]
                + ":" + base + ":recreate -->\nLegacy exact-source receipt"})
            owner.post("/issues/54/comments", {"body": "@dependabot recreate"})
            owner.comments[-1]["created_at"] = (start + timedelta(minutes=index)).isoformat()
        request_dependabot_refresh(owner, stale, CONFIG, observed_at=start + lease + timedelta(minutes=1))
        self.assertEqual(len(owner.comments), 6)
        self.assertIn(":recreate-retry -->", owner.comments[-2]["body"])
        owner.comments[-1]["created_at"] = (start + lease + timedelta(minutes=1)).isoformat()
        request_dependabot_refresh(owner, stale, CONFIG, observed_at=start + lease + timedelta(minutes=2))
        self.assertEqual(len(owner.comments), 6)

    def test_refresh_rebase_lease_survives_advancing_main_without_duplicate_rebase(self) -> None:
        stale = self._stale_refresh_fixture(published=False)
        start = datetime(2026, 12, 18, 12, tzinfo=timezone.utc)
        lease = timedelta(minutes=CONFIG["nativeRefreshEscalationMinutes"])
        owner = OwnerApi()
        request_dependabot_refresh(owner, stale, CONFIG, observed_at=start)
        owner.comments[1]["created_at"] = start.isoformat()
        object.__setattr__(stale, "base_sha", "d" * 40)
        request_dependabot_refresh(owner, stale, CONFIG, observed_at=start + lease)
        self.assertEqual([item["body"] for item in owner.comments if item["body"].startswith("@")],
                         ["@dependabot rebase", "@dependabot recreate"])

    def test_refresh_retry_resumes_marker_only_write_without_duplicate_audit(self) -> None:
        stale = self._stale_refresh_fixture()
        start = datetime(2026, 12, 18, 12, tzinfo=timezone.utc)
        lease = timedelta(minutes=CONFIG["nativeRefreshEscalationMinutes"])
        class FailRetryOnce(OwnerApi):
            fail_once = True
            def post(self, path: str, payload: dict) -> dict:
                if len(self.comments) == 3 and payload.get("body") == "@dependabot recreate" and self.fail_once:
                    self.fail_once = False
                    raise GovernanceError("interrupted native retry command")
                return super().post(path, payload)
        owner = FailRetryOnce()
        request_dependabot_refresh(owner, stale, CONFIG, observed_at=start)
        owner.comments[1]["created_at"] = start.isoformat()
        with self.assertRaisesRegex(GovernanceError, "interrupted native retry"):
            request_dependabot_refresh(owner, stale, CONFIG, observed_at=start + lease)
        self.assertEqual(len(owner.comments), 3)
        request_dependabot_refresh(owner, stale, CONFIG, observed_at=start + lease)
        self.assertEqual(len(owner.comments), 4)
        request_dependabot_refresh(owner, stale, CONFIG, observed_at=start + lease)
        self.assertEqual(len(owner.comments), 4)

    def test_refresh_rejects_duplicate_receipts_and_commands_without_extra_writes(self) -> None:
        stale = self._stale_refresh_fixture()
        owner = OwnerApi()
        request_dependabot_refresh(owner, stale, CONFIG)
        owner.post("/issues/54/comments", {"body": owner.comments[0]["body"]})
        with self.assertRaisesRegex(GovernanceError, "ambiguous"):
            request_dependabot_refresh(owner, stale, CONFIG)
        self.assertEqual(len(owner.comments), 3)
        owner = OwnerApi()
        request_dependabot_refresh(owner, stale, CONFIG)
        owner.post("/issues/54/comments", {"body": "@dependabot recreate"})
        with self.assertRaisesRegex(GovernanceError, "standalone commands"):
            request_dependabot_refresh(owner, stale, CONFIG)
        self.assertEqual(len(owner.comments), 3)

    def test_refresh_does_not_borrow_a_command_after_another_head_receipt(self) -> None:
        stale = self._stale_refresh_fixture()
        owner = OwnerApi()
        request_dependabot_refresh(owner, stale, CONFIG)
        owner.comments.pop()
        owner.post("/issues/54/comments", {"body":
            "<!-- dependency-owner-refresh:v1:" + "e" * 40 + ":" + stale.base_sha + ":recreate -->"})
        owner.post("/issues/54/comments", {"body": "@dependabot recreate"})
        with self.assertRaisesRegex(GovernanceError, "no attributable command"):
            request_dependabot_refresh(owner, stale, CONFIG)
        self.assertEqual(len(owner.comments), 3)

    def test_refresh_forged_owner_app_receipts_cannot_authorize_retry(self) -> None:
        stale = self._stale_refresh_fixture()
        owner = OwnerApi()
        request_dependabot_refresh(owner, stale, CONFIG)
        owner.comments[0]["performed_via_github_app"] = {"id": 15368}
        request_dependabot_refresh(owner, stale, CONFIG)
        self.assertEqual(len(owner.comments), 4)
        self.assertNotIn(":recreate-retry", owner.comments[-2]["body"])

    def test_refresh_retry_requires_valid_execution_clock_and_grounded_history(self) -> None:
        stale = self._stale_refresh_fixture()
        start = datetime(2026, 12, 18, 12, tzinfo=timezone.utc)
        lease = timedelta(minutes=CONFIG["nativeRefreshEscalationMinutes"])
        for stamp in ("invalid", "2100-01-01T00:00:00Z", "2026-12-18T12:00:00"):
            owner = OwnerApi()
            request_dependabot_refresh(owner, stale, CONFIG, observed_at=start)
            owner.comments[1]["created_at"] = stamp
            request_dependabot_refresh(owner, stale, CONFIG, observed_at=start + lease)
            self.assertEqual(len(owner.comments), 2)
        owner = OwnerApi()
        owner.post("/issues/54/comments", {"body":
            "<!-- dependency-owner-refresh:v1:" + stale.pull["head"]["sha"]
            + ":" + stale.base_sha + ":recreate-retry -->"})
        with self.assertRaisesRegex(GovernanceError, "ungrounded"):
            request_dependabot_refresh(owner, stale, CONFIG, observed_at=start)

    def test_version_comparison_treats_zero_minor_as_breaking_risk(self) -> None:
        self.assertEqual(compare_versions("7.0.1", "7.0.2"), "patch")
        self.assertEqual(compare_versions("7.0.1", "7.1.0"), "minor")
        self.assertEqual(compare_versions("7.0.1", "8.0.0"), "major")
        self.assertEqual(compare_versions("0.36.0", "0.37.0"), "major-risk")
        self.assertEqual(compare_versions("7.0.1", "6.9.9"), "downgrade")

    def test_workflow_identity_binds_name_path_event_head_branch_and_optional_pr(self) -> None:
        _, head, pull, _ = canonical_fixture()
        requirement = CONFIG["requiredWorkflows"][0]
        run = {
            "id": 1,
            "name": requirement["workflow"],
            "path": f".github/workflows/{requirement['file']}",
            "event": "pull_request",
            "head_sha": head,
            "head_branch": pull["head"]["ref"],
            "pull_requests": [],
            "updated_at": "2026-09-02T10:00:00Z",
        }
        self.assertTrue(workflow_identity_matches(run, pull, requirement))
        self.assertTrue(
            workflow_identity_matches(
                {**run, "pull_requests": [{"number": pull["number"]}]}, pull, requirement
            )
        )
        for mutation in (
            {"name": "fake"},
            {"path": ".github/workflows/fake.yml"},
            {"event": "push"},
            {"head_sha": "c" * 40},
            {"head_branch": "dependabot/other"},
            {"pull_requests": [{"number": 999}]},
        ):
            self.assertFalse(workflow_identity_matches({**run, **mutation}, pull, requirement))
        newer_wrong = {
            **run,
            "id": 2,
            "path": ".github/workflows/fake.yml",
            "updated_at": "2026-09-02T11:00:00Z",
        }
        self.assertEqual(select_qualification_run([newer_wrong, run], pull, requirement)["id"], 1)

    def test_trusted_workflow_dispatch_is_exact_actor_and_subject_bound(self) -> None:
        _, head, pull, _ = canonical_fixture()
        requirement = CONFIG["requiredWorkflows"][0]
        dispatch = {
            "id": 2,
            "name": requirement["workflow"],
            "path": f".github/workflows/{requirement['file']}",
            "event": "workflow_dispatch",
            "head_sha": head,
            "head_branch": pull["head"]["ref"],
            "actor": {
                "login": CONFIG["trustedWorkflowDispatchActorLogin"],
                "id": CONFIG["trustedWorkflowDispatchActorUserId"],
            },
            "triggering_actor": {
                "login": CONFIG["trustedWorkflowDispatchActorLogin"],
                "id": CONFIG["trustedWorkflowDispatchActorUserId"],
            },
            "updated_at": "2026-09-02T11:00:00Z",
        }
        self.assertTrue(
            trusted_dispatch_identity_matches(dispatch, pull, requirement, CONFIG)
        )
        for mutation in (
            {"event": "push"},
            {"head_sha": "c" * 40},
            {"head_branch": "dependabot/other"},
            {"actor": {"login": "portyu9", "id": CONFIG["ownerApprovalUserId"]}},
            {
                "triggering_actor": {
                    "login": "portyu9",
                    "id": CONFIG["ownerApprovalUserId"],
                }
            },
        ):
            self.assertFalse(
                trusted_dispatch_identity_matches(
                    {**dispatch, **mutation}, pull, requirement, CONFIG
                )
            )

        pull_run = {
            **dispatch,
            "id": 1,
            "event": "pull_request",
            "actor": None,
            "triggering_actor": None,
            "pull_requests": [{"number": pull["number"]}],
            "updated_at": "2026-09-02T10:00:00Z",
        }
        selected = select_qualification_run(
            [pull_run, dispatch], pull, requirement, CONFIG
        )
        self.assertEqual(selected["id"], 2)

    def test_published_pip_consumes_only_expected_lock_action_required_run(self) -> None:
        _, head, pull, _ = canonical_fixture()

        class QualificationApi:
            def __init__(self) -> None:
                self.runs: list[dict] = []
                self.jobs: dict[int, list[dict]] = {}
                for index, requirement in enumerate(CONFIG["requiredWorkflows"], start=10):
                    self.runs.append(
                        {
                            "id": index,
                            "name": requirement["workflow"],
                            "path": f".github/workflows/{requirement['file']}",
                            "event": "workflow_dispatch",
                            "head_sha": head,
                            "head_branch": pull["head"]["ref"],
                            "actor": {
                                "login": CONFIG["trustedWorkflowDispatchActorLogin"],
                                "id": CONFIG["trustedWorkflowDispatchActorUserId"],
                            },
                            "triggering_actor": {
                                "login": CONFIG["trustedWorkflowDispatchActorLogin"],
                                "id": CONFIG["trustedWorkflowDispatchActorUserId"],
                            },
                            "status": "completed",
                            "conclusion": "success",
                            "updated_at": f"2026-09-02T12:00:{index:02d}Z",
                        }
                    )
                    self.jobs[index] = [
                        {
                            "name": requirement["gate"],
                            "status": "completed",
                            "conclusion": "success",
                        }
                    ]
                self.lock_run = {
                    "id": 99,
                    "name": "dependency-locks",
                    "path": ".github/workflows/dependency-locks.yml",
                    "event": "pull_request",
                    "head_sha": head,
                    "head_branch": pull["head"]["ref"],
                    "pull_requests": [{"number": pull["number"]}],
                    "status": "completed",
                    "conclusion": "action_required",
                    "updated_at": "2026-09-02T12:01:00Z",
                }
                self.runs.append(self.lock_run)

            def paginate(self, path: str, selector: str | None = None) -> list[dict]:
                if path.startswith("/actions/runs?"):
                    self.assert_selector = selector
                    return list(self.runs)
                match = re.fullmatch(r"/actions/runs/(\d+)/jobs", path)
                if match:
                    return list(self.jobs[int(match.group(1))])
                raise AssertionError(path)

        api = QualificationApi()
        published = qualification_for_head(
            api,
            pull,
            CONFIG,
            consumed_action_required_pull_paths=PUBLISHED_PIP_CONSUMED_PULL_WORKFLOW_PATHS,
        )
        self.assertTrue(published["allSuccess"], published)
        self.assertFalse(published["anyFailed"])

        untrusted_exception = qualification_for_head(api, pull, CONFIG)
        self.assertFalse(untrusted_exception["allSuccess"])
        self.assertTrue(untrusted_exception["anyFailed"])

        api.lock_run["conclusion"] = "failure"
        failed_lock = qualification_for_head(
            api,
            pull,
            CONFIG,
            consumed_action_required_pull_paths=PUBLISHED_PIP_CONSUMED_PULL_WORKFLOW_PATHS,
        )
        self.assertFalse(failed_lock["allSuccess"])
        self.assertTrue(failed_lock["anyFailed"])

    def test_action_required_runs_dispatch_exact_head_once_with_security_refs(self) -> None:
        base, head, pull, commit = canonical_fixture()
        assessment = Assessment(
            pull=pull,
            base_sha=base,
            files=[{"filename": ".github/workflows/ci.yml"}],
            ecosystem="github-actions",
            provenance={"eligible": True, "reasons": [], "commit": commit},
            metadata={"eligible": True, "reasons": [], "metadata": []},
            semantic={"eligible": True, "reasons": [], "changes": []},
            qualification={"allSuccess": False, "anyFailed": True, "qualifications": []},
        )

        class QualificationApi:
            def __init__(self) -> None:
                self.posts: list[tuple[str, dict]] = []
                self.runs = []
                for index, requirement in enumerate(CONFIG["requiredWorkflows"], start=1):
                    self.runs.append(
                        {
                            "id": index,
                            "name": requirement["workflow"],
                            "path": f".github/workflows/{requirement['file']}",
                            "event": "pull_request",
                            "head_sha": head,
                            "head_branch": pull["head"]["ref"],
                            "pull_requests": [{"number": pull["number"]}],
                            "status": "completed",
                            "conclusion": "action_required",
                            "updated_at": f"2026-09-02T10:00:0{index}Z",
                        }
                    )

            def get(self, path: str) -> dict:
                self.assert_ref_path = path
                return {"object": {"sha": head}}

            def paginate(self, path: str, selector: str | None = None) -> list[dict]:
                self.assert_runs_path = path
                self.assert_selector = selector
                return list(self.runs)

            def post(self, path: str, payload: dict) -> None:
                self.posts.append((path, payload))

        api = QualificationApi()
        outcomes = request_exact_head_qualification_dispatches(
            api, assessment, CONFIG
        )
        self.assertEqual(len(api.posts), len(CONFIG["requiredWorkflows"]))
        self.assertTrue(all(item["state"] == "requested" for item in outcomes))
        security_post = next(
            payload
            for path, payload in api.posts
            if path.endswith("/security.yml/dispatches")
        )
        self.assertEqual(security_post["ref"], pull["head"]["ref"])
        self.assertEqual(
            security_post["inputs"],
            {"governance-base-sha": base, "governance-head-sha": head},
        )

        trusted_existing = []
        for index, requirement in enumerate(CONFIG["requiredWorkflows"], start=100):
            trusted_existing.append(
                {
                    "id": index,
                    "name": requirement["workflow"],
                    "path": f".github/workflows/{requirement['file']}",
                    "event": "workflow_dispatch",
                    "head_sha": head,
                    "head_branch": pull["head"]["ref"],
                    "actor": {
                        "login": CONFIG["trustedWorkflowDispatchActorLogin"],
                        "id": CONFIG["trustedWorkflowDispatchActorUserId"],
                    },
                    "triggering_actor": {
                        "login": CONFIG["trustedWorkflowDispatchActorLogin"],
                        "id": CONFIG["trustedWorkflowDispatchActorUserId"],
                    },
                    "status": "queued",
                    "conclusion": None,
                    "updated_at": f"2026-09-02T11:00:{index - 100:02d}Z",
                }
            )
        api.runs.extend(trusted_existing)
        api.posts.clear()
        outcomes = request_exact_head_qualification_dispatches(
            api, assessment, CONFIG
        )
        self.assertEqual(api.posts, [])
        self.assertTrue(all(item["state"] == "existing-queued" for item in outcomes))

    def test_published_native_action_required_runs_are_owner_approved_exactly(self) -> None:
        base, head, pull, commit = canonical_fixture()
        assessment = Assessment(
            pull=pull,
            base_sha=base,
            files=[{"filename": "requirements.txt"}],
            ecosystem="pip",
            provenance={
                "eligible": True,
                "reasons": [],
                "commit": commit,
                "state": "dependabot-plus-trusted-lock-publisher",
            },
            metadata={"eligible": True, "reasons": [], "metadata": []},
            semantic={"eligible": True, "reasons": [], "changes": []},
            qualification={"allSuccess": True, "anyFailed": False, "qualifications": []},
        )

        class NativeApi:
            def __init__(self) -> None:
                self.runs: list[dict] = []
                for index, requirement in enumerate(CONFIG["requiredWorkflows"], start=40):
                    self.runs.append(
                        {
                            "id": index,
                            "name": requirement["workflow"],
                            "path": f".github/workflows/{requirement['file']}",
                            "event": "pull_request",
                            "head_sha": head,
                            "head_branch": pull["head"]["ref"],
                            "pull_requests": [{"number": pull["number"]}],
                            "actor": {
                                "login": CONFIG["trustedWorkflowDispatchActorLogin"],
                                "id": CONFIG["trustedWorkflowDispatchActorUserId"],
                            },
                            "triggering_actor": {
                                "login": CONFIG["trustedWorkflowDispatchActorLogin"],
                                "id": CONFIG["trustedWorkflowDispatchActorUserId"],
                            },
                            "status": "completed",
                            "conclusion": "action_required",
                            "updated_at": f"2026-09-02T12:00:{index:02d}Z",
                        }
                    )

            def get(self, path: str) -> dict:
                match = re.fullmatch(r"/actions/runs/(\d+)", path)
                if match:
                    run_id = int(match.group(1))
                    return next(run for run in self.runs if int(run["id"]) == run_id)
                self.ref_path = path
                return {"object": {"sha": head}}

            def paginate(self, path: str, selector: str | None = None) -> list[dict]:
                self.runs_path = path
                self.selector = selector
                return list(self.runs)

        api = NativeApi()
        owner = OwnerApi(CONFIG["ownerApprovalLogin"], CONFIG["ownerApprovalUserId"])
        outcomes = request_exact_head_native_workflow_approvals(
            api, owner, assessment, CONFIG
        )
        self.assertEqual(
            owner.workflow_approvals,
            list(range(40, 40 + len(CONFIG["requiredWorkflows"]))),
        )
        self.assertTrue(
            all(item["state"] == "approval-requested" for item in outcomes)
        )

        class RacingOwnerApi(OwnerApi):
            def __init__(self, native_api: NativeApi, *, converge: bool) -> None:
                super().__init__(CONFIG["ownerApprovalLogin"], CONFIG["ownerApprovalUserId"])
                self.native_api = native_api
                self.converge = converge
                self.raced = False

            def post(self, path: str, payload: dict) -> dict:
                match = re.fullmatch(r"/actions/runs/(\d+)/approve", path)
                if match and not self.raced:
                    self.raced = True
                    run_id = int(match.group(1))
                    run = next(item for item in self.native_api.runs if int(item["id"]) == run_id)
                    if self.converge:
                        run["status"] = "queued"
                        run["conclusion"] = None
                        run["triggering_actor"] = {
                            "login": CONFIG["ownerApprovalLogin"],
                            "id": CONFIG["ownerApprovalUserId"],
                        }
                    raise GovernanceError(
                        "GitHub API POST https://api.github.com/repos/o/r/actions/runs/"
                        f"{run_id}/approve failed (403): "
                        '{"message":"This workflow run is not waiting for approval"}'
                    )
                return super().post(path, payload)

        race_api = NativeApi()
        racing_owner = RacingOwnerApi(race_api, converge=True)
        race_outcomes = request_exact_head_native_workflow_approvals(
            race_api, racing_owner, assessment, CONFIG
        )
        self.assertEqual(race_outcomes[0]["state"], "already-queued")
        self.assertEqual(
            racing_owner.workflow_approvals,
            list(range(41, 40 + len(CONFIG["requiredWorkflows"]))),
        )

        blocked_race_api = NativeApi()
        with self.assertRaisesRegex(GovernanceError, "not waiting for approval"):
            request_exact_head_native_workflow_approvals(
                blocked_race_api,
                RacingOwnerApi(blocked_race_api, converge=False),
                assessment,
                CONFIG,
            )

        api.runs[0]["actor"] = {
            "login": CONFIG["ownerApprovalLogin"],
            "id": CONFIG["ownerApprovalUserId"],
        }
        with self.assertRaises(PolicyBlock):
            request_exact_head_native_workflow_approvals(
                api, OwnerApi(), assessment, CONFIG
            )

    def test_native_protected_check_qualification_requires_exact_gate_success(self) -> None:
        _, head, pull, _ = canonical_fixture()

        class NativeApi:
            def __init__(self) -> None:
                self.runs: list[dict] = []
                self.jobs: dict[int, list[dict]] = {}
                for index, requirement in enumerate(CONFIG["requiredWorkflows"], start=60):
                    self.runs.append(
                        {
                            "id": index,
                            "name": requirement["workflow"],
                            "path": f".github/workflows/{requirement['file']}",
                            "event": "pull_request",
                            "head_sha": head,
                            "head_branch": pull["head"]["ref"],
                            "pull_requests": [{"number": pull["number"]}],
                            "actor": {
                                "login": CONFIG["trustedWorkflowDispatchActorLogin"],
                                "id": CONFIG["trustedWorkflowDispatchActorUserId"],
                            },
                            "triggering_actor": {
                                "login": CONFIG["trustedWorkflowDispatchActorLogin"],
                                "id": CONFIG["trustedWorkflowDispatchActorUserId"],
                            },
                            "status": "completed",
                            "conclusion": "success",
                            "updated_at": f"2026-09-02T12:01:{index:02d}Z",
                        }
                    )
                    self.jobs[index] = [
                        {
                            "name": requirement["gate"],
                            "status": "completed",
                            "conclusion": "success",
                        }
                    ]

            def paginate(self, path: str, selector: str | None = None) -> list[dict]:
                if path.startswith("/actions/runs?"):
                    return list(self.runs)
                match = re.fullmatch(r"/actions/runs/(\d+)/jobs", path)
                if match:
                    return list(self.jobs[int(match.group(1))])
                raise AssertionError(path)

        api = NativeApi()
        result = native_required_pull_qualification(
            api,
            pull,
            CONFIG,
            require_trusted_publisher_actor=True,
        )
        self.assertTrue(result["allSuccess"], result)
        self.assertFalse(result["anyFailed"])

        first_id = int(api.runs[0]["id"])
        api.jobs[first_id][0]["conclusion"] = "failure"
        failed = native_required_pull_qualification(
            api,
            pull,
            CONFIG,
            require_trusted_publisher_actor=True,
        )
        self.assertFalse(failed["allSuccess"])
        self.assertTrue(failed["anyFailed"])

        api.jobs[first_id][0]["conclusion"] = "success"
        api.runs[0]["triggering_actor"] = {
            "login": CONFIG["ownerApprovalLogin"],
            "id": CONFIG["ownerApprovalUserId"],
        }
        owner_approved = native_required_pull_qualification(
            api,
            pull,
            CONFIG,
            require_trusted_publisher_actor=True,
        )
        self.assertTrue(owner_approved["allSuccess"], owner_approved)
        self.assertFalse(owner_approved["anyFailed"])

        api.runs[0]["triggering_actor"] = {"login": "someone", "id": 123}
        spoofed = native_required_pull_qualification(
            api,
            pull,
            CONFIG,
            require_trusted_publisher_actor=True,
        )
        self.assertFalse(spoofed["allSuccess"])
        self.assertTrue(spoofed["anyFailed"])

    def test_native_check_wait_combines_protected_gate_evidence(self) -> None:
        base, head, pull, commit = canonical_fixture()
        assessment = Assessment(
            pull=pull,
            base_sha=base,
            files=[{"filename": "requirements.txt"}],
            ecosystem="pip",
            provenance={
                "eligible": True,
                "reasons": [],
                "commit": commit,
                "state": "dependabot-plus-trusted-lock-publisher",
            },
            metadata={"eligible": True, "reasons": [], "metadata": []},
            semantic={"eligible": True, "reasons": [], "changes": []},
            qualification={"allSuccess": True, "anyFailed": False, "qualifications": []},
        )

        class NativeApi:
            def __init__(self) -> None:
                self.runs: list[dict] = []
                self.jobs: dict[int, list[dict]] = {}
                for index, requirement in enumerate(CONFIG["requiredWorkflows"], start=80):
                    self.runs.append(
                        {
                            "id": index,
                            "name": requirement["workflow"],
                            "path": f".github/workflows/{requirement['file']}",
                            "event": "pull_request",
                            "head_sha": head,
                            "head_branch": pull["head"]["ref"],
                            "pull_requests": [{"number": pull["number"]}],
                            "actor": {
                                "login": CONFIG["trustedWorkflowDispatchActorLogin"],
                                "id": CONFIG["trustedWorkflowDispatchActorUserId"],
                            },
                            "triggering_actor": {
                                "login": CONFIG["trustedWorkflowDispatchActorLogin"],
                                "id": CONFIG["trustedWorkflowDispatchActorUserId"],
                            },
                            "status": "completed",
                            "conclusion": "success",
                            "updated_at": f"2026-09-02T12:02:{index:02d}Z",
                        }
                    )
                    self.jobs[index] = [
                        {
                            "name": requirement["gate"],
                            "status": "completed",
                            "conclusion": "success",
                        }
                    ]

            def get(self, path: str) -> dict:
                if path == f"/pulls/{pull['number']}":
                    return pull
                if path.startswith("/git/ref/heads/"):
                    return {"object": {"sha": base}}
                raise AssertionError(path)

            def paginate(self, path: str, selector: str | None = None) -> list[dict]:
                if path.startswith("/actions/runs?"):
                    return list(self.runs)
                match = re.fullmatch(r"/actions/runs/(\d+)/jobs", path)
                if match:
                    return list(self.jobs[int(match.group(1))])
                raise AssertionError(path)

        api = NativeApi()
        with patch("dependency_governance.assess_pull", return_value=assessment):
            result = wait_for_exact_head_native_required_checks(
                api,
                assessment,
                CONFIG,
                [{"workflow": "ci", "state": "approval-requested", "runId": 80}],
                sleep_fn=lambda _: None,
                poll_attempts=1,
                poll_interval_seconds=0,
            )
        self.assertTrue(result.qualification["allSuccess"])
        self.assertTrue(
            result.qualification["nativePullQualification"]["allSuccess"]
        )

    def test_requested_dispatches_are_waited_for_until_exact_head_success(self) -> None:
        base, head, pull, commit = canonical_fixture()
        pending = Assessment(
            pull=pull,
            base_sha=base,
            files=[{"filename": "requirements.txt"}],
            ecosystem="pip",
            provenance={"eligible": True, "reasons": [], "commit": commit},
            metadata={"eligible": True, "reasons": [], "metadata": []},
            semantic={"eligible": True, "reasons": [], "changes": []},
            qualification={"allSuccess": False, "anyFailed": True, "qualifications": []},
        )
        still_pending = Assessment(
            pull=pull,
            base_sha=base,
            files=pending.files,
            ecosystem=pending.ecosystem,
            provenance=pending.provenance,
            metadata=pending.metadata,
            semantic=pending.semantic,
            qualification={"allSuccess": False, "anyFailed": False, "qualifications": []},
        )
        success = Assessment(
            pull=pull,
            base_sha=base,
            files=pending.files,
            ecosystem=pending.ecosystem,
            provenance=pending.provenance,
            metadata=pending.metadata,
            semantic=pending.semantic,
            qualification={"allSuccess": True, "anyFailed": False, "qualifications": []},
        )
        sleeps: list[float] = []
        with patch(
            "dependency_governance.assess_pull",
            side_effect=[still_pending, success],
        ) as reassess:
            result = wait_for_exact_head_qualification_dispatches(
                object(),
                pending,
                CONFIG,
                [{"file": "ci.yml", "state": "requested"}],
                sleep_fn=sleeps.append,
                poll_attempts=3,
                poll_interval_seconds=0.25,
            )
        self.assertIs(result, success)
        self.assertEqual(sleeps, [0.25, 0.25])
        self.assertEqual(reassess.call_count, 2)
        self.assertEqual((result.pull["head"] or {})["sha"], head)

    def test_published_pip_provenance_accepts_only_safe_collapsed_pr_paths(self) -> None:
        base, source_sha, pull, source = canonical_fixture()
        publisher_sha = "c" * 40
        pull = {
            **pull,
            "commits": 2,
            "changed_files": 2,
            "head": {
                **pull["head"],
                "ref": "dependabot/pip/pytest-rerunfailures",
                "sha": publisher_sha,
            },
        }
        commits = [source, {"sha": publisher_sha}]

        class PublishedApi:
            def get(self, path: str) -> dict:
                if path == f"/commits/{source_sha}":
                    return source
                raise AssertionError(path)

        scope = {
            "eligible": True,
            "reasons": [],
            "provenanceState": "dependabot-plus-trusted-lock-publisher",
            "sourceCommit": source_sha,
        }
        with patch("dependency_recovery.assess_recovery_scope", return_value=scope):
            accepted = published_pip_provenance(
                PublishedApi(),
                pull,
                [
                    {"filename": "requirements.txt"},
                    {"filename": "requirements-lock/manifest.json"},
                ],
                commits,
                base,
                CONFIG,
            )
            self.assertIsNotNone(accepted)
            assert accepted is not None
            self.assertTrue(accepted["eligible"], accepted["reasons"])

            self.assertIsNone(
                published_pip_provenance(
                    PublishedApi(),
                    pull,
                    [{"filename": "requirements-lock/manifest.json"}],
                    commits,
                    base,
                    CONFIG,
                )
            )
            self.assertIsNone(
                published_pip_provenance(
                    PublishedApi(),
                    pull,
                    [
                        {"filename": "requirements.txt"},
                        {"filename": "pyproject.toml"},
                    ],
                    commits,
                    base,
                    CONFIG,
                )
            )

    def test_dispatch_wait_fails_closed_on_subject_drift(self) -> None:
        base, _, pull, commit = canonical_fixture()
        pending = Assessment(
            pull=pull,
            base_sha=base,
            files=[{"filename": "requirements.txt"}],
            ecosystem="pip",
            provenance={"eligible": True, "reasons": [], "commit": commit},
            metadata={"eligible": True, "reasons": [], "metadata": []},
            semantic={"eligible": True, "reasons": [], "changes": []},
            qualification={"allSuccess": False, "anyFailed": False, "qualifications": []},
        )
        moved_pull = {**pull, "head": {**pull["head"], "sha": "c" * 40}}
        moved = Assessment(
            pull=moved_pull,
            base_sha=base,
            files=pending.files,
            ecosystem=pending.ecosystem,
            provenance=pending.provenance,
            metadata=pending.metadata,
            semantic=pending.semantic,
            qualification={"allSuccess": True, "anyFailed": False, "qualifications": []},
        )
        sleeps: list[float] = []
        with patch("dependency_governance.assess_pull", return_value=moved) as reassess:
            result = wait_for_exact_head_qualification_dispatches(
                object(),
                pending,
                CONFIG,
                [{"file": "ci.yml", "state": "requested"}],
                sleep_fn=sleeps.append,
                poll_attempts=4,
                poll_interval_seconds=0.1,
            )
        self.assertIs(result, pending)
        self.assertEqual(sleeps, [0.1])
        self.assertEqual(reassess.call_count, 1)

    def test_completed_dispatches_do_not_add_wait_latency(self) -> None:
        base, _, pull, commit = canonical_fixture()
        assessment = Assessment(
            pull=pull,
            base_sha=base,
            files=[{"filename": "requirements.txt"}],
            ecosystem="pip",
            provenance={"eligible": True, "reasons": [], "commit": commit},
            metadata={"eligible": True, "reasons": [], "metadata": []},
            semantic={"eligible": True, "reasons": [], "changes": []},
            qualification={"allSuccess": True, "anyFailed": False, "qualifications": []},
        )
        sleeps: list[float] = []
        result = wait_for_exact_head_qualification_dispatches(
            object(),
            assessment,
            CONFIG,
            [{"file": "ci.yml", "state": "existing-success"}],
            sleep_fn=sleeps.append,
            poll_attempts=1,
            poll_interval_seconds=0,
        )
        self.assertIs(result, assessment)
        self.assertEqual(sleeps, [])

    def test_publisher_completion_is_trusted_bulk_reconcile_wake(self) -> None:
        event = {
            "workflow_run": {
                "name": "dependency-lock-publisher",
                "path": ".github/workflows/dependency-lock-publisher.yml",
                "event": "workflow_run",
                "status": "completed",
                "head_branch": CONFIG["baseBranch"],
                "pull_requests": [],
            }
        }
        self.assertTrue(should_bulk_reconcile(event, "workflow_run", CONFIG))
        for mutation in (
            {"name": "dependency-locks"},
            {"path": ".github/workflows/fake.yml"},
            {"event": "push"},
            {"status": "in_progress"},
            {"head_branch": "feature/untrusted"},
        ):
            changed = json.loads(json.dumps(event))
            changed["workflow_run"].update(mutation)
            self.assertFalse(should_bulk_reconcile(changed, "workflow_run", CONFIG))
        self.assertTrue(should_bulk_reconcile({}, "schedule", CONFIG))
        self.assertTrue(should_bulk_reconcile({}, "push", CONFIG))
        self.assertFalse(should_bulk_reconcile(event, "pull_request_target", CONFIG))

    def test_manual_dispatch_input_is_strict(self) -> None:
        self.assertEqual(
            event_pull_number({"inputs": {"pr-number": "54"}}, "workflow_dispatch"), 54
        )
        for bad in ("0", "-1", "1.2", "nope"):
            with self.assertRaises(GovernanceError):
                event_pull_number({"inputs": {"pr-number": bad}}, "workflow_dispatch")

    def test_schedule_reconciliation_isolates_failures(self) -> None:
        pulls = [{"number": 1}, {"number": 2}, {"number": 3}]
        visited: list[int] = []

        def processor(pull: dict) -> str:
            visited.append(pull["number"])
            if pull["number"] == 2:
                raise RuntimeError("boom")
            return "ok"

        results, failures = reconcile_independently(pulls, processor)
        self.assertEqual(visited, [1, 2, 3])
        self.assertEqual([number for number, _ in results], [1, 3])
        self.assertEqual(failures, [(2, "boom")])

    def test_comment_documents_safety_boundary(self) -> None:
        base, _, pull, commit = canonical_fixture()
        assessment = Assessment(
            pull=pull,
            base_sha=base,
            files=[{"filename": "requirements.txt"}],
            ecosystem="pip",
            provenance={"eligible": True, "reasons": [], "commit": commit},
            metadata={"eligible": True, "reasons": [], "metadata": []},
            semantic=validate_pip_manual(CONFIG),
            qualification={
                "allSuccess": False,
                "anyFailed": False,
                "qualifications": [
                    {**item, "state": "not-evaluated", "runId": None}
                    for item in CONFIG["requiredWorkflows"]
                ],
            },
        )
        body = render_comment(assessment, CONFIG)
        self.assertIn("never regenerates Python locks", body)
        self.assertIn("MANUAL / WAIT", body)

    def test_privileged_workflow_never_checks_out_dependabot_head(self) -> None:
        workflow = (
            ROOT / ".github" / "workflows" / "dependency-governance.yml"
        ).read_text(encoding="utf-8")
        self.assertIn("push:", workflow)
        self.assertIn("branches: [main]", workflow)
        self.assertNotRegex(workflow, r"(?m)^  pull_request_target:\s*$")
        self.assertIn("workflow_run:", workflow)
        self.assertIn("workflows: [ci, extended, security, docs, dependency-locks, dependency-lock-publisher]", workflow)
        self.assertIn("schedule:", workflow)
        self.assertIn("cron: '17 * * * *'", workflow)
        self.assertIn("ref: ${{ github.event.repository.default_branch }}", workflow)
        self.assertIn("persist-credentials: false", workflow)
        self.assertNotRegex(workflow, r"ref:\s*\$\{\{\s*github\.event\.pull_request\.head")
        self.assertNotRegex(workflow, r"ref:\s*\$\{\{\s*github\.event\.workflow_run\.head_sha")
        self.assertIn(
            "group: dependency-governance-${{ github.event_name == 'pull_request' && github.event.pull_request.head.ref || github.event_name == 'workflow_run' && github.event.workflow_run.name == 'dependency-lock-publisher' && 'publisher-reconcile' || 'reconcile' }}",
            workflow,
        )
        self.assertIn("'publisher-reconcile'", workflow)
        self.assertIn("cancel-in-progress: false", workflow)
        self.assertIn("DEPENDABOT_OWNER_TOKEN: ${{ secrets.DEPENDABOT_OWNER_TOKEN }}", workflow)
        self.assertIn("timeout-minutes: 30", workflow)
        self.assertIn("github.event_name == 'push'", workflow)
        security = (ROOT / ".github" / "workflows" / "security.yml").read_text(
            encoding="utf-8"
        )
        self.assertIn("governance-base-sha:", security)
        self.assertIn("governance-head-sha:", security)
        self.assertIn(
            "base-ref: ${{ github.event.pull_request.base.sha || inputs.governance-base-sha }}",
            security,
        )
        self.assertIn(
            "head-ref: ${{ github.event.pull_request.head.sha || inputs.governance-head-sha }}",
            security,
        )


class GovernanceGetRetryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.api = GitHubApi("fixture-token", "portyu9/qa-automation-python-pytest", 2)

    @staticmethod
    def server_error(status: int) -> urllib.error.HTTPError:
        return urllib.error.HTTPError(
            "https://api.github.com/user",
            status,
            "fixture",
            {},
            io.BytesIO(b"fixture server error"),
        )

    def test_transient_get_recovers_with_exact_bearer_identity(self) -> None:
        for status in (500, 502, 503, 504):
            with (
                self.subTest(status=status),
                patch(
                    "dependency_governance.urllib.request.urlopen",
                    side_effect=[self.server_error(status), io.BytesIO(b'{"login":"owner"}')],
                ) as urlopen,
                patch("dependency_governance.time.sleep") as sleep,
            ):
                result = self.api.get("https://api.github.com/user")
                self.assertEqual(result, {"login": "owner"})
                self.assertEqual(urlopen.call_count, 2)
                self.assertEqual(sleep.call_count, 1)
                self.assertEqual(sleep.call_args.args[0], 0.25)
                request = urlopen.call_args.args[0]
                self.assertEqual(request.get_method(), "GET")
                self.assertEqual(request.get_header("Authorization"), "Bearer fixture-token")

    def test_exhausted_get_is_bounded_and_fails_closed(self) -> None:
        with (
            patch(
                "dependency_governance.urllib.request.urlopen",
                side_effect=[self.server_error(500) for _ in range(3)],
            ) as urlopen,
            patch("dependency_governance.time.sleep") as sleep,
            self.assertRaisesRegex(GovernanceError, r"failed \(500\)"),
        ):
            self.api.get("/pulls/17")
        self.assertEqual(urlopen.call_count, 3)
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [0.25, 0.5])

    def test_policy_and_rate_limit_get_errors_never_retry(self) -> None:
        for status in (400, 401, 403, 404, 409, 422, 429):
            with (
                self.subTest(status=status),
                patch(
                    "dependency_governance.urllib.request.urlopen",
                    side_effect=self.server_error(status),
                ) as urlopen,
                patch("dependency_governance.time.sleep") as sleep,
                self.assertRaises(GovernanceError),
            ):
                self.api.get("/pulls/17")
            self.assertEqual(urlopen.call_count, 1)
            sleep.assert_not_called()

    def test_post_patch_and_put_never_replay_even_on_http_500(self) -> None:
        for method in ("POST", "PATCH", "PUT"):
            with (
                self.subTest(method=method),
                patch(
                    "dependency_governance.urllib.request.urlopen",
                    side_effect=self.server_error(500),
                ) as urlopen,
                patch("dependency_governance.time.sleep") as sleep,
                self.assertRaises(GovernanceError),
            ):
                self.api.request(method, "/pulls/17", {"event": "APPROVE"})
            self.assertEqual(urlopen.call_count, 1)
            self.assertEqual(urlopen.call_args.args[0].get_method(), method)
            sleep.assert_not_called()


class MergeCollisionTests(unittest.TestCase):
    def setUp(self) -> None:
        base_sha, self.head, pull, _ = canonical_fixture()
        self.assessment = Assessment(
            pull, base_sha, [], "pip",
            {"eligible": True}, {"eligible": True}, {"eligible": True},
            {"allSuccess": True},
        )
        self.api = MagicMock()
        self.api.repository = "o/r"
        self.owner = MagicMock()
        self.merged = copy.deepcopy(pull)
        self.merged.update(
            state="closed",
            merged=True,
            merged_at="2026-12-05T18:52:49Z",
            merge_commit_sha="c" * 40,
        )
        self.open = copy.deepcopy(pull)
        self.open["merged"] = False

    def test_exact_merge_readback_polls_without_replaying_write(self) -> None:
        self.api.get.side_effect = [self.open, self.merged]
        with patch("dependency_governance.time.sleep") as sleep:
            result = observe_exact_merge_collision(self.api, self.assessment, CONFIG)
        self.assertEqual(result, self.merged)
        self.assertEqual(self.api.get.call_count, 2)
        self.api.put.assert_not_called()
        self.api.post.assert_not_called()
        sleep.assert_called_once()

    def test_unsettled_merge_is_not_reported_as_success(self) -> None:
        self.api.get.return_value = self.open
        with (
            patch("dependency_governance.time.sleep") as sleep,
            self.assertRaisesRegex(GovernanceError, "did not settle"),
        ):
            observe_exact_merge_collision(self.api, self.assessment, CONFIG)
        self.assertEqual(self.api.get.call_count, MERGE_COLLISION_POLL_ATTEMPTS)
        self.assertEqual(sleep.call_count, MERGE_COLLISION_POLL_ATTEMPTS - 1)
        self.api.put.assert_not_called()

    def test_closed_or_changed_subject_refuses_collision_recovery(self) -> None:
        changes = [
            {"number": 55},
            {"head": {**self.merged["head"], "sha": "d" * 40}},
            {"base": {**self.merged["base"], "ref": "other"}},
            {"head": {**self.merged["head"], "repo": {"full_name": "other/r"}}},
            {"merged": False},
            {"merge_commit_sha": "invalid"},
            {"merged_at": None},
        ]
        for change in changes:
            with self.subTest(change=change):
                self.api.reset_mock()
                self.api.get.return_value = {**self.merged, **change}
                with self.assertRaises(GovernanceError):
                    observe_exact_merge_collision(self.api, self.assessment, CONFIG)
                self.api.get.assert_called_once()
                self.api.put.assert_not_called()

    def test_concurrent_merge_is_observed_only_after_existing_gates(self) -> None:
        self.api.put.side_effect = GitHubHttpError(
            "PUT", "https://api.github.com/repos/o/r/pulls/54/merge", 405,
            '{"message":"Merge already in progress"}',
        )
        self.api.get.return_value = self.merged
        with (
            patch("dependency_governance.ensure_owner_review_and_approval") as approve,
            patch("dependency_governance.assess_pull", return_value=self.assessment),
            patch("dependency_governance.verify_owner_identity") as identity,
            patch("dependency_governance.has_exact_owner_approval", return_value=True) as exact,
        ):
            merged, observed, dispatches = maybe_merge(
                self.api, self.owner, self.assessment, CONFIG, True
            )
        self.assertTrue(merged)
        self.assertEqual(observed.pull, self.merged)
        self.assertEqual(dispatches, [])
        approve.assert_called_once()
        identity.assert_called_once()
        exact.assert_called_once()
        self.api.put.assert_called_once()
        self.assertEqual(self.api.put.call_args.args[1]["sha"], self.head)
        self.api.post.assert_not_called()

    def test_unrelated_http_errors_do_not_trigger_merge_readback(self) -> None:
        for status, message in (
            (405, "Required status check failed"),
            (403, "Merge already in progress"),
            (409, "Merge already in progress"),
            (500, "Merge already in progress"),
        ):
            with self.subTest(status=status, message=message):
                self.api.reset_mock()
                self.api.put.side_effect = GitHubHttpError(
                    "PUT", "https://api.github.com/repos/o/r/pulls/54/merge", status,
                    json.dumps({"message": message}),
                )
                with (
                    patch("dependency_governance.ensure_owner_review_and_approval"),
                    patch("dependency_governance.assess_pull", return_value=self.assessment),
                    patch("dependency_governance.verify_owner_identity"),
                    patch("dependency_governance.has_exact_owner_approval", return_value=True),
                    self.assertRaises(GitHubHttpError),
                ):
                    maybe_merge(self.api, self.owner, self.assessment, CONFIG, True)
                self.api.put.assert_called_once()
                self.api.get.assert_not_called()
                self.api.post.assert_not_called()

    def test_http_error_retains_status_and_exact_message(self) -> None:
        api = GitHubApi("fixture-token", "o/r", 2)
        error = urllib.error.HTTPError(
            "https://api.github.com/repos/o/r/pulls/54/merge",
            405, "fixture", {}, io.BytesIO(b'{"message":"Merge already in progress"}'),
        )
        with (
            patch("dependency_governance.urllib.request.urlopen", side_effect=error) as urlopen,
            self.assertRaises(GitHubHttpError) as caught,
        ):
            api.put("/pulls/54/merge", {"sha": self.head})
        self.assertEqual(caught.exception.status, 405)
        self.assertEqual(caught.exception.api_message, "Merge already in progress")
        urlopen.assert_called_once()



class ProtectedGovernanceRefTests(unittest.TestCase):
    def test_owner_authenticated_reconciliation_rejects_non_main_ref(self) -> None:
        workflow = (Path(__file__).resolve().parents[1] / "workflows" / "dependency-governance.yml").read_text(
            encoding="utf-8"
        )
        self.assertEqual(
            workflow.split("\n  govern:\n", 1)[1].split("    runs-on:", 1)[0].strip(),
            "\n".join(
                (
                    "name: govern-dependabot",
                    "    if: >-",
                    "      github.event_name != 'pull_request' &&",
                    "      github.ref == 'refs/heads/main' &&",
                    "      github.event.repository.default_branch == 'main'",
                )
            ),
        )



if __name__ == "__main__":
    unittest.main(verbosity=2)
