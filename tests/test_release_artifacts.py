"""Release checks reject sensitive payloads and hostile archives without echoing them."""

import gzip
import importlib.util
import io
import stat
import struct
import tarfile
import zipfile
from pathlib import Path
from urllib.parse import quote_from_bytes

import pytest

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("check_release_artifacts", ROOT / "scripts/check_release_artifacts.py")
assert SPEC and SPEC.loader
checker = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(checker)


def wheel(path, entries, *, comment=b"", symlink=False):
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.comment = comment
        for name, data in entries:
            info = zipfile.ZipInfo(name)
            if symlink:
                info.create_system = 3
                info.external_attr = (stat.S_IFLNK | 0o777) << 16
            archive.writestr(info, data)
    return path


def sdist(path, entries, *, kind=tarfile.REGTYPE, owner="", filename=""):
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w") as archive:
        for name, data in entries:
            info = tarfile.TarInfo(name)
            info.type = kind
            info.uname = owner
            info.size = len(data) if kind == tarfile.REGTYPE else 0
            info.linkname = "outside" if kind in {tarfile.SYMTYPE, tarfile.LNKTYPE} else ""
            archive.addfile(info, io.BytesIO(data) if info.isfile() else None)
    with path.open("wb") as stream:
        with gzip.GzipFile(fileobj=stream, mode="wb", filename=filename, mtime=0) as compressed:
            compressed.write(raw.getvalue())
    return path


def scan(path, canaries=()):
    scanner = checker.Scanner(canaries)
    scanner.artifact(path, 1)
    return scanner.findings


def test_clean_release_and_public_examples_pass(tmp_path, capsys):
    payload = b"https://service.example/v1\nhttp://127.0.0.1:8000\nhttps://[::1]/\nhttps://192.0.2.1/\n"
    archive = wheel(tmp_path / "release.whl", [("package/module.py", payload)])
    source = sdist(tmp_path / "release.tar.gz", [("frontierease-1.0/README.md", payload)])
    requirements = tmp_path / "requirements.lock.txt"
    requirements.write_text("example==1.0 --hash=sha256:" + "a" * 64 + "\n")
    sums = tmp_path / "SHA256SUMS"
    sums.write_text("a" * 64 + "  ./release.whl\n")
    commit = tmp_path / "SOURCE-COMMIT"
    commit.write_text("a" * 40 + "\n")
    assert checker.main([str(item) for item in (archive, source, requirements, sums, commit)]) == 0
    assert "5 artifact(s), 2 archive member(s)" in capsys.readouterr().out


SENSITIVE = [
    (b"/" + b"home/private-user/project", "private-home-path"),
    (b"/" + b"Users/private-user/project", "private-home-path"),
    (b"C:" + b"\\Users\\private-user\\project", "private-home-path"),
    (b"/run/" + b"user/1234/private", "machine-path"),
    (b"file:" + b"///private/place", "machine-path"),
    (b"10." + b"23.45.67", "private-address"),
    (b"172." + b"20.30.40", "private-address"),
    (b"192." + b"168.23.45", "private-address"),
    (b"169." + b"254.23.45", "private-address"),
    (b"100." + b"100.23.45", "private-address"),
    (b"https://" + b"backend.internal:1234/v1", "private-endpoint"),
    (b"https://" + b"private.ts.net/v1", "private-endpoint"),
    (b"https://[" + b"fc00::1234]/v1", "private-endpoint"),
    (b"https://[" + b"fe80::1234]/v1", "private-endpoint"),
    (b"https://" + b"private-user:private-password@service.example/", "url-credentials"),
    (b"https://service.example/?access_" + b"token=opaque-private-value", "url-credential-parameter"),
    (b"sk-" + b"syntheticvalue" * 3, "provider-token"),
    (b"ghp_" + b"s" * 36, "provider-token"),
    (b"AKIA" + b"S" * 16, "provider-token"),
    (b"Authorization: " + b"Bearer synthetic-private-token", "bearer-token"),
    (b"eyJ" + b"a" * 12 + b"." + b"b" * 20 + b"." + b"c" * 20, "jwt-token"),
    (b"api_" + b'key = "synthetic-private-value"', "credential-literal"),
    (b"-----BEGIN " + b"RSA PRIVATE KEY-----", "private-key"),
]


@pytest.mark.parametrize("payload,rule", SENSITIVE, ids=[item[1] for item in SENSITIVE])
@pytest.mark.parametrize("container", ["wheel", "sdist", "plain"])
def test_private_patterns_fail_without_printing_values(tmp_path, capsys, payload, rule, container):
    if container == "wheel":
        path = wheel(tmp_path / "private-artifact-name.whl", [("private-member-name", b"public\n" + payload)])
    elif container == "sdist":
        path = sdist(tmp_path / "private-artifact-name.tar.gz", [("private-member-name", b"public\n" + payload)])
    else:
        path = tmp_path / "private-artifact-name.txt"
        path.write_bytes(b"public\n" + payload)
    assert checker.main([str(path)]) == 1
    output = capsys.readouterr().err
    assert rule in output and "line[2]" in output
    assert payload.decode() not in output
    assert "private-artifact-name" not in output and "private-member-name" not in output
    assert str(tmp_path) not in output


@pytest.mark.parametrize("name", ["../escape", "/absolute", "C:/drive", "folder\\escape", "a/../escape", "a\x01b"])
@pytest.mark.parametrize("container", ["wheel", "sdist"])
def test_unsafe_archive_paths_fail_without_extraction(tmp_path, name, container):
    path = (wheel if container == "wheel" else sdist)(
        tmp_path / ("release.whl" if container == "wheel" else "release.tar.gz"), [(name, b"safe")]
    )
    assert any("unsafe-member-path" in finding for finding in scan(path))
    assert list(tmp_path.iterdir()) == [path]


@pytest.mark.parametrize(
    "name", [".env", "a/.env.production", "a/.ssh/config", "a/auth.json", "a/__pycache__/x.pyc", "a/private.key"]
)
def test_sensitive_member_names_fail(tmp_path, name):
    assert any(
        "sensitive-member-name" in finding for finding in scan(wheel(tmp_path / "release.whl", [(name, b"safe")]))
    )


@pytest.mark.parametrize("kind", [tarfile.SYMTYPE, tarfile.LNKTYPE, tarfile.FIFOTYPE])
def test_tar_links_and_special_files_are_rejected(tmp_path, kind):
    assert any(
        "unsupported-member" in finding
        for finding in scan(sdist(tmp_path / "release.tar.gz", [("link", b"")], kind=kind))
    )


def test_zip_symlink_is_rejected(tmp_path):
    assert any(
        "unsupported-member" in finding
        for finding in scan(wheel(tmp_path / "release.whl", [("link", b"outside")], symlink=True))
    )


def test_duplicate_members_are_rejected(tmp_path):
    with pytest.warns(UserWarning):
        archive = wheel(tmp_path / "release.whl", [("same", b"one"), ("same", b"two")])
    assert any("duplicate-member" in finding for finding in scan(archive))
    source = sdist(tmp_path / "release.tar.gz", [("same", b"one"), ("same", b"two")])
    assert any("duplicate-member" in finding for finding in scan(source))


def test_archive_metadata_is_scanned(tmp_path):
    private = b"/" + b"home/private-user/work"
    archive = wheel(tmp_path / "release.whl", [("safe", b"safe")], comment=private)
    assert any("private-home-path" in finding for finding in scan(archive))
    source = sdist(tmp_path / "release.tar.gz", [("safe", b"safe")], filename=private.decode())
    raw = source.read_bytes()
    # GzipFile deliberately writes only a basename; emulate an untrusted header.
    end = raw.index(b"\0", 10)
    source.write_bytes(raw[:10] + private + b"\0" + raw[end + 1 :])
    assert any("private-home-path" in finding for finding in scan(source))
    source = sdist(tmp_path / "release.tar.gz", [("safe", b"safe")], owner="private-owner")
    assert any("machine-owner-metadata" in finding for finding in scan(source))


def test_nested_archives_fail_instead_of_skipping_compressed_content(tmp_path):
    assert any(
        "nested-archive" in finding for finding in scan(wheel(tmp_path / "release.whl", [("hidden.zip", b"hidden")]))
    )


@pytest.mark.parametrize("payload", [b"not an archive", b"\x1f\x8b", b"PK\x03\x04"])
def test_invalid_archives_fail_without_traceback(tmp_path, capsys, payload):
    path = tmp_path / "private-name.whl"
    path.write_bytes(payload)
    assert checker.main([str(path)]) == 1
    assert "private-name" not in capsys.readouterr().err


def test_canaries_from_environment_and_private_file_are_redacted(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("FRONTIEREASE_RELEASE_CANARIES", "opaque-private-canary")
    path = tmp_path / "requirements.txt"
    path.write_text("opaque-private-canary\nsecond-private-canary")
    canaries = tmp_path / "private-canary-file"
    canaries.write_text("second-private-canary\n")
    assert checker.main(["--canary-file", str(canaries), str(path)]) == 1
    output = capsys.readouterr().err
    assert (
        "private-canary" in output and "opaque-private-canary" not in output and "second-private-canary" not in output
    )
    assert "private-canary-file" not in output


def test_percent_encoded_content_is_checked_twice(tmp_path):
    private = b"/" + b"home/private-user/place"
    path = tmp_path / "requirements.txt"
    path.write_text(quote_from_bytes(quote_from_bytes(private, safe="").encode(), safe=""))
    assert any("private-home-path" in finding for finding in scan(path))
    assert any("private-canary" in finding for finding in scan(path, (private,)))


@pytest.mark.parametrize("relative", checker.FIXTURES)
def test_fixture_exemptions_require_exact_bytes_and_exact_paths(relative):
    path = ROOT / relative
    if not path.is_file():
        path = ROOT / "src" / relative  # Wheel layout for the pinned upstream module.
    data = path.read_bytes()
    expected = checker.FIXTURES[relative][1]
    assert checker.fixture_rules(relative, data) == expected
    assert checker.fixture_rules("frontierease-0.1.0/" + relative, data) == expected
    assert not checker.fixture_rules("untrusted/" + relative, data)
    assert not checker.fixture_rules(relative, data + b"\n")


def test_canary_is_never_exempted_in_an_upstream_fixture():
    name = "third-party/rutherford/tests/test_session.py"
    data = (ROOT / name).read_bytes()
    scanner = checker.Scanner((b"secrettoken" + b"123456",))
    scanner.payload(name, data, "artifact[1] member[1]")
    assert len(scanner.findings) == 1 and "private-canary" in scanner.findings[0]


def test_checker_and_own_regressions_need_no_fixture_exemption():
    scanner = checker.Scanner()
    for relative in ("scripts/check_release_artifacts.py", "tests/test_release_artifacts.py"):
        assert relative not in checker.FIXTURES
        scanner.payload(relative, (ROOT / relative).read_bytes(), "artifact[1] member[1]")
    assert not scanner.findings


def test_canary_errors_do_not_echo_paths_or_values(tmp_path, monkeypatch, capsys):
    path = tmp_path / "release.txt"
    path.write_text("safe")
    missing = tmp_path / "private-canary-path"
    assert checker.main(["--canary-file", str(missing), str(path)]) == 2
    monkeypatch.setenv("FRONTIEREASE_RELEASE_CANARIES", "short")
    monkeypatch.setattr(checker, "MAX_CANARY_BYTES", 4)
    assert checker.main([str(path)]) == 2
    output = capsys.readouterr().err
    assert "private-canary-path" not in output and "short" not in output and str(tmp_path) not in output


def test_size_and_member_limits_are_enforced(tmp_path, monkeypatch):
    archive = wheel(tmp_path / "release.whl", [("one", b"a" * 100), ("two", b"safe")])
    monkeypatch.setattr(checker, "MAX_MEMBER_BYTES", 50)
    assert any("member-size-limit" in finding for finding in scan(archive))
    monkeypatch.setattr(checker, "MAX_MEMBER_BYTES", 1000)
    monkeypatch.setattr(checker, "MAX_MEMBERS", 1)
    assert scan(archive)
    monkeypatch.setattr(checker, "MAX_MEMBERS", 10)
    monkeypatch.setattr(checker, "MAX_ARTIFACT_BYTES", 10)
    assert any("size-limit" in finding for finding in scan(archive))


def test_gzip_expansion_is_bounded_before_tar_parsing(tmp_path, monkeypatch):
    path = tmp_path / "release.tar.gz"
    path.write_bytes(gzip.compress(b"a" * 4096))
    monkeypatch.setattr(checker, "MAX_EXPANDED_BYTES", 100)
    assert any("size-limit" in finding for finding in scan(path))


def test_zip_false_central_directory_count_is_rejected_before_zipfile(tmp_path, monkeypatch):
    path = wheel(tmp_path / "release.whl", [("one", b"safe"), ("two", b"safe")])
    raw = bytearray(path.read_bytes())
    end = raw.rfind(b"PK\x05\x06")
    struct.pack_into("<HH", raw, end + 8, 1, 1)
    path.write_bytes(raw)

    def forbidden(*args, **kwargs):
        raise AssertionError("ZipFile must not parse a forged entry count")

    monkeypatch.setattr(checker.zipfile, "ZipFile", forbidden)
    assert any("invalid-archive" in finding for finding in scan(path))


@pytest.mark.parametrize("name", ["../outside", "/absolute", "a/../outside"])
def test_checksum_paths_are_checked(tmp_path, name):
    path = tmp_path / "SHA256SUMS"
    path.write_text("a" * 64 + "  " + name + "\n")
    assert any("unsafe-checksum-path" in finding for finding in scan(path))


def test_plain_binary_and_disguised_archives_fail(tmp_path):
    path = tmp_path / "release.txt"
    path.write_bytes(b"not plain\0text")
    assert any("unsupported-plain-file" in finding for finding in scan(path))
    path.write_bytes(gzip.compress(b"private content"))
    assert any("unsupported-archive" in finding for finding in scan(path))


def test_input_symlink_is_rejected_without_following_it(tmp_path):
    target = tmp_path / "target.txt"
    target.write_text("safe")
    link = tmp_path / "link.txt"
    link.symlink_to(target)
    assert any("invalid-input-file" in finding for finding in scan(link))
