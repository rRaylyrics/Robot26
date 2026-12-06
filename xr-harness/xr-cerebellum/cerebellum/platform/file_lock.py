"""Exclusive sidecar-file locking shared by the laptop platform stores."""
import os


if os.name == "nt":
    import errno
    import msvcrt
    import time

    LOCK_EX = 2
    LOCK_NB = 4
    LOCK_UN = 8

    def flock(handle, operation):
        fd = handle if isinstance(handle, int) else handle.fileno()
        offset = os.lseek(fd, 0, os.SEEK_CUR)
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            if operation == LOCK_UN:
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                return
            while True:
                try:
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    return
                except OSError as error:
                    if error.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                        raise
                    if operation & LOCK_NB:
                        raise BlockingIOError(errno.EAGAIN, "File lock is held") from error
                    time.sleep(0.05)
        finally:
            os.lseek(fd, offset, os.SEEK_SET)
else:
    from fcntl import LOCK_EX, LOCK_NB, LOCK_UN, flock
