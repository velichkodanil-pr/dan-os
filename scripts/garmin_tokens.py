"""One-time Garmin login on YOUR computer → the GARMIN_TOKENS value for Railway.

Use it when Garmin refuses the login from Railway's servers (cloud IPs are
often blocked by Garmin's SSO) or when you prefer not to keep the Garmin
password in Railway at all.

    pip install "garminconnect>=0.3.22" curl_cffi
    python scripts/garmin_tokens.py

It asks for the e-mail, the password (hidden) and, if the account has 2FA, the
code Garmin sends. The token JSON is written to garmin_tokens.json next to
this script (only your user can read it). Copy its contents into the Railway
variable GARMIN_TOKENS of the dan-os service, then delete the file. DAN.OS
keeps the tokens encrypted and refreshes them itself; this is needed again
only if Garmin revokes the session.
"""
import getpass
import os
import sys

from garminconnect import Garmin


def main() -> int:
    email = input("Garmin e-mail: ").strip()
    password = getpass.getpass("Garmin password: ")
    g = Garmin(email, password, return_on_mfa=True)
    status, state = g.login()
    if status == "needs_mfa":
        code = input("Code from Garmin (e-mail / SMS): ").strip()
        g.resume_login(state, code)
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "garmin_tokens.json")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(g.client.dumps())
    print(f"OK — tokens saved to {path}. Put its contents into GARMIN_TOKENS in Railway, "
          "then delete the file.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
