# Putting the CV Screener on Vercel

About 30 minutes. You need a GitHub account and a Vercel account. Vercel's free Hobby plan is for
personal, non-commercial use, so company recruitment needs **Vercel Pro**.

## 1. Put the code on GitHub

1. Unzip `cv-screener-vercel.zip`.
2. On github.com, create a new repository. Set it to **Private**.
3. Choose **uploading an existing file** and drag in everything inside the `cv-screener-vercel` folder
   (`app`, `static`, `server.py`, `requirements.txt`, `vercel.json` and the rest). Commit.
   `server.py` must be at the top level, not inside another folder. Files starting with a dot may be
   hidden on a Mac: press Cmd + Shift + . to show them.

## 2. Create the project on Vercel

1. vercel.com > **Add New > Project** > import the repository.
2. Leave the detected settings as they are (FastAPI) and click **Deploy**.
3. Open the address. A page titled **Almost there** lists what is missing. That is expected.

## 3. Add the database

1. In the project, open **Storage** > create a **Neon** Postgres database.
2. Region: pick the one closest to the project's function region. Vercel's default is Washington, D.C. (`iad1`).
3. Connect it to this project for **Production**. This adds `DATABASE_URL` for you.

The app creates its own tables. The CV files are stored in this database too, so watch its size:
1 GB holds roughly 2,000 CVs of 500 KB each.

## 4. Add the settings

**Settings > Environment Variables**, for **Production**. Type these in yourself, and don't send them by chat or email.

| Name | Value |
|---|---|
| `APP_PASSWORD` | The team's login password. At least 12 characters; use a long, new one |
| `ENCRYPTION_KEY` | Random text, at least 24 characters. Keep a copy and **never change it** |
| `CRON_SECRET` | Random letters and numbers, at least 16 characters |
| `ANTHROPIC_API_KEY` | Your Claude API key from platform.claude.com |

To make random text: `openssl rand -hex 24` in a terminal, or a password manager.

Then **Deployments** > the latest one > **Redeploy**. Settings only take effect after a redeploy.

## 5. Set up the app

Open the address. Any username works, with your `APP_PASSWORD`.

1. **Admin > Vacancies**: add one role and its scoring matrix.
2. **Screening > Upload CVs**: upload 2 or 3 real CVs. Check that the scores and reasons make sense before going further.
3. **Admin > CV mailboxes**: add the inbox and click **Test**.
4. **Admin > WhatsApp invites**: enter the Phone number ID, Business Account ID, access token and **App secret**,
   choose the approved template, and fill in Message details.
5. **WhatsApp webhook** (Meta app > WhatsApp > Configuration): use the callback URL and verify token shown in Admin,
   and subscribe to **messages**. Save the App secret first: without it the app refuses Meta's updates.
6. Send yourself a test invite. Automatic sending is off until you switch it on.

## Automatic inbox checks

`vercel.json` checks the inbox once a day at 02:00 UTC, which works on every plan. On Pro, to check every
30 minutes, change `"0 2 * * *"` to `"*/30 * * * *"` and commit. New CVs cost money to score, so test first.

## Good to know

- **Uploads:** 4 MB per file. Larger CVs can still arrive by email, up to 15 MB.
- **Keep a Screening page open during a big batch.** If everyone closes it, scoring pauses and carries on
  when someone opens the page, or at the next scheduled check.
- **Backups:** everything is in the database. Turn on backups there, or export regularly.
- **Data from the old version** is not included. This one starts empty.
- **Shared password:** everyone uses the same login, and there is no record of who did what.

## If something goes wrong

| Problem | Fix |
|---|---|
| "Almost there" page | Add the settings it lists, then redeploy |
| 500 error | Project > Logs. Usually the database isn't connected to Production |
| Asks for the password again and again | Wrong `APP_PASSWORD`, or not redeployed since changing it |
| "ENCRYPTION_KEY has changed" | Put the old key back, or enter the mailbox and WhatsApp passwords again |
| A CV shows Error | Open it to see why, then click Screen again. Check your Claude credit |
| Webhook won't verify | Copy the verify token from Admin again, with no spaces |
| Scheduled check returns 401 | `CRON_SECRET` is missing, or not redeployed since it was added |
