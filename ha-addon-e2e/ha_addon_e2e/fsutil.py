"""Ownership of host directories a container wrote into."""

import os
import shutil
import subprocess
import warnings
from pathlib import Path

# Standalone callers have no add-on image at hand; launch() always passes the
# image it built, which is guaranteed present and carries chown.
CHOWN_IMAGE = "alpine:latest"


def chown(path, uid, gid, image=CHOWN_IMAGE):
    try:
        subprocess.run(
            ["docker", "run", "--rm", "--network", "none", "--entrypoint", "chown",
             "-v", f"{path}:/x", image, "-R", f"{uid}:{gid}", "/x"],
            capture_output=True, text=True, timeout=120, check=True,
        )
        return True
    except (subprocess.SubprocessError, OSError) as error:
        warnings.warn(f"ha-addon-e2e: could not reclaim {path} ({error}); leaving as-is")
        return False


def reclaim(path, image=CHOWN_IMAGE):
    return chown(path, os.getuid(), os.getgid(), image=image)


def remove_tree(path, image=CHOWN_IMAGE):
    path = Path(path)
    if not path.exists():
        return
    reclaim(path, image=image)
    shutil.rmtree(path, ignore_errors=True)
