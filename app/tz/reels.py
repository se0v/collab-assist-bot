import re
from dataclasses import dataclass

from .links import clean_url, code_from_pk

CODE = re.compile(r"^[A-Za-z0-9_-]{5,20}$")
VIEW_KEYS = ("play_count", "view_count", "ig_play_count", "video_view_count", "video_play_count")
MEDIA_KEYS = ("pk", "id", "media_type", "product_type", "taken_at", "play_count", "video_versions", "clips_metadata", "is_video")


@dataclass
class Reel:
    code: str
    views: int = 0
    author: str = ""
    caption: str = ""
    video: bool | None = None
    hint: str = ""
    likes: int | None = None

    @property
    def url(self) -> str:
        return clean_url(self.code)


def to_int(value) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def media_code(node: dict) -> str:
    for key in ("code", "shortcode"):
        code = node.get(key)
        if isinstance(code, str) and CODE.match(code):
            return code
    if node.get("media_type") is None and node.get("product_type") is None:
        return ""
    pk = str(node.get("pk") or node.get("id") or "").split("_")[0]
    if pk.isdigit() and len(pk) >= 15:
        return code_from_pk(pk)
    return ""


def media_caption(node: dict) -> str:
    caption = node.get("caption")
    if isinstance(caption, dict):
        caption = caption.get("text")
    if not caption:
        edges = (node.get("edge_media_to_caption") or {}).get("edges") or []
        if edges and isinstance(edges[0], dict):
            caption = (edges[0].get("node") or {}).get("text")
    return str(caption or "").replace("\n", " ")


def media_author(node: dict) -> str:
    for key in ("user", "owner"):
        user = node.get(key)
        if isinstance(user, dict) and user.get("username"):
            return str(user["username"])
    return ""


def media_likes(node: dict) -> int | None:
    for value in (node.get("like_count"), (node.get("edge_liked_by") or {}).get("count"), (node.get("edge_media_preview_like") or {}).get("count")):
        if isinstance(value, int) and value >= 0:
            return value
    return None


def collect_media(node, found: dict[str, Reel]):
    if isinstance(node, dict):
        code = media_code(node)
        if code and any(key in node for key in MEDIA_KEYS) and node.get("media_type") not in (1, 8):
            found.setdefault(code, Reel(
                code=code,
                views=max(to_int(node.get(key)) for key in VIEW_KEYS),
                author=media_author(node),
                caption=media_caption(node),
                video=True,
                likes=media_likes(node),
            ))
        for value in node.values():
            collect_media(value, found)
    elif isinstance(node, list):
        for value in node:
            collect_media(value, found)
