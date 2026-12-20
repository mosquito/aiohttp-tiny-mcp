import re
from importlib.metadata import version

import pytest

monty = pytest.importorskip("pydantic_monty")
from aiohttp_tiny_mcp.monty.stdlib import STANDARD_MODULES  # noqa: E402

SAMPLES = {
    "annotationlib": "annotationlib.get_annotations(int)",
    "asyncio": "await asyncio.gather(asyncio.sleep(0))",
    "base64": "base64.b64encode(b'a')",
    "binascii": "binascii.hexlify(b'a')",
    "bisect": "bisect.bisect_left([1],2)",
    "collections": "collections.Counter('aba')['a']",
    "colorsys": "colorsys.rgb_to_hsv(1,0,0)",
    "copy": "copy.deepcopy([1])",
    "csv": "list(csv.reader(['x,y']))",
    "dataclasses": "dataclasses.is_dataclass(1)",
    "datetime": "datetime.date(2020,1,1).isoformat()",
    "decimal": "str(decimal.Decimal('1.5'))",
    "fnmatch": "fnmatch.fnmatch('a','*')",
    "functools": "functools.reduce(lambda a,b: a+b, [1,2])",
    "hashlib": "hashlib.sha256(b'x').hexdigest()",
    "itertools": "list(itertools.chain([1],[2]))",
    "json": "json.loads(json.dumps([1]))",
    "keyword": "keyword.iskeyword('def')",
    "math": "math.sqrt(9)",
    "os": "os.path.join('a','b')",
    "os.path": "os.path.basename('/a/b')",
    "pathlib": "pathlib.Path('a/b').name",
    "posixpath": "posixpath.dirname('/a/b')",
    "random": "random.randint(1,2)",
    "re": "re.findall('a','ab')",
    "stat": "stat.S_ISDIR(0)",
    "statistics": "statistics.median([1,3])",
    "sys": "sys.version",
    "time": "time.sleep(0)",
    "tomllib": "tomllib.loads('a = 1')",
    "typing": "typing.Any is not None",
    "unicodedata": "unicodedata.normalize('NFC','x')",
}


def test_standard_library():
    assert version("pydantic-monty").startswith("1.7.")
    assert STANDARD_MODULES.keys() == SAMPLES.keys()
    assert "correlation" not in STANDARD_MODULES["statistics"]
    with monty.Monty() as pool:
        for name, expression in SAMPLES.items():
            with pool.checkout(limits={"max_total_sleep_secs": 0.0}) as session:
                session.feed_run(f"import {name}\n{expression}")
                names = re.sub(r"\([^)]*\)", "", STANDARD_MODULES[name].split(". ")[0])
                for entry in names.split(", "):
                    attr = entry.removeprefix("await ").partition(".")[0]
                    assert session.feed_run(f"{name}.{attr} is not None")
