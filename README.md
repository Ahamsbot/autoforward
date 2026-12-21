# Telegram Forwarder Bot (Smart + Advance)

Python 3.11+, Kurigram (Pyrogram), MongoDB. Run: `pip install -r requirements.txt` then `python main.py`.

## Kaunsa feature kis file me (edit yahi karo)

| Feature | File |
|---|---|
| **ADMIN PANEL** menu | `admin/panel.py` |
| Premium (user request + admin approve + admin panel) | `admin/premium.py` |
| Admins setup (kaun admin hai, `ADMIN_IDS`) | `admin/admins.py` |
| Backup / Restore menu | `admin/backup_restore.py` |
| **USER PANEL** (/start, welcome, menu, profile, commands) | `user/panel.py` |
| Login (phone / 2FA / session) | `user/login.py` |
| Logout | `user/logout.py` |
| **ADVANCE** Step 1: Source ➜ Converter bot | `advance/step1_source_to_converter.py` |
| **ADVANCE** Step 2: Converter ➜ Engine channel | `advance/step2_converter_to_engine.py` |
| **ADVANCE** Step 3: Engine ➜ Destination channel | `advance/step3_engine_to_destination.py` |
| Advance: organisation list / rename / delete | `advance/organisations.py` |
| Advance: Engine Backup (step 2 ka part) | `advance/engine_backup.py` |
| Advance: buttons ka map (`ao:` / `af:`) | `advance/routes.py` |
| **SMART FORWARDING** home screen | `smart/smart_forwarding.py` |

### `shared/` = jo Smart aur Advance DONO use karte hain
`features.py` (header/footer/filters/media types) · `sources.py` · `channels.py` (channel dhoondna/link) · `power.py` (main ON/OFF) ·
`home.py` · `destinations.py` · `old_posts.py` · `old_schedule.py` · `batch_message.py` · `media_fx.py` · `chat_picker.py` ·
`common.py` · `input_prompts.py` · `sf_routes.py` (Smart/Advance screens ke buttons ka map `sf:`)

### Engine room (features nahi, kaam karne wale services) — inhe tab hi chhedo jab zarurat ho
`forwarding/` `dispatch/` `converter/` `pipeline/` `media/` `schedulers/` `backup/` `db/` `utils/` `core/guard.py` `main.py` `config.py`

### Font / emoji / button style
Poore bot ka font ek jagah se lagta hai: `utils/fonts.py` (small caps `sc()`) aur `utils/ui.py` (`btn`, `edit`, `send`).
Card look (`╭ ├ ╰` tree, autopay jaisa): `utils/card.py` (`tree()`), status block `utils/status.py`, profile/welcome `user/panel.py`.
Naya feature jodna ho: file banao, usme `register(router, scheduler)` likho, aur `core/register.py` ke `FEATURES` me daal do.

## Setup
1. `cp .env.example .env` aur bharo (`API_ID`, `API_HASH`, `BOT_TOKEN`, `MONGO_URI`, `ADMIN_IDS`).
2. MongoDB ko bot ke server ke **same region** me rakho (button speed ke liye important).
3. `python main.py`

## GitHub par daalna
```bash
cd forwarder_project
git init
git add .
git status            # check: ".env" list me NAHI dikhna chahiye
git commit -m "first commit"
git branch -M main
git remote add origin https://github.com/<username>/<repo>.git   # pehle GitHub par PRIVATE repo banao
git push -u origin main
```
Baad me change ke baad: `git add . && git commit -m "kya badla" && git push`.

## Deploy (Render / Railway / VPS)
* Start command: `python main.py` (Procfile bhi hai).
* Secrets (`API_ID`, `API_HASH`, `BOT_TOKEN`, `MONGO_URI`, `ADMIN_IDS` ...) dashboard ke **Environment** me daalo, repo me nahi.
* Render "Web Service" ho to `PORT` apne aap milta hai, bot health check serve karta hai. VPS par: `pm2 start "python main.py" --name forwarder` ya systemd.
* GitHub repo connect karo: har `git push` par auto-deploy.
