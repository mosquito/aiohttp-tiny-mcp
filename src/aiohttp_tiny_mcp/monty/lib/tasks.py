"""Use from tasks import Job and await job.wait(). Save job.id and restore with Job(id=job_id).
Read initial metadata from job.meta. Use await job.cancel() to request cancellation."""

import asyncio

import _jobs  # ty: ignore[import-not-found]

pending = {}


class Job:
    def __init__(self, id, meta=None):
        if not isinstance(id, str) or not id:
            raise RuntimeError("Job unavailable.")
        self.id = id
        self.meta = {} if meta is None else meta

    async def wait(self):
        if self.id not in pending:
            pending[self.id] = asyncio.create_task(_jobs.wait(self.id))
        return await pending[self.id]

    async def cancel(self):
        return await _jobs.cancel(self.id)

    def __repr__(self):
        return f"Job(id={self.id!r})"


def unpack(pair):
    task_id, value = pair
    return value if task_id is None else Job(id=task_id, meta=value)
