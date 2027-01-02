# Railway hosting

## First GitHub upload

1. Create an empty repository on GitHub.
2. Open Command Prompt in this project folder and run the commands shown by `update_github.bat` on its first run, replacing `YOUR_GITHUB_REPOSITORY_URL` with your repository URL. Sign in to GitHub when Git prompts you.
3. In Railway, create a project from that GitHub repository. Railway detects `railway.json` and starts the web server on its assigned port.
4. In Railway service settings, add a Volume mounted at `/data`. The app detects this mount automatically, so no `CRAFTLAND_DATA_DIR` variable is needed. This keeps uploaded accounts, counters, and the uploaded proxy pool across redeploys.
5. Set `CRAFTLAND_USER` and `CRAFTLAND_PASS` in Railway Variables to private, strong values. The server will not start on Railway until `CRAFTLAND_PASS` is set.
6. Generate a public Railway domain in the service's Networking settings.

Uploads are written to the detected data directory's `accounts.json` and `proxies.txt`; a mounted `/data` Volume keeps them through redeploys. At startup, the app merges the remote account store with the local backup by UID and restores local-only rows to the remote store. Each UID is assigned a stable proxy across the full pool, which spreads separate Railway services across different proxies without changing the login concurrency setting. Supabase can be used instead so account data is stored in the database and loaded again at app startup.

## Supabase account storage

1. Create a Supabase project and open its SQL Editor.
2. Run the SQL in `supabase_schema.sql` once. It creates a private `craftland_accounts_railway2` table with row-level security enabled and no public policies. This table keeps Railway-2 accounts separate from other apps using the same Supabase project.
3. In Railway service Variables, set `SUPABASE_SERVICE_ROLE_KEY` to the server-side service role key. This repository is pinned to the existing Supabase project URL. Keep the key private; never put it in GitHub or browser code. Set `SUPABASE_ACCOUNTS_TABLE=craftland_accounts_railway2`.
4. Redeploy the Railway app. On startup it loads accounts from `craftland_accounts_railway2`. Bulk uploads save new account rows there; banned-account and Delete All actions also update that table. If Supabase variables are absent, the app uses the JSON file store.

When enabling Supabase for an app that already has accounts in the JSON file, upload the account JSON/TXT once after setting the variables. Supabase becomes the source for the account list on subsequent starts.

After setup, run `update_github.bat` to commit and push changes. Railway deploys pushes automatically when its GitHub service is connected.

The `.gitignore` excludes `accounts.json`, `proxies.txt`, and runtime data so credentials and account lists are not uploaded. Upload account data through the app after the `/data` volume is mounted.

## Local Windows run

Run `run_ui.bat`, or use:

```bat
cd /d "C:\Users\Admin\Downloads\MIDX_EMPIRE_PROXY_BOT\CHINNU_CRATLAND_ALL2\ff-craftland-railway-2"
python ui_server.py --host 127.0.0.1 --port 8765
```

`requirements.txt` has no pinned versions, so Railway installs the listed packages during build.
