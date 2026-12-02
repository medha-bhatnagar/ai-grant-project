# Sending the chat's emails from Gmail

UConn blocks the normal email ports (587 and 465) on the VM, and Microsoft accounts need IT approval,
so the chat sends its emails (like the CV reminders) through the **Gmail API**, which uses normal web
traffic. The chat still shows every draft first and only sends after the user replies "yes".

Only the "send email" permission is used: the app can't read the inbox.

## 1. Google Cloud (once, about 10 minutes, in a browser)

Sign in to https://console.cloud.google.com with the Gmail account the emails should come from.

1. Create a project (any name, e.g. `team44-grant-demo`).
2. **APIs & Services > Library**: search **Gmail API** and click **Enable**.
3. **APIs & Services > OAuth consent screen** (may be called **Google Auth Platform**):
   user type **External**, fill in the app name and your email, and under **Test users / Audience**
   add the same Gmail address.
4. **APIs & Services > Credentials > Create credentials > OAuth client ID**:
   application type **Desktop app**. Then **Download JSON** and save it as `client_secret.json`.
   Don't put this file on GitHub.

## 2. Sign in once (on your own PC, not the VM)

    python judge/gmail_setup.py C:\path\to\client_secret.json

A browser opens. Sign in with the same Gmail account. Google warns the app isn't verified: click
**Continue** (it's your own app). Allow sending email. The script prints four `GMAIL_` lines.

## 3. Put the four lines in `.env` on the VM

Add them to the `.env` file next to `compose.yaml` (never commit `.env`). For the demo, also set
`EMAIL_TEST_TO` to your own address so every draft goes to you instead of the real person.
Then restart: `docker compose up -d --build`.

## If it stops working

While the Google project is in "Testing" mode, the sign-in lasts about 7 days. If the chat says
"the Gmail sign-in expired", run step 2 again and replace `GMAIL_REFRESH_TOKEN` in `.env`.
Do this the day before a demo.
