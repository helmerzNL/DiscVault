from __future__ import annotations

import os
import sys
import unittest
from unittest.mock import MagicMock, patch

repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
if repo_root not in sys.path:
    sys.path.insert(0, repo_root)

from app.backend import next_worker as worker

PAYLOAD = {"cacheId": "c", "assetId": "a", "variant": "display"}


def _run(job, summary):
    conn = MagicMock()
    conn.__enter__.return_value = conn
    with patch.object(worker, "connect", return_value=conn), patch.object(
        worker, "run_poster_cache_job", return_value=summary
    ):
        return worker.process_movievault_v2_poster_cache(job, PAYLOAD, "w")


class PosterCacheRetryTests(unittest.TestCase):
    def test_rate_limit_returns_the_job_to_the_queue_with_backoff(self):
        with self.assertRaises(worker.JobRetry) as ctx:
            _run({"attempts": 0}, {"outcome": "failed", "error": "rate_limited"})
        self.assertEqual(ctx.exception.delay_seconds, worker.POSTER_RETRY_BACKOFF_MINUTES[0] * 60)

    def test_backoff_grows_with_attempts(self):
        with self.assertRaises(worker.JobRetry) as ctx:
            _run({"attempts": 2}, {"outcome": "failed", "error": "http_status_503"})
        self.assertEqual(ctx.exception.delay_seconds, worker.POSTER_RETRY_BACKOFF_MINUTES[2] * 60)

    def test_gives_up_after_the_ladder_is_spent(self):
        attempts = len(worker.POSTER_RETRY_BACKOFF_MINUTES)
        result = _run({"attempts": attempts}, {"outcome": "failed", "error": "rate_limited"})
        self.assertEqual(result["outcome"], "failed")

    def test_permanent_failures_and_evictions_are_not_retried(self):
        for error in ("http_status_404", "checksum_mismatch"):
            with self.subTest(error=error):
                result = _run({"attempts": 0}, {"outcome": "failed", "error": error})
                self.assertEqual(result["error"], error)

    def test_success_is_not_retried(self):
        result = _run({"attempts": 0}, {"outcome": "ready", "variant": "thumbnail"})
        self.assertEqual(result["outcome"], "ready")


if __name__ == "__main__":
    unittest.main()
