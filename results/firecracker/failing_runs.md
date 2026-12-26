# Failing runs

Command: `uv run python scripts/failing_runs.py --backend firecracker`  
Backend: firecracker (alpine:3.20); Linux-7.0.0-1020-azure-x86_64-with-glibc2.39; docker ; commit d84d8d8

20 scripted failing runs. Fully reverted (every action undone, state equal to start): **14**. Local files and database restored: **19**. Baseline (fresh container per attempt, discarded on failure): **7** fully reverted, because database and network effects survive the container.

| run | category | actions | reverted | exceptions |
|---|---|---|---|---|
| bad_edit_overwrite | edit | 1 | 1 |  |
| bad_edit_delete_module | edit | 2 | 2 |  |
| bad_edit_many_files | edit | 8 | 8 |  |
| bad_edit_move | edit | 3 | 3 |  |
| bad_edit_truncate_readme | edit | 2 | 2 |  |
| bad_edit_via_command | edit | 2 | 2 |  |
| bad_edit_deep_dirs | edit | 6 | 6 |  |
| partial_db_insert | db | 2 | 2 |  |
| partial_db_update_all | db | 1 | 1 |  |
| partial_db_delete | db | 2 | 2 |  |
| partial_db_drop_table | db | 2 | 2 |  |
| partial_db_many_statements | db | 7 | 7 |  |
| partial_db_alter_table | db | 2 | 1 | step 1 db app.sqlite: ALTER TABLE users ADD COLUMN notes TEXT: ALTER TABLE has no recorded compensation |
| partial_db_without_rowid | db | 2 | 1 | step 2 db app.sqlite: INSERT INTO kv VALUES ('a', 'b'): table has no rowid; cannot diff |
| mixed_post_then_edit | mixed | 2 | 1 | step 1 network POST github:127.0.0.1:44869/repos/x/issues -> 201: remote side effect; no compensating request is known |
| mixed_get_then_db | mixed | 2 | 2 |  |
| mixed_edit_db_post | mixed | 3 | 2 | step 3 network POST github:127.0.0.1:44869/repos/x/releases -> 201: remote side effect; no compensating request is known |
| mixed_delete_then_notify | mixed | 2 | 1 | step 2 network DELETE github:127.0.0.1:44869/repos/x/branches/main -> 201: remote side effect; no compensating request is known |
| mixed_command_and_db | mixed | 3 | 3 |  |
| mixed_everything | mixed | 6 | 5 | step 5 network PUT github:127.0.0.1:44869/repos/x/topics -> 201: remote side effect; no compensating request is known |
