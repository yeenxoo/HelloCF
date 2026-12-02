# HelloCF

Discord bot：Codeforces / AtCoder 比賽提醒（資料來自 clist.by）。

- 設定：`config.toml`（提醒時間、比賽白名單）；提醒頻道和身分組由管理員用 `/init_setting` 設定，存在 `data/guilds.json`
- 密鑰：`.env`（discord_token、clist_username、clist_api_key）
- 指令：`/cf`、`/init_setting`
- 部署：`docker compose up -d --build`，改設定後 `docker compose restart`
