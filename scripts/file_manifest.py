"""Check an upload package; rebuild its manifest only from Git-tracked files.

Run ``python scripts/file_manifest.py --write`` after staging new release files.
The default is read-only. No directory walk, credentials, runtime data or network.
"""

import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts import update_local as updater  # noqa: E402
from scripts.update_local import MAX_PACKAGE_FILES, VERSION, safe_path, write_bytes  # noqa: E402

MANIFEST = "docs/FILE_MANIFEST.json"


def tracked_names(root):
    result = subprocess.run(
        ["git", "-C", str(root), "ls-files", "-z"], check=True,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    return result.stdout.decode("utf-8").rstrip("\0").split("\0")


def build_manifest(root, names):
    root = Path(root)
    paths = [name for name in names if name != MANIFEST]
    if not 1 <= len(paths) <= MAX_PACKAGE_FILES or len(paths) != len(set(paths)):
        raise ValueError("Invalid or duplicate package file list")
    # A combined release may retire files. Take the exact list from the
    # checked-in updater, never from untrusted or stale incoming JSON.
    retired = sorted(getattr(updater, "RETIRED_COMMENT_FILES", ()))
    if set(retired).intersection(paths):
        raise ValueError("Retired file is still tracked")
    retired_paths = [safe_path(root, name) for name in retired]
    if any(path.exists() for path in retired_paths):
        raise ValueError("Retired file is still in the package")
    rows = []
    # Validate every path before reading any payload, even if Git accidentally
    # tracks a private runtime file. The updater applies the same path policy.
    files = [(name, safe_path(root, name)) for name in sorted(paths)]
    for name, path in files:
        data = path.read_bytes()
        rows.append({"path": name, "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()})
    result = {"version": VERSION, "credentials_included": False, "files": rows}
    if retired:
        result["removed_files"] = retired
    return result


def check_manifest(root, *, names=None):
    root = Path(root)
    data = json.loads(safe_path(root, MANIFEST).read_bytes())
    keys = {"version", "credentials_included", "files"}
    if getattr(updater, "RETIRED_COMMENT_FILES", ()):
        keys.add("removed_files")
    if (not isinstance(data, dict) or set(data) != keys
            or data["version"] != VERSION or data["credentials_included"] is not False
            or not isinstance(data["files"], list)):
        raise ValueError("Invalid package manifest")
    for row in data["files"]:
        if (not isinstance(row, dict) or set(row) != {"path", "bytes", "sha256"}
                or not isinstance(row["path"], str) or type(row["bytes"]) is not int
                or not isinstance(row["sha256"], str) or row["path"] == MANIFEST):
            raise ValueError("Invalid package manifest row")
    recorded = [row["path"] for row in data["files"]]
    expected = build_manifest(root, names if names is not None else recorded)
    if data != expected:
        raise ValueError("Package manifest differs from file contents or tracked file list")
    return len(expected["files"])


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--write", action="store_true", help="rebuild from the Git index file list")
    args = parser.parse_args(argv)
    try:
        # Archives have no Git metadata: they can verify every recorded file,
        # while repository checks additionally detect omissions from the list.
        names = tracked_names(ROOT) if args.write or (ROOT / ".git").exists() else None
        if args.write:
            data = build_manifest(ROOT, names)
            write_bytes(safe_path(ROOT, MANIFEST),
                        (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode(), 0o600)
        count = check_manifest(ROOT, names=names)
    except (OSError, ValueError, KeyError, TypeError, subprocess.CalledProcessError):
        print("Package manifest check failed; stage intended release files and run "
              "python scripts/file_manifest.py --write", file=sys.stderr)
        return 1
    print(f"Package manifest verified: {count} files; "
          + ("complete Git-tracked file list" if names is not None else "recorded archive files"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
