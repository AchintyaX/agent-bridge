# Dashboards

Two dashboards show every task, where it has got to, and what needs you. Both are read-mostly views over the same local [API](api.md): they can cancel a task, but submitting stays with your agent.

Progress comes from the notes the worker writes (`CHANGELOG.md` and `DECISIONS.md` in the task's docs folder), the task state, and the worker's activity log. Both update live as the worker writes.

## Terminal: `bridge tui`

```bash
bridge tui          # active tasks
bridge tui --all    # include finished ones
```

The main screen is a table of tasks with a coloured state, the harness, the title, the repo, the age and the latest note. Press ++enter++ on a row for the detail view: anything that needs you (with the exact action to take), the notes timeline, the spec, the verification results, the git branch and merge commit, and the worker's live activity.

| Key | Does |
|---|---|
| ++enter++ | Open the selected task |
| ++esc++ | Back to the list |
| ++c++ | Cancel the selected task (asks first; only for unfinished tasks) |
| ++a++ | Switch between active and all tasks |
| ++r++ | Refresh |
| ++o++ | Open the selected task in the web dashboard |
| ++q++ | Quit |

The header shows the connection: **live** while the event stream is up, **reconnecting** while it falls back to polling every 2 seconds, and **server down** if Bridge isn't running (run `bridge doctor`).

## Web: `bridge open`

```bash
bridge open              # the task list
bridge open t-1a2b3c4d   # straight to one task
```

`bridge open` signs your browser in and opens `http://127.0.0.1:7878/ui/`. The link it prints works once, within 60 seconds, and the session lasts 12 hours or until the server restarts. If the page says you're signed out, run `bridge open` again.

- **Task list.** Active or all tasks, each with a coloured state, the title, harness, repo and target branch, age, and the latest note. Tasks that need you are highlighted with the action to take, and the browser tab shows how many need you.
- **Task detail.** Linkable as `#/tasks/<task-id>`. Shows what needs you (with a copy button for the action), the notes timeline with `BLOCKED` entries highlighted, the spec, the verification results, the git details and the live activity log (the worker's messages and tool calls, tool calls that failed and why, and notices such as provider retries or the Pi guard's status). Unfinished tasks have a **Cancel** button with a confirm step.
- **Light and dark.** Follows your system setting; the toggle in the header overrides it.

The page loads nothing from the internet and runs under a strict content security policy. Text written by workers is always shown as plain text.

## Security

- Both dashboards talk only to `127.0.0.1`. The API refuses requests whose `Host` isn't a loopback name, which blocks DNS-rebinding attacks from web pages.
- The terminal dashboard uses the Bridge token from `~/.bridge/token`. The browser never sees that token: it gets an `HttpOnly`, `SameSite=Strict` session cookie, and cancelling also needs a CSRF header and a matching `Origin`.
- Workers can't use the dashboard API: requests carrying a worker token are refused.

Details: [Dashboard API](api.md).
