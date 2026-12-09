"""Optional read-only Textual dashboard."""

import time

from . import attempts, workspace


def create(repo):
    try:
        from rich.text import Text
        from textual.app import App, ComposeResult
        from textual.containers import Horizontal, Vertical, VerticalScroll
        from textual.widgets import DataTable, Footer, Header, Static
    except ImportError as error:
        raise ValueError("Install Agent Runner's tui extra for the interactive dashboard") from error

    class Dashboard(App):
        TITLE = "Agent Runner"
        BINDINGS = [("q", "quit", "Quit"), ("r", "refresh_status", "Refresh")]
        CSS = """
        Screen { layout: vertical; }
        #progress { padding: 0 1; height: 2; }
        #main { height: 1fr; }
        #jobs { width: 3fr; }
        #details { width: 2fr; min-width: 20; border-left: solid $accent; }
        #selection, #quota, #issues { height: auto; padding: 1; }
        """

        def __init__(self):
            super().__init__()
            self._data = {}
            self._selected = None
            self._last_rows = None

        def compose(self) -> ComposeResult:
            yield Header()
            yield Static(id="progress")
            with Horizontal(id="main"):
                with Vertical(id="jobs"):
                    yield DataTable(id="job-table", cursor_type="row")
                with VerticalScroll(id="details"):
                    yield Static(id="selection")
                    yield Static(id="quota")
                    yield Static(id="issues")
            yield Footer()

        def on_mount(self):
            table = self.query_one("#job-table", DataTable)
            table.add_columns("Job", "State", "Provider", "Attempt", "Elapsed")
            self.action_refresh_status()
            self.set_interval(2, self.action_refresh_status)

        def action_refresh_status(self):
            try:
                data = workspace.state(repo, workspace.read_settings(repo))
            except (OSError, ValueError) as error:
                self.query_one("#progress", Static).update(Text(f"Status unavailable · {error}"))
                return
            self._data = {job["id"]: job for job in data["jobs"]}
            table = self.query_one("#job-table", DataTable)
            rows = []
            for job in data["jobs"]:
                active = data["workers"].get(job["id"])
                elapsed = f"{max(0, int(time.time() - active['started_at']))}s" if active else ""
                rows.append((job["id"], job["state"], job["provider"] or "", job["attempt_state"] or "", elapsed))
            if rows != self._last_rows:
                table.clear()
                for row in rows:
                    table.add_row(*(Text(value) for value in row), key=row[0])
                if self._selected in self._data:
                    table.move_cursor(row=list(self._data).index(self._selected))
                self._last_rows = rows
            self.query_one("#progress", Static).update(Text(
                f"{data['title']} · {data['complete']} / {len(rows)} complete · {data.get('feedback_open', 0)} open comments"))
            quota = []
            for provider, windows in data["quota"].items():
                quota.append(provider)
                quota.extend(f"  {window['window']} · {window.get('used_percentage', '—')}% · {window['status']}"
                             if "used_percentage" in window else f"  {window['window']} · {window['status']}"
                             for window in windows)
                if not windows:
                    quota.append("  unknown")
            self.query_one("#quota", Static).update(Text("Quota\n" + ("\n".join(quota) or "No accounts configured")))
            issues = [f"{issue['job']} · {issue['attempt_state'] or issue['state']}" for issue in data["issues"]]
            self.query_one("#issues", Static).update(Text("Issues\n" + ("\n".join(issues) or "None")))
            self.show_job()

        def on_data_table_row_highlighted(self, event: DataTable.RowHighlighted):
            self._selected = event.row_key.value
            self.show_job()

        def show_job(self):
            job = self._data.get(self._selected)
            content = "Select a job" if not job else (
                f"{job['id']} · {job['state']}\n{job['model'] or 'Model pending'}\n"
                f"Dependencies: {', '.join(job['depends_on']) or 'none'}\n"
                + "\n".join(f"{key}: {value}" for key, value in (job["usage"] or {}).items())
            )
            if job and job.get("dispatch_queue"):
                content += "\n" + attempts.queue_description(job["dispatch_queue"])
            self.query_one("#selection", Static).update(Text(content))

    return Dashboard()
