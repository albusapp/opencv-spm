#!/usr/bin/env python3
"""Writes the vcpkg.json that declares the content of opencv2.xcframework, for dependency scanners."""

import argparse
import json
import re
import sys
from pathlib import Path

BUILTIN_BASELINE = "9eec002df1cd109f8f104cd966a763daf9751489"
COMMENT = (
    "Describes the content of opencv2.xcframework from opencv-spm, so that dependency scanners can match its CVEs. "
    "vcpkg isn't used to build anything."
)


class GenerationError(Exception):
    pass


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--opencv", type=Path, required=True, help="OpenCV source directory")
    parser.add_argument("--build", type=Path, required=True, help="Output directory of build_xcframework.py")
    parser.add_argument("--output", type=Path, required=True, help="vcpkg.json to write")
    args = parser.parse_args()

    try:
        manifest = generate_manifest(args.build, args.opencv)
    except (GenerationError, OSError) as error:
        sys.exit(f"error: {error}")
    args.output.write_text(manifest)


def generate_manifest(build_dir, opencv_dir):
    """Returns the vcpkg.json of the builds of the xcframework, after checking that they all embed the same libraries."""
    summaries = sorted(build_dir.glob("**/modules/core/version_string.inc"))
    if not summaries:
        raise GenerationError(f"no modules/core/version_string.inc under {build_dir}")
    builds = {}
    for path in summaries:
        lines = parse_version_string(path)
        builds[path] = (opencv_version(lines), embedded_dependencies(lines, opencv_dir))
    if len(set(builds.values())) != 1:
        details = "\n".join(
            f"  {path}: opencv4 {opencv} " + " ".join(f"{port.name} {version}" for port, version in dependencies)
            for path, (opencv, dependencies) in builds.items()
        )
        raise GenerationError(f"the builds don't embed the same libraries:\n{details}")
    return render_manifest(*builds[summaries[0]])


def parse_version_string(path):
    """Returns the lines of a `version_string.inc`, which holds one C string literal per line."""
    lines = []
    for literal in path.read_text().splitlines():
        match = re.fullmatch(r'\s*"(.*)\\n"\s*', literal)
        if match:
            lines.append(match.group(1).replace('\\"', '"').replace("\\\\", "\\"))
    return lines


def field(lines, name):
    """Returns the value of the line `name: value` of the summary."""
    for line in lines:
        match = re.fullmatch(rf"\s*{re.escape(name)}:\s*(.*?)\s*", line)
        if match:
            return match.group(1)
    raise GenerationError(f"no '{name}:' line in the build summary")


def opencv_version(lines):
    for line in lines:
        match = re.match(r"General configuration for OpenCV (\S+)", line)
        if match:
            return match.group(1)
    raise GenerationError("no 'General configuration for OpenCV' line in the build summary")


def built_version(lines, name):
    """Returns the version of a library of the summary that OpenCV builds from its 3rdparty directory."""
    value = field(lines, name)
    match = re.fullmatch(r"build(?:-\S+)? \(ver (\S+)\)", value)
    if not match:
        raise GenerationError(f"'{name}: {value}' isn't a library built by OpenCV")
    return match.group(1)


def libjpeg_turbo_version(lines, _):
    # The summary appends the libjpeg API level to the libjpeg-turbo version (3.1.0-70), so drop it to keep the
    # libjpeg-turbo version.
    return re.sub(r"-\d+$", "", built_version(lines, "JPEG"))


def libwebp_version(_, opencv_dir):
    # The summary only gives the ABI versions of libwebp, so read the libwebp version from its decoder header.
    header = (opencv_dir / "3rdparty/libwebp/src/dec/vp8i_dec.h").read_text()
    parts = [re.search(rf"#define DEC_{part}_VERSION (\d+)", header) for part in ("MAJ", "MIN", "REV")]
    if not all(parts):
        raise GenerationError("no DEC_MAJ/MIN/REV_VERSION in 3rdparty/libwebp/src/dec/vp8i_dec.h")
    return ".".join(part.group(1) for part in parts)


def ade_version(_, opencv_dir):
    script = (opencv_dir / "modules/gapi/cmake/DownloadADE.cmake").read_text()
    match = re.search(r'set\(ade_subdir "ade-([^"]+)"\)', script)
    if not match:
        raise GenerationError("no ade_subdir in modules/gapi/cmake/DownloadADE.cmake")
    return match.group(1)


class Port:
    """A vcpkg port, with the function that reads its version from the build summary and the OpenCV sources."""

    def __init__(self, name, read_version, has_semantic_version=True):
        self.name = name
        self.read_version = read_version
        # vcpkg only compares the versions of the ports that have a `version`, `version-semver` or `version-date`, so
        # a port with a `version-string` can't have a `version>=` constraint.
        self.has_semantic_version = has_semantic_version


OPENCV = Port("opencv4", None)

# The 3rdparty dependencies of the build summary, in the order of the vcpkg.json.
PORTS = {
    "libjpeg-turbo": Port("libjpeg-turbo", libjpeg_turbo_version),
    "libpng": Port("libpng", lambda lines, _: built_version(lines, "PNG")),
    "zlib": Port("zlib", lambda lines, _: built_version(lines, "ZLib")),
    "libwebp": Port("libwebp", libwebp_version),
    "ade": Port("ade", ade_version, has_semantic_version=False),
}


def embedded_dependencies(lines, opencv_dir):
    """Returns the vcpkg port and version of each library that OpenCV embeds in the xcframework."""
    embedded = field(lines, "3rdparty dependencies").split()
    unknown = [name for name in embedded if name not in PORTS]
    if unknown:
        raise GenerationError(
            f"unknown 3rdparty dependencies {', '.join(unknown)}: add them to PORTS in {Path(__file__).name}"
        )
    return tuple((port, port.read_version(lines, opencv_dir)) for name, port in PORTS.items() if name in embedded)


def render_manifest(opencv, dependencies):
    """Returns the vcpkg.json, with one dependency per line so that its diffs stay readable."""
    entries = ((OPENCV, opencv),) + dependencies
    constraints = [
        {"name": port.name, "version>=": version} if port.has_semantic_version else {"name": port.name}
        for port, version in entries
    ]
    overrides = [{"name": port.name, "version": version} for port, version in entries]

    def block(items):
        return ",\n".join(
            "    { " + ", ".join(f"{json.dumps(key)}: {json.dumps(value)}" for key, value in item.items()) + " }"
            for item in items
        )

    return (
        "{\n"
        f'  "$comment": {json.dumps(COMMENT)},\n'
        '  "name": "albusair-opencv-spm",\n'
        f'  "version": {json.dumps(opencv)},\n'
        f'  "builtin-baseline": "{BUILTIN_BASELINE}",\n'
        '  "dependencies": [\n'
        f"{block(constraints)}\n"
        "  ],\n"
        '  "overrides": [\n'
        f"{block(overrides)}\n"
        "  ]\n"
        "}\n"
    )


if __name__ == "__main__":
    main()
