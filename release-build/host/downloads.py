"""Pinned downloads, kept in the cache by sha256."""

import hashlib
import http.client
import os
import tempfile
import time
import urllib.request

from .common import Error, file_sha256, log

# For one file. The largest pinned one has about 150 MB.
MAX_BYTES = 1 << 30
MAX_SECONDS = 3600


def fetch(cache, url, sha256):
    """Return the path of the file at url, downloading it if it is not cached.

    The file is checked against sha256 every time it is returned, so a cached
    file that changed is caught before it is used.
    """
    directory = os.path.join(cache, "downloads")
    path = os.path.join(directory, sha256)
    if not os.path.exists(path):
        os.makedirs(directory, exist_ok=True)
        log(f"downloading {url}")
        digest = hashlib.sha256()
        size = 0
        deadline = time.monotonic() + MAX_SECONDS
        fd, partial = tempfile.mkstemp(dir=directory, prefix=f"{sha256}.", suffix=".part")
        try:
            request = urllib.request.Request(url, headers={"User-Agent": "release-build"})
            with os.fdopen(fd, "wb") as out, urllib.request.urlopen(request, timeout=60) as response:
                # read1 returns what has arrived, so a slow server cannot delay the checks.
                while chunk := response.read1(1 << 20):
                    size += len(chunk)
                    if size > MAX_BYTES:
                        raise Error(f"{url} is larger than {MAX_BYTES} bytes")
                    if time.monotonic() > deadline:
                        raise Error(f"{url} took longer than {MAX_SECONDS} seconds")
                    digest.update(chunk)
                    out.write(chunk)
            if digest.hexdigest() != sha256:
                raise Error(f"{url} has sha256 {digest.hexdigest()}, expected {sha256}")
            os.chmod(partial, 0o444)
            os.rename(partial, path)
        except (OSError, http.client.HTTPException) as e:
            raise Error(f"cannot download {url}: {e}") from e
        finally:
            if os.path.exists(partial):
                os.unlink(partial)
    actual = file_sha256(path)
    if actual != sha256:
        raise Error(f"cached {path} has sha256 {actual}, expected {sha256}; delete it to download it again")
    return path
