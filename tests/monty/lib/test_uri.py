"""tests/monty/lib/conftest.py runs each test function of this file in the sandbox.

Use only syntax that the sandbox supports: no decorators, no pytest and no `with`.
"""

import itertools

from uri import URL, parse, quote, unquote


def url(
    scheme="http", host="host", port=None, path="/", query=(), fragment="", user="", password=""
):
    return URL(scheme, host, port, path, tuple(query), fragment, user, password)


# Each case gives the input, the parsed value and the text of str(). None means the input.
CASES = [
    ("https://example.com", url("https", "example.com"), "https://example.com/"),
    (
        "HTTPS://Example.COM:8443/a/b?x=1&y=2#frag",
        url("https", "example.com", 8443, "/a/b", [("x", "1"), ("y", "2")], "frag"),
        "https://example.com:8443/a/b?x=1&y=2#frag",
    ),
    # Login: the last @ ends it and the first colon splits it.
    (
        "http://user:p:a@ss@host/",
        url(user="user", password="p:a@ss"),
        "http://user:p%3Aa%40ss@host/",
    ),
    ("http://u@v:p@w@host/", url(user="u@v", password="p@w"), "http://u%40v:p%40w@host/"),
    ("http://user::@host/", url(user="user", password=":"), "http://user:%3A@host/"),
    ("http://user:@@host/", url(user="user", password="@"), "http://user:%40@host/"),
    ("http://user:@host/", url(user="user"), "http://user@host/"),
    ("http://:secret@host/", url(password="secret"), None),
    ("http://@host/", url(), "http://host/"),
    (
        "http://us%40er:p%3Aw%2F%3F%23@host:80/p",
        url(port=80, path="/p", user="us@er", password="p:w/?#"),
        None,
    ),
    ("http://user:p%25%20w@host/", url(user="user", password="p% w"), None),
    ("http://user:п@host/", url(user="user", password="п"), "http://user:%D0%BF@host/"),
    ("http://user:p+w@host/", url(user="user", password="p+w"), "http://user:p%2Bw@host/"),
    ("redis://:pw@localhost:6379/0", url("redis", "localhost", 6379, "/0", password="pw"), None),
    # Query: order, repeated names, names without a value and empty values stay.
    (
        "http://host/?foo=1&foo=2&bar&baz=",
        url(query=[("foo", "1"), ("foo", "2"), ("bar", None), ("baz", "")]),
        None,
    ),
    ("http://host/?foo=1&foo=1", url(query=[("foo", "1"), ("foo", "1")]), None),
    (
        "http://host/p?a=b=c&=v&&",
        url(path="/p", query=[("a", "b=c"), ("", "v")]),
        "http://host/p?a=b%3Dc&=v",
    ),
    ("http://host?x=1", url(query=[("x", "1")]), "http://host/?x=1"),
    ("http://host/?", url(), "http://host/"),
    (
        "http://host/?q=a+b&c=%2B",
        url(query=[("q", "a b"), ("c", "+")]),
        "http://host/?q=a%20b&c=%2B",
    ),
    ("http://host/?a=1?2/3", url(query=[("a", "1?2/3")]), "http://host/?a=1%3F2%2F3"),
    (
        "http://host/?u=http://x/?y=1%26z=2",
        url(query=[("u", "http://x/?y=1&z=2")]),
        "http://host/?u=http%3A%2F%2Fx%2F%3Fy%3D1%26z%3D2",
    ),
    ("http://host/?к=в", url(query=[("к", "в")]), "http://host/?%D0%BA=%D0%B2"),
    # Path and fragment.
    ("http://host/a%20b/%D0%BF", url(path="/a b/п"), None),
    ("http://host/a//b/", url(path="/a//b/"), None),
    ("http://host/a+b", url(path="/a+b"), "http://host/a%2Bb"),
    ("http://host#f", url(fragment="f"), "http://host/#f"),
    ("http://host/#a#b?c", url(fragment="a#b?c"), "http://host/#a%23b%3Fc"),
    ("file:///etc/hosts", url("file", "", path="/etc/hosts"), None),
    # Host and port.
    ("http://[::1]:8080/x", url(host="[::1]", port=8080, path="/x"), None),
    ("http://[2001:db8::1]/", url(host="[2001:db8::1]"), None),
    ("http://user:p@[::1]/", url(host="[::1]", user="user", password="p"), None),
    ("http://host:0080/", url(port=80), "http://host:80/"),
    # An invalid escape or a result that is not UTF-8 stays as text.
    ("http://host/%zz%4", url(path="/%zz%4"), "http://host/%25zz%254"),
    ("http://host/%ff", url(path="/%ff"), "http://host/%25ff"),
]
INVALID = [
    "",
    "host/path",
    "/just/path",
    "http//x",
    "mailto:a@b.c",
    "http://host:port/",
    "http://host:80:81/",
    "http://ho st/",
    "http://[::1/",
    "://host/",
]
ODD = ["", "p", ":", "@", "p:a@ss", "a/b?c#d", "%", "%41", "a b+c", "пароль", "&="]


def test_parse_and_write():
    for text, expected, written in CASES:
        parsed = URL.parse(text)
        assert parsed == expected, text
        assert str(parsed) == (written or text), text
        assert URL.parse(str(parsed)) == parsed, text


def test_invalid():
    for text in INVALID:
        try:
            parse(text)
        except ValueError as exc:
            assert str(exc) == "Invalid URL: " + repr(text)
        else:
            raise AssertionError(text)


def test_generated_round_trip():
    count = 0
    for user, password, port in itertools.product(ODD, ODD, (None, 0, 8443)):
        for path, name, fragment in zip(ODD, reversed(ODD), ODD[3:] + ODD[:3], strict=True):
            query = [(name, password), (name or "n", None), (user, ""), (name, password)]
            made = url("https", "example.com", port, "/" + path, query, fragment, user, password)
            assert URL.parse(str(made)) == made, str(made)
            count += 1
    assert count == 3993


def test_operations():
    base = URL.parse("https://api.example.com/v1/?page=1&tag=a&tag=b")
    items = base / "items" / "/a b"
    assert str(items) == "https://api.example.com/v1/items/a%20b?page=1&tag=a&tag=b"
    assert base.params() == {"page": ["1"], "tag": ["a", "b"]}
    changed = base.with_query({"tag": ["x", "y"], "n": 2, "flag": None})
    assert str(changed) == "https://api.example.com/v1/?tag=x&tag=y&n=2&flag"
    assert (
        str(base.replace(scheme="http", port=8080, query=())) == "http://api.example.com:8080/v1/"
    )
    assert base == URL.parse(str(base))
    assert base != changed
    assert len({base, URL.parse(str(base)), changed}) == 2
    assert f"{base}" == str(base)


def test_frozen():
    base = URL.parse("http://host/")
    try:
        base.host = "other"
    except Exception:
        assert base.host == "host"
    else:
        raise AssertionError("The URL changed.")


def test_quote():
    assert quote("a b/é?") == "a%20b/%C3%A9%3F"
    assert quote("a/b", "") == "a%2Fb"
    assert quote("") == ""
    assert unquote("a%20b%2f%C3%A9") == "a b/é"
    assert unquote("100%") == "100%"
    assert unquote("%E0%A4%A") == "%E0%A4%A"
    for text in ODD:
        assert unquote(quote(text, "")) == text, text
