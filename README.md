main.py            <- ALL features, commands, plans, texts. Future updates: edit ONLY this file.
core/              <- stable plumbing (do not touch for features)
  config.py          env variables
  database.py        Motor (async MongoDB) + background write-through
  cache.py           RAM cache (rules, index, sessions, msg-id map)
  loop_guard.py      self / reverse / multi-hop loop detection
  entities.py        text edits that keep Telegram entities (bold, links, emojis...) correct
  ratelimit.py       per-destination limiter, FloodWait propagation, TTL dedup
  health.py          aiohttp health server + self-ping
requirements.txt  render.yaml  .python-version  .env.example
