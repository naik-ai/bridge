"""Reads many files at once, each in a helper process, so a file that crashes or hangs its reader costs only itself."""

from __future__ import annotations

import json
import multiprocessing
import os
from collections import deque
from collections.abc import Iterator
from concurrent.futures import FIRST_COMPLETED, Future, ProcessPoolExecutor, wait
from concurrent.futures.process import BrokenProcessPool
from pathlib import Path

from . import readers

FEW = 12  # starting helpers takes about as long as reading this many ordinary files
BIG = 48 * 2**20  # these use every core by themselves
BIG_PDF = 2**20
STALLED = 900  # seconds without any file finishing
CRASHED = "The file stopped its reader, which happens with damaged files or ones too large for this computer's memory"
HUNG = "Reading took too long and was stopped"

Job = tuple[int, str, str, str, list, str, str]  # source, blob, extension, label, recipes, grids folder, name stem
Read = tuple[str, str | None, list[tuple]]


def one(job: Job) -> Read:
    """(status, reason, grids). Each grid is written to its own file and described by a tuple."""
    _, blob, ext, label, recipes, folder, stem = job
    try:
        found = []
        for idx, g in enumerate(readers.read(Path(blob), ext, label, recipes)):
            gid = f"{stem}_{idx}"
            n, w = readers.write_grid(g, Path(folder) / f"{gid}.parquet", Path(blob))
            meta = json.dumps({**g.meta, "header": g.header})
            found.append((gid, idx, g.sheet, g.kind, None if g.parent is None else f"{stem}_{g.parent}", n, w, meta))
        return "parsed", None, found
    except readers.Unreadable as e:
        return e.status, str(e), []
    except Exception as e:  # reported against the file, never swallowed
        return "failed", f"{type(e).__name__}: {e}", []


def _helper() -> None:
    readers._one_thread()
    readers.CORES = 1


def _pool(n: int) -> ProcessPoolExecutor:
    return ProcessPoolExecutor(n, multiprocessing.get_context("spawn"), _helper)


def _stop(pool: ProcessPoolExecutor) -> None:
    for p in list((pool._processes or {}).values()):
        p.kill()
    pool.shutdown(wait=True, cancel_futures=True)


def _alone(job: Job) -> Read:
    pool = _pool(1)
    try:
        return pool.submit(one, job).result(STALLED)
    except BrokenProcessPool:
        return "failed", CRASHED, []
    except TimeoutError:
        return "failed", HUNG, []
    finally:
        _stop(pool)


def read_all(jobs: list[Job]) -> Iterator[tuple[int, Read]]:
    """Results in whatever order files finish."""
    heavy = lambda j: (size := os.path.getsize(j[1])) > BIG or (j[2] not in readers.PLAIN and size > BIG_PDF)
    light = [j for j in jobs if not heavy(j)]
    workers = min(readers.CORES, len(light))
    if workers > 1 and len(light) >= FEW and (pool := _started(workers)):
        yield from _together(pool, workers, light)
    else:
        light = []
    seen = {j[0] for j in light}
    for job in jobs:
        if job[0] not in seen:
            yield job[0], one(job)


def _started(workers: int) -> ProcessPoolExecutor | None:
    pool = _pool(workers)
    try:
        pool.submit(os.getpid).result(60)
        return pool
    except (BrokenProcessPool, TimeoutError):  # helpers cannot run here, so files are read one after another
        _stop(pool)
        return None


def _together(pool: ProcessPoolExecutor, workers: int, jobs: list[Job]) -> Iterator[tuple[int, Read]]:
    waiting, running = deque(jobs), {}
    try:
        while waiting or running:
            broken, doubt = False, []
            while waiting and len(running) < workers * 2:  # few at a time, so a crash leaves few in doubt
                try:
                    running[pool.submit(one, waiting[0])] = waiting[0]
                except BrokenProcessPool:
                    broken = True
                    break
                waiting.popleft()
            done: set[Future] = wait(running, STALLED, FIRST_COMPLETED).done
            broken |= not done
            for f in done:
                job = running.pop(f)
                try:
                    yield job[0], f.result()
                except BrokenProcessPool:
                    broken = True
                    doubt.append(job)
            if broken:  # whichever file did it is found by reading those in doubt one by one
                _stop(pool)
                for job in [*doubt, *running.values()]:
                    yield job[0], _alone(job)
                running, pool = {}, _pool(workers)
    finally:
        _stop(pool)
