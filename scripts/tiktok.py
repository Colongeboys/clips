#!/usr/bin/env python3
"""TikTok Content Posting API helpers for the daily pipeline.

Uses the official Direct Post flow (video.publish scope). Tokens are OAuth 2.0:
access tokens are short-lived, refresh tokens rotate and must be persisted.
"""
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request

TOKEN_URL = "https://open.tiktokapis.com/v2/oauth/token/"
CREATOR_INFO_URL = "https://open.tiktokapis.com/v2/post/publish/creator_info/query/"
INIT_URL = "https://open.tiktokapis.com/v2/post/publish/video/init/"
STATUS_URL = "https://open.tiktokapis.com/v2/post/publish/status/fetch/"


def _form_post(url, data):
    body = urllib.parse.urlencode(data).encode()
    req = urllib.request.Request(url, data=body,
                                headers={"Content-Type": "application/x-www-form-urlencoded"},
                                method="POST")
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read())


def _json_post(url, data, access_token):
    body = json.dumps(data).encode()
    req = urllib.request.Request(url, data=body, method="POST", headers={
        "Content-Type": "application/json; charset=UTF-8",
        "Authorization": "Bearer " + access_token,
    })
    with urllib.request.urlopen(req, timeout=120) as r:
        return json.loads(r.read())


def _check(resp):
    err = resp.get("error") if isinstance(resp, dict) else None
    if isinstance(err, dict):
        code = err.get("code")
        if code not in (None, "ok", 0, "0"):
            raise RuntimeError("TikTok error %s: %s" % (code, err.get("message") or err))
    return resp.get("data", resp) if isinstance(resp, dict) else resp


def refresh_access_token(client_key, client_secret, refresh_token):
    resp = _form_post(TOKEN_URL, {
        "client_key": client_key,
        "client_secret": client_secret,
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
    })
    data = _check(resp)
    if not data.get("access_token"):
        raise RuntimeError("TikTok token refresh returned no access token: %s" % resp)
    return data


def creator_info(access_token):
    resp = _json_post(CREATOR_INFO_URL, {}, access_token)
    return _check(resp)


def init_video(access_token, title, privacy, video_size, chunk_size, total_chunks):
    body = {
        "post_info": {
            "title": title,
            "privacy_level": privacy,
            "disable_duet": False,
            "disable_stitch": False,
            "disable_comment": False,
            "video_cover_timestamp_ms": 1000,
        },
        "source_info": {
            "source": "FILE_UPLOAD",
            "video_size": video_size,
            "chunk_size": chunk_size,
            "total_chunk_count": total_chunks,
        },
    }
    resp = _json_post(INIT_URL, body, access_token)
    data = _check(resp)
    if not data.get("publish_id") or not data.get("upload_url"):
        raise RuntimeError("TikTok init returned no publish_id/upload_url: %s" % resp)
    return data


def upload_chunk(upload_url, data, start, total):
    end = start + len(data) - 1
    req = urllib.request.Request(upload_url, data=data, method="PUT", headers={
        "Content-Type": "video/mp4",
        "Content-Length": str(len(data)),
        "Content-Range": "bytes %d-%d/%d" % (start, end, total),
    })
    with urllib.request.urlopen(req, timeout=300) as r:
        if r.status not in (200, 201, 206):
            raise RuntimeError("TikTok chunk upload HTTP %d" % r.status)
        return r.status


def fetch_status(access_token, publish_id):
    resp = _json_post(STATUS_URL, {"publish_id": publish_id}, access_token)
    return _check(resp)


def post_clip(access_token, path, title, privacy, poll_timeout=300):
    size = os.path.getsize(path)
    if size <= 64 * 1024 * 1024:
        chunk_size = size
        total_chunks = 1
    else:
        chunk_size = 10 * 1024 * 1024
        total_chunks = (size + chunk_size - 1) // chunk_size
    init = init_video(access_token, title, privacy, size, chunk_size, total_chunks)
    publish_id = init["publish_id"]
    upload_url = init["upload_url"]

    with open(path, "rb") as f:
        offset = 0
        idx = 0
        while offset < size:
            if idx < total_chunks - 1:
                n = chunk_size
            else:
                n = size - offset
            data = f.read(n)
            if not data:
                break
            upload_chunk(upload_url, data, offset, size)
            offset += len(data)
            idx += 1

    deadline = time.time() + poll_timeout
    while time.time() < deadline:
        st = fetch_status(access_token, publish_id)
        status = st.get("status")
        if status == "PUBLISH_COMPLETE":
            return {"publish_id": publish_id, "status": status}
        if status in ("FAILED", "PUBLISH_FAILED"):
            raise RuntimeError("TikTok publish failed: %s" % (st.get("fail_reason") or st))
        time.sleep(5)
    raise RuntimeError("TikTok publish timed out for %s" % publish_id)
