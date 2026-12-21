"""Use from uri import URL. URL.parse(text), str(url), url / name, url.params(),
url.with_query(params), url.replace(**fields), quote(text, safe="/"), unquote(text).
Fields: scheme, host, port, path, query, fragment, user, password."""

import re
from dataclasses import dataclass

EXP = re.compile(
    r"^(?P<scheme>[^:/?#]+)://"
    r"((?P<login>[^/?#]*)@)?"
    r"(?P<host>[^/:?#@\[\]\s]*|\[[^/?#@\]\s]+\])"
    r"(:(?P<port>\d+))?"
    r"(?P<path>/[^?#]*)?"
    r"(\?(?P<query>[^#]*))?"
    r"(#(?P<fragment>.*))?$"
)
SAFE = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_.-~"
HEX = "0123456789abcdefABCDEF"


def quote(text, safe="/"):
    """Replace each character outside `safe` and the unreserved set with %XX."""
    return "".join(
        char if char in SAFE or char in safe else "".join(f"%{byte:02X}" for byte in char.encode())
        for char in text
    )


def unquote(text):
    """Replace each %XX with its character. Return `text` if the result is not UTF-8."""
    head, *parts = text.split("%")
    data = head.encode()
    for part in parts:
        if len(part) > 1 and part[0] in HEX and part[1] in HEX:
            data += bytes.fromhex(part[:2]) + part[2:].encode()
        else:
            data += b"%" + part.encode()
    try:
        return data.decode()
    except ValueError:
        return text


@dataclass(frozen=True)
class URL:
    """One URL with decoded parts. `query` holds (name, value) pairs in order."""

    scheme: str
    host: str = ""
    port: int | None = None
    path: str = "/"
    query: tuple = ()
    fragment: str = ""
    user: str = ""
    password: str = ""

    def __str__(self):
        text = self.scheme + "://"
        if self.user or self.password:
            text += quote(self.user, "")
            if self.password:
                text += ":" + quote(self.password, "")
            text += "@"
        text += self.host
        if self.port is not None:
            text += ":" + str(self.port)
        text += quote(self.path)
        if self.query:
            text += "?" + "&".join(
                quote(name, "") if value is None else quote(name, "") + "=" + quote(value, "")
                for name, value in self.query
            )
        if self.fragment:
            text += "#" + quote(self.fragment, "")
        return text

    def __truediv__(self, name):
        return self.replace(path=self.path.rstrip("/") + "/" + name.lstrip("/"))

    def replace(self, **changes):
        """Return a copy with the given fields changed."""
        fields = {
            "scheme": self.scheme,
            "host": self.host,
            "port": self.port,
            "path": self.path,
            "query": self.query,
            "fragment": self.fragment,
            "user": self.user,
            "password": self.password,
        }
        fields.update(changes)
        return URL(**fields)

    def params(self):
        """Return the query as a dictionary of name to list of values."""
        result = {}
        for name, value in self.query:
            result.setdefault(name, []).append(value)
        return result

    def with_query(self, params):
        """Return a copy with the query from a dictionary. A list gives repeated names."""
        query = []
        for name, value in params.items():
            for item in value if isinstance(value, (list, tuple)) else [value]:
                query.append((name, item if item is None else str(item)))
        return self.replace(query=tuple(query))


def parse(text):
    """Split an absolute URL such as https://user@host:8443/path?name=value#fragment."""
    match = EXP.match(text)
    if match is None:
        raise ValueError("Invalid URL: " + repr(text))
    part = match.groupdict()
    user, _, password = (part["login"] or "").partition(":")
    query = []
    for item in (part["query"] or "").split("&"):
        if item:
            name, found, value = item.replace("+", " ").partition("=")
            query.append((unquote(name), unquote(value) if found else None))
    return URL(
        scheme=part["scheme"].lower(),
        host=(part["host"] or "").lower(),
        port=int(part["port"]) if part["port"] else None,
        path=unquote(part["path"] or "/"),
        query=tuple(query),
        fragment=unquote(part["fragment"] or ""),
        user=unquote(user),
        password=unquote(password),
    )


# Classmethod behaviour emulation
URL.parse = parse  # ty: ignore[missing-attribute]
