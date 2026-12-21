"""Selected operations from the partial standard library in Monty 1.7."""

STANDARD_MODULES = {
    "annotationlib": "get_annotations(obj)",
    "asyncio": "await gather(*awaitables), await sleep(0). Positive delays are disabled.",
    "base64": "b64encode(data), b64decode(data)",
    "binascii": "hexlify(data), unhexlify(data)",
    "bisect": "bisect_left(items, value), bisect_right(items, value)",
    "collections": "Counter(items), defaultdict(factory), deque(items)",
    "colorsys": "rgb_to_hsv(r, g, b), hsv_to_rgb(h, s, v)",
    "copy": "copy(obj), deepcopy(obj)",
    "csv": "reader(lines), DictReader(lines)",
    "dataclasses": "dataclass, is_dataclass(obj)",
    "datetime": "date(year, month, day), timedelta(days=0)",
    "decimal": "Decimal(text)",
    "fnmatch": "fnmatch(name, pattern), filter(names, pattern)",
    "functools": "reduce(function, items), partial(function, *args)",
    "hashlib": "sha256(data).hexdigest()",
    "itertools": "chain(*iterables), islice(items, stop), groupby(items, key)",
    "json": "loads(text), dumps(value)",
    "keyword": "iskeyword(name)",
    "math": "sqrt(x), ceil(x), floor(x), log(x), isfinite(x), pi",
    "os": "path.join(*parts). No environment, file or process access.",
    "os.path": "basename(path), dirname(path), join(*parts)",
    "pathlib": "Path(path).name, Path(path).suffix. File access depends on the server.",
    "posixpath": "dirname(path), basename(path), join(*parts)",
    "random": "randint(low, high), choice(items)",
    "re": "findall(pattern, text), search(pattern, text), sub(pattern, replacement, text)",
    "stat": "S_ISDIR(mode), S_ISREG(mode)",
    "statistics": (
        "mean(data), fmean(data), median(data), median_low(data), median_high(data), "
        "mode(data), multimode(data), pstdev(data), pvariance(data), stdev(data), "
        "variance(data), quantiles(data, n=4)"
    ),
    "sys": "version, builtin_module_names. These describe the interpreter only.",
    "time": "sleep(0). Positive delays are disabled.",
    "tomllib": "loads(text)",
    "typing": "Any, Optional, Union",
    "unicodedata": "normalize(form, text), category(character)",
}
