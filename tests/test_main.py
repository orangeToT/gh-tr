import contextlib
import io
import os
import unittest
from unittest.mock import Mock, patch

import requests

import main as bot


def response(status=200, body=None, html="", headers=None):
    result = Mock(spec=requests.Response)
    result.status_code = status
    result.headers = headers or {}
    result.text = html
    result.json.return_value = body
    return result


def article(index=0, description="<p>説明 <b>テスト</b></p>"):
    return f'<article class="Box-row"><h2><a href="/owner/repo-{index}">owner / repo</a></h2>{description}</article>'


def repo(description="説明"):
    return {"name": "owner/repo", "url": "https://github.com/owner/repo", "description": description}


class ParsingTests(unittest.TestCase):
    def test_top_ten_in_order_and_nested_description(self):
        repos = bot.parse_trending("".join(article(i) for i in range(12)))
        self.assertEqual(len(repos), 10)
        self.assertEqual(repos[0], {
            "name": "owner/repo-0", "url": "https://github.com/owner/repo-0", "description": "説明 テスト",
        })
        self.assertEqual(repos[-1]["name"], "owner/repo-9")

    def test_missing_or_empty_description(self):
        for description in ("", "<p> </p>"):
            with self.subTest(description=description):
                self.assertEqual(bot.parse_trending(article(description=description))[0]["description"], "説明がありません")

    def test_invalid_html_fails_instead_of_empty_or_partial_notification(self):
        for html in ("", "<html>maintenance</html>", '<article class="Box-row"></article>',
                     article() + '<article class="Box-row"><h2><a>missing href</a></h2></article>',
                     article().replace('/owner/repo-0', 'https://example.com/repo'), article() * 2):
            with self.subTest(html=html), self.assertRaises(bot.BotError):
                bot.parse_trending(html)


class FormattingTests(unittest.TestCase):
    def test_each_period_labels_all_split_messages(self):
        for period, label in (("daily", "今日"), ("weekly", "今週"), ("monthly", "今月")):
            with self.subTest(period=period):
                messages = bot.build_messages([repo("🔥" * 2200)], period)
                self.assertGreater(len(messages), 1)
                for message in messages:
                    self.assertIn(f"{label}のGitHub Trending (Top 1)", message)
                    self.assertLessEqual(bot.message_length(message), 2000)

    def test_title_uses_actual_count(self):
        self.assertIn("Top 3", bot.build_messages([repo()] * 3)[0])

    def test_long_content_is_preserved_with_unicode(self):
        repos = [repo("日本語🔥🚀" * 1500), repo("second repository")]
        messages = bot.build_messages(repos)
        self.assertGreater(len(messages), 1)
        header = "🔥 **今日のGitHub Trending (Top 2)** 🔥\n\n"
        self.assertTrue(all(message.startswith(header) for message in messages))
        self.assertTrue(all(bot.message_length(message) <= 2000 for message in messages))
        reconstructed = "".join(message[len(header):] for message in messages)
        expected = "\n\n".join(f"**[{r['name']}]({r['url']})**\n{r['description']}" for r in repos)
        self.assertEqual(reconstructed, expected)

    def test_split_boundaries(self):
        for text, limit in (("a" * 2000, 2000), ("a" * 2001, 2000), ("🔥" * 1001, 2000), ("a\nb\n", 2)):
            with self.subTest(limit=limit, length=len(text)):
                parts = list(bot.split_text(text, limit))
                self.assertEqual("".join(parts), text)
                self.assertTrue(all(0 < bot.message_length(part) <= limit for part in parts))

    def test_empty_repos_rejected(self):
        with self.assertRaises(bot.BotError):
            bot.build_messages([])


class NetworkTests(unittest.TestCase):
    def setUp(self):
        self.session = Mock(spec=requests.Session)
        self.sleep = patch.object(bot.time, "sleep").start()
        self.addCleanup(patch.stopall)

    def test_get_retries_transient_errors_and_closes_responses(self):
        unavailable = response(503)
        success = response(html=article())
        self.session.request.side_effect = [requests.ReadTimeout(), unavailable, success]
        self.assertEqual(len(bot.get_github_trending(self.session)), 1)
        self.assertEqual(self.session.request.call_count, 3)
        self.assertEqual([c.args[0] for c in self.sleep.call_args_list], [1, 2])
        unavailable.close.assert_called_once()
        success.close.assert_called_once()
        self.assertEqual(self.session.request.call_args.kwargs["timeout"], (5, 20))

    def test_permanent_get_failure_is_not_retried(self):
        self.session.request.return_value = response(403)
        with self.assertRaisesRegex(bot.BotError, "HTTP 403"):
            bot.get_github_trending(self.session)
        self.assertEqual(self.session.request.call_count, 1)

    def test_retry_exhaustion(self):
        for failure in (response(503), requests.ConnectTimeout()):
            with self.subTest(failure=type(failure).__name__):
                self.session.reset_mock(side_effect=True)
                self.session.request.side_effect = [failure] * 3
                with self.assertRaises(bot.BotError):
                    bot.get_github_trending(self.session)
                self.assertEqual(self.session.request.call_count, 3)

    def test_rate_limit_uses_body_or_header(self):
        for limited, delay in ((response(429, {"retry_after": 0.25}), 0.25),
                               (response(429, headers={"Retry-After": "0.5"}), 0.5)):
            with self.subTest(delay=delay):
                self.session.request.side_effect = [limited, response(body={"id": "123"})]
                with contextlib.redirect_stdout(io.StringIO()):
                    bot.send_to_discord([repo()], "https://example.invalid/webhook", self.session)
                self.sleep.assert_called_with(delay)
                limited.close.assert_called_once()

    def test_invalid_or_excessive_retry_wait_fails(self):
        for value in ("NaN", "inf", "-1", "61", "invalid"):
            with self.subTest(value=value), self.assertRaises(bot.BotError):
                bot.retry_delay(response(429, headers={"Retry-After": value}), 0)

    def test_retry_after_http_date(self):
        self.assertEqual(bot.retry_delay(response(503, headers={"Retry-After": "Wed, 01 Jan 2020 00:00:00 GMT"}), 0), 0)

    def test_post_connect_timeout_can_retry(self):
        self.session.request.side_effect = [requests.ConnectTimeout(), response(body={"id": "123"})]
        with contextlib.redirect_stdout(io.StringIO()):
            bot.send_to_discord([repo()], "https://example.invalid/webhook", self.session)
        self.assertEqual(self.session.request.call_count, 2)

    def test_ambiguous_post_failure_not_retried_and_secret_not_logged(self):
        secret = "https://example.invalid/secret-token"
        for failure in (requests.ReadTimeout(secret), requests.ConnectionError(secret), response(500), response(302)):
            with self.subTest(failure=type(failure).__name__):
                self.session.reset_mock(side_effect=True)
                self.session.request.side_effect = [failure]
                with self.assertRaises(bot.BotError) as raised:
                    bot.send_to_discord([repo()], secret, self.session)
                self.assertNotIn(secret, str(raised.exception))
                self.assertEqual(self.session.request.call_count, 1)

    def test_send_payload_and_order(self):
        repos = [repo("🔥" * 2500)]
        self.session.request.return_value = response(body={"id": "123"})
        with contextlib.redirect_stdout(io.StringIO()):
            bot.send_to_discord(repos, "https://example.invalid/webhook", self.session)
        calls = self.session.request.call_args_list
        self.assertEqual([c.kwargs["json"]["content"] for c in calls], bot.build_messages(repos))
        for call in calls:
            self.assertEqual(call.kwargs["params"], {"wait": "true"})
            self.assertFalse(call.kwargs["allow_redirects"])
            self.assertEqual(call.kwargs["json"]["allowed_mentions"], {"parse": []})

    def test_partial_failure_stops_and_reports_confirmed_count(self):
        self.session.request.side_effect = [response(body={"id": "123"}), response(400)]
        with contextlib.redirect_stdout(io.StringIO()), self.assertRaisesRegex(bot.BotError, "確認済み 1件"):
            bot.send_to_discord([repo("a" * 6000)], "https://example.invalid/webhook", self.session)
        self.assertEqual(self.session.request.call_count, 2)

    def test_invalid_confirmation_is_failure(self):
        invalid_json = response()
        invalid_json.json.side_effect = ValueError("invalid")
        for result in (response(body={}), response(body=[]), invalid_json, response(204)):
            with self.subTest(status=result.status_code):
                self.session.request.return_value = result
                with self.assertRaises(bot.BotError):
                    bot.send_to_discord([repo()], "https://example.invalid/webhook", self.session)

    def test_no_webhook_rejected_before_sending(self):
        with self.assertRaises(bot.BotError):
            bot.send_to_discord([repo()], " ", self.session)
        self.session.request.assert_not_called()


class CliTests(unittest.TestCase):
    @patch.dict(os.environ, {}, clear=True)
    @patch.object(bot.requests, "Session")
    def test_each_period_dry_run_uses_matching_query_and_title(self, session_class):
        session = session_class.return_value.__enter__.return_value
        session.request.return_value = response(html=article())
        for period, label in (("daily", "今日"), ("weekly", "今週"), ("monthly", "今月")):
            with self.subTest(period=period):
                session.reset_mock()
                with contextlib.redirect_stdout(io.StringIO()) as output:
                    self.assertEqual(bot.main(["--period", period, "--dry-run"]), 0)
                session.request.assert_called_once_with(
                    "GET", "https://github.com/trending", timeout=(5, 20), params={"since": period},
                )
                self.assertIn(f"{label}のGitHub Trending", output.getvalue())

    @patch.dict(os.environ, {"DISCORD_WEBHOOK_URL": "https://example.invalid/secret"})
    @patch.object(bot.requests, "Session")
    def test_weekly_and_monthly_delivery_keep_selected_period(self, session_class):
        session = session_class.return_value.__enter__.return_value
        for period, label in (("weekly", "今週"), ("monthly", "今月")):
            with self.subTest(period=period):
                session.reset_mock()
                session.request.side_effect = [response(html=article()), response(body={"id": "123"})]
                with contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(bot.main(["--period", period]), 0)
                get, post = session.request.call_args_list
                self.assertEqual(get.kwargs["params"], {"since": period})
                self.assertEqual(post.args[0], "POST")
                self.assertIn(f"{label}のGitHub Trending", post.kwargs["json"]["content"])

    @patch.object(bot.requests, "Session")
    def test_invalid_period_fails_before_network(self, session):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as error:
            bot.main(["--period", "yearly", "--dry-run"])
        self.assertEqual(error.exception.code, 2)
        session.assert_not_called()

    @patch.dict(os.environ, {}, clear=True)
    @patch.object(bot.requests, "Session")
    def test_missing_configuration_fails_before_network(self, session):
        with contextlib.redirect_stderr(io.StringIO()) as error:
            self.assertEqual(bot.main([]), 1)
        session.assert_not_called()
        self.assertIn("DISCORD_WEBHOOK_URL", error.getvalue())

    @patch.dict(os.environ, {}, clear=True)
    @patch.object(bot.requests, "Session")
    def test_dry_run_only_gets_without_webhook(self, session_class):
        session = session_class.return_value.__enter__.return_value
        session.request.return_value = response(html=article())
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(bot.main(["--dry-run"]), 0)
        self.assertIn("Top 1", output.getvalue())
        self.assertEqual([call.args[0] for call in session.request.call_args_list], ["GET"])
        self.assertEqual(session.request.call_args.kwargs["params"], {"since": "daily"})

    @patch.dict(os.environ, {"DISCORD_WEBHOOK_URL": "https://example.invalid/secret"})
    @patch.object(bot.requests, "Session")
    def test_delivery_failure_sets_nonzero_exit(self, session_class):
        session = session_class.return_value.__enter__.return_value
        session.request.side_effect = [response(html=article()), response(401)]
        with contextlib.redirect_stderr(io.StringIO()) as error:
            self.assertEqual(bot.main([]), 1)
        self.assertIn("HTTP 401", error.getvalue())
        self.assertNotIn("secret", error.getvalue())

    @patch.dict(os.environ, {"DISCORD_WEBHOOK_URL": "https://example.invalid/secret"})
    @patch.object(bot.requests, "Session")
    def test_success_exit(self, session_class):
        session = session_class.return_value.__enter__.return_value
        session.request.side_effect = [response(html=article()), response(body={"id": "123"})]
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(bot.main([]), 0)


if __name__ == "__main__":
    unittest.main()
