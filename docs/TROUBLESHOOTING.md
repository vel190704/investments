# Troubleshooting: a failed import, cold starts and the Render Free limits

For the admin. It needs the Render dashboard (Logs and Events) and nothing else. Never paste log lines that you
have not read into a chat or an issue. The app's lines carry only ids, counts, durations and error classes, but
check anyway.

**Contents:** 1 Reading a failed import · 2 What the messages on screen mean · 3 Cold starts · 4 Render Free
limits (measured) · 5 Still failing: checklist

## 1. Reading a failed import: from the request id to the log lines

Every error box shows a **request id** with a copy button, for example `HTTP 500 · request 4f1c2a9be0d1` or
`no response · request w3fa9c01b2d4e`. The browser creates an id for each request (ids starting with `w`) and
sends it. The backend adopts it, so the id can be found in the log even when the answer never reached the phone.

1. Copy the id from the error box.
2. Go to Render › the backend service › **Logs**, set the time range, and search for the id itself (for example
   `w3fa9c01b2d4e`). This works for both `LOG_FORMAT=kv` (`rid=…`) and `json` (`"rid": "…"`).
3. Read the lines for that id:

| You find | Meaning | Next step |
|---|---|---|
| `msg=import_stage op=preview stage=upload outcome=rejected status=400` (or 413) | The file was refused before parsing. The screen shows the reason: not .xlsx, old .xls, empty, not a real Excel file, or over 10 MB. | Fix the file as the message says. |
| `msg=import_stage op=preview stage=parse outcome=fatal` | A missing sheet or column, or a sheet the importer could not read. The screen names the sheet. | Compare the workbook with README › Excel format. |
| `msg=import_stage op=… stage=done outcome=row_errors errors=N` | Rows with problems. The screen lists the row numbers. | Fix those rows. Nothing is removed while errors exist. |
| `msg=import_stage op=confirm stage=done outcome=ok` | Confirm applied the file. | Nothing to fix. If the phone showed an error, the answer was lost on the way. Import history shows the run. |
| `msg=import_stage op=confirm stage=write outcome=fatal` or `outcome=error` | Writing failed, and the rows were rolled back. The line names the error class. | Retry once. If it repeats, look for `level=ERROR` lines just before it. |
| `msg=import_stage op=resolve stage=resolve` | The background identifier matching that runs after Confirm. `outcome=failed` or `problems=N` means NSE or AMFI could not be reached. | The import itself is fine. Matching runs again after the next import or refresh. |
| `msg=outbound source=EQUITY_L.csv host=nsearchives.nseindia.com … outcome=error error=ConnectTimeout` | A source download timed out. Also seen for `NAVAll.txt` on `www.amfiindia.com`. | It only affects matching and classification, not the import. |
| `msg=http_request method=POST path=/api/import/confirm status=500` with `level=ERROR` and a traceback | An unexpected server error. | The traceback names the code. Open an issue with the error class, never the data. |
| **Nothing at all for the id** | The request never reached the app. The server was asleep or starting, a deploy was restarting it, or the phone dropped the connection: screen locked, app switched, network changed. | See §3. Check Render › **Events** around that minute for a spin-up, a deploy or a restart. |

Useful searches without an id: `import_stage`, `outcome=fatal`, `level=ERROR`, `startup_catchup`, `outbound
source=NAVAll.txt`, `Application startup complete`, and `database dialect=` (printed once per start).

## 2. What the messages on screen mean

| On screen | Kind | What the app did |
|---|---|---|
| Banner "Still waiting for the server…" | slow | A request has been running for more than 3 s. Nothing is wrong yet. Keep the page open and the phone awake. |
| Banner "The server is waking up … Retrying automatically…" | cold start | It is really retrying: page loads (GET) and the import preview, for up to 90 s. |
| "Still failing after N s … request id …" | persistent failure | The retries are used up. Look up the id (§1). |
| "No answer from the server … may or may not have been saved" | no response on a write | A Confirm or another change is never resent automatically. Check Import history before trying again. |
| Message with `HTTP 5xx · request …` | server error | The app answered with an error. Look up the id. |
| Message with `HTTP 400/413/422` | validation | The app refused the input. The message or the preview's row list says why. |
| "Preview expired or not found … check Import history" (404) | used token | The preview token works once, for 24 hours. The file may already be applied. |

## 3. Cold starts

- Render Free spins the service down after 15 minutes without inbound traffic. The next request starts it again,
  which Render says takes about a minute. On top of that, the app starts in about 20 s at 0.1 CPU (measured with
  the image, migrations included).
- While the service spins up, Render answers with its own loading page. That page has no CORS headers, so a call
  from the frontend (another origin) fails in the browser as a network error with no status. The app treats that
  as a cold start: it retries reads and the import preview, and says so in the banner.
- A **Confirm** is not resent automatically, because it writes. If it gets no answer, check Import history first.
- After a wake, the app runs a start-up catch-up in the background: it refreshes prices for all held securities
  through yfinance and records missed days. On 0.1 CPU this slows the first minute or two of requests.
- The download cache (NSE lists, AMFI NAVAll.txt) lives on the instance's disk, which is lost on every restart and
  spin-down. The first identifier matching after a wake downloads everything again. Since this change it runs
  after Confirm has answered.
- Tip: open the app and wait for the dashboard before you upload. The preview then hits a warm server.

## 4. Render Free limits (measured locally with the production image)

Render documents for Free web services: 0.1 CPU and 512 MB RAM, spin-down after 15 minutes idle, about one minute
to spin up, and 750 free instance hours per month. Render staff and Render's own articles give 100 minutes as the
HTTP request limit, so Render does not cut a request after 30, 60 or 120 s. Next.js `proxyTimeout` (120 s) applies
only to the local dev proxy: deployed, the browser calls the backend directly (`NEXT_PUBLIC_API_URL`).

Measured with `docker run --cpus 0.1 --memory 512m` on the backend image, against Postgres, with a 19-row
workbook (18 KB):

| Step | Before this change | After |
|---|---|---|
| Container start until `/api/health` answers | 19.5-20 s | same |
| Preview | 1.6-1.7 s | 1.4-1.5 s |
| Confirm, sources reachable | 9 s, or 13 s during the start-up price refresh | 1.3-1.4 s. Matching then runs for about 12 s in the background. |
| Confirm, NSE/AMFI unreachable (connections hang) | **122 s**: four sequential 30 s connect timeouts, after the rows had already been committed | 0.8 s. The background step takes 121 s and logs `problems=2`. |
| Memory | about 100 MB idle, 141 MB peak, 169 MB with the start-up refresh in parallel. No OOM kill. | 124 MB peak, 177 MB with the start-up refresh. No OOM kill. |

Limits inside the app: 10 MB per request (`MAX_REQUEST_BYTES`) and per file, and 20 uploads per 10 minutes per
signed-in session (HTTP 429 with `Retry-After`). Source downloads have a `HTTP_TIMEOUT_SECONDS` (30 s) timeout
per connect or read, not in total.

## 5. Still failing: checklist

1. Copy the request id from the error box and search for it in the Render logs (§1).
2. No line for it: look at Render › Events for that minute (spin-up, deploy, restart, memory). Try again with the
   app already open and warm, and keep the phone screen on until the preview appears.
3. `import_stage … outcome=fatal`: the message on screen names the sheet or the stage. Fix the workbook.
4. `level=ERROR` with a traceback: note the error class and the route, and open an issue without any data.
5. Check that `NEXT_PUBLIC_API_URL` in Vercel (Production) is the Render backend's own `https://…onrender.com`
   origin, or your API domain, and not the Vercel site. The repo's `vercel.json` routes `/api/*` to a
   Vercel-hosted copy of the backend, which has Vercel's function limits, not Render's.
