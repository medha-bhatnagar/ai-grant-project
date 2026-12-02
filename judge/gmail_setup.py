"""One-time Gmail sign-in, so the app can send email from a Gmail account.

Run this on your OWN PC (it opens a browser), not on the VM:

    python judge/gmail_setup.py path\\to\\client_secret.json

client_secret.json is the file you download from Google Cloud after making an OAuth client
(type "Desktop app"). Sign in with the Gmail account the emails should come from and allow
"Send email on your behalf". This prints four lines to put in the .env file on the VM.

Only the gmail.send permission is asked for: the app can send email, but can't read the inbox.
Uses only Python's standard library, so there's nothing to install.
"""

import http.server
import json
import secrets
import sys
import urllib.error
import urllib.parse
import urllib.request
import webbrowser

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
SCOPE = "https://www.googleapis.com/auth/gmail.send"


def main():
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    try:
        with open(sys.argv[1], encoding="utf-8") as f:
            info = json.load(f)
    except (OSError, json.JSONDecodeError) as e:
        sys.exit(f"Couldn't read {sys.argv[1]}: {e}")
    client = info.get("installed") or info.get("web")
    if not client:
        sys.exit("That file doesn't look like an OAuth client file. Download it again from Google Cloud "
                 "(Credentials > your OAuth client > Download JSON). The client type should be 'Desktop app'.")
    client_id, client_secret = client["client_id"], client["client_secret"]

    state = secrets.token_urlsafe(16)
    result = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            if "code" not in query and "error" not in query:
                self.send_response(404)
                self.end_headers()
                return
            result.update({k: v[0] for k, v in query.items()})
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(b"<h2>Done. You can close this tab and go back to the terminal.</h2>")

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    redirect_uri = f"http://127.0.0.1:{server.server_port}"
    url = AUTH_URL + "?" + urllib.parse.urlencode({
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": SCOPE,
        "access_type": "offline",     # gives a refresh token the VM can keep using
        "prompt": "consent",
        "state": state,
    })
    print("Opening your browser to sign in to Gmail. If it doesn't open, paste this link into it:\n")
    print(url + "\n")
    webbrowser.open(url)
    while "code" not in result and "error" not in result:
        server.handle_request()
    server.server_close()

    if "error" in result:
        sys.exit(f"Google sign-in was cancelled or failed: {result['error']}")
    if result.get("state") != state:
        sys.exit("The sign-in reply didn't match this request. Run the script again.")

    data = urllib.parse.urlencode({
        "code": result["code"],
        "client_id": client_id,
        "client_secret": client_secret,
        "redirect_uri": redirect_uri,
        "grant_type": "authorization_code",
    }).encode()
    try:
        with urllib.request.urlopen(urllib.request.Request(TOKEN_URL, data=data), timeout=20) as resp:
            tokens = json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        sys.exit(f"Google refused the sign-in code ({e.code}): {e.read().decode(errors='ignore')[:300]}")

    refresh = tokens.get("refresh_token")
    if not refresh:
        sys.exit("Google didn't send a refresh token. Remove this app's access at "
                 "https://myaccount.google.com/permissions and run the script again.")

    sender = input("\nSigned in. Which Gmail address did you sign in with? ").strip()
    print("\nPut these four lines in the .env file on the VM (never on GitHub):\n")
    print(f"GMAIL_SENDER={sender}")
    print(f"GMAIL_CLIENT_ID={client_id}")
    print(f"GMAIL_CLIENT_SECRET={client_secret}")
    print(f"GMAIL_REFRESH_TOKEN={refresh}")


if __name__ == "__main__":
    main()
