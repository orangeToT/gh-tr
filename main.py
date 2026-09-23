"""Fetch GitHub Trending and deliver it to Discord, or preview with --dry-run."""

import argparse
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import math
import os
import re
import sys
import time

import requests
from bs4 import BeautifulSoup

TRENDING_URL = "https://github.com/trending"
PERIOD_LABELS = {"daily": "今日", "weekly": "今週", "monthly": "今月"}
REPO_LIMIT = 10
MESSAGE_LIMIT = 2000
TIMEOUT = (5, 20)  # connect, read (seconds)
MAX_ATTEMPTS = 3
MAX_RETRY_WAIT = 60
RETRY_STATUSES = {429, 500, 502, 503, 504}


class BotError(Exception):
    """An operational error whose message is safe to print without credentials."""


def retry_delay(response, attempt):
    """Honor server retry timing, but fail instead of waiting indefinitely."""
    value = response.headers.get("Retry-After")
    if value is None and response.status_code == 429:
        try:
            body = response.json()
            value = body.get("retry_after") if isinstance(body, dict) else None
        except ValueError:
            pass
    if value is None:
        return 2 ** attempt
    try:
        delay = float(value)
    except (TypeError, ValueError):
        try:
            date = parsedate_to_datetime(value)
            delay = max(0, (date - datetime.now(timezone.utc)).total_seconds())
        except (TypeError, ValueError, OverflowError):
            raise BotError("再試行の待機時間を読み取れません。") from None
    if not math.isfinite(delay) or delay < 0 or delay > MAX_RETRY_WAIT:
        raise BotError("再試行の待機時間が許容範囲（0〜60秒）外です。")
    return delay


def request_with_retry(session, method, url, label, **kwargs):
    for attempt in range(MAX_ATTEMPTS):
        try:
            response = session.request(method, url, timeout=TIMEOUT, **kwargs)
        except requests.RequestException as error:
            # POST may already have succeeded on a read timeout or disconnect.
            retryable = (
                isinstance(error, (requests.Timeout, requests.ConnectionError))
                if method == "GET"
                else isinstance(error, requests.ConnectTimeout)
            )
            if retryable and attempt + 1 < MAX_ATTEMPTS:
                time.sleep(2 ** attempt)
                continue
            raise BotError(f"{label}: 通信に失敗しました（{type(error).__name__}）。") from None

        if response.status_code == 200:
            return response
        retryable = (
            response.status_code in RETRY_STATUSES
            if method == "GET"
            else response.status_code == 429
        )
        try:
            if not retryable or attempt + 1 == MAX_ATTEMPTS:
                raise BotError(f"{label}: HTTP {response.status_code} で失敗しました。")
            delay = retry_delay(response, attempt)
        finally:
            response.close()
        time.sleep(delay)


def parse_trending(html):
    soup = BeautifulSoup(html, "html.parser")
    articles = soup.select("article.Box-row")[:REPO_LIMIT]
    if not articles:
        raise BotError("Trendingが0件です。GitHubの応答やHTML構造を確認してください。")

    repos = []
    seen = set()
    for article in articles:
        link = article.select_one("h2 a[href]")
        href = link.get("href", "") if link else ""
        if not re.fullmatch(r"/[A-Za-z0-9-]+/[A-Za-z0-9_.-]+", href) or href in seen:
            raise BotError("Trendingのリポジトリを解析できません。HTML構造を確認してください。")
        seen.add(href)
        description = article.select_one("p")
        description = description.get_text(" ", strip=True) if description else ""
        repos.append({
            "name": href[1:],
            "url": "https://github.com" + href,
            "description": description or "説明がありません",
        })
    return repos


def get_github_trending(session, period="daily"):
    response = request_with_retry(
        session, "GET", TRENDING_URL, "GitHub取得", params={"since": period},
    )
    try:
        return parse_trending(response.text)
    finally:
        response.close()


def message_length(text):
    # Conservatively count non-BMP characters (e.g. emoji) as two units.
    return len(text.encode("utf-16-le")) // 2


def split_text(text, limit):
    """Split without losing characters, preferring existing line boundaries."""
    while text:
        units = 0
        end = 0
        for char in text:
            width = 2 if ord(char) > 0xFFFF else 1
            if units + width > limit:
                break
            units += width
            end += 1
        if end == 0:
            raise BotError("メッセージの分割幅が不足しています。")
        if end < len(text):
            newline = text.rfind("\n", 0, end)
            if newline >= 0:
                end = newline + 1
        yield text[:end]
        text = text[end:]


def build_messages(repos, period="daily"):
    if not repos:
        raise BotError("送信対象のリポジトリがありません。")
    header = f"🔥 **{PERIOD_LABELS[period]}のGitHub Trending (Top {len(repos)})** 🔥\n\n"
    body = "\n\n".join(
        f"**[{repo['name']}]({repo['url']})**\n{repo['description']}"
        for repo in repos
    )
    return [header + chunk for chunk in split_text(body, MESSAGE_LIMIT - message_length(header))]


def send_to_discord(repos, webhook_url, session, period="daily"):
    if not webhook_url or not webhook_url.strip():
        raise BotError("DISCORD_WEBHOOK_URLが設定されていません。")
    messages = build_messages(repos, period)
    for index, content in enumerate(messages, 1):
        label = f"Discord送信 {index}/{len(messages)}（確認済み {index - 1}件）"
        response = request_with_retry(
            session, "POST", webhook_url.strip(), label,
            params={"wait": "true"},
            allow_redirects=False,
            json={
                "content": content,
                "username": "GitHub Trending Bot",
                "allowed_mentions": {"parse": []},
            },
        )
        try:
            try:
                message = response.json()
            except ValueError:
                raise BotError(f"{label}: 送信確認の応答を読み取れません。") from None
            if not isinstance(message, dict) or not message.get("id"):
                raise BotError(f"{label}: 送信済みメッセージを確認できません。")
        finally:
            response.close()
        print(f"Discordへの送信が成功しました: {index}/{len(messages)}")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="取得結果を表示し、Discordへ送信しない")
    parser.add_argument(
        "--period", choices=PERIOD_LABELS, default="daily",
        help="Trendingの対象期間（既定: daily）",
    )
    args = parser.parse_args(argv)
    try:
        webhook_url = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
        if not args.dry_run and not webhook_url:
            raise BotError("DISCORD_WEBHOOK_URLが設定されていません。")
        with requests.Session() as session:
            repos = get_github_trending(session, args.period)
            if args.dry_run:
                for index, content in enumerate(build_messages(repos, args.period), 1):
                    print(f"--- メッセージ {index} ---\n{content}")
            else:
                send_to_discord(repos, webhook_url, session, args.period)
    except BotError as error:
        print(f"エラー: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
