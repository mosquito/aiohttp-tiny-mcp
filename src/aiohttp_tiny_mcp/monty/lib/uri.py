"""An immutable URL with an interface close to yarl.URL. Use from uri import URL.
URL(text) parses an absolute URL, URL.build(scheme=..., host=...) makes one, str(url) writes it.
Read scheme, user, password, host, port, path, query, fragment, name, parts and raw_path.
Change with url / name, url % params, with_path, with_query, update_query and other with_ methods.
"""

import re
from dataclasses import dataclass

EXP = re.compile(
    r"^(?P<scheme>[A-Za-z][A-Za-z0-9+.-]*)://"
    r"((?P<login>[^/?#]*)@)?"
    r"(?P<host>\[[^/?#@\[\]\s]+\]|[^/:?#@\[\]\s]*)"
    r"(:(?P<port>\d*))?"
    r"(?P<path>/[^?#]*)?"
    r"(\?(?P<query>[^#]*))?"
    r"(#(?P<fragment>.*))?$"
)
SAFE = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_.-~"
HEX = "0123456789abcdefABCDEF"
# Characters that each part of a URL can hold without percent-encoding.
LOGIN = "!$&'()*+,;="
PATH = "!$&'()*+,;=:@/"
QUERY = "!$'()*,;:@/?"
FRAGMENT = "!$&'()*+,;=:@/?"
MISSING = ["missing"]


def quote(text, safe="/"):
    """Replace each character outside `safe` and the unreserved set with %XX."""
    out = []
    for char in text:
        if char in SAFE or char in safe:
            out.append(char)
        else:
            out.append("".join(f"%{byte:02X}" for byte in char.encode()))
    return "".join(out)


def decode(run):
    """Decode bytes as UTF-8. A byte that is not part of a character becomes %XX text."""
    try:
        return run.decode()
    except ValueError:
        pass
    out = []
    index = 0
    while index < len(run):
        for size in (1, 2, 3, 4, 0):
            try:
                out.append(run[index : index + size].decode() if size else f"%{run[index]:02X}")
            except ValueError:
                continue
            break
        index += size or 1
    return "".join(out)


def unquote(text):
    """Replace each %XX with its character. Bytes that are not UTF-8 stay as %XX text."""
    head, *parts = text.split("%")
    out = [head]
    run = b""
    for part in [*parts, None]:
        rest = None
        if part is not None and len(part) > 1 and part[0] in HEX and part[1] in HEX:
            run += bytes.fromhex(part[:2])
            if not part[2:]:
                continue
            rest = part[2:]
        elif part is not None:
            rest = "%" + part
        if run:
            out.append(decode(run))
            run = b""
        if rest is not None:
            out.append(rest)
    return "".join(out)


def requote(text, safe, keep=""):
    """Write `text`, which can hold %XX, in one standard form.

    A %XX of a character in `safe` or in the unreserved set becomes that
    character, but not if the character is in `keep`. Each other %XX stays, in
    upper case. Each other character outside `safe` becomes %XX.
    """
    out = []
    index = 0
    while index < len(text):
        char = text[index]
        pair = text[index + 1 : index + 3]
        index += 1
        if char == "%" and len(pair) == 2 and pair[0] in HEX and pair[1] in HEX:
            index += 2
            code = int(pair, 16)
            plain = code < 128 and chr(code) not in keep
            if plain and (chr(code) in SAFE or chr(code) in safe):
                out.append(chr(code))
            else:
                out.append("%" + pair.upper())
        elif char in SAFE or char in safe:
            out.append(char)
        else:
            out.append(quote(char, ""))
    return "".join(out)


def compose(scheme, user, password, host, port, path, query, fragment):
    """Write a URL from parts that are percent-encoded."""
    text = scheme + "://"
    if user or password:
        text += (user or "") + (":" + password if password else "") + "@"
    host = host or ""
    text += "[" + host.replace("%", "%25") + "]" if ":" in host else host
    if port is not None:
        text += f":{port}"
    if path and not path.startswith("/"):
        text += "/"
    text += path
    if query:
        text += "?" + query
    if fragment:
        text += "#" + fragment
    return text


def pairs_of(query):
    """Return the (name, value) pairs of a mapping, of a Query or of a list of pairs."""
    if query is None:
        return []
    if isinstance(query, Query):
        return list(query.pairs)
    items = query.items() if isinstance(query, dict) else query
    pairs = []
    for name, value in items:
        values = value if isinstance(value, (list, tuple)) else [value]
        for item in values:
            pairs.append((str(name), None if item is None else str(item)))
    return pairs


def query_text(pairs):
    """Write (name, value) pairs as a percent-encoded query string."""
    out = []
    for name, value in pairs:
        name = quote(name, QUERY)
        out.append(name if value is None else name + "=" + quote(value, QUERY))
    return "&".join(out)


@dataclass(frozen=True)
class Query:
    """The query of a URL: (name, value) pairs in order. A name can occur many times."""

    pairs: tuple = ()

    def __getitem__(self, name):
        for key, value in self.pairs:
            if key == name:
                return value
        raise KeyError(name)

    def __contains__(self, name):
        return any(key == name for key, _ in self.pairs)

    def __iter__(self):
        return iter(self.keys())

    def get(self, name, default=None):
        """Return the first value of `name`, or `default`."""
        return self[name] if name in self else default

    def getall(self, name, default=MISSING):
        """Return all values of `name`. Without `default`, a name that is absent raises KeyError."""
        values = [value for key, value in self.pairs if key == name]
        if values or default is MISSING:
            return values if values else self[name]
        return default

    def keys(self):
        """Return each name one time, in the order of its first pair."""
        names = []
        for key, _ in self.pairs:
            if key not in names:
                names.append(key)
        return names

    def values(self):
        return [value for _, value in self.pairs]

    def items(self):
        return list(self.pairs)


@dataclass(frozen=True)
class URL:
    """One absolute URL. The interface is close to yarl.URL.

    `user`, `password`, `path`, `query` and `fragment` are decoded. The fields
    with the `raw_` prefix are percent-encoded. `host` has no brackets.
    """

    scheme: str = ""
    user: str | None = None
    password: str | None = None
    host: str | None = None
    port: int | None = None
    path: str = ""
    query: Query = Query()
    fragment: str = ""
    name: str = ""
    parts: tuple = ()
    suffix: str = ""
    query_string: str = ""
    path_qs: str = ""
    raw_user: str | None = None
    raw_password: str | None = None
    raw_path: str = ""
    raw_query_string: str = ""
    raw_path_qs: str = ""
    raw_fragment: str = ""

    def __init__(self, text):
        if not isinstance(text, str):
            raise TypeError("Constructor parameter should be str")
        match = EXP.match(text)
        if match is None or any(ord(char) < 32 or ord(char) == 127 for char in text):
            raise ValueError(f"Invalid URL: {text!r}")
        part = match.groupdict()
        user, _, password = (part["login"] or "").partition(":")
        user = requote(user, LOGIN) or None
        password = requote(password, LOGIN) or None
        host = part["host"].lower()
        if host.startswith("["):
            host = host[1:-1].replace("%25", "%")
        port = int(part["port"]) if part["port"] else None
        if port is not None and port > 65535:
            raise ValueError(f"Invalid URL: {text!r}")
        if not host and (user or password or part["port"] is not None):
            raise ValueError(f"Invalid URL: {text!r}")
        path = requote(part["path"] or "", PATH, "/")
        raw_pairs = []
        for item in (part["query"] or "").split("&"):
            if item:
                name, found, value = item.replace("+", "%20").partition("=")
                raw_pairs.append((requote(name, QUERY), requote(value, QUERY) if found else None))
        query = "&".join(name if value is None else name + "=" + value for name, value in raw_pairs)
        pairs = tuple(
            (unquote(name), None if value is None else unquote(value)) for name, value in raw_pairs
        )
        fragment = requote(part["fragment"] or "", FRAGMENT)
        segments = [unquote(segment) for segment in path.split("/")[1:]]
        name = segments[-1] if segments else ""
        dot = name.rfind(".")
        # The decoded query string keeps the characters that divide it percent-encoded.
        decoded = query
        for char in "&=+;":
            decoded = decoded.replace(quote(char, ""), "%25" + quote(char, "")[1:])
        decoded = unquote(decoded)
        fields = {
            "scheme": part["scheme"].lower(),
            "user": unquote(user) if user else None,
            "password": unquote(password) if password else None,
            "host": host or None,
            "port": port,
            "path": unquote(path),
            "query": Query(pairs),
            "fragment": unquote(fragment),
            "name": name,
            "parts": ("/", *segments) if path else (),
            "suffix": name[dot:] if 0 < dot < len(name) - 1 else "",
            "query_string": decoded,
            "path_qs": unquote(path) + ("?" + decoded if decoded else ""),
            "raw_user": user,
            "raw_password": password,
            "raw_path": path,
            "raw_query_string": query,
            "raw_path_qs": path + ("?" + query if query else ""),
            "raw_fragment": fragment,
        }
        for key, value in fields.items():
            object.__setattr__(self, key, value)

    def __str__(self):
        return compose(
            self.scheme,
            self.raw_user,
            self.raw_password,
            self.host,
            self.port,
            self.raw_path,
            self.raw_query_string,
            self.raw_fragment,
        )

    def __repr__(self):
        return f"URL({str(self)!r})"

    def __truediv__(self, name):
        return self.joinpath(name)

    def __mod__(self, query):
        return self.update_query(query)

    def change(self, **changes):
        """Return a copy with new percent-encoded parts. Use the `with_` methods instead."""
        parts = {
            "scheme": self.scheme,
            "user": self.raw_user,
            "password": self.raw_password,
            "host": self.host,
            "port": self.port,
            "path": self.raw_path,
            "query": self.raw_query_string,
            "fragment": self.raw_fragment,
        }
        return URL(compose(**{**parts, **changes}))

    def with_scheme(self, scheme):
        return self.change(scheme=scheme)

    def with_user(self, user):
        """Return a copy with a new user. None removes the user and the password."""
        if user is None:
            return self.change(user=None, password=None)
        return self.change(user=quote(user, LOGIN))

    def with_password(self, password):
        return self.change(password=None if password is None else quote(password, LOGIN))

    def with_host(self, host):
        return self.change(host=host)

    def with_port(self, port):
        if port is not None and (not isinstance(port, int) or isinstance(port, bool)):
            raise TypeError(f"port should be int or None, got {type(port)}")
        return self.change(port=port)

    def with_path(self, path, *, encoded=False, keep_query=False, keep_fragment=False):
        """Return a copy with a new path. The query and the fragment go, unless kept."""
        return self.change(
            path=path if encoded else quote(path, PATH),
            query=self.raw_query_string if keep_query else "",
            fragment=self.raw_fragment if keep_fragment else "",
        )

    def with_query(self, query=None, **params):
        """Return a copy with a new query: a mapping, a list of pairs, a string or None."""
        if isinstance(query, str):
            return self.change(query=query)
        return self.change(query=query_text(pairs_of(query) + pairs_of(params)))

    def update_query(self, query=None, **params):
        """Return a copy where the given names have new values. None removes the query."""
        if query is None and not params:
            return self.change(query="")
        new = pairs_of(URL("x://x").with_query(query, **params).query)
        names = []
        pairs = []
        for name, value in self.query.pairs:
            if name not in [key for key, _ in new]:
                pairs.append((name, value))
            elif name not in names:
                names.append(name)
                pairs += [pair for pair in new if pair[0] == name]
        pairs += [pair for pair in new if pair[0] not in names]
        return self.change(query=query_text(pairs))

    def extend_query(self, query=None, **params):
        """Return a copy with the given pairs after the pairs of this URL."""
        new = pairs_of(URL("x://x").with_query(query, **params).query)
        return self.change(query=query_text(list(self.query.pairs) + new))

    def without_query_params(self, *names):
        return self.change(
            query=query_text([pair for pair in self.query.pairs if pair[0] not in names])
        )

    def with_fragment(self, fragment):
        return self.change(fragment=quote(fragment or "", FRAGMENT))

    def with_name(self, name, *, keep_query=False, keep_fragment=False):
        """Return a copy with a new last part of the path."""
        if "/" in name:
            raise ValueError("Slash in name is not allowed")
        path = self.raw_path.rpartition("/")[0] + "/" + quote(name, PATH)
        return self.with_path(
            path, encoded=True, keep_query=keep_query, keep_fragment=keep_fragment
        )

    def with_suffix(self, suffix, *, keep_query=False, keep_fragment=False):
        """Return a copy where the last part of the path has a new suffix, such as ".txt"."""
        if suffix and (not suffix.startswith(".") or suffix == "." or "/" in suffix):
            raise ValueError(f"Invalid suffix {suffix!r}")
        if not self.name:
            raise ValueError(f"{self!r} has an empty name")
        name = self.name[: len(self.name) - len(self.suffix)] + suffix
        return self.with_name(name, keep_query=keep_query, keep_fragment=keep_fragment)

    def joinpath(self, *names, encoded=False):
        """Return a copy with more parts at the end of the path, without query and fragment."""
        path = self.raw_path
        for name in names:
            if name.startswith("/"):
                raise ValueError("Appending path starting from slash is forbidden")
            path += ("" if path.endswith("/") else "/") + (name if encoded else quote(name, PATH))
        return self.with_path(path, encoded=True)

    def origin(self):
        """Return a copy with the scheme, the host and the port only."""
        return URL(compose(self.scheme, None, None, self.host, self.port, "", "", ""))

    def is_absolute(self):
        return True

    def human_repr(self):
        """Return the URL as text without percent-encoding."""
        return compose(
            self.scheme,
            self.user,
            self.password,
            self.host,
            self.port,
            self.path,
            self.query_string,
            self.fragment,
        )


def build(
    *,
    scheme,
    user=None,
    password=None,
    host="",
    port=None,
    path="",
    query=None,
    query_string="",
    fragment="",
    encoded=False,
):
    """Make a URL from parts. The parts are decoded, unless `encoded` is true."""
    if not encoded:
        user = None if user is None else quote(user, LOGIN)
        password = None if password is None else quote(password, LOGIN)
        path = quote(path, PATH)
        fragment = quote(fragment, FRAGMENT)
    made = URL(compose(scheme, user, password, host, port, path, query_string, fragment))
    return made if query is None else made.with_query(query).with_fragment(made.fragment)


URL.build = build  # ty: ignore[missing-attribute]
