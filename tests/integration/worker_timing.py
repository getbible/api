"""Disposable Gunicorn timing observer. Installed only in the private load job."""

import gc
import logging
import os
import re
import time


def install(directory):
    # Workers inherit one append-only tmpfs descriptor per service. No messages,
    # arguments, domain names or credentials are copied into the timing stream.
    fd = os.open(directory + "/timings", os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    original = logging.Logger.handle
    begin = 0

    def collected(phase, info):
        nonlocal begin
        if phase == "start":
            begin = time.time_ns()
        else:
            end = time.time_ns()
            if end - begin >= 1_000_000:
                os.write(fd, f"{os.getpid()} gc{info['generation']} {begin} {end}\n".encode())

    def timed(logger, record):
        if getattr(record, "event", None) != "request":
            return original(logger, record)
        start = time.time_ns()
        result = original(logger, record)
        end = time.time_ns()
        identity = getattr(record, "request_id", "")
        if re.fullmatch("[0-9a-f]{32}", identity):
            os.write(fd, f"{os.getpid()} {identity} {start} {end}\n".encode())
        return result

    gc.callbacks.append(collected)
    logging.Logger.handle = timed


if __name__ == "sitecustomize" and os.environ.get("GB_CI_DISPOSABLE_HOST") == "1":
    install(os.environ["RUNTIME_DIRECTORY"])
