"""One bot per user account on this computer: two would store and post everything twice."""
import pathlib

try:
    import fcntl
except ImportError:         # Windows, for development
    fcntl = None
    import msvcrt

# Outside the program's own folder, because every release has a folder of its own.
LOCK = pathlib.Path.home() / ".crownle.lock"


def take(path=LOCK):
    """The lock, to be kept until the end, or None if another bot has it.

    The operating system holds it for the open file, so it is released however the process
    ends. What is in the file, and that it exists, means nothing.
    """
    file = open(path, "a+")
    try:
        if fcntl:
            fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        else:
            file.seek(0)
            msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
    except (BlockingIOError, PermissionError):
        file.close()
        return None
    return file
