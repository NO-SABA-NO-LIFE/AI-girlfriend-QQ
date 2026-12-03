"""Local operations entry point for reviewed public HD2 guide snapshots."""

from __future__ import annotations

import argparse
import os
import tempfile
from pathlib import Path

from .core.public_guides import CORPUS_FILENAME, PublicGuideCorpus, _MAX_CORPUS_BYTES

_OPERATOR_GROUP = "atri-guide-ops"


def _has_publish_role() -> bool:
    # Use the process identity assigned by the OS. Do not accept claimed IDs or
    # a publishing token from command-line arguments or the bot's web/QQ APIs.
    try:
        import grp

        gid = grp.getgrnam(_OPERATOR_GROUP).gr_gid
        return gid == os.getegid() or gid in os.getgroups()
    except (ImportError, KeyError, OSError):
        return False


def publish(source: Path, directory: Path) -> Path:
    """Validate before replacing the fixed corpus file in the operations directory."""
    if not _has_publish_role():
        raise PermissionError(f"publishing requires membership in {_OPERATOR_GROUP}")
    with source.open("rb") as fp:
        payload = fp.read(_MAX_CORPUS_BYTES + 1)
    PublicGuideCorpus.from_bytes(payload)

    target = directory / CORPUS_FILENAME
    staged = None
    try:
        with tempfile.NamedTemporaryFile(dir=directory, prefix=".guide-", delete=False) as fp:
            staged = Path(fp.name)
            fp.write(payload)
            fp.flush()
            os.fchmod(fp.fileno(), 0o644)
            os.fsync(fp.fileno())
        directory_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            staged.replace(target)
            try:
                os.fsync(directory_fd)
            except OSError as exc:
                raise OSError(
                    exc.errno, "public guide replaced but directory durability unconfirmed", target,
                ) from exc
        finally:
            os.close(directory_fd)
    finally:
        if staged is not None:
            staged.unlink(missing_ok=True)
    return target


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="Reviewed public corpus JSON")
    parser.add_argument("--directory", required=True, type=Path, help="Operations publication directory")
    args = parser.parse_args()
    try:
        print(publish(args.source, args.directory))
    except (OSError, ValueError, RecursionError) as exc:
        parser.exit(1, f"Public guide publication failed: {exc}\n")


if __name__ == "__main__":
    main()
