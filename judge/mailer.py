"""Sending the emails the chat drafted, only after the user approved them (see Judge in judge.py).

Two ways to send, picked automatically:

1. Gmail (used on the VM). Sends through the Gmail API over normal web traffic (HTTPS), because UConn
   blocks the usual email ports (587 and 465) on the VM. Turned on when GMAIL_REFRESH_TOKEN is set.
   Set these in .env (never commit them):
       GMAIL_SENDER          the Gmail address the emails come from
       GMAIL_CLIENT_ID       from the Google Cloud OAuth client
       GMAIL_CLIENT_SECRET   from the Google Cloud OAuth client
       GMAIL_REFRESH_TOKEN   made once by running judge/gmail_setup.py on your own PC
   Only the "send email" permission is requested, so this can't read anyone's inbox.

2. Classic Outlook desktop app (a Windows PC signed in with a UConn account). Used when Gmail isn't set up.
"""

import base64
import json
import os
import urllib.error
import urllib.parse
import urllib.request
from email.message import EmailMessage

TOKEN_URL = "https://oauth2.googleapis.com/token"
SEND_URL = "https://gmail.googleapis.com/gmail/v1/users/me/messages/send"


class MailError(RuntimeError):
    pass


def send(to, subject, body, reply_to=None):
    """Send one plain-text email. Returns the address it was sent from. reply_to: where answers go (the signed-in
    person), since every email leaves from the one app account."""
    if not to or "@" not in to:
        raise MailError("no email address to send to")
    if os.environ.get("GMAIL_REFRESH_TOKEN", "").strip():
        return _send_gmail(to, subject, body, reply_to)
    return _send_outlook(to, subject, body)


# ---------------------------------------------------------------------------- Gmail

def _gmail_settings():
    names = ("GMAIL_SENDER", "GMAIL_CLIENT_ID", "GMAIL_CLIENT_SECRET", "GMAIL_REFRESH_TOKEN")
    values = {n: os.environ.get(n, "").strip() for n in names}
    missing = [n for n, v in values.items() if not v]
    if missing:
        raise MailError(f"Gmail sending is half set up. Missing in .env: {', '.join(missing)}")
    return values


def _post(url, data, headers):
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        detail = e.read().decode(errors="ignore")[:300]
        raise MailError(f"Google answered {e.code}: {detail}") from None
    except urllib.error.URLError as e:
        raise MailError(f"couldn't reach Google ({e.reason})") from None


def _access_token(s):
    """Trade the long-lived refresh token for a short-lived access token."""
    data = urllib.parse.urlencode({
        "client_id": s["GMAIL_CLIENT_ID"],
        "client_secret": s["GMAIL_CLIENT_SECRET"],
        "refresh_token": s["GMAIL_REFRESH_TOKEN"],
        "grant_type": "refresh_token",
    }).encode()
    try:
        result = _post(TOKEN_URL, data, {"Content-Type": "application/x-www-form-urlencoded"})
    except MailError as e:
        if "invalid_grant" in str(e):
            raise MailError("the Gmail sign-in expired. Run judge/gmail_setup.py again on your PC and put the "
                            "new GMAIL_REFRESH_TOKEN in .env") from None
        raise
    token = result.get("access_token")
    if not token:
        raise MailError("Google didn't return an access token")
    return token


def build_message(sender, to, subject, body, reply_to=None):
    """The email in the format the Gmail API expects (base64url text)."""
    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = to
    if reply_to and "@" in reply_to:
        msg["Reply-To"] = reply_to
    msg["Subject"] = subject
    msg.set_content(body)
    return base64.urlsafe_b64encode(msg.as_bytes()).decode()


def _send_gmail(to, subject, body, reply_to=None):
    s = _gmail_settings()
    token = _access_token(s)
    raw = build_message(s["GMAIL_SENDER"], to, subject, body, reply_to)
    _post(SEND_URL, json.dumps({"raw": raw}).encode(),
          {"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
    return s["GMAIL_SENDER"]


# ---------------------------------------------------------------------------- Outlook (Windows PC only)

def _send_outlook(to, subject, body):
    try:
        import pythoncom
        import win32com.client
    except ImportError:
        raise MailError("email isn't set up here. On the VM, set the GMAIL_ settings in .env "
                        "(see judge/mailer.py); on a Windows PC, classic Outlook also works")
    pythoncom.CoInitialize()          # the web server answers on worker threads
    try:
        try:
            outlook = win32com.client.Dispatch("Outlook.Application")
            session = outlook.GetNamespace("MAPI")
            accounts = [session.Accounts.Item(i + 1).SmtpAddress for i in range(session.Accounts.Count)]
        except Exception as e:
            raise MailError(f"classic Outlook isn't ready ({e}). Open classic Outlook once and sign in with "
                            f"your UConn account.")
        if not accounts:
            raise MailError("classic Outlook has no email account. Open classic Outlook and sign in with your "
                            "UConn account first.")
        mail = outlook.CreateItem(0)   # 0 = an email
        mail.To = to
        mail.Subject = subject
        mail.Body = body
        mail.Send()
        return accounts[0]
    finally:
        pythoncom.CoUninitialize()
