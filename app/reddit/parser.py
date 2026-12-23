import re

SOURCE_PATTERN = re.compile(
    r"reddit\.com/(?P<kind>user|u|r)/(?P<name>[A-Za-z0-9_-]+)",
    re.IGNORECASE,
)


def parse_reddit_url(url):
    """Return ("user"|"subreddit", lowercase name) or None."""
    match = SOURCE_PATTERN.search(url or "")
    if not match:
        return None

    kind = "subreddit" if match.group("kind").lower() == "r" else "user"
    return kind, match.group("name").lower()


def parse_reddit_urls(urls):
    sources = []
    for url in urls or []:
        source = parse_reddit_url(url)
        if source and source not in sources:
            sources.append(source)
    return sources


PREFIX_PATTERN = re.compile(r"^/?(?:(r)|(u|user))/([A-Za-z0-9_-]+)/?$", re.IGNORECASE)
MENTION_PATTERN = re.compile(r"^@([A-Za-z0-9_-]+)$")
BARE_NAME_PATTERN = re.compile(r"^/?([A-Za-z0-9_-]+)/?$")
MULTI_URL_PATTERN = re.compile(r"reddit\.com/(?:u|user)/([A-Za-z0-9_-]+)/m/([A-Za-z0-9_-]+)", re.IGNORECASE)
MULTI_SHORT_PATTERN = re.compile(r"^/?m/([A-Za-z0-9_-]+)/([A-Za-z0-9_-]+)/?$", re.IGNORECASE)


def parse_source_input(text):
    """Return ("subreddit"|"user"|"multireddit", lowercase name) from user input.

    Multireddit source names are stored as "owner/multiname".
    Accepts full Reddit URLs, r/NAME, u/NAME, user/NAME, @NAME, m/OWNER/NAME, or a bare
    NAME (subreddit). Raises ValueError when it is not a subreddit, user or multireddit.
    """
    value = (text or "").strip()
    if not value:
        raise ValueError("Enter a subreddit (r/name), user (u/name) or multireddit (m/owner/name)")

    match = MULTI_URL_PATTERN.search(value) or MULTI_SHORT_PATTERN.match(value)
    if match:
        owner, name = match.group(1).lower(), match.group(2)
        if owner == "me":
            raise ValueError(
                "Use the full multireddit URL with your username: https://www.reddit.com/user/USERNAME/m/NAME/"
            )
        return "multireddit", f"{owner}/{name}"

    if re.search(r"reddit\.com/me/m/", value, re.IGNORECASE):
        raise ValueError(
            "Use the full multireddit URL with your username: https://www.reddit.com/user/USERNAME/m/NAME/"
        )

    source = parse_reddit_url(value)
    if source:
        return source

    match = PREFIX_PATTERN.match(value)
    if match:
        kind = "subreddit" if match.group(1) else "user"
        return kind, match.group(3).lower()

    match = MENTION_PATTERN.match(value)
    if match:
        return "user", match.group(1).lower()

    bare = BARE_NAME_PATTERN.match(value)
    if bare:
        return "subreddit", bare.group(1).lower()

    raise ValueError(f"Not a subreddit or user: {value[:100]}")


# Post links: /r/SUB/comments/ID, /user/NAME/comments/ID, /comments/ID, /gallery/ID, redd.it/ID.
POST_PATTERN = re.compile(
    r"^(?:[a-z0-9-]+\.)?reddit\.com/(?:(?:r|u|user)/[^/?#]+/)?(?:comments|gallery)/(?P<id>[a-z0-9]+)"
    r"|^redd\.it/(?P<short_id>[a-z0-9]+)",
    re.IGNORECASE,
)
# Share links from the Reddit app (/r/SUB/s/CODE); the post ID is only known after following the redirect.
SHARE_PATTERN = re.compile(r"^(?:[a-z0-9-]+\.)?reddit\.com(?P<path>/(?:r|u|user)/[^/?#]+/s/[a-z0-9]+)", re.IGNORECASE)
MEDIA_HOSTS = ("i.redd.it", "v.redd.it", "preview.redd.it")


def parse_post_url(url):
    """Return (reddit_id or None, URL for gallery-dl). Raises ValueError for links that are not a Reddit post.

    reddit_id is "t3_<id>" like in the RSS feed; it is None for share links.
    """
    text = (url or "").strip()
    bare = re.sub(r"^https?://", "", text, flags=re.IGNORECASE)

    if bare.lower().split("/")[0] in MEDIA_HOSTS:
        raise ValueError("Direct media link; share the Reddit post link instead")

    match = POST_PATTERN.match(bare)
    if match:
        post_id = (match.group("id") or match.group("short_id")).lower()
        return f"t3_{post_id}", f"https://www.reddit.com/comments/{post_id}/"

    match = SHARE_PATTERN.match(bare)
    if match:
        return None, "https://www.reddit.com" + match.group("path")

    raise ValueError(f"Not a Reddit post link: {text[:200] or '(empty)'}")
