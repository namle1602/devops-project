
import importlib.util
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from tools.final.release_evidence import canonical_digest


SCRIPT_PATH = Path(__file__).with_name("record_release.py")

TEST_ENV = {
    "PRODUCTION_NS": "devops-project",
    "IMAGE_REPO": "ghcr.io/namle1602/devops-flask-app",
    "IMAGE_DIGEST": "sha256:" + "b" * 64,
    "IMAGE_TAG": "33",
    "PRODUCTION_RELEASE_ID": "cd-test-33-production",
    "BUILD_NUMBER": "25",
    "JOB_NAME": "Production-Release/devops-cd-pipeline",
    "PRODUCTION_INFO_URL": "https://example.test/api/info",
    "CI_COMMIT": "a" * 40,
}
TEST_ENV["DEPLOY_IMAGE"] = f"{TEST_ENV['IMAGE_REPO']}@{TEST_ENV['IMAGE_DIGEST']}"

TEST_SHA = "a" * 40


def load_script():
    with patch.dict(os.environ, TEST_ENV):
        spec = importlib.util.spec_from_file_location(
            "record_release_test_target",
            SCRIPT_PATH
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module


class TestRecordRelease(unittest.TestCase):

    def setUp(self):
        self.enterContext(patch.dict(os.environ, TEST_ENV))
        self.script = load_script()
        self.script.EVIDENCE_DIR = Path(self.enterContext(tempfile.TemporaryDirectory()))
        run = {"job": TEST_ENV["JOB_NAME"], "build": 25}
        target = {"environment": "production", "namespace": TEST_ENV["PRODUCTION_NS"],
                  "release_id": TEST_ENV["PRODUCTION_RELEASE_ID"]}
        descriptor = {
            "version": "33",
            "source": {"commit": TEST_SHA},
            "ci": {"job": "Main-CI/devops-ci-pipeline", "build": 33},
            "cd": run,
            "targets": [target],
            "artifact": {"repository": TEST_ENV["IMAGE_REPO"], "digest": TEST_ENV["IMAGE_DIGEST"]},
        }
        binding = {
            "descriptor_digest": canonical_digest(descriptor),
            "image_digest": TEST_ENV["IMAGE_DIGEST"],
            "registry_digest": TEST_ENV["IMAGE_DIGEST"],
            "image_repository": TEST_ENV["IMAGE_REPO"],
            "jenkins_run": run,
            "source_commit": TEST_SHA,
            "target": target,
        }
        self.documents = {
            "descriptor.json": descriptor,
            "request.json": {"binding": binding, "at": "2026-12-21T01:10:00+00:00",
                             "expires_at": "2026-12-21T01:15:00+00:00"},
            "decision.json": {"decision": "APPROVED", "actor": "approved-user",
                              "binding": binding, "at": "2026-12-21T01:12:33+00:00"},
            "write-attempt.json": {"actor": "approved-user", "target": target,
                                   "at": "2026-12-21T01:12:36+00:00"},
        }
        self.write_evidence()

    def write_evidence(self):
        for name, document in self.documents.items():
            (self.script.EVIDENCE_DIR / name).write_text(json.dumps(document), encoding="utf-8")

    def test_unverified_approval_cannot_update_history(self):
        cases = (
            {"decision": "DENIED"},
            {"actor": ""},
            {"actor": "different-user"},
            {"binding": {}},
            {"at": "2026-12-21T01:16:00+00:00"},
        )
        original_decision = self.documents["decision.json"]
        for update in cases:
            with self.subTest(update=update), patch.object(self.script, "kubectl") as read_configmap:
                self.documents["decision.json"] = {**original_decision, **update}
                self.write_evidence()
                with self.assertRaisesRegex(RuntimeError, "approval|approved"):
                    self.script.record_release(TEST_SHA)
                read_configmap.assert_not_called()

    def test_approval_for_different_descriptor_cannot_update_history(self):
        self.documents["descriptor.json"]["ci"]["job"] = "some-other-job"
        self.write_evidence()
        with patch.object(self.script, "kubectl") as read_configmap:
            with self.assertRaisesRegex(RuntimeError, "Recorder identity differs"):
                self.script.record_release(TEST_SHA)
            read_configmap.assert_not_called()

    def test_missing_decision_cannot_update_history(self):
        (self.script.EVIDENCE_DIR / "decision.json").unlink()
        with patch.object(self.script, "kubectl") as read_configmap:
            with self.assertRaises(FileNotFoundError):
                self.script.record_release(TEST_SHA)
            read_configmap.assert_not_called()

    def test_record_new_release(self):
        history = {
            "schema_version": 1,
            "releases": [],
        }

        configmap = {
            "metadata": {"resourceVersion": "10"},
            "data": {
                "releases.json": json.dumps(history)
            },
        }

        with patch.object(
            self.script,
            "kubectl",
            return_value=json.dumps(configmap)
        ), patch.object(
            self.script.subprocess,
            "run",
            return_value=Mock(returncode=0, stderr="")
        ) as run_mock:

            self.script.record_release(TEST_SHA)

            self.assertEqual(run_mock.call_count, 1)

            command = run_mock.call_args.args[0]
            self.assertEqual(command[:3], [
                "kubectl", "replace", "-f"
            ])

    def test_duplicate_release_is_not_written(self):
        history = {
            "schema_version": 1,
            "releases": [
                {
                    "version": "33",
                    "release_id": "cd-test-33-production",
                    "commit": TEST_SHA,
                }
            ],
        }

        configmap = {
            "metadata": {"resourceVersion": "10"},
            "data": {
                "releases.json": json.dumps(history)
            },
        }

        with patch.object(
            self.script,
            "kubectl",
            return_value=json.dumps(configmap)
        ), patch.object(
            self.script.subprocess,
            "run"
        ) as run_mock:

            self.script.record_release(TEST_SHA)

            run_mock.assert_not_called()

    def test_production_image_mismatch(self):
        deployment = {
            "metadata": {"generation": 1},
            "spec": {
                "template": {
                    "metadata": {
                        "annotations": {
                            "devops.example.com/release-id":
                                "cd-test-33-production"
                        }
                    },
                    "spec": {
                        "containers": [
                            {
                                "name": "flask-app",
                                "image": "wrong-image:latest",
                            }
                        ]
                    },
                }
            },
            "status": {
                "readyReplicas": 2,
                "updatedReplicas": 2,
                "availableReplicas": 2,
                "observedGeneration": 1,
            },
        }

        with patch.object(
            self.script,
            "kubectl",
            return_value=json.dumps(deployment)
        ):
            with self.assertRaisesRegex(
                RuntimeError,
                "Production image mismatch"
            ):
                self.script.validate_production()

    def test_configmap_update_failure(self):
        history = {
            "schema_version": 1,
            "releases": [],
        }

        configmap = {
            "metadata": {"resourceVersion": "10"},
            "data": {
                "releases.json": json.dumps(history)
            },
        }

        with patch.object(
            self.script,
            "kubectl",
            return_value=json.dumps(configmap)
        ), patch.object(
            self.script.subprocess,
            "run",
            return_value=Mock(
                returncode=1,
                stderr="Forbidden: update denied"
            )
        ):
            with self.assertRaisesRegex(
                RuntimeError,
                "Forbidden"
            ):
                self.script.record_release(TEST_SHA)

    def test_recorded_json_content(self):
        legacy = {
            "version": "32", "commit": "c" * 40,
            "release_id": "cd-test-32-production", "cd_build": 24,
        }
        history = {
            "schema_version": 1,
            "releases": [legacy],
        }

        configmap = {
            "metadata": {"resourceVersion": "10"},
            "data": {
                "releases.json": json.dumps(history)
            },
        }

        captured = {}

        def fake_run(command, **kwargs):
            path = Path(command[3])
            captured["configmap"] = json.loads(
                path.read_text(encoding="utf-8")
            )
            return Mock(returncode=0, stderr="")

        with patch.object(
            self.script,
            "kubectl",
            return_value=json.dumps(configmap)
        ), patch.object(
            self.script.subprocess,
            "run",
            side_effect=fake_run
        ):
            self.script.record_release(TEST_SHA)

        updated = captured["configmap"]

        self.assertEqual(
            updated["metadata"]["resourceVersion"], "10"
        )

        saved_history = json.loads(
            updated["data"]["releases.json"]
        )

        self.assertEqual(saved_history["schema_version"], 1)

        release = saved_history["releases"][0]

        self.assertEqual(release["version"], "33")
        self.assertEqual(release["commit"], TEST_SHA)
        self.assertEqual(
            release["image"],
            TEST_ENV["DEPLOY_IMAGE"]
        )
        self.assertEqual(
            release["release_id"],
            "cd-test-33-production"
        )
        self.assertEqual(release["cd_build"], 25)
        self.assertEqual(release["status"], "success")
        self.assertIsNotNone(release["deployed_at"])
        self.assertEqual(release["approval_actor"], "approved-user")
        self.assertEqual(saved_history["releases"][1:], [legacy])


    def test_configmap_conflict_retries(self):
        history = {
            "schema_version": 1,
            "releases": [],
        }

        versions = iter(["10", "11"])

        def fake_kubectl(*args):
            configmap = {
                "metadata": {
                    "resourceVersion": next(versions)
                },
                "data": {
                    "releases.json": json.dumps(history)
                },
            }
            return json.dumps(configmap)

        captured_versions = []

        def fake_run(command, **kwargs):
            path = Path(command[3])
            data = json.loads(
                path.read_text(encoding="utf-8")
            )

            captured_versions.append(
                data["metadata"]["resourceVersion"]
            )

            if len(captured_versions) == 1:
                return Mock(
                    returncode=1,
                    stderr="Conflict: object has been modified"
                )

            return Mock(returncode=0, stderr="")

        with patch.object(
            self.script,
            "kubectl",
            side_effect=fake_kubectl
        ), patch.object(
            self.script.subprocess,
            "run",
            side_effect=fake_run
        ), patch.object(
            self.script.time,
            "sleep"
        ):
            self.script.record_release(TEST_SHA)

        self.assertEqual(
            captured_versions,
            ["10", "11"]
        )

if __name__ == "__main__":
    unittest.main()
