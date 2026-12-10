"""Pin standalone release builds to the wheel served by PyPI."""

from pathlib import Path

import yaml

WORKFLOWS = Path(__file__).resolve().parents[2] / ".github" / "workflows"


def test_standalone_release_reuses_the_pypi_wheel():
    workflow = yaml.safe_load((WORKFLOWS / "publish-pypi.yml").read_text(encoding="utf-8"))
    jobs = workflow["jobs"]
    assert "standalone" in jobs, "release workflow must build standalone archives"
    standalone = jobs["standalone"]
    assert isinstance(standalone["needs"], list) and set(standalone["needs"]) == {
        "test",
        "publish",
    }, "standalone must wait for tests and PyPI publication"
    assert standalone["uses"] == "./.github/workflows/build-standalone.yml"
    assert jobs["test"].get("outputs", {}).get("source-sha") == "${{ steps.source.outputs.sha }}"
    checkout_refs = [
        step["with"]["ref"]
        for step in jobs["publish"]["steps"]
        if step.get("uses", "").startswith("actions/checkout@")
    ]
    assert checkout_refs == ["${{ needs.test.outputs.source-sha }}"]
    assert standalone["with"]["release_sha"] == "${{ needs.test.outputs.source-sha }}"
    assert not any(
        step.get("with", {}).get("name") == "dblift-release-wheel"
        for step in jobs["publish"]["steps"]
    )


def test_standalone_runner_matrix_builds_and_smokes_native_archives():
    path = WORKFLOWS / "build-standalone.yml"
    assert path.is_file(), "standalone runner workflow is missing"
    workflow = yaml.safe_load(path.read_text(encoding="utf-8"))
    triggers = workflow.get("on", workflow.get(True))
    assert "workflow_call" in triggers and "workflow_dispatch" in triggers
    rehearsal = triggers.get("pull_request", {})
    assert rehearsal.get("paths"), "standalone workflow needs a path-scoped PR rehearsal"
    assert ".github/workflows/build-standalone.yml" in rehearsal["paths"]
    assert workflow["permissions"] == {"contents": "read"}
    build = workflow["jobs"]["build"]
    assert {entry["target"] for entry in build["strategy"]["matrix"]["include"]} == {
        "linux-x86_64",
        "macos-arm64",
        "windows-x86_64",
    }
    steps = build["steps"]
    release_wheel = [step for step in steps if "pip download" in step.get("run", "")]
    assert len(release_wheel) == 1, "standalone release must download the published wheel"
    release_wheel = release_wheel[0]
    assert release_wheel["if"] == "inputs.release_sha != ''"
    command = release_wheel["run"]
    assert "https://pypi.org/simple" in command
    assert "--no-deps" in command and "--only-binary=:all:" in command
    assert '"dblift==$VERSION"' in command
    assert any(
        step.get("if") == "inputs.release_sha == ''" and "build --wheel" in step.get("run", "")
        for step in steps
    )
    runs = "\n".join(step.get("run", "") for step in steps)
    assert "build_standalone.py" in runs
    assert "smoke_standalone.py" in runs
    assert "release upload" not in runs
    uploads = [
        step for step in steps if step.get("uses", "").startswith("actions/upload-artifact@")
    ]
    assert len(uploads) == 1, "approved releases must transfer tested installer files"
    assert "inputs.asset_tag != ''" in uploads[0]["if"] and "macOS" in uploads[0]["if"]
    assert "github.event_name == 'release'" in uploads[0]["if"]
    assert "github.event_name == 'workflow_dispatch'" in uploads[0]["if"]
    assert uploads[0]["with"]["path"] == "release-assets/"
    stage = next(
        step for step in steps if "standalone_release_assets.py stage" in step.get("run", "")
    )
    assert steps.index(stage) < steps.index(uploads[0])


def test_linux_qualifies_the_debian_runtime_source_companion():
    workflow = yaml.safe_load((WORKFLOWS / "build-standalone.yml").read_text(encoding="utf-8"))
    steps = workflow["jobs"]["build"]["steps"]
    assert any(
        step.get("if") == "runner.os == 'Linux'"
        and "build_standalone_debian_sources.py" in step.get("run", "")
        and "standalone-dist" in step["run"]
        for step in steps
    ), "Linux CI must build matching Debian runtime sources from the tested artifacts"
    summary = next(step["run"] for step in steps if "GITHUB_STEP_SUMMARY" in step.get("run", ""))
    assert "debian-sources" in summary


def test_linux_rehearsal_installs_the_debian_package_without_network():
    workflow = yaml.safe_load((WORKFLOWS / "build-standalone.yml").read_text(encoding="utf-8"))
    linux_steps = [
        step.get("run", "")
        for step in workflow["jobs"]["build"]["steps"]
        if step.get("if") == "runner.os == 'Linux'"
    ]
    assert any(
        "--network none" in run and "apt-get install" in run and ".deb" in run
        for run in linux_steps
    ), "the offline Linux rehearsal must install the actual .deb with APT"


def test_linux_rehearses_the_driver_source_archive_before_recording_checksums():
    workflow = yaml.safe_load((WORKFLOWS / "build-standalone.yml").read_text(encoding="utf-8"))
    steps = workflow["jobs"]["build"]["steps"]
    index = next(i for i, step in enumerate(steps) if "GITHUB_STEP_SUMMARY" in step.get("run", ""))
    assert any(
        step.get("if") == "runner.os == 'Linux'"
        and "build_standalone_driver_sources.py" in step.get("run", "")
        and "release-wheel" in step["run"]
        and "standalone-dist" in step["run"]
        for step in steps[:index]
    ), "native qualification must build the matching driver sources alongside its binaries"


def test_windows_rehearsal_exercises_the_relinked_cli_after_the_archive_smoke():
    workflow = yaml.safe_load((WORKFLOWS / "build-standalone.yml").read_text(encoding="utf-8"))
    steps = workflow["jobs"]["build"]["steps"]
    smoke = next(i for i, step in enumerate(steps) if "smoke_standalone.py" in step.get("run", ""))
    assert any(
        step.get("if") == "runner.os == 'Windows'"
        and "smoke_windows_relink.py" in step.get("run", "")
        for step in steps[smoke + 1 :]
    ), "Windows qualification must exercise the rebuilt driver inside the frozen CLI"


def test_release_attaches_qualified_installers_after_the_native_matrix():
    workflow = yaml.safe_load((WORKFLOWS / "publish-pypi.yml").read_text(encoding="utf-8"))
    job = workflow["jobs"].get("publish-installers")
    assert job is not None, "a published release currently discards the tested installers"
    assert "standalone" in job["needs"]
    assert job["permissions"] == {"contents": "write"}


def test_pypi_recovery_requires_explicit_opt_in_for_installer_publication():
    workflow = yaml.safe_load((WORKFLOWS / "publish-pypi.yml").read_text(encoding="utf-8"))
    triggers = workflow.get("on", workflow.get(True))
    inputs = triggers["workflow_dispatch"]["inputs"]
    assert inputs["publish_installers"]["type"] == "boolean"
    assert inputs["publish_installers"]["default"] is False
    assert workflow["permissions"] == {"contents": "read"}
    jobs = workflow["jobs"]
    for name, job in jobs.items():
        scopes = job.get("permissions", workflow["permissions"])
        assert (scopes.get("id-token") == "write") == (name in {"publish", "publish-pytest-dblift"})
        assert (scopes.get("contents") == "write") == (name == "publish-installers")


def test_installer_release_checks_pypi_wheel_contents_before_native_builds():
    publisher = yaml.safe_load((WORKFLOWS / "publish-pypi.yml").read_text(encoding="utf-8"))
    standalone = yaml.safe_load((WORKFLOWS / "build-standalone.yml").read_text(encoding="utf-8"))
    publish_job = publisher["jobs"]["publish"]
    assert (
        "wheel-contents" in publish_job["outputs"]
    ), "native builds lack the tagged wheel identity"
    assert (
        publisher["jobs"]["standalone"]["with"]["wheel_contents"]
        == "${{ needs.publish.outputs.wheel-contents }}"
    )
    steps = standalone["jobs"]["build"]["steps"]
    download = next(i for i, step in enumerate(steps) if "pip download" in step.get("run", ""))
    verify = next(
        i for i, step in enumerate(steps) if "standalone_wheel_contents.py" in step.get("run", "")
    )
    build = next(
        i for i, step in enumerate(steps) if "scripts/build_standalone.py" in step.get("run", "")
    )
    assert download < verify < build
    assert steps[verify]["if"] == "inputs.asset_tag != ''"


def test_installer_release_checks_canonical_tag_before_publication():
    workflow = yaml.safe_load((WORKFLOWS / "publish-pypi.yml").read_text(encoding="utf-8"))
    preflight = next(s["run"] for s in workflow["jobs"]["test"]["steps"] if s.get("id") == "source")
    gate = "if [[ -f scripts/standalone_release_assets.py ]]; then"
    check = 'python scripts/standalone_release_assets.py check-tag --tag "$TAG"'
    assert check in preflight, "installer preflight accepts versions whose wheel names change"
    assert preflight.index(gate) < preflight.index(check) < preflight.index("state=$(gh api")
    assert workflow["jobs"]["publish"]["needs"] == "test"
