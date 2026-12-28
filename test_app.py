import unittest
from datetime import datetime, timezone
import app

class TestBountyRadar(unittest.TestCase):

    def test_money_amount_title_precedence(self):
        title = "[listing-submission] BNB Chain Privacy Hackathon — $65,000, online, deadline 2027-01-15 23:59 UTC"
        body = "Total ecosystem grant pool is $120,000 across multiple tracks."
        amt = app.money_amount(title, body)
        self.assertEqual(amt, 65000.0)

    def test_money_amount_usdc_and_bounty(self):
        title = "Bounty P1 (25 USDC): Public integration of sic-escrow-mcp"
        body = "Reference issue #875 for detail."
        amt = app.money_amount(title, body)
        self.assertEqual(amt, 25.0)

    def test_money_amount_fallback_to_body(self):
        title = "Hackathon project submission"
        body = "Prize pool: $5,000 for top winners."
        amt = app.money_amount(title, body)
        self.assertEqual(amt, 5000.0)

    def test_parse_deadline_explicit_keyword(self):
        title = "[listing-submission] BNB Chain Privacy Hackathon — $65,000, online, deadline 2027-01-15 23:59 UTC"
        dt = app.parse_deadline(title)
        self.assertIsNotNone(dt)
        self.assertEqual(dt.year, 2027)
        self.assertEqual(dt.month, 1)
        self.assertEqual(dt.day, 15)

    def test_parse_deadline_month_name(self):
        title = "VisionPsy Hackathon: Build Agents That See — 2,750 USDT, online, Jan 11–17 2027"
        dt = app.parse_deadline(title)
        self.assertIsNotNone(dt)
        self.assertEqual(dt.year, 2027)
        self.assertEqual(dt.month, 1)
        self.assertEqual(dt.day, 17)

    def test_score_issue(self):
        issue = {
            "title": "[listing-submission] BNB Chain Privacy Hackathon — $65,000, online, deadline 2027-01-15 23:59 UTC",
            "body": "Hackathon event details...",
            "labels": [{"name": "hackathon"}],
            "comments": 1,
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "html_url": "https://github.com/remtion/payout-skip-index/issues/53"
        }
        scored = app.score_issue(issue)
        self.assertEqual(scored["amount"], 65000.0)
        self.assertEqual(scored["deadline"], "2027-01-15")
        self.assertIn("hackathon +12", scored["reasons"])
        self.assertIn("money clue ~$65,000 +25", scored["reasons"])

if __name__ == "__main__":
    unittest.main()