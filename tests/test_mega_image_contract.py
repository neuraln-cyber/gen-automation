import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DOCKERFILE_PATH = ROOT / "Dockerfile.mega"
CI_PATH = ROOT / ".github" / "workflows" / "ci.yml"

MEGACMD_VERSION = "2.7.1-1.1"
MEGACMD_SHA256 = "c5eac2e35031701bee220d0d95e9be87cef15d86fd525e0fadb668e11e3162bc"


def test_mega_image_has_a_reproducible_default_package() -> None:
    dockerfile = DOCKERFILE_PATH.read_text(encoding="utf-8")

    assert (
        f"ARG MEGACMD_DEB_URL=https://mega.nz/linux/repo/Debian_13/amd64/"
        f"megacmd_{MEGACMD_VERSION}_amd64.deb"
    ) in dockerfile
    assert f"ARG MEGACMD_DEB_SHA256={MEGACMD_SHA256}" in dockerfile
    assert (
        f'test "$(dpkg-deb --field /tmp/megacmd.deb Version)" = "{MEGACMD_VERSION}"' in dockerfile
    )
    assert re.findall(r"^USER\s+(.+)$", dockerfile, flags=re.MULTILINE) == ["10001:10001"]
    assert ":latest" not in dockerfile.casefold()
    assert (
        "COPY scripts/runpod_i2v_seed_volume.py ./scripts/runpod_i2v_seed_volume.py"
    ) in dockerfile
    for command in ("mega-cmd", "mega-whoami", "mega-https"):
        assert f"command -v {command}" in dockerfile


def test_ci_builds_scans_and_generates_an_sbom_for_the_mega_image() -> None:
    ci = CI_PATH.read_text(encoding="utf-8")

    assert "--file Dockerfile.mega" in ci
    assert "--tag gen-automation-control-plane-mega:test" in ci
    assert "image: gen-automation-control-plane-mega:test" in ci
    assert "output-file: control-plane-mega.spdx.json" in ci
    assert "sbom: control-plane-mega.spdx.json" in ci


def test_private_cache_is_exact_read_only_and_outside_the_build_context() -> None:
    action = (ROOT / ".github/actions/fetch-megacmd/action.yml").read_text(encoding="utf-8")
    ci = CI_PATH.read_text(encoding="utf-8")
    publish = (ROOT / ".github/workflows/publish-images.yml").read_text(encoding="utf-8")
    assert re.search(r"ref: [a-f0-9]{40}\n", action)
    assert "persist-credentials: false" in action and "ssh-strict: true" in action
    assert MEGACMD_SHA256 in action and "sha256sum --check --strict" in action
    assert "path: artifacts/megacmd-build-cache" in action
    assert "artifacts" in (ROOT / ".dockerignore").read_text().splitlines()
    assert "github.event.pull_request.head.repo.full_name == github.repository" in ci
    assert "github.actor != 'dependabot[bot]'" in ci
    assert "if: matrix.component == 'control-plane-mega'" in publish
    for workflow in (ci, publish):
        assert workflow.count("secrets.MEGACMD_CACHE_READ_KEY") == 1
        assert "uses: ./.github/actions/fetch-megacmd" in workflow
    dockerfile = DOCKERFILE_PATH.read_text(encoding="utf-8")
    assert "FROM scratch AS megacmd-input" in dockerfile
    assert "type=bind,from=megacmd-input,target=/run/megacmd-input,ro" in dockerfile
    assert '--build-context "megacmd-input=$RUNNER_TEMP/megacmd-build-input"' in ci
    assert "build-contexts:" in publish and "runner.temp" in publish
    assert "matrix.component == 'control-plane-mega' && 'min' || 'max'" in publish
    assert 'install -m 0444 "$package" "$RUNNER_TEMP/megacmd-build-input/megacmd.deb"' in action
    assert "MEGACMD_CACHE_READ_KEY" not in dockerfile
    # Both cache and network branches must converge on the same checks before installing.
    verified = dockerfile.split('"${MEGACMD_DEB_URL}"; fi', 1)[1]
    before_install = verified.split(
        "apt-get install --yes --no-install-recommends /tmp/megacmd.deb", 1
    )[0]
    for marker in (
        "sha256sum -c -",
        'Package)" = "megacmd"',
        f'Version)" = "{MEGACMD_VERSION}"',
        'Architecture)" = "amd64"',
    ):
        assert marker in before_install
