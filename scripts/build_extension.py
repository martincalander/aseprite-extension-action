#!/usr/bin/env python3
"""Validate and deterministically package an Aseprite extension.

The packager intentionally depends only on Python's standard library.  In Git
mode it packages tracked files from the current checkout.  Workspace mode is
provided for local folders that are not Git repositories.
"""

from __future__ import annotations

import argparse
import dataclasses
import fnmatch
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import subprocess
import sys
import tempfile
import unicodedata
import zipfile


FIXED_ZIP_TIME = (1980, 1, 1, 0, 0, 0)
DEFAULT_MAX_FILES = 10_000
DEFAULT_MAX_FILE_BYTES = 64 * 1024 * 1024
DEFAULT_MAX_TOTAL_BYTES = 256 * 1024 * 1024

SEMVER_RE = re.compile(
    r"^(0|[1-9][0-9]*)\."
    r"(0|[1-9][0-9]*)\."
    r"(0|[1-9][0-9]*)"
    r"(?:-((?:0|[1-9][0-9]*|[0-9]*[A-Za-z-][0-9A-Za-z-]*)"
    r"(?:\.(?:0|[1-9][0-9]*|[0-9]*[A-Za-z-][0-9A-Za-z-]*))*))?"
    r"(?:\+([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?$"
)
PACKAGE_NAME_RE = re.compile(r"^[a-z0-9](?:[a-z0-9._-]*[a-z0-9])?$")
WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:")
WINDOWS_RESERVED = {
    "con",
    "prn",
    "aux",
    "nul",
    *(f"com{number}" for number in range(1, 10)),
    *(f"lpt{number}" for number in range(1, 10)),
}
WINDOWS_INVALID_CHARS = set('<>:"|?*')


class PackageError(RuntimeError):
    """Raised when extension source is unsafe or invalid."""


@dataclasses.dataclass(frozen=True)
class SourceFile:
    archive_path: str
    disk_path: Path
    permissions: int


@dataclasses.dataclass(frozen=True)
class PackageResult:
    package_name: str
    display_name: str
    version: str
    asset_name: str
    asset_path: Path
    sha256: str
    checksum_path: Path
    source_mode: str
    file_count: int
    uncompressed_bytes: int


@dataclasses.dataclass(frozen=True)
class IgnoreRule:
    pattern: str
    negated: bool
    directory_only: bool
    anchored: bool

    def matches(self, archive_path: str) -> bool:
        path = archive_path.strip("/")
        pattern = self.pattern

        if self.directory_only:
            ancestors = [
                "/".join(path.split("/")[:index])
                for index in range(1, len(path.split("/")) + 1)
            ]
            return any(self._matches_one(candidate, pattern) for candidate in ancestors)

        return self._matches_one(path, pattern)

    def _matches_one(self, path: str, pattern: str) -> bool:
        if self.anchored or "/" in pattern:
            return fnmatch.fnmatchcase(path, pattern)
        return any(fnmatch.fnmatchcase(part, pattern) for part in path.split("/"))


def _positive_int(value: str) -> int:
    try:
        number = int(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("must be an integer") from error
    if number <= 0:
        raise argparse.ArgumentTypeError("must be greater than zero")
    return number


def _parse_ignore_file(package_root: Path) -> list[IgnoreRule]:
    ignore_path = package_root / ".aseprite-extension-ignore"
    if not ignore_path.exists():
        return []
    if ignore_path.is_symlink() or not ignore_path.is_file():
        raise PackageError(".aseprite-extension-ignore must be a regular file")

    try:
        contents = ignore_path.read_text(encoding="utf-8")
    except UnicodeDecodeError as error:
        raise PackageError(".aseprite-extension-ignore must be UTF-8") from error

    rules: list[IgnoreRule] = []
    for line_number, raw_line in enumerate(contents.splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        negated = line.startswith("!")
        if negated:
            line = line[1:]
        if not line:
            raise PackageError(
                f"invalid empty ignore pattern on line {line_number}"
            )
        if "\\" in line or "\0" in line:
            raise PackageError(
                f"invalid ignore pattern on line {line_number}: use '/' separators"
            )
        anchored = line.startswith("/")
        line = line.lstrip("/")
        directory_only = line.endswith("/")
        line = line.rstrip("/")
        if not line or any(part == ".." for part in line.split("/")):
            raise PackageError(f"unsafe ignore pattern on line {line_number}")
        rules.append(IgnoreRule(line, negated, directory_only, anchored))
    return rules


def _matches_user_ignore(archive_path: str, rules: list[IgnoreRule]) -> bool:
    ignored = False
    for rule in rules:
        if rule.matches(archive_path):
            ignored = not rule.negated
    return ignored


def _is_builtin_excluded(archive_path: str) -> bool:
    parts = archive_path.split("/")
    name = parts[-1]
    folded_parts = [part.casefold() for part in parts]
    folded_name = name.casefold()

    if any(part == ".github" for part in folded_parts):
        return True
    if parts[0].casefold() == "dist":
        return True
    if any(part in {".git", ".idea", ".vscode", "__macosx"} for part in folded_parts):
        return True
    if any(part.startswith(".aem-") for part in folded_parts):
        return True
    if name.startswith("._"):
        return True
    if folded_name in {
        ".ds_store",
        "thumbs.db",
        "desktop.ini",
        "__info.json",
        "__pref.lua",
    }:
        return True
    if len(parts) == 1 and folded_name in {
        ".gitignore",
        ".gitattributes",
        ".emmyrc.json",
        ".aseprite-extension-ignore",
    }:
        return True
    return folded_name.endswith(".aseprite-extension") or folded_name.endswith(
        ".aseprite-extension.sha256"
    )


def _is_output_path(archive_path: str, output_prefix: str | None) -> bool:
    if not output_prefix:
        return False
    return archive_path == output_prefix or archive_path.startswith(output_prefix + "/")


def _validate_portable_archive_path(archive_path: str) -> None:
    if not archive_path or archive_path.startswith("/"):
        raise PackageError(f"unsafe archive path: {archive_path!r}")
    if "\\" in archive_path or "\0" in archive_path:
        raise PackageError(f"unsafe archive path: {archive_path!r}")
    if WINDOWS_DRIVE_RE.match(archive_path):
        raise PackageError(f"absolute Windows path is not allowed: {archive_path!r}")
    try:
        archive_path.encode("utf-8")
    except UnicodeEncodeError as error:
        raise PackageError(f"archive path is not valid UTF-8: {archive_path!r}") from error

    path = PurePosixPath(archive_path)
    if path.is_absolute() or any(part in {"", ".", ".."} for part in path.parts):
        raise PackageError(f"unsafe archive path: {archive_path!r}")

    for part in path.parts:
        if any(ord(character) < 32 or ord(character) == 127 for character in part):
            raise PackageError(f"control character in archive path: {archive_path!r}")
        if any(character in WINDOWS_INVALID_CHARS for character in part):
            raise PackageError(
                f"archive path is not portable to Windows: {archive_path!r}"
            )
        if part.endswith((" ", ".")):
            raise PackageError(
                f"archive path is not portable to Windows: {archive_path!r}"
            )
        if part.split(".", 1)[0].casefold() in WINDOWS_RESERVED:
            raise PackageError(
                f"reserved Windows path component in archive: {archive_path!r}"
            )


def _validate_archive_paths(files: list[SourceFile]) -> None:
    exact: set[str] = set()
    portable: dict[str, str] = {}
    for source in files:
        archive_path = source.archive_path
        _validate_portable_archive_path(archive_path)
        if archive_path in exact:
            raise PackageError(f"duplicate archive path: {archive_path}")
        exact.add(archive_path)

        collision_key = unicodedata.normalize("NFC", archive_path).casefold()
        previous = portable.get(collision_key)
        if previous is not None:
            raise PackageError(
                "case- or Unicode-colliding archive paths: "
                f"{previous!r} and {archive_path!r}"
            )
        portable[collision_key] = archive_path


def _archive_path_from_disk(package_root: Path, disk_path: Path) -> str:
    try:
        relative = disk_path.relative_to(package_root)
    except ValueError as error:
        raise PackageError(f"file escapes package root: {disk_path}") from error
    return relative.as_posix()


def _workspace_files(
    package_root: Path,
    ignore_rules: list[IgnoreRule],
    output_prefix: str | None,
) -> list[SourceFile]:
    files: list[SourceFile] = []
    stack = [package_root]
    while stack:
        directory = stack.pop()
        try:
            entries = list(os.scandir(directory))
        except OSError as error:
            raise PackageError(f"cannot read source directory {directory}: {error}") from error

        for entry in entries:
            disk_path = Path(entry.path)
            archive_path = _archive_path_from_disk(package_root, disk_path)
            builtin_excluded = _is_builtin_excluded(archive_path) or _is_output_path(
                archive_path, output_prefix
            )
            try:
                entry_stat = entry.stat(follow_symlinks=False)
            except OSError as error:
                raise PackageError(f"cannot inspect {archive_path}: {error}") from error

            if builtin_excluded:
                continue
            if stat.S_ISLNK(entry_stat.st_mode):
                raise PackageError(f"symbolic links are not supported: {archive_path}")
            if stat.S_ISDIR(entry_stat.st_mode):
                stack.append(disk_path)
                continue
            if not stat.S_ISREG(entry_stat.st_mode):
                raise PackageError(f"special files are not supported: {archive_path}")
            if _matches_user_ignore(archive_path, ignore_rules):
                continue
            permissions = 0o755 if entry_stat.st_mode & 0o111 else 0o644
            files.append(SourceFile(archive_path, disk_path, permissions))
    return files


def _git_repository(package_root: Path) -> Path | None:
    try:
        result = subprocess.run(
            ["git", "-C", str(package_root), "rev-parse", "--show-toplevel"],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
    except (FileNotFoundError, subprocess.CalledProcessError):
        return None
    try:
        repository = Path(os.fsdecode(result.stdout).strip()).resolve(strict=True)
        package_root.relative_to(repository)
    except (OSError, ValueError) as error:
        raise PackageError("package root is not safely contained in its Git repository") from error
    return repository


def _git_files(
    package_root: Path,
    repository: Path,
    ignore_rules: list[IgnoreRule],
    output_prefix: str | None,
) -> list[SourceFile]:
    package_prefix = package_root.relative_to(repository).as_posix()
    pathspec = package_prefix if package_prefix != "." else "."
    try:
        result = subprocess.run(
            [
                "git",
                "-C",
                str(repository),
                "ls-files",
                "--cached",
                "--stage",
                "-z",
                "--",
                pathspec,
            ],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    except (FileNotFoundError, subprocess.CalledProcessError) as error:
        details = ""
        if isinstance(error, subprocess.CalledProcessError):
            details = os.fsdecode(error.stderr).strip()
        raise PackageError(f"could not enumerate tracked files: {details or error}") from error

    files: list[SourceFile] = []
    for record in result.stdout.split(b"\0"):
        if not record:
            continue
        try:
            header, encoded_repo_path = record.split(b"\t", 1)
            encoded_mode, _object_id, encoded_stage = header.split(b" ", 2)
            mode = encoded_mode.decode("ascii")
            stage = encoded_stage.decode("ascii")
            repo_path = os.fsdecode(encoded_repo_path)
        except (ValueError, UnicodeDecodeError) as error:
            raise PackageError("Git returned an invalid index record") from error
        if stage != "0":
            raise PackageError(f"unresolved Git index entry: {repo_path}")
        if package_prefix == ".":
            archive_path = repo_path
        else:
            prefix = package_prefix + "/"
            if not repo_path.startswith(prefix):
                raise PackageError(f"Git path escapes package root: {repo_path}")
            archive_path = repo_path[len(prefix) :]
        if _is_builtin_excluded(archive_path) or _is_output_path(
            archive_path, output_prefix
        ):
            continue
        if _matches_user_ignore(archive_path, ignore_rules):
            continue
        if mode == "120000":
            raise PackageError(f"symbolic links are not supported: {archive_path}")
        if mode == "160000":
            raise PackageError(f"Git submodules are not supported: {archive_path}")
        if mode not in {"100644", "100755"}:
            raise PackageError(f"unsupported Git file mode {mode}: {archive_path}")

        disk_path = repository.joinpath(*PurePosixPath(repo_path).parts)
        try:
            disk_stat = disk_path.lstat()
        except OSError as error:
            raise PackageError(
                f"tracked source file is missing or unreadable: {archive_path}"
            ) from error
        if stat.S_ISLNK(disk_stat.st_mode):
            raise PackageError(f"symbolic links are not supported: {archive_path}")
        if not stat.S_ISREG(disk_stat.st_mode):
            raise PackageError(f"tracked source is not a regular file: {archive_path}")
        permissions = 0o755 if mode == "100755" else 0o644
        files.append(SourceFile(archive_path, disk_path, permissions))
    return files


def _read_source_files(
    files: list[SourceFile],
    max_files: int,
    max_file_bytes: int,
    max_total_bytes: int,
) -> tuple[dict[str, bytes], int]:
    if len(files) > max_files:
        raise PackageError(f"package contains too many files ({len(files)} > {max_files})")
    if not files:
        raise PackageError("package contains no files")

    data: dict[str, bytes] = {}
    total = 0
    for source in files:
        try:
            before = source.disk_path.lstat()
            if stat.S_ISLNK(before.st_mode) or not stat.S_ISREG(before.st_mode):
                raise PackageError(
                    f"source changed into a non-regular file: {source.archive_path}"
                )
            if before.st_size > max_file_bytes:
                raise PackageError(
                    f"source file is too large: {source.archive_path} "
                    f"({before.st_size} > {max_file_bytes} bytes)"
                )
            contents = source.disk_path.read_bytes()
            after = source.disk_path.lstat()
        except PackageError:
            raise
        except OSError as error:
            raise PackageError(f"cannot read {source.archive_path}: {error}") from error
        if (
            before.st_dev,
            before.st_ino,
            before.st_size,
            before.st_mtime_ns,
        ) != (
            after.st_dev,
            after.st_ino,
            after.st_size,
            after.st_mtime_ns,
        ):
            raise PackageError(f"source changed while packaging: {source.archive_path}")
        if len(contents) > max_file_bytes:
            raise PackageError(f"source file is too large: {source.archive_path}")
        total += len(contents)
        if total > max_total_bytes:
            raise PackageError(
                f"package is too large ({total} > {max_total_bytes} bytes)"
            )
        data[source.archive_path] = contents
    return data, total


def _nonempty_string(manifest: dict[str, object], key: str) -> str:
    value = manifest.get(key)
    if not isinstance(value, str) or not value.strip():
        raise PackageError(f"package.json field {key!r} must be a non-empty string")
    if value != value.strip():
        raise PackageError(f"package.json field {key!r} cannot have outer whitespace")
    return value


def _normalize_contribution_path(value: str) -> str:
    if not value or value != value.strip():
        raise PackageError("contribution path must be a non-empty trimmed string")
    if "\\" in value or "\0" in value:
        raise PackageError(f"unsafe contribution path: {value!r}")
    if value.startswith("/") or WINDOWS_DRIVE_RE.match(value):
        raise PackageError(f"absolute contribution path is not allowed: {value!r}")
    if value in {".", "./"}:
        return "."
    while value.startswith("./"):
        value = value[2:]
    path = PurePosixPath(value)
    if not value or path.is_absolute() or any(part in {"", ".", ".."} for part in path.parts):
        raise PackageError(f"unsafe contribution path: {value!r}")
    normalized = path.as_posix()
    _validate_portable_archive_path(normalized)
    return normalized


def _contribution_paths(value: object, location: str = "contributes") -> list[str]:
    paths: list[str] = []
    if isinstance(value, dict):
        for key, child in value.items():
            child_location = f"{location}.{key}"
            if key == "path":
                if not isinstance(child, str):
                    raise PackageError(f"{child_location} must be a string")
                paths.append(_normalize_contribution_path(child))
            else:
                paths.extend(_contribution_paths(child, child_location))
    elif isinstance(value, list):
        for index, child in enumerate(value):
            paths.extend(_contribution_paths(child, f"{location}[{index}]"))
    return paths


def _validate_manifest(data: dict[str, bytes]) -> tuple[dict[str, object], list[str]]:
    manifest_paths = [
        path for path in data if PurePosixPath(path).name.casefold() == "package.json"
    ]
    if "package.json" not in data:
        raise PackageError("a UTF-8 package.json is required at the package root")
    if manifest_paths != ["package.json"]:
        others = ", ".join(sorted(path for path in manifest_paths if path != "package.json"))
        raise PackageError(f"nested or duplicate package.json is not allowed: {others}")

    def reject_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
        parsed: dict[str, object] = {}
        for key, value in pairs:
            if key in parsed:
                raise PackageError(f"package.json contains duplicate key: {key!r}")
            parsed[key] = value
        return parsed

    def reject_nonfinite_number(value: str) -> object:
        raise PackageError(
            f"package.json contains non-standard numeric constant: {value}"
        )

    try:
        manifest = json.loads(
            data["package.json"].decode("utf-8"),
            object_pairs_hook=reject_duplicate_keys,
            parse_constant=reject_nonfinite_number,
        )
    except UnicodeDecodeError as error:
        raise PackageError("package.json must be UTF-8") from error
    except json.JSONDecodeError as error:
        raise PackageError(
            f"package.json is invalid JSON at line {error.lineno}, column {error.colno}"
        ) from error
    if not isinstance(manifest, dict):
        raise PackageError("package.json root must be an object")

    package_name = _nonempty_string(manifest, "name")
    if not PACKAGE_NAME_RE.fullmatch(package_name):
        raise PackageError(
            "package.json field 'name' must contain lowercase letters, digits, '.', '_' or '-'"
        )
    _nonempty_string(manifest, "displayName")
    version = _nonempty_string(manifest, "version")
    if not SEMVER_RE.fullmatch(version):
        raise PackageError("package.json field 'version' must be valid MAJOR.MINOR.PATCH SemVer")
    _nonempty_string(manifest, "publisher")
    _nonempty_string(manifest, "license")

    contributes = manifest.get("contributes")
    if not isinstance(contributes, dict) or not contributes:
        raise PackageError("package.json field 'contributes' must be a non-empty object")
    contribution_paths = _contribution_paths(contributes)
    for contribution_path in contribution_paths:
        if contribution_path == ".":
            if not any(path != "package.json" for path in data):
                raise PackageError(
                    "root contribution path '.' requires at least one included payload file"
                )
            continue
        if contribution_path not in data:
            raise PackageError(
                f"contribution file is missing or excluded: {contribution_path}"
            )
    return manifest, contribution_paths


def _write_deterministic_zip(
    destination: Path,
    files: list[SourceFile],
    data: dict[str, bytes],
) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary_handle = tempfile.NamedTemporaryFile(
        prefix=destination.name + ".",
        suffix=".tmp",
        dir=destination.parent,
        delete=False,
    )
    temporary_path = Path(temporary_handle.name)
    temporary_handle.close()
    try:
        with zipfile.ZipFile(
            temporary_path,
            mode="w",
            compression=zipfile.ZIP_STORED,
            allowZip64=False,
        ) as archive:
            archive.comment = b""
            for source in sorted(files, key=lambda item: item.archive_path.encode("utf-8")):
                info = zipfile.ZipInfo(source.archive_path, FIXED_ZIP_TIME)
                info.create_system = 3
                info.compress_type = zipfile.ZIP_STORED
                info.external_attr = (
                    (stat.S_IFREG | source.permissions) & 0xFFFF
                ) << 16
                info.internal_attr = 0
                info.extra = b""
                info.comment = b""
                archive.writestr(info, data[source.archive_path])
        os.replace(temporary_path, destination)
    except Exception:
        temporary_path.unlink(missing_ok=True)
        raise


def _verify_zip(
    asset_path: Path,
    files: list[SourceFile],
    data: dict[str, bytes],
) -> None:
    expected = {
        source.archive_path: (source.permissions, data[source.archive_path])
        for source in files
    }
    try:
        with zipfile.ZipFile(asset_path, mode="r") as archive:
            infos = archive.infolist()
            names = [info.filename for info in infos]
            if names != sorted(expected, key=lambda item: item.encode("utf-8")):
                raise PackageError("archive entries are missing, duplicated or out of order")
            for info in infos:
                if info.is_dir() or info.flag_bits & 0x1:
                    raise PackageError(f"unsafe generated ZIP entry: {info.filename}")
                permissions, expected_data = expected[info.filename]
                actual_permissions = (info.external_attr >> 16) & 0o777
                if actual_permissions != permissions:
                    raise PackageError(
                        f"generated ZIP mode mismatch for {info.filename}: "
                        f"{oct(actual_permissions)} != {oct(permissions)}"
                    )
                if archive.read(info) != expected_data:
                    raise PackageError(f"generated ZIP content mismatch: {info.filename}")
            corrupt = archive.testzip()
            if corrupt is not None:
                raise PackageError(f"generated ZIP failed CRC validation: {corrupt}")
    except (OSError, zipfile.BadZipFile, KeyError) as error:
        raise PackageError(f"generated package is not a valid ZIP: {error}") from error


def _write_checksum(path: Path, sha256: str, asset_name: str) -> None:
    contents = f"{sha256}  {asset_name}\n"
    temporary_handle = tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        newline="\n",
        prefix=path.name + ".",
        suffix=".tmp",
        dir=path.parent,
        delete=False,
    )
    temporary_path = Path(temporary_handle.name)
    try:
        with temporary_handle:
            temporary_handle.write(contents)
            temporary_handle.flush()
            os.fsync(temporary_handle.fileno())
        os.replace(temporary_path, path)
    except Exception:
        temporary_path.unlink(missing_ok=True)
        raise


def _relative_output_prefix(package_root: Path, output_directory: Path) -> str | None:
    try:
        relative = output_directory.relative_to(package_root)
    except ValueError:
        return None
    if relative == Path("."):
        return None
    return relative.as_posix().rstrip("/")


def build_package(
    package_root: Path,
    output_directory: Path,
    source_mode: str = "auto",
    max_files: int = DEFAULT_MAX_FILES,
    max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
    max_total_bytes: int = DEFAULT_MAX_TOTAL_BYTES,
) -> PackageResult:
    if package_root.is_symlink():
        raise PackageError("package root cannot be a symbolic link")
    try:
        package_root = package_root.resolve(strict=True)
    except OSError as error:
        raise PackageError(f"package root does not exist: {package_root}") from error
    if not package_root.is_dir():
        raise PackageError(f"package root is not a directory: {package_root}")
    output_directory = output_directory.resolve(strict=False)

    if source_mode not in {"auto", "git", "workspace"}:
        raise PackageError("source mode must be one of: auto, git, workspace")
    ignore_rules = _parse_ignore_file(package_root)
    output_prefix = _relative_output_prefix(package_root, output_directory)
    repository = _git_repository(package_root) if source_mode != "workspace" else None
    if source_mode == "git" and repository is None:
        raise PackageError("Git source mode requested, but package root is not in a Git repository")
    actual_source_mode = "git" if repository is not None else "workspace"
    if actual_source_mode == "git":
        files = _git_files(package_root, repository, ignore_rules, output_prefix)
    else:
        files = _workspace_files(package_root, ignore_rules, output_prefix)

    _validate_archive_paths(files)
    files = sorted(files, key=lambda item: item.archive_path.encode("utf-8"))
    data, total_bytes = _read_source_files(
        files, max_files, max_file_bytes, max_total_bytes
    )
    manifest, _paths = _validate_manifest(data)

    package_name = str(manifest["name"])
    display_name = str(manifest["displayName"])
    version = str(manifest["version"])
    asset_name = f"{package_name}-{version}.aseprite-extension"
    asset_path = output_directory / asset_name
    checksum_path = output_directory / f"{asset_name}.sha256"
    _write_deterministic_zip(asset_path, files, data)
    _verify_zip(asset_path, files, data)
    sha256 = hashlib.sha256(asset_path.read_bytes()).hexdigest()
    _write_checksum(checksum_path, sha256, asset_name)

    return PackageResult(
        package_name=package_name,
        display_name=display_name,
        version=version,
        asset_name=asset_name,
        asset_path=asset_path,
        sha256=sha256,
        checksum_path=checksum_path,
        source_mode=actual_source_mode,
        file_count=len(files),
        uncompressed_bytes=total_bytes,
    )


def _write_github_outputs(result: PackageResult) -> None:
    output_path = os.environ.get("GITHUB_OUTPUT")
    if not output_path:
        return
    values = {
        "asset-path": str(result.asset_path),
        "asset-name": result.asset_name,
        "package-name": result.package_name,
        "display-name": result.display_name,
        "version": result.version,
        "sha256": result.sha256,
        "checksum-path": str(result.checksum_path),
    }
    try:
        with open(output_path, "a", encoding="utf-8", newline="\n") as handle:
            for key, value in values.items():
                if "\n" in value or "\r" in value:
                    raise PackageError(f"GitHub output {key!r} contains a newline")
                handle.write(f"{key}={value}\n")
    except OSError as error:
        raise PackageError(f"could not write GitHub Actions outputs: {error}") from error


def _argument_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--package-root", default=".", type=Path)
    parser.add_argument("--output-directory", default="dist", type=Path)
    parser.add_argument(
        "--source-mode", choices=("auto", "git", "workspace"), default="auto"
    )
    parser.add_argument("--max-files", type=_positive_int, default=DEFAULT_MAX_FILES)
    parser.add_argument(
        "--max-file-bytes", type=_positive_int, default=DEFAULT_MAX_FILE_BYTES
    )
    parser.add_argument(
        "--max-total-bytes", type=_positive_int, default=DEFAULT_MAX_TOTAL_BYTES
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    arguments = _argument_parser().parse_args(argv)
    try:
        result = build_package(
            package_root=arguments.package_root,
            output_directory=arguments.output_directory,
            source_mode=arguments.source_mode,
            max_files=arguments.max_files,
            max_file_bytes=arguments.max_file_bytes,
            max_total_bytes=arguments.max_total_bytes,
        )
        _write_github_outputs(result)
    except PackageError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1

    print(
        f"Packaged {result.package_name} {result.version}: {result.asset_path}\n"
        f"SHA-256: {result.sha256}\n"
        f"Source: {result.source_mode}; files: {result.file_count}; "
        f"uncompressed bytes: {result.uncompressed_bytes}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
