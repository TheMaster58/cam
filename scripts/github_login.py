"""Log in through a GitHub OAuth app (device flow) and save the token for `pytest -m live`.

    uv run python scripts/github_login.py <client id>

The app needs "Enable Device Flow". The token goes to CAM_TEST_GITHUB_TOKEN in .env, never to the screen.
"""

import re
import sys
import time
from pathlib import Path

import httpx

ENV_FILE = Path(__file__).parent.parent / ".env"
VARIABLE = "CAM_TEST_GITHUB_TOKEN"
SCOPES = "read:user user:email read:org"  # what Cognitest will ask for


def post(url: str, **data: str) -> dict[str, str]:
    response = httpx.post(url, data=data, headers={"Accept": "application/json"}, timeout=30)
    if response.status_code >= 500:
        response.raise_for_status()
    return response.json()


def fail(answer: dict[str, str]) -> None:
    sys.exit(f"GitHub refused: {answer.get('error')}: {answer.get('error_description', '')}")


def wait_for_token(client_id: str, start: dict[str, str]) -> str:
    interval, deadline = int(start["interval"]), time.monotonic() + int(start["expires_in"])
    while time.monotonic() < deadline:
        time.sleep(interval)
        answer = post(
            "https://github.com/login/oauth/access_token",
            client_id=client_id,
            device_code=start["device_code"],
            grant_type="urn:ietf:params:oauth:grant-type:device_code",
        )
        if token := answer.get("access_token"):
            print("Granted scopes:", answer.get("scope") or "(none)")
            return token
        if answer.get("error") == "slow_down":
            interval = int(answer.get("interval", interval + 5))
        elif answer.get("error") != "authorization_pending":
            fail(answer)
    sys.exit("The code expired. Run the script again.")


def save(token: str) -> None:
    text = ENV_FILE.read_text(encoding="utf-8") if ENV_FILE.exists() else ""
    line = f"{VARIABLE}={token}"
    text, replaced = re.subn(rf"^{VARIABLE}=.*$", line, text, flags=re.MULTILINE)
    if not replaced:
        text = f"{text.rstrip()}\n{line}\n".lstrip()
    ENV_FILE.write_text(text, encoding="utf-8")


def main() -> None:
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    client_id = sys.argv[1]
    start = post("https://github.com/login/device/code", client_id=client_id, scope=SCOPES)
    if "device_code" not in start:
        fail(start)
    minutes = int(start["expires_in"]) // 60
    print(
        f"Open {start['verification_uri']} and enter {start['user_code']} (valid {minutes} minutes)",
        flush=True,
    )
    token = wait_for_token(client_id, start)
    save(token)
    print(f"Saved a {token[:4]}... token as {VARIABLE} in .env")


if __name__ == "__main__":
    main()
