import argparse
import hashlib
import json
import os
import subprocess
import tempfile
from pathlib import Path, PurePosixPath


PUBLIC_DIR = Path("public")
MANIFEST = ".deployment-manifest.json"
PENDING = ".deployment-pending.json"

FTP_HOST = os.environ["FTP_HOST"]
FTP_USER = os.environ["FTP_USER"]


def quote(value):
    """Quote a string for lftp."""
    value = str(value)
    return "'" + value.replace("'", "'\\''") + "'"


def run_lftp(commands, capture=False):
    """Execute commands using verified, encrypted FTPS."""

    configuration = [
        "set cmd:fail-exit yes",
        "set net:timeout 30",
        "set net:max-retries 3",
        "set ssl:ca-file /etc/ssl/certs/ca-certificates.crt",
        "set ssl:verify-certificate yes",
        "set ssl:check-hostname yes",
        "set ftp:ssl-allow yes",
        "set ftp:ssl-force yes",
        "set ftp:ssl-protect-data yes",
        "set ftp:passive-mode yes",
        f"open --env-password -u {quote(FTP_USER)} {quote(FTP_HOST)}",
    ]

    script = "\n".join(configuration + commands + ["bye", ""])

    return subprocess.run(
        ["lftp"],
        input=script,
        text=True,
        check=True,
        capture_output=capture,
    )


def sha256(path):
    """Calculate a file's SHA-256 checksum."""

    digest = hashlib.sha256()

    with path.open("rb") as file:
        for chunk in iter(lambda: file.read(1024 * 1024), b""):
            digest.update(chunk)

    return digest.hexdigest()


def build_manifest():
    """Generate checksums for the complete Hugo output."""

    return {
        path.relative_to(PUBLIC_DIR).as_posix(): sha256(path)
        for path in sorted(PUBLIC_DIR.rglob("*"))
        if path.is_file()
    }


def validate_manifest(manifest):
    """Reject malformed manifests and unsafe remote paths."""

    if not isinstance(manifest, dict):
        raise ValueError("Invalid deployment manifest")

    for name, checksum in manifest.items():
        path = PurePosixPath(name)

        if (
            path.is_absolute()
            or ".." in path.parts
            or not path.parts
            or path.as_posix() != name
            or "\\" in name
            or any(ord(c) < 32 for c in name)
            or name in {MANIFEST, PENDING}
        ):
            raise ValueError(f"Unsafe manifest path: {name!r}")

        if (
            not isinstance(checksum, str)
            or len(checksum) != 64
            or any(c not in "0123456789abcdef" for c in checksum)
        ):
            raise ValueError(f"Invalid checksum: {name!r}")

    return manifest


def upload_manifest(manifest, local_path, remote_name):
    """Upload a manifest and rename it into place."""

    local_path.write_text(
        json.dumps(manifest, indent=2, sort_keys=True),
        encoding="utf-8",
    )

    temporary_name = remote_name + ".tmp"

    run_lftp([
        f"put {quote(local_path)} -o {quote(temporary_name)}",
        f"mv {quote(temporary_name)} {quote(remote_name)}",
    ])


def deploy(force=False):

    if not PUBLIC_DIR.is_dir():
        raise RuntimeError("Hugo output directory does not exist")

    current = validate_manifest(build_manifest())

    if not current or "index.html" not in current:
        raise RuntimeError("Hugo output appears incomplete")

    with tempfile.TemporaryDirectory() as directory:

        workdir = Path(directory)

        # Discover existing deployment state.
        result = run_lftp(["cls -a -1"], capture=True)
        remote_files = set(result.stdout.splitlines())

        previous = {}
        pending = {}

        for remote_name, target in [
            (MANIFEST, previous),
            (PENDING, pending),
        ]:
            if remote_name in remote_files:
                local_path = workdir / remote_name

                run_lftp([
                    f"get {quote(remote_name)} -o {quote(local_path)}"
                ])

                target.update(
                    validate_manifest(
                        json.loads(local_path.read_text(encoding="utf-8"))
                    )
                )

        # Recover conservatively from an interrupted deployment.
        recovery = PENDING in remote_files

        full = force or recovery or MANIFEST not in remote_files

        managed = {**previous, **pending}

        changed = sorted(
            name for name, checksum in current.items()
            if full or previous.get(name) != checksum
        )

        obsolete = sorted(set(managed) - set(current))

        unchanged = len(current) - len(changed)

        transfer_size = sum(
            (PUBLIC_DIR / name).stat().st_size
            for name in changed
        )

        print(f"Total files:     {len(current)}", flush=True)
        print(f"Unchanged files: {unchanged}", flush=True)
        print(f"Files to upload: {len(changed)}", flush=True)
        print(f"Files to delete: {len(obsolete)}", flush=True)
        print(f"Upload size:     {transfer_size / 1024**2:.2f} MB",
              flush=True)
        print(f"Full deployment: {full}", flush=True)
        print(f"Recovery mode:   {recovery}", flush=True)

        if not changed and not obsolete and not recovery:
            print("Website is already up to date.")
            return

        # Record intended changes before modifying the website.
        upload_manifest(
            {**managed, **current},
            workdir / "pending.json",
            PENDING,
        )

        # Create a staging tree containing only changed files.
        staging = workdir / "upload"
        staging.mkdir()

        for name in changed:
            destination = staging / name
            destination.parent.mkdir(parents=True, exist_ok=True)

            os.link(PUBLIC_DIR / name, destination)

        # Upload only files in the staging tree.
        if changed:
            run_lftp([
                f"mirror -R --transfer-all --parallel=5 "
                f"--verbose=2 {quote(str(staging) + '/')} ./"
            ])

        # Delete only obsolete files from previous deployments.
        if obsolete:
            run_lftp([
                f"rm -f {quote(name)}"
                for name in obsolete
            ])

        # Commit deployment state only after successful transfers.
        upload_manifest(
            current,
            workdir / "manifest.json",
            MANIFEST,
        )

        run_lftp([f"rm {quote(PENDING)}"])

        print("Deployment completed successfully.", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--full",
        action="store_true",
        help="Force upload of every website file",
    )

    args = parser.parse_args()
    deploy(force=args.full)