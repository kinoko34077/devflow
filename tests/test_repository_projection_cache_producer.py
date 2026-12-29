import subprocess
import sys
import unittest
from pathlib import Path

from tools import human_portfolio_cache
from tools import maintenance_sync_check
from tools import repository_projection_cache as cache
from tools import repository_projection_cache_producer as producer
from scripts import repository_projection_cache as cache_script


REPOSITORY = "kinoko34077/demo"
CONTROL_REPOSITORY = "kinoko34077/devflow"
CONTROL_NUMBER = 7
CONTROL_BODY = "## Repository\n\n`kinoko34077/demo`\n\n## Active Work\n\nHuman text.\n"
GENERATED_AT = "2026-10-04T05:56:00Z"
OBSERVED_AT = "2026-10-04T05:55:00Z"


def projection():
    return {
        "repository": REPOSITORY,
        "observed_at": OBSERVED_AT,
        "source_status": "AVAILABLE",
        "source_freshness": "CURRENT",
        "source_error": None,
        "open_issue_count": 2,
        "machine_task_count": 0,
        "legacy_hint_count": 1,
        "unclassified_count": 1,
        "invalid_metadata_count": 0,
        "untrusted_metadata_count": 0,
        "machine_type_counts": {},
        "legacy_hint_type_counts": {"BUG": 1},
        "task_records": [],
        "ready_tasks": [],
        "implementing_tasks": [],
        "newest_open_issue": None,
        "recently_active_issue": None,
        "records": [],
    }


def human_read():
    return {
        "schema_version": "human-portfolio-read.v1",
        "repository": REPOSITORY,
        "observed_at": OBSERVED_AT,
        "complete": True,
        "repository_source": {
            "status": "AVAILABLE",
            "freshness": "CURRENT",
            "error": None,
        },
        "reconciliation_source": {
            "status": "AVAILABLE",
            "trust": "VERIFIED",
            "control_issue_number": CONTROL_NUMBER,
            "control_url": (
                "https://github.com/kinoko34077/devflow/issues/"
                + str(CONTROL_NUMBER)
            ),
            "error": None,
            "task_errors": [],
        },
        "entries": [],
    }


class FakeReader:
    def __init__(self, issue):
        self.issue = dict(issue)

    def get_issue(self, repository, number):
        if repository != CONTROL_REPOSITORY or number != CONTROL_NUMBER:
            raise AssertionError("unexpected Control read")
        return dict(self.issue)


class FakeService:
    devflow_repository = CONTROL_REPOSITORY

    def __init__(
        self,
        issue,
        *,
        trusted=True,
        control_number=CONTROL_NUMBER,
        projection_override=None,
        human_override=None,
        human_error=None,
    ):
        self.reader = FakeReader(issue)
        self.trusted = trusted
        self.control_number = control_number
        self.projection_override = projection_override
        self.human_override = human_override
        self.human_error = human_error

    def get_repository_control(self, repository):
        self.last_control_repository = repository
        return {
            "repository": repository,
            "issue_number": self.control_number,
        }

    def is_repository_control_trusted(self, issue, repository):
        self.last_trust = (issue["number"], repository)
        return self.trusted

    def get_repository_projection(self, repository):
        self.last_projection_repository = repository
        return (
            self.projection_override
            if self.projection_override is not None
            else projection()
        )

    def get_human_portfolio(self, repository):
        self.last_human_repository = repository
        if self.human_error is not None:
            raise RuntimeError(self.human_error)
        return (
            self.human_override
            if self.human_override is not None
            else human_read()
        )


class FakeWriter:
    def __init__(self, body=CONTROL_BODY, *, persist=True):
        self.body = body
        self.persist = persist
        self.update_calls = []

    def get_issue(self, repository, number):
        return {
            "number": number,
            "title": "[REPO] demo",
            "state": "open",
            "updated_at": "2026-10-04T05:49:00Z",
            "author_association": "OWNER",
            "body": self.body,
        }

    def update_issue_body(
        self, repository, number, body, *,
        expected_body_sha256, expected_updated_at,
        expected_control_repository, trust_checker,
    ):
        if (
            maintenance_sync_check.canonical_body_sha256(self.body) != expected_body_sha256
            or expected_updated_at != "2026-10-04T05:49:00Z"
        ):
            return False
        self.update_calls.append((repository, number, body))
        if self.persist:
            self.body = body
        return True


def control_issue(*, association="OWNER"):
    return {
        "number": CONTROL_NUMBER,
        "title": "[REPO] demo",
        "state": "open",
        "body": CONTROL_BODY,
        "author_association": association,
        "updated_at": "2026-10-04T05:49:00Z",
    }


class ProjectionCacheProducerPlanTests(unittest.TestCase):
    def test_direct_control_uses_shared_verifier_and_builds_fenced_plan(self):
        service = FakeService(control_issue(association="OWNER"), trusted=True)
        plan = producer.prepare_target(
            service,
            REPOSITORY,
            CONTROL_NUMBER,
            generated_at=GENERATED_AT,
        )
        self.assertEqual(plan.repository, REPOSITORY)
        self.assertEqual(plan.control_issue_number, CONTROL_NUMBER)
        self.assertEqual(
            plan.expected_body_sha256,
            maintenance_sync_check.canonical_body_sha256(CONTROL_BODY),
        )
        self.assertTrue(plan.changed)
        self.assertIn(cache.CACHE_MARKER_BEGIN, plan.desired_body)
        self.assertIn(
            human_portfolio_cache.CACHE_MARKER_BEGIN,
            plan.desired_body,
        )
        self.assertTrue(plan.human_portfolio_complete)
        self.assertTrue(plan.human_portfolio_generation_id.startswith("sha256:"))
        self.assertEqual(service.last_trust, (CONTROL_NUMBER, REPOSITORY))
        self.assertEqual(service.last_human_repository, REPOSITORY)

    def test_bootstrap_derived_control_is_accepted_only_via_shared_verifier(self):
        service = FakeService(control_issue(association="NONE"), trusted=True)
        plan = producer.prepare_target(
            service,
            REPOSITORY,
            CONTROL_NUMBER,
            generated_at=GENERATED_AT,
        )
        self.assertTrue(plan.changed)
        self.assertEqual(plan.source_status, "AVAILABLE")

    def test_untrusted_control_fails_closed(self):
        service = FakeService(control_issue(association="NONE"), trusted=False)
        with self.assertRaisesRegex(
            producer.RepositoryProjectionCacheProducerError,
            "trusted",
        ):
            producer.prepare_target(
                service,
                REPOSITORY,
                CONTROL_NUMBER,
                generated_at=GENERATED_AT,
            )

    def test_control_number_mismatch_fails_closed(self):
        service = FakeService(
            control_issue(),
            trusted=True,
            control_number=99,
        )
        with self.assertRaisesRegex(
            producer.RepositoryProjectionCacheProducerError,
            "Control issue number",
        ):
            producer.prepare_target(
                service,
                REPOSITORY,
                CONTROL_NUMBER,
                generated_at=GENERATED_AT,
            )

    def test_human_portfolio_read_failure_aborts_atomic_plan(self):
        service = FakeService(
            control_issue(),
            trusted=True,
            human_error="simulated Human Portfolio read failure",
        )
        with self.assertRaisesRegex(
            producer.RepositoryProjectionCacheProducerError,
            "Human Portfolio",
        ):
            producer.prepare_target(
                service,
                REPOSITORY,
                CONTROL_NUMBER,
                generated_at=GENERATED_AT,
            )

    def test_source_unavailable_cache_remains_fail_closed(self):
        unavailable = projection()
        unavailable.update(
            {
                "source_status": "UNAVAILABLE",
                "source_freshness": "UNKNOWN",
                "source_error": "GitHub read failed",
                "open_issue_count": 0,
                "machine_task_count": 0,
                "legacy_hint_count": 0,
                "unclassified_count": 0,
                "invalid_metadata_count": 0,
                "untrusted_metadata_count": 0,
                "legacy_hint_type_counts": {},
            }
        )
        service = FakeService(
            control_issue(),
            trusted=True,
            projection_override=unavailable,
        )
        plan = producer.prepare_target(
            service,
            REPOSITORY,
            CONTROL_NUMBER,
            generated_at=GENERATED_AT,
        )
        parsed = cache.parse_cached_projection(plan.desired_body, REPOSITORY)
        self.assertIsNotNone(parsed)
        self.assertEqual(plan.source_status, "UNAVAILABLE")
        self.assertEqual(plan.coverage_status, "UNAVAILABLE")
        self.assertTrue(parsed.payload["coverage"]["ambiguous"])
        self.assertEqual(
            parsed.payload["coverage"]["active_work_evidence"],
            "SOURCE_UNAVAILABLE",
        )
        self.assertFalse(
            parsed.payload["coverage"]["can_replace_manual_active_work"]
        )


class ProjectionCacheProducerApplyTests(unittest.TestCase):
    def _plan(self):
        return producer.prepare_target(
            FakeService(control_issue(), trusted=True),
            REPOSITORY,
            CONTROL_NUMBER,
            generated_at=GENERATED_AT,
        )

    def test_prewrite_drift_blocks_update(self):
        plan = self._plan()
        writer = FakeWriter(CONTROL_BODY + "\nHuman edit after plan.\n")
        with self.assertRaisesRegex(
            producer.RepositoryProjectionCacheProducerError,
            "pre-write",
        ):
            producer.apply_plan(writer, plan, service=FakeService(control_issue()))
        self.assertEqual(writer.update_calls, [])

    def test_apply_updates_marker_only_and_confirms_readback(self):
        plan = self._plan()
        writer = FakeWriter()
        result = producer.apply_plan(writer, plan, service=FakeService(control_issue()))
        self.assertEqual(result["status"], "UPDATED")
        self.assertEqual(result["generation_id"], plan.generation_id)
        self.assertEqual(len(writer.update_calls), 1)
        self.assertIn("Human text.", writer.body)
        parsed = cache.parse_cached_projection(writer.body, REPOSITORY)
        self.assertEqual(parsed.payload["generation_id"], plan.generation_id)
        human_parsed = human_portfolio_cache.parse_cached_human_portfolio(
            writer.body,
            REPOSITORY,
        )
        self.assertIsNotNone(human_parsed)
        self.assertEqual(
            human_parsed.payload["generation_id"],
            plan.human_portfolio_generation_id,
        )

    def test_postwrite_mismatch_fails_closed(self):
        plan = self._plan()
        writer = FakeWriter(persist=False)
        with self.assertRaisesRegex(
            producer.RepositoryProjectionCacheProducerError,
            "post-write",
        ):
            producer.apply_plan(writer, plan, service=FakeService(control_issue()))


    def test_prewrite_metadata_only_change_denies_without_patch(self):
        plan = self._plan()
        for drift in (
            {"title": "[REPO] other"},
            {"state": "closed"},
            {"number": 8},
            {"updated_at": "2026-10-04T05:50:00Z"},
        ):
            with self.subTest(drift=drift):
                class DriftWriter(FakeWriter):
                    def get_issue(self, repository, number):
                        issue = super().get_issue(repository, number)
                        issue.update(drift)
                        return issue

                writer = DriftWriter()
                with self.assertRaisesRegex(
                    producer.RepositoryProjectionCacheProducerError,
                    "pre-write",
                ):
                    producer.apply_plan(
                        writer, plan, service=FakeService(control_issue())
                    )
                self.assertEqual(writer.update_calls, [])

    def test_prewrite_canonical_number_and_verifier_drift_denies(self):
        plan = self._plan()
        for kwargs in (
            {"control_number": 999},
            {"trusted": False},
        ):
            with self.subTest(kwargs=kwargs):
                writer = FakeWriter()
                with self.assertRaisesRegex(
                    producer.RepositoryProjectionCacheProducerError,
                    "pre-write",
                ):
                    producer.apply_plan(
                        writer,
                        plan,
                        service=FakeService(control_issue(), **kwargs),
                    )
                self.assertEqual(writer.update_calls, [])

    def test_bootstrap_provenance_trust_is_shared_not_author_only(self):
        plan = self._plan()
        writer = FakeWriter()
        # Verified bootstrap provenance may be acceptable even when the
        # original issue author is not directly OWNER/MEMBER/COLLABORATOR.
        class ProvenanceWriter(FakeWriter):
            def get_issue(self, repository, number):
                issue = super().get_issue(repository, number)
                issue["author_association"] = "NONE"
                return issue

        writer = ProvenanceWriter()
        result = producer.apply_plan(
            writer, plan, service=FakeService(control_issue(), trusted=True)
        )
        self.assertEqual(result["status"], "UPDATED")
        self.assertEqual(len(writer.update_calls), 1)


class FakeFleetService:
    devflow_repository = CONTROL_REPOSITORY

    def __init__(self):
        self.repositories = ["kinoko34077/demo", "kinoko34077/broken"]
        self.control_reads = []
        self.reader = self
        self.issues = {
            7: {
                "number": 7,
                "title": "[REPO] demo",
                "state": "open",
                "body": CONTROL_BODY,
                "author_association": "OWNER",
                "updated_at": "2026-10-04T05:49:00Z",
            },
            8: {
                "number": 8,
                "title": "[REPO] broken",
                "state": "open",
                "body": "## Repository\n\nkinoko34077/broken\n",
                "author_association": "OWNER",
                "updated_at": "2026-10-04T05:49:00Z",
            },
        }

    def list_managed_repositories(self):
        return list(self.repositories)

    def get_repository_control(self, repository):
        self.control_reads.append(repository)
        return {
            "repository": repository,
            "issue_number": 7 if repository.endswith("/demo") else 8,
        }

    def get_issue(self, repository, number):
        if repository != CONTROL_REPOSITORY:
            raise AssertionError(repository)
        return dict(self.issues[number])

    def is_repository_control_trusted(self, issue, repository):
        return True

    def get_repository_projection(self, repository):
        if repository.endswith("/broken"):
            raise RuntimeError("simulated source read failure")
        return projection()

    def get_human_portfolio(self, repository):
        return human_read()


class FakeFleetWriter:
    def __init__(self, issues):
        self.issues = issues
        self.bodies = {number: str(issue["body"]) for number, issue in issues.items()}
        self.update_calls = []

    def get_issue(self, repository, number):
        return {
            **self.issues[number],
            "updated_at": "2026-10-04T05:49:00Z",
            "body": self.bodies[number],
        }

    def update_issue_body(
        self, repository, number, body, *,
        expected_body_sha256, expected_updated_at,
        expected_control_repository, trust_checker,
    ):
        if (
            maintenance_sync_check.canonical_body_sha256(self.bodies[number]) != expected_body_sha256
            or expected_updated_at != "2026-10-04T05:49:00Z"
        ):
            return False
        self.update_calls.append((repository, number, body))
        self.bodies[number] = body
        return True


class ProjectionCacheFleetProducerTests(unittest.TestCase):
    def test_fleet_continues_after_one_repository_failure_without_writing_failed_repo(self):
        service = FakeFleetService()
        writer = FakeFleetWriter(service.issues)

        result = producer.run_fleet(
            service,
            writer,
            generated_at=GENERATED_AT,
            apply=True,
        )

        self.assertEqual(result["repository_count"], 2)
        self.assertEqual(result["success_count"], 1)
        self.assertEqual(result["failure_count"], 1)
        self.assertEqual(
            [item["repository"] for item in result["results"]],
            ["kinoko34077/demo", "kinoko34077/broken"],
        )
        self.assertEqual(result["results"][0]["status"], "UPDATED")
        self.assertEqual(result["results"][1]["status"], "FAILED")
        self.assertIn("source read failure", result["results"][1]["error"])
        self.assertEqual([call[1] for call in writer.update_calls], [7])
        self.assertEqual(writer.bodies[8], service.issues[8]["body"])
        # One preparation resolution per target; successful apply independently
        # resolves the canonical Control at effect time.
        self.assertEqual(service.control_reads, [REPOSITORY, REPOSITORY, "kinoko34077/broken"])

    def test_fleet_preview_performs_no_writes(self):
        service = FakeFleetService()
        service.repositories = ["kinoko34077/demo"]
        writer = FakeFleetWriter(service.issues)

        result = producer.run_fleet(
            service,
            writer,
            generated_at=GENERATED_AT,
            apply=False,
        )

        self.assertEqual(result["success_count"], 1)
        self.assertEqual(result["failure_count"], 0)
        self.assertEqual(result["results"][0]["status"], "PREVIEW")
        self.assertEqual(writer.update_calls, [])
        self.assertEqual(service.control_reads, [REPOSITORY])
        targeted = producer.prepare_target(
            service, REPOSITORY, CONTROL_NUMBER, generated_at=GENERATED_AT,
        )
        self.assertEqual(result["results"][0], {
            "status": "PREVIEW",
            "repository": targeted.repository,
            "control_issue_number": targeted.control_issue_number,
            "generation_id": targeted.generation_id,
            "human_portfolio_generation_id": targeted.human_portfolio_generation_id,
            "human_portfolio_complete": targeted.human_portfolio_complete,
            "source_status": targeted.source_status,
            "coverage_status": targeted.coverage_status,
            "changed": targeted.changed,
            "expected_body_sha256": targeted.expected_body_sha256,
        })


class ProjectionCacheScriptTests(unittest.TestCase):
    def test_fleet_partial_result_fails(self):
        self.assertEqual(cache_script._fleet_exit_code(
            {"repository_count": 2, "success_count": 1, "failure_count": 1}), 1)

    def test_fleet_complete_result_succeeds(self):
        self.assertEqual(cache_script._fleet_exit_code(
            {"repository_count": 2, "success_count": 2, "failure_count": 0}), 0)

    def test_fleet_inconsistent_or_missing_counters_fail_closed(self):
        self.assertEqual(cache_script._fleet_exit_code(
            {"repository_count": 2, "success_count": 1, "failure_count": 0}), 1)
        self.assertEqual(cache_script._fleet_exit_code({}), 1)


    def test_direct_script_help_is_import_safe(self):
        root = Path(__file__).resolve().parents[1]
        result = subprocess.run(
            [sys.executable, "scripts/repository_projection_cache.py", "--help"],
            cwd=root,
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--repository", result.stdout)
        self.assertIn("--control", result.stdout)
        self.assertIn("--apply", result.stdout)
        self.assertIn("--fleet", result.stdout)


if __name__ == "__main__":
    unittest.main()
