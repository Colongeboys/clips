#!/usr/bin/env python3
"""One-time helper to obtain the first TikTok refresh token.

Usage:
  1. Set env TIKTOK_CLIENT_KEY, TIKTOK_CLIENT_SECRET, TIKTOK_REDIRECT_URI.
  2. Run: python scripts/tiktok_auth.py url
     Open the printed URL, authorize, copy the ?code=... from the redirect.
  3. Run: python scripts/tiktok_auth.py exchange <code>
     Prints the refresh token. Save it as GitHub secret TIKTOK_REFRESH_TOKEN
     and (optionally) seed site storage via the daily pipeline.
"""
import os
import sys
import urllib.parse
import urllib.request
import json

CLIENT_KEY = os.environ.get("TIKTOK_CLIENT_KEY", "")
CLIENT_SECRET = os.environ.get("TIKTOK_CLIENT_SECRET", "")
REDIRECT = os.environ.get("TIKTOK_REDIRECT_URI", "https://example.com/callback")
SCOPE = os.environ.get("TIKTOK_SCOPE", "user.info.basic,video.publish")
AUTH_URL = "https://www.tiktok.com/v2/auth/authorize/"
TOKEN_URL = "https://open.tiktokapis.com/v2/oauth/token/"


def cmd_url():
    q = urllib.parse.urlencode({
        "client_key": CLIENT_KEY,
        "scope": SCOPE,
        "response_type": "code",
        "redirect_uri": REDIRECT,
        "state": "clips-daily",
    })
    print(AUTH_URL + "?" + q)


def cmd_exchange(code):
    data = urllib.parse.urlencode({
        "client_key": CLIENT_KEY,
        "client_secret": CLIENT_SECRET,
        "code": code,
        "grant_type": "authorization_code",
        "redirect_uri": REDIRECT,
    }).encode()
    req = urllib.request.Request(TOKEN_URL, data=data,
                                headers={"Content-Type": "application/x-www-form-urlencoded"},
                                method="POST")
    with urllib.request.urlopen(req, timeout=60) as r:
        resp = json.loads(r.read())
    print(json.dumps(resp, indent=2))
    d = resp.get("data", resp)
    if d.get("refresh_token"):
        print("\nREFRESH TOKEN (save as TIKTOK_REFRESH_TOKEN):\n" + d["refresh_token"])


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("usage: tiktok_auth.py url | exchange <code>")
        sys.exit(1)
    if sys.argv[1] == "url":
        cmd_url()
    elif sys.argv[1] == "exchange" and len(sys.argv) >= 3:
        cmd_exchange(sys.argv[2])
    else:
        print("unknown command")
        sys.exit(1)
