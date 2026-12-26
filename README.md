# Student Overworking Prediction Portal

A bilingual (中文 / English) participant portal for collecting questionnaire data on student overworking. Built with FastAPI, Jinja2 and SQLite.

## Features

- Pseudonymous registration: participants receive an anonymous `SOP-...` token and set a password; no name or class is collected.
- Signed, HTTP-only cookie sessions.
- Preceding-factor and overworking-status questionnaires, plus a raffle / voucher flow, all stored against the anonymous token.
- Prediction page is intentionally locked.
- Admin console: participant records, deactivate/reactivate accounts, reset passwords, edit bilingual questionnaires (versioned, each submission stores a question snapshot), survey windows and raffle schedules (Asia/Singapore time), and Excel export of an ML-ready dataset.
- Language switch (`中 / EN`) in the top-right corner.

## Quick start

Requires Python 3.10+.

```sh
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt

export PORTAL_ADMIN_PASSWORD='choose-a-strong-password'   # recommended
./run.sh
```

Open <http://127.0.0.1:8001>. Use `PORT` to change the port and `PORTAL_PYTHON` to use a specific interpreter.

## Configuration

| Variable | Purpose | Default |
| --- | --- | --- |
| `PORTAL_ADMIN_USERNAME` | Admin login (entered as the token on the login page) | `admin` |
| `PORTAL_ADMIN_PASSWORD` | Admin password, used only when the admin account is first created | random, printed once to the console |
| `PORTAL_SESSION_SECRET` | Key used to sign session cookies | random, saved to `.session-secret` |

The SQLite database `portal.db` and `.session-secret` are created automatically on first run. Both are git-ignored — **never commit them**. Passwords are stored only as bcrypt hashes.

## Admin

Sign in from the normal login page with the admin username; admins are redirected to `/admin`. From there you can manage participants, questionnaires, survey windows, raffle access, and use **Export ML dataset Excel** to download an `.xlsx` workbook (`ML_Dataset` has one row per submission, joinable by `participant_id` and `window_id`; other sheets cover participants, raffle draws, voucher claims, windows, a data dictionary, value codes and questionnaire versions). Admin record pages show 50 rows per page up to 1,000 records; the Excel export contains everything.

## Security notes for deployment

- Set `PORTAL_ADMIN_PASSWORD` and `PORTAL_SESSION_SECRET` explicitly and serve over HTTPS.
- Back up `portal.db` yourself; it contains participant data and is not part of the repository.
- Review applicable data-protection and ethics requirements before collecting real participant data.

## License

Released under the [MIT License](LICENSE).

## Project layout

```
main.py          FastAPI app, database and routes
i18n.py          中 / EN translations
templates/       Jinja2 templates
static/          CSS
run.sh           Dev server launcher
```
