from hashlib import blake2b

from fastapi import Response
from fastapi.responses import FileResponse


def media_response(request, *, media=None, path=None):
    private = "private, max-age=0, must-revalidate"
    if media is not None:
        digest = media["sha256"] or blake2b(media["data"], digest_size=16).hexdigest()
    else:
        st = path.stat()
        digest = f"{st.st_size}-{st.st_mtime_ns}"
    headers = {"ETag": f'"{digest}"', "Cache-Control": private}
    if request.headers.get("if-none-match") == headers["ETag"]:
        return Response(status_code=304, headers=headers)
    if media is not None:
        return Response(media["data"], media_type="image/webp", headers=headers)
    headers["Cache-Control"] = "public, max-age=3600"
    return FileResponse(str(path), media_type="image/webp", headers=headers)
