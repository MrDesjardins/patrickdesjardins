"""Durable LinkedIn receipts, committed before and after the non-idempotent API call.

An uncertain outcome stays `sending` and requires manual reconciliation. Never
automatically repeat a request that LinkedIn might already have accepted.
"""

import base64
import datetime
import json
import os
from pathlib import Path

import requests

from social_common import get_social_content_config, parse_frontmatter

HISTORY_PATH = Path(__file__).with_name("posts.json")
REPO_PATH = "tools/linkedin/posts.json"


class History:
    def __init__(self):
        self.token = os.environ.get("GH_TOKEN")
        self.repo = os.environ.get("GITHUB_REPOSITORY")
        self.sha = None
        if os.environ.get("GITHUB_ACTIONS") and not (self.token and self.repo):
            raise RuntimeError("GitHub Actions requires GH_TOKEN to persist LinkedIn receipts")
        if self.token and self.repo:
            response = requests.get(self.url, headers=self.headers, params={"ref": "master"}, timeout=30)
            response.raise_for_status()
            document = response.json()
            self.sha = document["sha"]
            self.data = json.loads(base64.b64decode(document["content"]))
        else:
            self.data = json.loads(HISTORY_PATH.read_text())
        datetime.date.fromisoformat(self.data["start_date"])

    @property
    def url(self):
        return f"https://api.github.com/repos/{self.repo}/contents/{REPO_PATH}"

    @property
    def headers(self):
        return {"Authorization": f"Bearer {self.token}", "Accept": "application/vnd.github+json"}

    def save(self):
        content = json.dumps(self.data, indent=2) + "\n"
        if self.token and self.repo:
            response = requests.put(
                self.url, headers=self.headers, timeout=30,
                json={"message": "Update LinkedIn posting receipts [skip ci]", "branch": "master",
                      "sha": self.sha, "content": base64.b64encode(content.encode()).decode()},
            )
            response.raise_for_status()
            self.sha = response.json()["content"]["sha"]
        else:
            temporary = HISTORY_PATH.with_suffix(".tmp")
            temporary.write_text(content)
            temporary.replace(HISTORY_PATH)

    def pending(self, kind, target_date, exact_date=False):
        candidates = []
        for path in Path(get_social_content_config()["posts_dir"]).rglob("*"):
            if path.suffix not in (".md", ".mdx"):
                continue
            content = path.read_text()
            metadata = parse_frontmatter(content)
            date = str(metadata.get("date", ""))[:10]
            if not (self.data["start_date"] <= date <= target_date):
                continue
            if exact_date and date != target_date:
                continue
            key = f"{kind}/{path.stem}"
            receipt = self.data["posts"].get(key)
            if receipt:
                if receipt["status"] != "published":
                    raise RuntimeError(f"Uncertain LinkedIn outcome for {key}; check LinkedIn and reconcile posts.json before retrying")
                continue
            candidates.append((date, path.stem, metadata.get("title", "Untitled"), content, metadata))
        return sorted(candidates)
