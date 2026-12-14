"""Windows Authenticode signing: central artifact, evidence and provenance binding."""
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import verify_signed_windows_artifact as signing  # noqa: E402
import build_provenance  # noqa: E402
import package_component  # noqa: E402
import test_delivery  # noqa: E402
from build_provenance import record, record_signed, verify  # noqa: E402

WORKFLOWS = (
    ".github/workflows/windows-signing.yml",
    ".github/workflows/publish.yml",
    ".github/workflows/ci.yml",
)


class IdentityTests(unittest.TestCase):
    def test_verifier_identity_matches_the_destination_repository(self):
        config = json.loads((ROOT / "template.json").read_text(encoding="utf-8"))
        self.assertEqual(signing.REPOSITORY, "miyako/" + config["repository"])
        self.assertEqual(signing.CALLER_WORKFLOW,
                         "miyako/CardDAV/.github/workflows/publish.yml@refs/heads/main")
        self.assertEqual(signing.CENTRAL_POLICY, "miyako/4d-windows-signing@refs/heads/main")

    def test_pinned_central_service_revision_is_identical_everywhere(self):
        pin = signing.CENTRAL_WORKFLOW.rsplit("@", 1)[1]
        self.assertRegex(pin, r"^[0-9a-f]{40}$")
        for workflow in (".github/workflows/windows-signing.yml", ".github/workflows/publish.yml"):
            contents = (ROOT / workflow).read_text(encoding="utf-8")
            self.assertIn("sign-windows.yml@" + pin, contents, workflow)

    def test_configured_cli_name_is_used_in_workflows_and_verifier(self):
        config = json.loads((ROOT / "template.json").read_text(encoding="utf-8"))
        executable = config["cli"] + ".exe"
        contents = (ROOT / ".github/workflows/windows-signing.yml").read_text(encoding="utf-8")
        self.assertIn("path: build/windows-x64/" + executable, contents)
        for workflow in WORKFLOWS:
            self.assertIn("windows-unsigned-", (ROOT / workflow).read_text(encoding="utf-8"))


class WorkflowStructureTests(unittest.TestCase):
    def _step(self, workflow, name):
        contents = (ROOT / workflow).read_text(encoding="utf-8")
        step = re.search(
            rf"(?m)^      - name: {re.escape(name)}\n((?:        .*\n|\n)*)", contents)
        self.assertIsNotNone(step, f"Missing step {name!r} in {workflow}")
        return step.group(1)

    def test_canary_downloads_the_exact_signed_artifact_by_id(self):
        step = self._step(".github/workflows/windows-signing.yml",
                          "Download the exact signed artifact")
        self.assertIn("artifact-ids: ${{ needs.sign.outputs.signed-artifact-id }}", step)
        self.assertIn("path: signed-artifact\n", step)
        self.assertIn("merge-multiple: true\n", step)

    def test_release_compile_downloads_and_stages_the_signed_artifact(self):
        step = self._step(".github/workflows/publish.yml",
                          "Download the centrally signed Windows artifact")
        self.assertIn(
            "artifact-ids: ${{ needs.sign-windows.outputs.signed-artifact-id }}", step)
        self.assertIn("path: build/windows-signed\n", step)
        self.assertIn("merge-multiple: true\n", step)
        stage = self._step(".github/workflows/publish.yml",
                           "Verify and stage the centrally signed Windows executable")
        self.assertIn("run: python scripts/stage_signed_windows.py --work build/windows-signed", stage)
        for variable in ("GH_TOKEN", "SIGNED_ARTIFACT_ID", "SIGNED_ARTIFACT_DIGEST",
                         "UNSIGNED_ARTIFACT_ID", "UNSIGNED_ARTIFACT_DIGEST"):
            self.assertIn(variable + ":", stage)

    def test_ci_uploads_the_raw_unsigned_windows_executable_on_the_native_leg(self):
        step = self._step(".github/workflows/ci.yml",
                          "Upload raw unsigned Windows executable for central signing")
        self.assertIn("if: matrix.target == 'windows-x64'\n", step)
        self.assertIn("name: windows-unsigned-${{ github.run_id }}-${{ github.run_attempt }}", step)
        self.assertIn("compression-level: 0\n", step)
        self.assertIn("retention-days: 1\n", step)
        self.assertIn("id: unsigned-windows\n", step)

    def test_release_signing_job_uses_the_central_service_with_oidc_permission(self):
        contents = (ROOT / ".github/workflows/publish.yml").read_text(encoding="utf-8")
        job = re.search(r"(?m)^  sign-windows:\n(?:    .*\n|\n)*", contents)
        self.assertIsNotNone(job)
        self.assertIn("id-token: write", job.group(0))
        self.assertIn("uses: miyako/4d-windows-signing/.github/workflows/sign-windows.yml@", job.group(0))
        self.assertIn("unsigned-artifact-id: ${{ needs.native.outputs.windows-unsigned-artifact-id }}",
                      job.group(0))
        reusable = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
        self.assertIn("windows-unsigned-artifact-id:", reusable)
        self.assertIn("${{ jobs.native.outputs.windows-unsigned-artifact-id }}", reusable)


def make_pe(marker):
    # Well-formed PE32+ through the data-directory table; the Authenticode
    # certificate-table directory (optional-header offset 144) stays zeroed.
    data = bytearray(256)
    data[:2] = b"MZ"
    data[60:64] = (64).to_bytes(4, "little")
    data[64:68] = b"PE\0\0"
    data[68:70] = (0x8664).to_bytes(2, "little")
    data[88:90] = (0x20B).to_bytes(2, "little")
    data[90:90 + len(marker)] = marker
    return bytes(data)


def signature():
    return {
        "valid": True,
        "timestamped": True,
        "subject": signing.PUBLISHER_SUBJECT,
        "profile_eku": signing.PROFILE_EKU,
        "signer_root_sha256": signing.SIGNER_ROOT_SHA256,
        "timestamp_root_sha256": signing.TIMESTAMP_ROOT_SHA256,
    }


class VerifySignedWindowsArtifactTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / "artifact"
        (self.root / "original").mkdir(parents=True)
        (self.root / "signed").mkdir()
        self.original = make_pe(b"unsigned")
        self.signed = make_pe(b"signed")
        (self.root / "original/carddav.exe").write_bytes(self.original)
        (self.root / "signed/carddav.exe").write_bytes(self.signed)
        self.run_id = "12345"
        self.attempt = "2"
        self.commit = "a" * 40
        self.unsigned_artifact_id = "67890"
        self.unsigned_digest = "1" * 64
        self.signed_artifact_id = "98765"
        self.signed_digest = "2" * 64
        self.expected = {
            "run_id": self.run_id,
            "run_attempt": self.attempt,
            "head_sha": self.commit,
            "artifact_id": self.signed_artifact_id,
            "artifact_digest": f"sha256:{self.signed_digest}",
            "unsigned_artifact_id": self.unsigned_artifact_id,
            "unsigned_artifact_digest": f"sha256:{self.unsigned_digest}",
        }
        self.evidence = {
            "schema_version": 1,
            "source": {
                "repository": signing.REPOSITORY,
                "repository_id": signing.REPOSITORY_ID,
                "owner_id": signing.OWNER_ID,
                "workflow_ref": signing.CALLER_WORKFLOW,
                "service_workflow_ref": signing.CENTRAL_WORKFLOW,
                "ref": "refs/heads/main",
                "event": "workflow_dispatch",
                "commit": self.commit,
                "run_id": self.run_id,
                "run_attempt": self.attempt,
                "artifact_id": self.unsigned_artifact_id,
                "artifact_sha256": f"sha256:{self.unsigned_digest}",
                "policy_ref": signing.CENTRAL_POLICY,
                "policy_sha": "b" * 40,
            },
            "files": [
                {
                    "path": "carddav.exe",
                    "original_sha256": hashlib.sha256(self.original).hexdigest(),
                    "signed_sha256": hashlib.sha256(self.signed).hexdigest(),
                    "signature": signature(),
                }
            ],
        }
        (self.root / "evidence.json").write_text(json.dumps(self.evidence), encoding="utf-8")
        self.addCleanup(self.temp.cleanup)

    def test_layout_evidence_and_hashes_are_accepted(self):
        evidence = signing._verify_artifact_files(self.root, self.expected)
        self.assertEqual(evidence["files"][0]["path"], "carddav.exe")

    def test_wrong_layout_is_rejected(self):
        (self.root / "extra.txt").write_text("surprise")
        with self.assertRaisesRegex(ValueError, "unexpected file layout"):
            signing._verify_artifact_files(self.root, self.expected)

    def test_symlinked_payload_is_rejected(self):
        (self.root / "extra.txt").unlink(missing_ok=True)
        (self.root / "signed/carddav.exe").unlink()
        (self.root / "signed/carddav.exe").symlink_to("../original/carddav.exe")
        with self.assertRaisesRegex(ValueError, "symbolic link"):
            signing._verify_artifact_files(self.root, self.expected)

    def test_modified_signed_bytes_are_rejected(self):
        (self.root / "signed/carddav.exe").write_bytes(self.signed + b"!")
        with self.assertRaisesRegex(ValueError, "Authenticode evidence failed verification"):
            signing._verify_artifact_files(self.root, self.expected)

    def test_unsigned_equal_to_signed_is_rejected(self):
        (self.root / "signed/carddav.exe").write_bytes(self.original)
        with self.assertRaisesRegex(ValueError, "Authenticode evidence failed verification"):
            signing._verify_artifact_files(self.root, self.expected)

    def test_wrong_publisher_or_non_timestamped_signature_is_rejected(self):
        for field, value in (("subject", "CN=Unexpected"), ("timestamped", False),
                             ("valid", False), ("profile_eku", "1.2.3"),
                             ("signer_root_sha256", "0" * 64)):
            evidence = json.loads(json.dumps(self.evidence))
            evidence["files"][0]["signature"][field] = value
            (self.root / "evidence.json").write_text(json.dumps(evidence), encoding="utf-8")
            with self.subTest(field=field), self.assertRaisesRegex(
                    ValueError, "Authenticode evidence failed verification"):
                signing._verify_artifact_files(self.root, self.expected)

    def test_evidence_not_binding_the_caller_run_or_policy_is_rejected(self):
        for pointer, value in (
            (("source", "repository"), "miyako/shadow"),
            (("source", "repository_id"), "999"),
            (("source", "owner_id"), "999"),
            (("source", "workflow_ref"), "miyako/CardDAV/.github/workflows/ci.yml@refs/heads/main"),
            (("source", "service_workflow_ref"), "miyako/other/sign-windows.yml@" + "a" * 40),
            (("source", "ref"), "refs/heads/stage"),
            (("source", "event"), "push"),
            (("source", "commit"), "c" * 40),
            (("source", "run_id"), "555"),
            (("source", "run_attempt"), "9"),
            (("source", "artifact_id"), "111"),
            (("source", "artifact_sha256"), "sha256:" + "3" * 64),
            (("source", "policy_ref"), "miyako/4d-windows-signing@refs/heads/stage"),
            (("source", "policy_sha"), "not-a-sha"),
            (("files", 0, "path"), "other.exe"),
        ):
            evidence = json.loads(json.dumps(self.evidence))
            target = evidence
            for key in pointer[:-1]:
                target = target[key]
            target[pointer[-1]] = value
            (self.root / "evidence.json").write_text(json.dumps(evidence), encoding="utf-8")
            with self.subTest(pointer=pointer), self.assertRaisesRegex(
                    ValueError, "evidence|executable"):
                signing._verify_artifact_files(self.root, self.expected)

    def test_metadata_must_match_the_current_run_and_api(self):
        run = {
            "id": int(self.run_id),
            "run_attempt": int(self.attempt),
            "event": "workflow_dispatch",
            "path": ".github/workflows/publish.yml",
            "head_branch": "main",
            "head_sha": self.commit,
            "repository": {"id": int(signing.REPOSITORY_ID)},
        }
        artifact = {
            "id": int(self.signed_artifact_id),
            "expired": False,
            "name": f"windows-signed-{self.run_id}-{self.attempt}",
            "digest": f"sha256:{self.signed_digest}",
            "workflow_run": {
                "id": int(self.run_id),
                "head_sha": self.commit,
                "repository_id": int(signing.REPOSITORY_ID),
            },
        }
        env = {
            "GITHUB_RUN_ID": self.run_id,
            "GITHUB_RUN_ATTEMPT": self.attempt,
            "GITHUB_SHA": self.commit,
            "SIGNED_ARTIFACT_ID": self.signed_artifact_id,
            "SIGNED_ARTIFACT_DIGEST": f"sha256:{self.signed_digest}",
            "UNSIGNED_ARTIFACT_ID": self.unsigned_artifact_id,
            "UNSIGNED_ARTIFACT_DIGEST": f"sha256:{self.unsigned_digest}",
            "GITHUB_REPOSITORY": signing.REPOSITORY,
            "GITHUB_WORKFLOW_REF": signing.CALLER_WORKFLOW,
            "GH_TOKEN": "token",
            "GITHUB_API_URL": "https://api.example.com",
        }
        with patch.dict(os.environ, env, clear=False), patch.object(
                signing, "_get_json", side_effect=[run, artifact]):
            evidence = signing.verify_release_artifact(self.root)
        self.assertEqual(evidence["files"][0]["path"], "carddav.exe")

    def test_wrong_caller_workflow_or_repository_fails_closed(self):
        env = {
            "GITHUB_RUN_ID": self.run_id,
            "GITHUB_RUN_ATTEMPT": self.attempt,
            "GITHUB_SHA": self.commit,
            "SIGNED_ARTIFACT_ID": self.signed_artifact_id,
            "SIGNED_ARTIFACT_DIGEST": f"sha256:{self.signed_digest}",
            "UNSIGNED_ARTIFACT_ID": self.unsigned_artifact_id,
            "UNSIGNED_ARTIFACT_DIGEST": f"sha256:{self.unsigned_digest}",
            "GITHUB_REPOSITORY": signing.REPOSITORY,
            "GITHUB_WORKFLOW_REF": "miyako/CardDAV/.github/workflows/ci.yml@refs/heads/main",
            "GH_TOKEN": "token",
            "GITHUB_API_URL": "https://api.example.com",
        }
        with patch.dict(os.environ, env, clear=False):
            with self.assertRaisesRegex(ValueError, "allowlisted main workflow"):
                signing.verify_release_artifact(self.root)
        with patch.dict(os.environ, env, clear=False), patch.dict(
                os.environ, {"GITHUB_REPOSITORY": "miyako/shadow"}):
            with self.assertRaisesRegex(ValueError, "unexpected repository"):
                signing.verify_release_artifact(self.root)

    def test_run_metadata_must_be_the_manual_main_publish_run(self):
        run = {
            "id": int(self.run_id),
            "run_attempt": int(self.attempt),
            "event": "workflow_dispatch",
            "path": ".github/workflows/windows-signing.yml",
            "head_branch": "main",
            "head_sha": self.commit,
            "repository": {"id": int(signing.REPOSITORY_ID)},
        }
        env = {
            "GITHUB_RUN_ID": self.run_id,
            "GITHUB_RUN_ATTEMPT": self.attempt,
            "GITHUB_SHA": self.commit,
            "SIGNED_ARTIFACT_ID": self.signed_artifact_id,
            "SIGNED_ARTIFACT_DIGEST": f"sha256:{self.signed_digest}",
            "UNSIGNED_ARTIFACT_ID": self.unsigned_artifact_id,
            "UNSIGNED_ARTIFACT_DIGEST": f"sha256:{self.unsigned_digest}",
            "GITHUB_REPOSITORY": signing.REPOSITORY,
            "GITHUB_WORKFLOW_REF": signing.CALLER_WORKFLOW,
            "GH_TOKEN": "token",
            "GITHUB_API_URL": "https://api.example.com",
        }
        with patch.dict(os.environ, env, clear=False), patch.object(
                signing, "_get_json", return_value=run):
            with self.assertRaisesRegex(ValueError, "manual main Publish run"):
                signing.verify_release_artifact(self.root)


class PackageResourceEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.component = Path(self.temp.name) / "component"
        bin_dir = self.component / "Resources" / "bin"
        (bin_dir / "macOS").mkdir(parents=True)
        (bin_dir / "Windows").mkdir()
        (bin_dir / "macOS" / "carddav").write_bytes(test_delivery.synthetic_universal())
        self.windows = bin_dir / "Windows" / "carddav.exe"
        self.evidence = self.windows.with_name(self.windows.name + ".signing-evidence.json")

    def valid_evidence(self):
        self.evidence.write_text(json.dumps(
            {"schema_version": 1, "files": [{"path": "carddav.exe"}]}), encoding="utf-8")

    def test_unsigned_resource_without_evidence_is_accepted(self):
        self.windows.write_bytes(test_delivery.synthetic_pe())
        package_component.validate_resources(self.component, "carddav")

    def test_signed_resource_requires_adjacent_evidence(self):
        payload = bytearray(test_delivery.synthetic_pe())
        payload[232:240] = (1).to_bytes(4, "little") + (8).to_bytes(4, "little")
        self.windows.write_bytes(payload)
        with self.assertRaisesRegex(ValueError, "requires adjacent signature evidence"):
            package_component.validate_resources(self.component, "carddav")

    def test_signed_resource_with_valid_evidence_is_accepted(self):
        payload = bytearray(test_delivery.synthetic_pe())
        payload[232:240] = (1).to_bytes(4, "little") + (8).to_bytes(4, "little")
        self.windows.write_bytes(payload)
        self.valid_evidence()
        package_component.validate_resources(self.component, "carddav")

    def test_signed_resource_with_malformed_evidence_is_rejected(self):
        payload = bytearray(test_delivery.synthetic_pe())
        payload[232:240] = (1).to_bytes(4, "little") + (8).to_bytes(4, "little")
        self.windows.write_bytes(payload)
        self.evidence.write_text("{}", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "signature evidence is malformed"):
            package_component.validate_resources(self.component, "carddav")

    def test_unsigned_resource_must_not_carry_evidence(self):
        self.windows.write_bytes(test_delivery.synthetic_pe())
        self.valid_evidence()
        with self.assertRaisesRegex(ValueError, "must not carry signature evidence"):
            package_component.validate_resources(self.component, "carddav")


class SignedProvenanceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / "repo"
        self.root.mkdir()
        (self.root / "template.json").write_text(json.dumps(
            {"schema": 1, "initialized": False, "repository": "CardDAV",
             "cli": "carddav", "version": "0.1.4"}), encoding="utf-8")
        (self.root / "package.json").write_text(json.dumps(
            {"name": "CardDAV", "version": "0.1.4"}), encoding="utf-8")
        (self.root / "cli").mkdir()
        (self.root / "cli" / "main.go").write_text("package main\n", encoding="utf-8")
        self.addCleanup(self.temp.cleanup)

    def stage(self, original=None, signed=None):
        output = self.root / "build" / "windows-x64"
        output.mkdir(parents=True, exist_ok=True)
        executable = output / "carddav.exe"
        executable.write_bytes(original if original is not None else make_pe(b"unsigned"))
        executable.chmod(0o755)
        record(self.root, "windows-x64", executable, True, "synthetic go 1.26.10")
        signed_bytes = signed if signed is not None else make_pe(b"signed")
        signed_path = executable.parent / "signed-carddav.exe"
        signed_path.write_bytes(signed_bytes)
        evidence_path = executable.parent / "evidence.json"
        evidence_path.write_text(json.dumps({
            "schema_version": 1,
            "source": {
                "repository": signing.REPOSITORY,
                "repository_id": signing.REPOSITORY_ID,
                "owner_id": signing.OWNER_ID,
                "workflow_ref": signing.CALLER_WORKFLOW,
                "service_workflow_ref": signing.CENTRAL_WORKFLOW,
                "ref": "refs/heads/main",
                "event": "workflow_dispatch",
                "commit": "a" * 40,
                "run_id": "1",
                "run_attempt": "1",
                "artifact_id": "2",
                "artifact_sha256": "sha256:" + "1" * 64,
                "policy_ref": signing.CENTRAL_POLICY,
                "policy_sha": "b" * 40,
            },
            "files": [{
                "path": "carddav.exe",
                "original_sha256": build_provenance.sha256(executable),
                "signed_sha256": build_provenance.sha256(signed_path),
                "signature": signature(),
            }],
        }), encoding="utf-8")
        return executable, signed_path, evidence_path

    def accept(self, executable, evidence_path):
        """Emulate stage_signed_windows staging: copy evidence, then rebind."""
        evidence_name = executable.parent / "carddav.exe.signing-evidence.json"
        evidence_name.write_text(evidence_path.read_text(encoding="utf-8"))
        return record_signed(self.root, "windows-x64", executable, evidence_name)

    def test_signed_manifest_binds_original_signed_and_evidence(self):
        executable, signed_path, evidence_path = self.stage()
        signed_bytes = signed_path.read_bytes()
        executable.write_bytes(signed_bytes)
        status = self.accept(executable, evidence_path)
        evidence_path.unlink()
        signed_path.unlink()
        manifest = json.loads((executable.parent / "build-manifest.json").read_text())
        self.assertEqual(manifest["binary_sha256"], hashlib.sha256(signed_bytes).hexdigest())
        self.assertEqual(manifest["signing"]["original_binary_sha256"],
                         hashlib.sha256(make_pe(b"unsigned")).hexdigest())
        self.assertEqual(manifest["signing"]["signature_evidence"], "carddav.exe.signing-evidence.json")
        self.assertEqual(manifest["signing"]["service_workflow_ref"], signing.CENTRAL_WORKFLOW)
        self.assertEqual(manifest["signing"]["policy_ref"], signing.CENTRAL_POLICY)
        self.assertEqual(status["target"], "windows-x64")
        verify(self.root, "windows-x64", executable)  # accepted binding

    def test_unsigned_manifest_without_signing_evidence_is_accepted(self):
        executable, _, _ = self.stage()
        verify(self.root, "windows-x64", executable)

    def test_evidence_without_signing_manifest_is_rejected(self):
        executable, _, evidence_path = self.stage()
        evidence_name = executable.parent / "carddav.exe.signing-evidence.json"
        evidence_name.write_text(evidence_path.read_text(encoding="utf-8"))
        with self.assertRaisesRegex(ValueError, "stale signing evidence"):
            verify(self.root, "windows-x64", executable)

    def test_modified_evidence_or_signed_bytes_are_rejected(self):
        for mutate in ("evidence", "signed"):
            executable, signed_path, evidence_path = self.stage()
            executable.write_bytes(signed_path.read_bytes())
            self.accept(executable, evidence_path)
            evidence_name = executable.parent / "carddav.exe.signing-evidence.json"
            if mutate == "evidence":
                evidence_name.write_text(evidence_name.read_text(encoding="utf-8") + " ")
                pattern = "signature evidence"
            else:
                executable.write_bytes(executable.read_bytes()[:-1] + b"!")
                pattern = "build manifest"
            with self.subTest(mutate=mutate), self.assertRaisesRegex(ValueError, pattern):
                verify(self.root, "windows-x64", executable)

    def test_missing_signing_manifest_fields_fail_closed(self):
        for mutate in (
            {"service_workflow_ref": "miyako/other/sign-windows.yml@" + "a" * 40},
            {"policy_ref": "miyako/other@refs/heads/main"},
            {"policy_sha": "short"},
            {"signature_evidence": "other.json"},
            {"original_binary_sha256": "0" * 64},
            {"signature_evidence_sha256": "0" * 64},
        ):
            executable, signed_path, evidence_path = self.stage()
            executable.write_bytes(signed_path.read_bytes())
            self.accept(executable, evidence_path)
            evidence_path.unlink()
            signed_path.unlink()
            manifest = json.loads((executable.parent / "build-manifest.json").read_text())
            manifest["signing"] = {**manifest["signing"], **mutate}
            (executable.parent / "build-manifest.json").write_text(json.dumps(manifest))
            with self.subTest(mutate=mutate), self.assertRaisesRegex(
                    ValueError, "signing manifest|evidence"):
                verify(self.root, "windows-x64", executable)

    def test_record_signed_rejects_mismatched_original_or_signed_bytes(self):
        executable, signed_path, evidence_path = self.stage()
        with self.assertRaisesRegex(ValueError, "does not bind the original and signed"):
            record_signed(self.root, "windows-x64", executable, evidence_path)
        executable.write_bytes(signed_path.read_bytes())
        (executable.parent / "build-manifest.json").write_text(json.dumps(
            {"schema": 1, "target": "macos-x64"}))
        with self.assertRaisesRegex(ValueError, "does not match the signed target"):
            record_signed(self.root, "windows-x64", executable, evidence_path)


if __name__ == "__main__":
    unittest.main()
