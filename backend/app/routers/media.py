from fastapi import HTTPException, Response

from ..config import config_manager
from ..services.media_store import MediaStore


def media_response(request, db, key, rel):
    inm = request.headers.get("if-none-match", "")
    result = MediaStore(db, config_manager.settings.index_share).read_with_etag(
        key, rel, if_none_match=inm
    )
    if not result:
        raise HTTPException(404, "缩略图不存在")
    data, etag = result
    headers = {"ETag": etag, "Cache-Control": "private, max-age=60, must-revalidate"}
    if data is None or inm == etag:
        return Response(status_code=304, headers=headers)
    return Response(data, media_type="image/webp", headers=headers)
