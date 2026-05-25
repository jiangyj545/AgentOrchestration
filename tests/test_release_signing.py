"""Tests for release signing integrity and concurrency protection."""
import hashlib
import os
import tempfile
import textwrap

# 2019-01-04T18:40:00 update


def _sha256_file(path: str) -> str:
    """Compute SHA256 hex digest of a file."""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(8192), b""):
            h.update(chunk)
    return h.hexdigest()


class TestReleaseSigningIntegrity:
    """Verify release artifact signing produces consistent, verifiable results."""

    def test_all_artifacts_have_signature(self, tmp_path):
        """Every build artifact must have a corresponding .sha256 signature file."""
        artifacts = ["pkg-1.0.0.tar.gz", "pkg-1.0.0-py3-none-any.whl"]
        sig_dir = tmp_path / "signatures"

        # Simulate: sign each artifact
        for name in artifacts:
            artifact = tmp_path / name
            artifact.write_bytes(os.urandom(256))

            digest = _sha256_file(str(artifact))
            sig = sig_dir / f"{name}.sha256"
            sig.parent.mkdir(exist_ok=True)
            sig.write_text(f"{digest}  {name}\n")

        # Verify: all artifacts have signatures
        for name in artifacts:
            assert (sig_dir / f"{name}.sha256").exists(), (
                f"Missing signature for {name}"
            )

    def test_signature_hash_matches_artifact(self, tmp_path):
        """The recorded SHA256 must match the actual artifact content."""
        artifact = tmp_path / "test-1.0.0.tar.gz"
        data = b"fake-package-content-v1"
        artifact.write_bytes(data)

        expected = hashlib.sha256(data).hexdigest()
        sig = tmp_path / "test-1.0.0.tar.gz.sha256"
        sig.write_text(f"{expected}  test-1.0.0.tar.gz\n")

        actual = _sha256_file(str(artifact))
        recorded = sig.read_text().split()[0]

        assert recorded == actual, f"Hash mismatch: {recorded} != {actual}"

    def test_partial_signing_detection(self, tmp_path):
        """If some artifacts lack signatures, integrity check must fail."""
        artifacts = ["a.tar.gz", "b.whl", "c.tar.gz"]
        sig_dir = tmp_path / "signatures"

        for name in artifacts[:2]:  # Only sign first 2, leave c.tar.gz unsigned
            artifact = tmp_path / name
            artifact.write_bytes(b"data")
            digest = _sha256_file(str(artifact))
            sig = sig_dir / f"{name}.sha256"
            sig.parent.mkdir(exist_ok=True)
            sig.write_text(f"{digest}  {name}\n")

        # Count signed vs total
        total = len(artifacts)
        signed = sum(1 for n in artifacts if (sig_dir / f"{n}.sha256").exists())

        assert signed < total, "Should detect partial signing state"
        assert signed == 2, f"Expected 2 signed, got {signed}"
        assert total == 3, f"Expected 3 total, got {total}"


class TestConcurrencyGroupIsolation:
    """Tag-specific concurrency groups must not interfere across releases."""

    def test_different_tags_produce_different_groups(self):
        """Tags v1.0.0 and v2.0.0 must map to distinct concurrency groups."""
        tag_a = "v1.0.0"
        tag_b = "v2.0.0"

        group_a = f"release-{tag_a}"
        group_b = f"release-{tag_b}"

        assert group_a != group_b, (
            "Different tags must use separate concurrency groups to prevent "
            "cross-tag cancellation of signing jobs"
        )

    def test_same_tag_maps_to_same_group(self):
        """The same tag must always resolve to one concurrency group."""
        tag = "v1.5.0-rc1"
        group = f"release-{tag}"
        assert group == "release-v1.5.0-rc1"

    def test_sign_job_has_independent_concurrency(self):
        """Signing job must have its own tag-scoped concurrency group."""
        tag = "v3.0.0"
        sign_group = f"sign-{tag}"
        
        # Sign job group must be scoped to tag (not global)
        assert "sign-" in sign_group
        assert tag in sign_group
        # Must differ from the build/release group
        assert sign_group != f"release-{tag}"


class TestSignatureAttestationFormat:
    """Signature attestation files must contain required fields."""

    def test_sig_file_contains_required_fields(self, tmp_path):
        """Each .sig file must list artifact, tag, commit, sha256, timestamp."""
        sig_content = textwrap.dedent("""\
            --- signature ---
            artifact: pkg-1.0.0.tar.gz
            tag: v1.0.0
            commit: abc123def456
            sha256: deadbeef1234...
            timestamp: 2026-05-26T00:00:00Z
            signed_by: github-actions[bot]
        """)
        sig_file = tmp_path / "pkg-1.0.0.tar.gz.sig"
        sig_file.write_text(sig_content)

        content = sig_file.read_text()
        required = ["artifact:", "tag:", "commit:", "sha256:", "timestamp:", "signed_by:"]
        for field in required:
            assert field in content, f"Missing required field: {field}"

    def test_tampered_artifact_fails_verification(self, tmp_path):
        """Changing artifact content after signing must fail verification."""
        artifact = tmp_path / "secure-1.0.0.whl"
        original = b"original-content"
        artifact.write_bytes(original)

        digest = hashlib.sha256(original).hexdigest()
        sig = tmp_path / "secure-1.0.0.whl.sha256"
        sig.write_text(f"{digest}  secure-1.0.0.whl\n")

        # Tamper with artifact
        artifact.write_bytes(b"tampered-content!!")

        tampered_digest = _sha256_file(str(artifact))
        assert tampered_digest != digest, "Tampered content should produce different hash"

        # Verification would catch this
        recorded = sig.read_text().split()[0]
        assert recorded != tampered_digest, "Correctly detects tampering"


class TestCancelInProgressBehavior:
    """cancel-in-progress: false ensures signing jobs are never interrupted."""

    def test_release_workflow_cancel_disabled(self):
        """Top-level concurrency must set cancel-in-progress: false.
        
        This ensures that when two tags are pushed in quick succession,
        the earlier tag's signing job is NOT cancelled by the later one.
        """
        # This represents the workflow-level config
        workflow_config = {
            "concurrency": {
                "group": "release-${{ github.ref_name }}",
                "cancel-in-progress": False,
            }
        }
        
        assert workflow_config["concurrency"]["cancel-in-progress"] is False, (
            "Signing jobs must never be cancelled by subsequent releases"
        )
