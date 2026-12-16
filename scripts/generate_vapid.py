#!/usr/bin/env python3
"""Generate a VAPID key pair (EC P-256) for Web Push notifications.

Outputs:
- VAPID_PUBLIC_KEY (base64url uncompressed 65-byte point for browser PushManager)
- VAPID_PRIVATE_KEY (base64url raw 32-byte scalar for GitHub Secrets / pywebpush)

Usage:
    python scripts/generate_vapid.py
    python scripts/generate_vapid.py --write   # also writes docs/vapid-public-key.txt
"""

from __future__ import annotations

import argparse
import base64
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec


def generate_vapid_keypair() -> tuple[str, str]:
    """Generate a URL-safe base64 VAPID (public_key, private_key) tuple."""
    private_key = ec.generate_private_key(ec.SECP256R1())
    raw_private = private_key.private_numbers().private_value.to_bytes(32, "big")
    raw_public = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.X962,
        format=serialization.PublicFormat.UncompressedPoint,
    )

    public_b64 = base64.urlsafe_b64encode(raw_public).rstrip(b"=").decode("ascii")
    private_b64 = base64.urlsafe_b64encode(raw_private).rstrip(b"=").decode("ascii")
    return public_b64, private_b64


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Web Push 用の VAPID 鍵ペアを生成します。"
    )
    parser.add_argument(
        "--write",
        action="store_true",
        help="生成した公開鍵を docs/vapid-public-key.txt に自動で書き込みます。",
    )
    parser.add_argument(
        "--public-key-path",
        type=Path,
        default=Path(__file__).resolve().parent.parent / "docs" / "vapid-public-key.txt",
        help="公開鍵の保存先パス（デフォルト: docs/vapid-public-key.txt）",
    )
    args = parser.parse_args()

    public_key, private_key = generate_vapid_keypair()

    if args.write:
        args.public_key_path.parent.mkdir(parents=True, exist_ok=True)
        args.public_key_path.write_text(public_key + "\n", encoding="utf-8")
        print(f"[OK] 公開鍵を書き込みました: {args.public_key_path}\n")

    print("=== VAPID 鍵ペアを生成しました ===")
    print()
    print("[1] VAPID 公開鍵 (docs/vapid-public-key.txt に保存してコミット):")
    print(public_key)
    print()
    print("[2] VAPID 秘密鍵 (GitHub Secrets の VAPID_PRIVATE_KEY に登録・絶対にコミットしないこと):")
    print(private_key)
    print()
    print("次のステップ:")
    if not args.write:
        print("  - 上記の公開鍵を docs/vapid-public-key.txt に貼り付けて保存（または --write 付きで再実行）")
    print("  - 上記の秘密鍵を GitHub リポジトリ Settings > Secrets > Actions > VAPID_PRIVATE_KEY に登録")
    print("  - VAPID_CLAIMS_SUB に mailto:your-email@example.com 形式で登録")


if __name__ == "__main__":
    main()
