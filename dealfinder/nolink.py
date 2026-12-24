"""Reading, writing and deleting in a folder that another account may write too: the public server's data folder, where
jobs of the owner's prune copies, leave a digest and read counts. Every step works on an open folder, never on a path
looked up again, and never goes through a link (tests/test_nolink.py). Standard library only (ops/public_switch.py).

    python dealfinder/nolink.py put FILE < bytes        for the shell scripts"""
import contextlib
import os
import secrets
import shutil
import stat
import sys

MAX_BYTES = 200_000_000          # one count file: the server stops adding to it here, a reader refuses a larger one


class Refused(OSError):
    pass


@contextlib.contextmanager
def folder(path):
    """An open descriptor of `path`, a plain folder and no link, for the dir_fd arguments of os and shutil. Its parent is
    trusted as given. In a parent of another account's, the folder must belong to that account or to us."""
    parent, name = os.path.split(os.path.abspath(path))
    up = os.open(parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=up)
        above = os.fstat(up).st_uid
    finally:
        os.close(up)
    try:
        if above != os.geteuid() and os.fstat(fd).st_uid not in (os.geteuid(), above):
            raise Refused(f"{path} belongs to an unexpected account")
        yield fd
    finally:
        os.close(fd)


@contextlib.contextmanager
def opened(path):
    """`path` open for reading as UTF-8 text: a regular file with one name, in a folder() of its own."""
    d, name = os.path.split(os.path.abspath(path))
    with folder(d) as fd:
        f = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)      # (a pipe would wait for ever)
        ours = (os.geteuid(), os.fstat(fd).st_uid)
    with open(f, encoding="utf-8", errors="replace") as fh:
        st = os.fstat(f)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink > 1 or st.st_uid not in ours or st.st_size > MAX_BYTES:
            raise Refused(f"{path} is not a plain file of ours under {MAX_BYTES} bytes")
        yield fh


def read(path) -> str:
    with opened(path) as fh:
        return fh.read(MAX_BYTES)


def put(path, data: bytes, mode: int = 0o644) -> None:
    """Write `path` in one step: a new file under a name nobody can know, renamed over the old one."""
    d, name = os.path.split(os.path.abspath(path))
    with folder(d) as fd:
        tmp = f".{name}.{secrets.token_hex(8)}"
        f = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode, dir_fd=fd)
        try:
            with open(f, "wb") as fh:
                fh.write(data)
            os.replace(tmp, name, src_dir_fd=fd, dst_dir_fd=fd)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp, dir_fd=fd)
            raise


def remove(name: str, fd: int) -> None:
    """Delete the folder `name` in the open folder `fd`, as far as it can be. A link is left alone, one inside goes as a link."""
    if not shutil.rmtree.avoids_symlink_attacks:
        raise Refused("this Python cannot delete a folder without following links")
    shutil.rmtree(name, ignore_errors=True, dir_fd=fd)


if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[1] != "put":
        sys.exit("usage: nolink.py put FILE < bytes")
    put(sys.argv[2], sys.stdin.buffer.read())
