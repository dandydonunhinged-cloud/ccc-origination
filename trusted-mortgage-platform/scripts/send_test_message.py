"""Sends one test message through the configured live sender and prints the result.

    python scripts/send_test_message.py --email you@example.com
    python scripts/send_test_message.py --sms +12145550100

Needs TMAP_LIVE_MESSAGING=1 and the sender's variables (see README). Prints no credentials.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tmap.kernel.envfile import load_env  # noqa: E402
from tmap.kernel.messaging import SendError, smtp_from_env, twilio_from_env  # noqa: E402


def main(argv=None, env=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--email")
    ap.add_argument("--sms")
    args = ap.parse_args(argv)
    if bool(args.email) == bool(args.sms):
        print("give exactly one of --email or --sms")
        return 2
    try:
        if args.email:
            sender = smtp_from_env(env)
            if sender is None:
                print("email is not configured: set TMAP_LIVE_MESSAGING=1, TMAP_SMTP_HOST, TMAP_SMTP_USER, "
                      "TMAP_SMTP_PASSWORD and TMAP_MAIL_FROM")
                return 1
            ref = sender.send(args.email, "Test message", "This is a test message from the platform.")
        else:
            sender = twilio_from_env(env)
            if sender is None:
                print("texting is not configured: set TMAP_LIVE_MESSAGING=1, TMAP_TWILIO_ACCOUNT_SID, "
                      "TMAP_TWILIO_AUTH_TOKEN and TMAP_SMS_FROM (or TMAP_TWILIO_MESSAGING_SERVICE_SID)")
                return 1
            ref = sender.send(args.sms, "Test message from the platform. Reply STOP to opt out.")
    except SendError as exc:
        print(f"FAILED: {exc}")
        return 1
    print(f"sent: {ref}")
    return 0


if __name__ == "__main__":
    load_env()
    sys.exit(main())
