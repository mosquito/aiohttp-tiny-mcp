"""Each test runs a program in the sandbox through the `monty` fixture of conftest.py."""

import json
import urllib.parse

import pytest
import yarl

pytestmark = pytest.mark.asyncio(loop_scope="module")

FACE = "\U0001f600"
FACE_ESCAPE = "%F0%9F%98%80"


def fields(text):
    """Return a program that parses `text` and gives the fields of the URL."""
    return f"""
from uri import URL

url = URL({text!r})
query = [list(pair) for pair in url.query.items()]
[url.scheme, url.host, url.port, url.path, query, url.fragment, url.user, url.password]
"""


def written(text):
    """Return a program that parses `text` and gives the text of the URL."""
    return f"from uri import URL\nstr(URL({text!r}))"


def url(
    scheme="http", host="host", port=None, path="/", query=(), fragment="", user=None, password=None
):
    pairs = [list(pair) for pair in query]
    return [scheme, host or None, port, path, pairs, fragment, user or None, password or None]


# Each case gives the input, the parsed fields and the text of str(). None means the input.
SCHEMES = [
    ("a://b", url("a", "b", path=""), None),
    ("https://example.com", url("https", "example.com", path=""), None),
    (
        "git+ssh://git@github.com/org/repo.git",
        url("git+ssh", "github.com", path="/org/repo.git", user="git"),
        None,
    ),
    (
        "GIT+SSH://Git@GitHub.com/Org",
        url("git+ssh", "github.com", path="/Org", user="Git"),
        "git+ssh://Git@github.com/Org",
    ),
    (
        "svn+ssh://user@svn.example.org/repo/trunk",
        url("svn+ssh", "svn.example.org", path="/repo/trunk", user="user"),
        None,
    ),
    (
        "postgresql+asyncpg://app:s3cr3t@db:5432/app?ssl=true",
        url(
            "postgresql+asyncpg",
            "db",
            5432,
            "/app",
            [("ssl", "true")],
            user="app",
            password="s3cr3t",
        ),
        None,
    ),
    (
        "redis+sentinel://:pw@s1:26379/mymaster/0",
        url("redis+sentinel", "s1", 26379, "/mymaster/0", password="pw"),
        None,
    ),
    (
        "coap+tcp://[2001:db8::1]:5683/sensors",
        url("coap+tcp", "2001:db8::1", 5683, "/sensors"),
        None,
    ),
    ("web+app://open/item?id=1", url("web+app", "open", path="/item", query=[("id", "1")]), None),
    ("http+://host/", url("http+"), None),
    ("a1+-.://host/", url("a1+-."), None),
    ("h2c://backend:8080/", url("h2c", "backend", 8080), None),
    ("x-custom.v1://host/path", url("x-custom.v1", path="/path"), None),
    (
        "ms-windows-store://pdp/?productid=9WZDNCRFJ3TJ",
        url("ms-windows-store", "pdp", query=[("productid", "9WZDNCRFJ3TJ")]),
        None,
    ),
    ("code-mode://guide", url("code-mode", "guide", path=""), None),
    ("skill://debug/SKILL.md", url("skill", "debug", path="/SKILL.md"), None),
    ("docker://info", url("docker", "info", path=""), None),
    (
        "docker://containers/web/files/etc/nginx/nginx.conf",
        url("docker", "containers", path="/web/files/etc/nginx/nginx.conf"),
        None,
    ),
    ("s3://bucket/key/with/slashes.txt", url("s3", "bucket", path="/key/with/slashes.txt"), None),
    ("unix:///var/run/docker.sock", url("unix", "", path="/var/run/docker.sock"), None),
    ("sqlite:///relative.db", url("sqlite", "", path="/relative.db"), None),
    ("sqlite:////abs/path.db", url("sqlite", "", path="//abs/path.db"), None),
    ("file:///etc/hosts", url("file", "", path="/etc/hosts"), None),
    ("file:///C:/Users/x/file.txt", url("file", "", path="/C:/Users/x/file.txt"), None),
    ("file://localhost/etc/hosts", url("file", "localhost", path="/etc/hosts"), None),
    (
        "amqp://guest:guest@rabbit:5672/%2F",
        url("amqp", "rabbit", 5672, "//", user="guest", password="guest"),
        None,
    ),
    (
        "ldap://ldap.example.com/dc=example,dc=com?cn?sub?(objectClass=*)",
        url(
            "ldap",
            "ldap.example.com",
            path="/dc=example,dc=com",
            query=[("cn?sub?(objectClass", "*)")],
        ),
        None,
    ),
    (
        "ftp://anonymous:user%40example.com@ftp.example.com/pub/file;type=i",
        url(
            "ftp",
            "ftp.example.com",
            path="/pub/file;type=i",
            user="anonymous",
            password="user@example.com",
        ),
        None,
    ),
]


@pytest.mark.parametrize(("text", "expected", "result"), SCHEMES, ids=[case[0] for case in SCHEMES])
async def test_scheme(monty, text, expected, result):
    assert await monty(fields(text)) == expected
    assert await monty(written(text)) == (result or text)
    assert await monty(fields(result or text)) == expected


# Login: the last @ ends it and the first colon splits it.
LOGINS = [
    ("http://user@host/", url(user="user"), None),
    ("http://user:pw@host/", url(user="user", password="pw"), None),
    ("http://USER:PASS@host/", url(user="USER", password="PASS"), None),
    ("http://:secret@host/", url(password="secret"), None),
    ("http://user:@host/", url(user="user"), "http://user@host/"),
    ("http://@host/", url(), "http://host/"),
    ("http://:@host/", url(), "http://host/"),
    (
        "http://user:p:a@ss@host/",
        url(user="user", password="p:a@ss"),
        "http://user:p%3Aa%40ss@host/",
    ),
    ("http://u@v:p@w@host/", url(user="u@v", password="p@w"), "http://u%40v:p%40w@host/"),
    ("http://user::@host/", url(user="user", password=":"), "http://user:%3A@host/"),
    ("http://user:::@host/", url(user="user", password="::"), "http://user:%3A%3A@host/"),
    ("http://user:@@host/", url(user="user", password="@"), "http://user:%40@host/"),
    ("http://@@host/", url(user="@"), "http://%40@host/"),
    ("http://@:@@host/", url(user="@", password="@"), "http://%40:%40@host/"),
    ("http://a:b%40c.d@e.f/", url(host="e.f", user="a", password="b@c.d"), None),
    ("http://us%3Aer:pw@host/", url(user="us:er", password="pw"), None),
    (
        "http://us%40er:p%3Aw%2F%3F%23@host:80/p",
        url(port=80, path="/p", user="us@er", password="p:w/?#"),
        None,
    ),
    ("http://user;x=1:pw@host/", url(user="user;x=1", password="pw"), None),
    (
        "http://a!$&'()*+,;=:b!$&'()*+,;=@host/",
        url(user="a!$&'()*+,;=", password="b!$&'()*+,;="),
        None,
    ),
    ("http://user:p+w@host/", url(user="user", password="p+w"), None),
    ("http://user:pa%2Bss@host/", url(user="user", password="pa+ss"), "http://user:pa+ss@host/"),
    ("http://user:pa%20ss@host/", url(user="user", password="pa ss"), None),
    ("http://u s:p w@host/", url(user="u s", password="p w"), "http://u%20s:p%20w@host/"),
    ("http://user:p%25%20w@host/", url(user="user", password="p% w"), None),
    ("http://user:100%@host/", url(user="user", password="100%"), "http://user:100%25@host/"),
    ("http://user:p%2541@host/", url(user="user", password="p%41"), None),
    ("http://user:p%41@host/", url(user="user", password="pA"), "http://user:pA@host/"),
    ("http://user:p%FFw@host/", url(user="user", password="p%FFw"), None),
    ("http://user:п@host/", url(user="user", password="п"), "http://user:%D0%BF@host/"),
    (
        "http://u:" + FACE + "@host/",
        url(user="u", password=FACE),
        "http://u:" + FACE_ESCAPE + "@host/",
    ),
    (
        'http://user:"<[^`{|}>@host/',
        url(user="user", password='"<[^`{|}>'),
        "http://user:%22%3C%5B%5E%60%7B%7C%7D%3E@host/",
    ),
    ("redis://:pw@localhost:6379/0", url("redis", "localhost", 6379, "/0", password="pw"), None),
    ("http://user:p@[::1]/", url(host="::1", user="user", password="p"), None),
]


@pytest.mark.parametrize(("text", "expected", "result"), LOGINS, ids=[case[0] for case in LOGINS])
async def test_login(monty, text, expected, result):
    assert await monty(fields(text)) == expected
    assert await monty(written(text)) == (result or text)
    assert await monty(fields(result or text)) == expected


HOSTS = [
    ("http://EXAMPLE.com/", url(host="example.com"), "http://example.com/"),
    ("http://example.com./", url(host="example.com."), None),
    ("http://ex_ample.com/", url(host="ex_ample.com"), None),
    ("http://a-b.c-d.example/", url(host="a-b.c-d.example"), None),
    ("http://127.0.0.1:8080/", url(host="127.0.0.1", port=8080), None),
    ("http://[::1]/", url(host="::1"), None),
    ("http://[::1]:8080/x", url(host="::1", port=8080, path="/x"), None),
    ("http://[2001:DB8::1]/", url(host="2001:db8::1"), "http://[2001:db8::1]/"),
    ("http://[::ffff:192.0.2.1]/", url(host="::ffff:192.0.2.1"), None),
    ("http://[fe80::1%25eth0]:8080/", url(host="fe80::1%eth0", port=8080), None),
    ("http://пример.рф/", url(host="пример.рф"), None),
    ("http://ПРИМЕР.РФ/", url(host="пример.рф"), "http://пример.рф/"),
    ("http://xn--e1afmkfd.xn--p1ai/", url(host="xn--e1afmkfd.xn--p1ai"), None),
    ("http://host", url(path=""), None),
    ("http://host:80", url(port=80, path=""), None),
    ("http://host:", url(path=""), "http://host"),
    ("http://host:/", url(), "http://host/"),
    ("http://host:0/", url(port=0), None),
    ("http://host:65535/", url(port=65535), None),
    ("http://host:0080/", url(port=80), "http://host:80/"),
    ("http:///path", url(host="", path="/path"), None),
]


@pytest.mark.parametrize(("text", "expected", "result"), HOSTS, ids=[case[0] for case in HOSTS])
async def test_host(monty, text, expected, result):
    assert await monty(fields(text)) == expected
    assert await monty(written(text)) == (result or text)
    assert await monty(fields(result or text)) == expected


# `path` is decoded: %2F and a slash give the same `path`. The text keeps the difference.
PATHS = [
    ("http://host/", url(), None),
    ("http://host/a/b/", url(path="/a/b/"), None),
    ("http://host/a//b/", url(path="/a//b/"), None),
    ("http://host/a/../b/./c", url(path="/a/../b/./c"), None),
    ("http://host/C:/Users", url(path="/C:/Users"), None),
    ("http://host/@user", url(path="/@user"), None),
    ("http://host/a:b", url(path="/a:b"), None),
    ("http://host/a;v=1/b;w=2", url(path="/a;v=1/b;w=2"), None),
    ("http://host/a,b=c&d", url(path="/a,b=c&d"), None),
    ("http://host/~user", url(path="/~user"), None),
    ("http://host/%7Euser", url(path="/~user"), "http://host/~user"),
    ("http://host/a+b", url(path="/a+b"), None),
    ("http://host/a%2Bb", url(path="/a+b"), "http://host/a+b"),
    ("http://host/a%20b/%D0%BF", url(path="/a b/п"), None),
    ("http://host/a b", url(path="/a b"), "http://host/a%20b"),
    ("http://host/путь", url(path="/путь"), "http://host/%D0%BF%D1%83%D1%82%D1%8C"),
    ("http://host/" + FACE_ESCAPE, url(path="/" + FACE), None),
    ("http://host/" + FACE, url(path="/" + FACE), "http://host/" + FACE_ESCAPE),
    ("http://host/%c3%a9", url(path="/é"), "http://host/%C3%A9"),
    ("http://host/a%3Fb%23c", url(path="/a?b#c"), None),
    ("http://host/a%0Ab", url(path="/a\nb"), None),
    ("http://host/[x]", url(path="/[x]"), "http://host/%5Bx%5D"),
    ("http://host/{id}", url(path="/{id}"), "http://host/%7Bid%7D"),
    ("http://host/a|b\\c", url(path="/a|b\\c"), "http://host/a%7Cb%5Cc"),
    ('http://host/"q"<x>^`', url(path='/"q"<x>^`'), "http://host/%22q%22%3Cx%3E%5E%60"),
    ("http://host/%2F", url(path="//"), None),
    ("http://host/a%2Fb", url(path="/a/b"), None),
    ("http://host/a%2fb", url(path="/a/b"), "http://host/a%2Fb"),
    ("http://host/a%252Fb", url(path="/a%2Fb"), None),
    ("http://host/100%25", url(path="/100%"), None),
    ("http://host/100%", url(path="/100%"), "http://host/100%25"),
    ("http://host/%41", url(path="/A"), "http://host/A"),
    ("http://host/%2541", url(path="/%41"), None),
    ("http://host/%25%34%31", url(path="/%41"), "http://host/%2541"),
    ("http://host/x%2520", url(path="/x%20"), None),
    ("http://host/a%25%32Fb", url(path="/a%2Fb"), "http://host/a%252Fb"),
    ("http://host/a%25252Fb", url(path="/a%252Fb"), None),
    ("http://host/%zz%4", url(path="/%zz%4"), "http://host/%25zz%254"),
    ("http://host/%ff", url(path="/%FF"), "http://host/%FF"),
    ("http://host/%C3", url(path="/%C3"), None),
    ("http://host/%C3%A9%FF", url(path="/é%FF"), None),
    ("http://host/%E0%A4%A", url(path="/%E0%A4%A"), "http://host/%E0%A4%25A"),
]


@pytest.mark.parametrize(("text", "expected", "result"), PATHS, ids=[case[0] for case in PATHS])
async def test_path(monty, text, expected, result):
    assert await monty(fields(text)) == expected
    assert await monty(written(text)) == (result or text)
    assert await monty(fields(result or text)) == expected


# A query keeps the order, repeated names, names without a value and empty values.
QUERIES = [
    ("http://host?x=1", url(path="", query=[("x", "1")]), None),
    ("http://host/?", url(), "http://host/"),
    ("http://host/?a", url(query=[("a", None)]), None),
    ("http://host/?a=", url(query=[("a", "")]), None),
    ("http://host/?a&a", url(query=[("a", None), ("a", None)]), None),
    ("http://host/?a=&a", url(query=[("a", ""), ("a", None)]), None),
    ("http://host/?=", url(query=[("", "")]), None),
    ("http://host/?=&=", url(query=[("", ""), ("", "")]), None),
    ("http://host/?=v", url(query=[("", "v")]), None),
    (
        "http://host/?foo=1&foo=2&bar&baz=",
        url(query=[("foo", "1"), ("foo", "2"), ("bar", None), ("baz", "")]),
        None,
    ),
    ("http://host/?foo=1&foo=1", url(query=[("foo", "1"), ("foo", "1")]), None),
    ("http://host/?b=2&a=1&b=3", url(query=[("b", "2"), ("a", "1"), ("b", "3")]), None),
    ("http://host/?a=1&A=2", url(query=[("a", "1"), ("A", "2")]), None),
    ("http://host/?&&a=1&&", url(query=[("a", "1")]), "http://host/?a=1"),
    ("http://host/p?a=b=c", url(path="/p", query=[("a", "b=c")]), "http://host/p?a=b%3Dc"),
    ("http://host/?a=1;b=2", url(query=[("a", "1;b=2")]), "http://host/?a=1;b%3D2"),
    (
        "http://host/?a[]=1&a[]=2",
        url(query=[("a[]", "1"), ("a[]", "2")]),
        "http://host/?a%5B%5D=1&a%5B%5D=2",
    ),
    ("http://host/?a[b]=c", url(query=[("a[b]", "c")]), "http://host/?a%5Bb%5D=c"),
    ("http://host/?email=a@b.c&t=12:30", url(query=[("email", "a@b.c"), ("t", "12:30")]), None),
    (
        "http://host/?q=a+b&c=%2B",
        url(query=[("q", "a b"), ("c", "+")]),
        "http://host/?q=a%20b&c=%2B",
    ),
    ("http://host/?q=1+1%3D2", url(query=[("q", "1 1=2")]), "http://host/?q=1%201%3D2"),
    ("http://host/?q=a%20b+c", url(query=[("q", "a b c")]), "http://host/?q=a%20b%20c"),
    ("http://host/?%20=%20", url(query=[(" ", " ")]), None),
    ("http://host/?a+b=c+d", url(query=[("a b", "c d")]), "http://host/?a%20b=c%20d"),
    ("http://host/?q=%26%3D%23%3F%2F", url(query=[("q", "&=#?/")]), "http://host/?q=%26%3D%23?/"),
    ("http://host/?a=1%262", url(query=[("a", "1&2")]), None),
    ("http://host/?a=1?2/3", url(query=[("a", "1?2/3")]), None),
    (
        "http://host/?next=http%3A%2F%2Fother%2F%3Fx%3D1",
        url(query=[("next", "http://other/?x=1")]),
        "http://host/?next=http://other/?x%3D1",
    ),
    (
        "http://host/?next=http://other/?x=1&y=2",
        url(query=[("next", "http://other/?x=1"), ("y", "2")]),
        "http://host/?next=http://other/?x%3D1&y=2",
    ),
    (
        "http://host/?u=http://x/?y=1%26z=2",
        url(query=[("u", "http://x/?y=1&z=2")]),
        "http://host/?u=http://x/?y%3D1%26z%3D2",
    ),
    ("http://host/?к=в", url(query=[("к", "в")]), "http://host/?%D0%BA=%D0%B2"),
    ("http://host/?utf8=%E2%9C%93", url(query=[("utf8", "\u2713")]), None),
    ("http://host/?x=%", url(query=[("x", "%")]), "http://host/?x=%25"),
    ("http://host/?x=%zz", url(query=[("x", "%zz")]), "http://host/?x=%25zz"),
    ("http://host/?x=%E0%A4%A", url(query=[("x", "%E0%A4%A")]), "http://host/?x=%E0%A4%25A"),
    ("http://host/?x=%2541", url(query=[("x", "%41")]), None),
    ("http://host/?x=a%2Fb%252F", url(query=[("x", "a/b%2F")]), "http://host/?x=a/b%252F"),
    ("http://host/?a=b#c?d=e", url(query=[("a", "b")], fragment="c?d=e"), None),
]


@pytest.mark.parametrize(("text", "expected", "result"), QUERIES, ids=[case[0] for case in QUERIES])
async def test_query(monty, text, expected, result):
    assert await monty(fields(text)) == expected
    assert await monty(written(text)) == (result or text)
    assert await monty(fields(result or text)) == expected


FRAGMENTS = [
    ("http://host#f", url(path="", fragment="f"), None),
    ("http://host/#", url(), "http://host/"),
    ("http://host/?#", url(), "http://host/"),
    ("http://host?#", url(path=""), "http://host"),
    ("http://host/#a#b?c", url(fragment="a#b?c"), "http://host/#a%23b?c"),
    ("http://host/#/route?x=1&y=2", url(fragment="/route?x=1&y=2"), None),
    ("http://host/#%23", url(fragment="#"), None),
    ("http://host/# space", url(fragment=" space"), "http://host/#%20space"),
    ("http://host/#якорь", url(fragment="якорь"), "http://host/#%D1%8F%D0%BA%D0%BE%D1%80%D1%8C"),
    ("http://host/#a%2Fb", url(fragment="a/b"), "http://host/#a/b"),
    ("http://host/#a+b", url(fragment="a+b"), None),
]


@pytest.mark.parametrize(
    ("text", "expected", "result"), FRAGMENTS, ids=[case[0] for case in FRAGMENTS]
)
async def test_fragment(monty, text, expected, result):
    assert await monty(fields(text)) == expected
    assert await monty(written(text)) == (result or text)
    assert await monty(fields(result or text)) == expected


MIXED = [
    (
        "HTTPS://Example.COM:8443/a/b?x=1&y=2#frag",
        url("https", "example.com", 8443, "/a/b", [("x", "1"), ("y", "2")], "frag"),
        "https://example.com:8443/a/b?x=1&y=2#frag",
    ),
    (
        "https://us%40er:p%3A%40w@[2001:db8::1]:8443/a%2Fb/c%20d?k=v&k=w&flag#top",
        url(
            "https",
            "2001:db8::1",
            8443,
            "/a/b/c d",
            [("k", "v"), ("k", "w"), ("flag", None)],
            "top",
            "us@er",
            "p:@w",
        ),
        None,
    ),
]


@pytest.mark.parametrize(("text", "expected", "result"), MIXED, ids=[case[0] for case in MIXED])
async def test_mixed(monty, text, expected, result):
    assert await monty(fields(text)) == expected
    assert await monty(written(text)) == (result or text)
    assert await monty(fields(result or text)) == expected


INVALID = [
    "",
    " ",
    "localhost",
    "localhost:8080",
    "example.com/path",
    "host/path",
    "/just/path",
    "//host/path",
    "http//x",
    "http:/host",
    "http:host",
    "mailto:a@b.c",
    "urn:isbn:0451450523",
    "data:text/plain,hi",
    "://host/",
    "1http://host/",
    "+http://host/",
    "ht_tp://host/",
    "ht tp://host/",
    " http://host/",
    "http ://host/",
    "http://host:port/",
    "http://host:80:81/",
    "http://host:-1/",
    "http://host:80a/",
    "http://host:65536/",
    "http://host:99999999999999999999/",
    "http://:80/",
    "http://user@/path",
    "http://user:pw@/",
    "http://:pw@:80/",
    "http://ho st/",
    "http://[::1/",
    "http://::1]/",
    "http://::1/",
    "http://[]/",
    "http://[::1]x/",
    "http://[::1][::2]/",
    "http://u:p/w@host/",
    "http://u:p?w@host/",
    "http://u:p#w@host/",
    "http://host/\n",
    "\nhttp://host/",
    "http://host/a\tb",
    "http://host/a\rb",
    "http://ho\x00st/",
    "http://host/\x7f",
]


@pytest.mark.parametrize("text", INVALID, ids=[ascii(text) for text in INVALID])
async def test_invalid(monty, text):
    with pytest.raises(AssertionError) as failure:
        await monty(f"from uri import URL\nURL({text!r})")
    assert str(failure.value) == f"ValueError: Invalid URL: {text!r}"


# yarl gives the same text and the same fields for these URLs too.
EXTRA = [
    "gs://bucket/o?generation=1",
    "amqp://guest:guest@rabbit:5672/%2Fvhost",
    "ws://host/socket?token=a.b-c_d~e",
    "http://1http/",
    "http://example.com.",
    "http://[FE80::1%25eth0]:8080/",
    "http://host/path?",
    "http://host/path#",
    "http://host/path?#",
    "http://host/#/route?x=1",
]
EMPTY_AUTHORITY = "yarl removes an empty authority"
EMPTY_LOGIN = "yarl keeps an empty user or password"
DEFAULT_PORT = "yarl removes the default port of the scheme and gives it as `port`"
IDNA = "yarl converts an international host name"
DOTS = "yarl removes dot segments"
EMPTY_PATH = "yarl writes an empty path as a slash"
EQUALS = "yarl keeps an equals sign in a query value"
PLUS = "yarl writes a space in a query as a plus sign"
YARL_REJECTS = 'http://user:"<[^`{|}>@host/'
# yarl writes each of these URLs in a different way.
YARL_DIFFERS = {
    "unix:///var/run/docker.sock": EMPTY_AUTHORITY,
    "sqlite:///relative.db": EMPTY_AUTHORITY,
    "http://user:@host/": EMPTY_LOGIN,
    "http://:@host/": EMPTY_LOGIN,
    "http://us%40er:p%3Aw%2F%3F%23@host:80/p": DEFAULT_PORT,
    "http://host:80": DEFAULT_PORT,
    "http://host:0080/": DEFAULT_PORT,
    "http://пример.рф/": IDNA,
    "http://ПРИМЕР.РФ/": IDNA,
    "http://host/a/../b/./c": DOTS,
    "http://host/a%2Bb": "yarl keeps %2B in a path",
    "http://host?x=1": EMPTY_PATH,
    "http://host#f": EMPTY_PATH,
    "http://host/?&&a=1&&": "yarl keeps empty query pairs",
    "http://host/p?a=b=c": EQUALS,
    "http://host/?a=1;b=2": EQUALS,
    "http://host/?next=http://other/?x=1&y=2": EQUALS,
    "http://host/?u=http://x/?y=1%26z=2": EQUALS,
    "http://host/?q=a+b&c=%2B": PLUS,
    "http://host/?q=1+1%3D2": PLUS,
    "http://host/?q=a%20b+c": PLUS,
    "http://host/?a+b=c+d": PLUS,
}
CASES = SCHEMES + LOGINS + HOSTS + PATHS + QUERIES + FRAGMENTS + MIXED
YARL_SAME = [text for text, _, _ in CASES if text not in YARL_DIFFERS] + EXTRA
YARL_SAME.remove(YARL_REJECTS)


@pytest.mark.parametrize("text", YARL_SAME)
async def test_same_as_yarl(monty, text):
    assert await monty(written(text)) == str(yarl.URL(text))


@pytest.mark.parametrize("text", YARL_DIFFERS)
async def test_differs_from_yarl(monty, text):
    assert await monty(written(text)) != str(yarl.URL(text)), YARL_DIFFERS[text]


async def test_yarl_rejects(monty):
    with pytest.raises(ValueError, match="Invalid IPv6 URL"):
        yarl.URL(YARL_REJECTS)
    assert await monty(written(YARL_REJECTS)) == "http://user:%22%3C%5B%5E%60%7B%7C%7D%3E@host/"


BASE = "https://user:pw@api.example.com:8443/v1/file.tar.gz?x=1&y=2&x=3#frag"
# Each expression runs with `URL` and with `base`, which is URL(BASE).
# yarl gives the same result for each of these expressions.
SAME = [
    "str(base)",
    "repr(base)",
    "base.scheme",
    "base.user",
    "base.password",
    "base.host",
    "base.port",
    "base.path",
    "base.fragment",
    "base.name",
    "list(base.parts)",
    "base.suffix",
    "base.query_string",
    "base.path_qs",
    "base.raw_user",
    "base.raw_password",
    "base.raw_path",
    "base.raw_query_string",
    "base.raw_path_qs",
    "base.raw_fragment",
    "base.query['x']",
    "base.query.get('x')",
    "base.query.get('zz')",
    "base.query.get('zz', 'd')",
    "base.query.getall('x')",
    "base.query.getall('zz', [])",
    "'x' in base.query",
    "'zz' in base.query",
    "list(base.query)",
    "list(base.query.keys())",
    "list(base.query.values())",
    "[list(p) for p in base.query.items()]",
    "str(base.with_scheme('http'))",
    "str(base.with_user('a b'))",
    "str(base.with_user(None))",
    "str(base.with_password('p:a@ss'))",
    "str(base.with_password(None))",
    "str(base.with_host('other.example'))",
    "str(base.with_host('::1'))",
    "str(base.with_port(80))",
    "str(base.with_port(None))",
    "str(base.with_path('/a b'))",
    "str(base.with_path('/a b', keep_query=True))",
    "str(base.with_path('/a b', keep_query=True, keep_fragment=True))",
    "str(base.with_path('/a%2Fb', encoded=True))",
    "str(base.with_path('/a%2Fb'))",
    "str(base.with_path(''))",
    "str(base.with_query({'a': 1}))",
    "str(base.with_query([('a', '1'), ('a', '2')]))",
    "str(base.with_query('a=1&b=2'))",
    "str(base.with_query(None))",
    "str(base.with_query(a=1, b='c&d=e'))",
    "str(base.with_query({}))",
    "str(base.with_query({'a': 0.5}))",
    "str(base.update_query({'x': 9}))",
    "str(base.update_query(z=1))",
    "str(base.update_query('x=7&w=8'))",
    "str(base.update_query([('y', 'q')]))",
    "str(base.extend_query({'x': 9}))",
    "str(base.extend_query(z=1))",
    "str(base.without_query_params('x'))",
    "str(base.without_query_params('x', 'y'))",
    "str(base % {'x': 9})",
    "str(base.with_fragment('a b'))",
    "str(base.with_fragment(None))",
    "str(base.with_name('other.txt'))",
    "str(base.with_name('a b', keep_query=True))",
    "str(base.with_suffix('.zip'))",
    "str(base.with_suffix(''))",
    "str(base.with_suffix('.zip', keep_query=True, keep_fragment=True))",
    "str(base.joinpath('a', 'b c'))",
    "str(base.joinpath('a%2Fb', encoded=True))",
    "str(base.joinpath('a%2Fb'))",
    "str(base / 'x')",
    "str(base / 'x' / 'y')",
    "str(base / 'a/b')",
    "str(base / '')",
    "str(base.origin())",
    "base.is_absolute()",
    "base.human_repr()",
    'URL("http://host/a%20b/%D0%BF?к=в+г#я b").human_repr()',
    'URL("http://host/a/").name',
    'list(URL("http://host/a/").parts)',
    'list(URL("http://host/").parts)',
    'URL("http://host/a%2Fb/c").path',
    'list(URL("http://host/a%2Fb/c").parts)',
    'URL("http://host/a%2Fb/c").raw_path',
    'URL("http://host/.bashrc").suffix',
    'URL("http://host/a.").suffix',
    'URL("http://host/a.b.c").suffix',
    'URL("http://host/dir.d/").suffix',
    'URL("http://host/a?b=c d&e=%26").query_string',
    'URL("http://host/a b?c=d e").path_qs',
    'URL("http://host/p") == URL("HTTP://HOST/p")',
    'URL("http://host/p") == URL("http://host/p?")',
    'URL("http://host/p") == "http://host/p"',
    'len({URL("http://host/p"), URL("http://host/p")})',
    'str(URL.build(scheme="http", host="host"))',
    'str(URL.build(scheme="http", host="host", user="a b", password="c:d"))',
    'str(URL.build(scheme="http", host="host", path="/a%2Fb", encoded=True))',
    'URL("http://host/p").user',
    'URL("http://host/p").password',
    'URL("unix:///run/x.sock").host',
    'URL("http://host/p").fragment',
    'str(URL("http://host").joinpath("a"))',
    'str(URL("http://host/a/").joinpath("b"))',
    'str(URL("http://host/a?x=1#f") / "b")',
    'str(URL("http://host/%ff?x=%ff#%ff"))',
    'URL("http://host/%ff").path',
    'str(URL("http://u:p%ff@host/"))',
    'str(URL("http://host/a") / "b c")',
    'str(URL("http://host/a") / "b?c#d")',
    'str(URL("http://host/a") / "ä")',
    'str(URL("http://host/a") / "50%")',
    'str(URL("http://host/a") / "b%2Fc")',
    'str(URL("http://host/a") / "b%41")',
    'str(URL("http://host/a//") / "b")',
    'str(URL("http://host/a") / "b/c/")',
    'str(URL("http://host/a").joinpath())',
    'base.with_query({"a b": "c&d=e", "plus": "1+1"}).query.getall("plus")',
    '[list(p) for p in base.with_query({"a b": "c&d=e", "%": "100%41"}).query.items()]',
    'str(URL("http://host/p").with_query([("a", 1), ("a", 2), ("b", 3)]))',
    'str(URL("http://host/p?a=1").with_query(URL("http://x/?z=9").query))',
    'str(URL("http://host/p?a=1").update_query(URL("http://x/?z=9").query))',
    'str(URL("http://host/p?a=1&b=2").update_query({"a": [7, 8]}))',
    'str(URL("http://host/p?a=1&b=2").extend_query([("a", "3")]))',
    'str(URL("http://host/p?a=1&b=2").update_query(None))',
    'str(URL("http://host/p?a=1&b=2").without_query_params("zz"))',
    'str(URL("http://host/p").with_fragment("якорь"))',
    'str(URL("http://host/p").with_fragment("a#b?c/d"))',
    'str(URL("http://host/p").with_user("us@er:x"))',
    'str(URL("http://u:p@host/p").with_user("v"))',
    'str(URL("http://host/p").with_password("pw"))',
    'str(URL("http://host/p").with_host("EXAMPLE.org"))',
    'str(URL("http://host/a/b.txt").with_name("c d.md"))',
    'str(URL("http://host/a/b/").with_name("c"))',
    'str(URL("http://host").with_name("c"))',
    'str(URL("http://host/a/b.tar.gz").with_suffix(".zip"))',
    'str(URL("http://host/a/b").with_suffix(".txt"))',
    'URL("http://host/a/b.tar.gz").with_suffix(".zip").name',
    'str(URL("http://u:p@host:81/a/b?c=d#e").origin())',
    'URL("http://u:p@host:81/a/b?c=d#e").human_repr()',
    'URL("http://host/путь").raw_path',
    'URL("http://host/путь").path',
    'URL("http://host/путь").name',
    'list(URL("http://host/a%20b/c%2Fd/").parts)',
    'URL("http://host/a%20b/c%2Fd").name',
    'URL("http://us%40er:p%3Aw@host/").user',
    'URL("http://us%40er:p%3Aw@host/").raw_user',
    'URL("http://us%40er:p%3Aw@host/").password',
    'URL("http://us%40er:p%3Aw@host/").raw_password',
    'URL("http://host/#a%20b").fragment',
    'URL("http://host/#a%20b").raw_fragment',
    'URL("http://[::1]:80/").host',
    'URL("http://[fe80::1%25eth0]/").host',
    'URL("http://host:8080/").port',
    'URL("HTTP://Host/").scheme',
    'repr(URL("http://host/a b"))',
    'URL("http://host/a?x=1") == URL("http://host/a?x=1")',
    'URL("http://host/a%2Fb") == URL("http://host/a/b")',
    'URL("http://host/a?x=1&y=2") == URL("http://host/a?y=2&x=1")',
    '{URL("http://host/a"): 1}[URL("HTTP://HOST/a")]',
    "f\"{URL('http://host/a b')}\"",
    'str(URL("http://host").with_path("x"))',
    'URL("http://host/p").query.get("a")',
    'URL("http://host/p?a=").query["a"]',
    'URL("http://host/p?a=1&a=2").query.getall("a")',
    'list(URL("http://host/p?b=1&a=2&b=3").query.values())',
    'str(URL.build(scheme="http", host="host", path="/%41"))',
    'str(URL.build(scheme="http", host="host", password="%2F"))',
    'URL.build(scheme="http", host="host", user="a").user',
    'URL("http://host/p").is_absolute()',
]


def by_yarl(expression):
    """Return the value that yarl gives for `expression`, as a JSON value."""
    names = {"URL": yarl.URL, "base": yarl.URL(BASE)}
    return json.loads(json.dumps(eval(expression, names)))


def program(expression):
    """Return a program that gives the value of `expression`."""
    return f"from uri import URL\nbase = URL({BASE!r})\n{expression}"


@pytest.mark.parametrize("expression", SAME)
async def test_expression_same_as_yarl(monty, expression):
    assert await monty(program(expression)) == by_yarl(expression)


# yarl raises the same exception for each of these expressions.
RAISES = [
    ('str(URL("http://host/a") / "/b")', ValueError),
    ('str(URL("http://host/p").with_name("a/b"))', ValueError),
    ('str(URL("http://host/").with_suffix(".x"))', ValueError),
    ('str(URL("http://host/p").with_suffix("x"))', ValueError),
    ('URL("http://host/p").query["zz"]', KeyError),
    ('URL("http://host/p").query.getall("zz")', KeyError),
    ('str(URL("http://host/p").with_port(70000))', ValueError),
    ('str(URL("http://host/a/b.txt").with_suffix("."))', ValueError),
    ('str(URL("http://host/a/b.txt").with_suffix(".a/b"))', ValueError),
    ('str(URL("http://host/p").with_port("80"))', TypeError),
    ('str(URL("http://host/p").with_port(-1))', ValueError),
    ('str(URL.build(scheme="http", host="ho st"))', ValueError),
    ("URL(5)", TypeError),
    ('str(URL("http://host/p").with_port(True))', TypeError),
]


@pytest.mark.parametrize(("expression", "error"), RAISES)
async def test_expression_raises_as_yarl(monty, expression, error):
    with pytest.raises(AssertionError, match=f"^{error.__name__}"):
        await monty(program(expression))
    with pytest.raises(error):
        by_yarl(expression)


LENIENT = "yarl rejects this value"
STRICT = "yarl accepts this value"
NO_VALUE = "yarl gives an empty string for a name without a value"
# Each case gives an expression, its result and the reason why yarl gives another result.
# ValueError and TypeError mean that the expression raises that exception.
OURS = [
    (
        "str(base.with_query({'a': [1, 2], 'b': 'x y'}))",
        "https://user:pw@api.example.com:8443/v1/file.tar.gz?a=1&a=2&b=x%20y#frag",
        PLUS,
    ),
    ('URL("http://host/a?b=c d&e=%26").raw_query_string', "b=c%20d&e=%26", PLUS),
    ('URL("http://host/a b?c=d e").raw_path_qs', "/a%20b?c=d%20e", PLUS),
    (
        'str(URL.build(scheme="http", host="host", path="/a b", query={"q": "x y"}))',
        "http://host/a%20b?q=x%20y",
        PLUS,
    ),
    (
        'str(URL.build(scheme="http", host="host", query_string="a=1&b=2"))',
        "http://host?a=1&b=2",
        EMPTY_PATH,
    ),
    ('str(URL.build(scheme="http", host="::1", port=80))', "http://[::1]:80", DEFAULT_PORT),
    ('str(URL("http://host/p").with_query({"a": None}))', "http://host/p?a", LENIENT),
    ('str(URL("http://host/p").with_query({"a": True}))', "http://host/p?a=True", LENIENT),
    ('str(URL("http://host/p").with_scheme("1x"))', ValueError, STRICT),
    ('str(URL("http://host/p").with_host(""))', "http:///p", LENIENT),
    ('str(URL("http://host/a") / "../b")', "http://host/a/../b", DOTS),
    ('str(URL("unix:///var/run") / "docker.sock")', "unix:///var/run/docker.sock", EMPTY_AUTHORITY),
    (
        'str(URL("http://host/p").with_query({"a b": "c&d=e", "к": "в", "%": "100%41"}))',
        "http://host/p?a%20b=c%26d%3De&%D0%BA=%D0%B2&%25=100%2541",
        PLUS,
    ),
    (
        'str(URL("http://host/p").with_query("a=b=c&d=e+f"))',
        "http://host/p?a=b%3Dc&d=e%20f",
        EQUALS,
    ),
    ('URL("http://host/").port', None, DEFAULT_PORT),
    ('URL("https://host/").port', None, DEFAULT_PORT),
    ('URL("http://host/p?a").query["a"]', None, NO_VALUE),
    ('str(URL.build(scheme="unix", path="/run/x.sock"))', "unix:///run/x.sock", EMPTY_AUTHORITY),
    ('str(URL.build(scheme="http", host="host", path="x"))', "http://host/x", LENIENT),
    (
        'str(URL.build(scheme="http", host="host", query=[("a", "1"), ("a", "2")], fragment="f"))',
        "http://host?a=1&a=2#f",
        EMPTY_PATH,
    ),
    ('str(URL.build(host="host"))', TypeError, STRICT),
]


@pytest.mark.parametrize(("expression", "expected", "reason"), OURS)
async def test_expression_differs_from_yarl(monty, expression, expected, reason):
    try:
        theirs = by_yarl(expression)
    except (TypeError, ValueError) as exc:
        theirs = type(exc)
    assert theirs != expected, reason
    if isinstance(expected, type):
        with pytest.raises(AssertionError, match=f"^{expected.__name__}"):
            await monty(program(expression))
    else:
        assert await monty(program(expression)) == expected


# Each value goes into each field of a URL.
ODD = [
    "",
    "p",
    ":",
    "@",
    "p:a@ss",
    "a/b?c#d",
    "%",
    "100%",
    "%zz",
    "%41",
    "%2F",
    "a b+c",
    "пароль",
    "&=",
    FACE,
    "[x]",
    "a;b=c,d",
    "'\"<>",
]


async def test_generated_round_trip(monty):
    program = """
from uri import URL

size = len(ODD)
failed = []
# Each pair of user and password occurs one time. The other fields rotate.
for first, user in enumerate(ODD):
    for second, password in enumerate(ODD):
        path = "/" + ODD[(first + second) % size]
        name = ODD[(first + 2 * second + 1) % size]
        fragment = ODD[(2 * first + second + 2) % size]
        query = [(name, password), (name or "n", None), (user, ""), (name, password)]
        made = URL.build(
            scheme="x+y",
            user=user,
            password=password,
            host="example.com",
            port=8443,
            path=path,
            query=query,
            fragment=fragment,
        )
        read = [made.user, made.password, made.path, made.query.items(), made.fragment]
        expected = [user or None, password or None, path, query, fragment]
        if read != expected or URL(str(made)) != made:
            failed.append(str(made))
failed
"""
    assert await monty(f"ODD = {ODD!r}\n{program}") == []


async def test_generated_query(monty):
    pairs = [[first + second, second + first] for first in ODD for second in ODD]
    program = """
from uri import URL

made = URL.build(scheme="http", host="host", query=pairs)
[[list(pair) for pair in URL(str(made)).query.items()], made.query.keys()]
"""
    names = list(dict.fromkeys(name for name, _ in pairs))
    assert await monty(f"pairs = {pairs!r}\n{program}") == [pairs, names]


async def test_frozen(monty):
    def program():
        from uri import URL

        base = URL("http://host/")
        try:
            base.host = "other"
        except Exception as exc:
            return [type(exc).__name__, base.host]
        return "The URL changed."

    assert await monty(program) == ["FrozenInstanceError", "host"]


QUOTE = [
    "",
    "a b/é?",
    "a:b@c",
    FACE,
    "\n\t\x00",
    "%",
    "%%",
    "%4",
    "%zz",
    "100% sure",
    "%41",
    "%2f%C3",
    "путь",
    "x" * 300,
    *ODD,
    *(chr(code) for code in range(32, 127)),
]


@pytest.mark.parametrize("safe", ["", "/", ":@", "!$&'()*+,;=:@/?"])
async def test_quote_same_as_urllib(monty, safe):
    program = f"""
from uri import quote, unquote

[[quote(text, {safe!r}), unquote(quote(text, {safe!r}))] for text in {QUOTE!r}]
"""
    assert await monty(program) == [[urllib.parse.quote(text, safe=safe), text] for text in QUOTE]


async def test_quote_default_safe(monty):
    assert await monty("from uri import quote\nquote('a b/c?')") == urllib.parse.quote("a b/c?")


# urllib gives the same text for each of these values.
UNQUOTE = [
    "",
    "abc",
    "a%20b%2f%C3%A9",
    "%c3%a9",
    FACE_ESCAPE,
    "%D0%BF%D1%83%D1%82%D1%8C",
    "a+b",
    "%41%42",
    "%25",
    "100%25",
    "100%",
    "%",
    "%%",
    "%2",
    "%zz",
    "%25zz",
    "%2541",
    "%25%34%31",
    "%%41",
    "a%2Fb",
    "a%252Fb",
]


@pytest.mark.parametrize("text", UNQUOTE)
async def test_unquote_same_as_urllib(monty, text):
    assert await monty(f"from uri import unquote\nunquote({text!r})") == urllib.parse.unquote(text)


# urllib replaces bytes that are not UTF-8. `unquote` keeps them as %XX text.
NOT_UTF8 = [
    ("%FF", "%FF"),
    ("%ff", "%FF"),
    ("%C3", "%C3"),
    ("%E0%A4%A", "%E0%A4%A"),
    ("a%C3%A9%FFb", "aé%FFb"),
    ("%F0%9F%98", "%F0%9F%98"),
    ("%FF%F0%9F%98%80%C3", "%FF" + FACE + "%C3"),
    ("%C3%A9x%FF", "éx%FF"),
]


@pytest.mark.parametrize(("text", "expected"), NOT_UTF8)
async def test_unquote_not_utf8(monty, text, expected):
    assert await monty(f"from uri import unquote\nunquote({text!r})") == expected
