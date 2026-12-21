"""Tests of tasks.py. A fake `_jobs` module gives the results of the jobs."""

import asyncio

import pytest

pytestmark = pytest.mark.asyncio(loop_scope="module")

WAITS = []
CANCELS = []


async def wait(task_id):
    WAITS.append(task_id)
    await asyncio.sleep(0)
    if task_id == "failed":
        raise RuntimeError("The job failed.")
    return {"job": task_id}


async def cancel(task_id):
    CANCELS.append(task_id)
    return "cancelled"


@pytest.fixture(scope="module")
def host_modules():
    return {"_jobs": {"wait": wait, "cancel": cancel}}


@pytest.fixture(autouse=True)
def clear():
    WAITS.clear()
    CANCELS.clear()


async def test_wait(monty):
    assert await monty("from tasks import Job\nawait Job(id='j1').wait()") == {"job": "j1"}
    assert WAITS == ["j1"]


async def test_one_host_wait_for_each_id(monty):
    async def program():
        import asyncio

        from tasks import Job

        job = Job(id="j1")
        first = await job.wait()
        again = await job.wait()
        other = await Job(id="j1").wait()
        both = await asyncio.gather(Job(id="j2").wait(), Job(id="j2").wait())
        return [first, again, other, list(both)]

    assert await monty(program) == [
        {"job": "j1"},
        {"job": "j1"},
        {"job": "j1"},
        [{"job": "j2"}, {"job": "j2"}],
    ]
    assert WAITS == ["j1", "j2"]


async def test_cancel(monty):
    assert await monty("from tasks import Job\nawait Job(id='j1').cancel()") == "cancelled"
    assert CANCELS == ["j1"]
    assert WAITS == []


async def test_failed_job(monty):
    async def program():
        from tasks import Job

        job = Job(id="failed")
        errors = []
        for _ in range(2):
            try:
                await job.wait()
            except RuntimeError as exc:
                errors.append(str(exc))
        return errors

    assert await monty(program) == ["The job failed.", "The job failed."]
    assert WAITS == ["failed"]


@pytest.mark.parametrize("value", ["''", "1", "None"])
async def test_invalid_id(monty, value):
    with pytest.raises(AssertionError, match="^RuntimeError: Job unavailable.$"):
        await monty(f"from tasks import Job\nJob(id={value})")


async def test_unpack(monty):
    program = "from tasks import unpack\n[unpack([None, 5]), repr(unpack(['j1', None]))]"
    assert await monty(program) == [5, "Job(id='j1')"]


async def test_job_in_output(monty):
    assert await monty("from tasks import Job\n[Job(id='j1')]") == ["Job(id='j1')"]
