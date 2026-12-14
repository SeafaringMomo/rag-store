"""`rag-store-pki`: create the root, hand it out, and renew the server cert.

Trust is a distribution problem, not a generation problem. This command's most
important subcommand is `ca-out` — the file it prints is the one an operator
installs on each client. Everything else exists so that file never has to change.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from rag_store.gateway import pki
from rag_store.sdk.settings import Settings, load_settings


def main(argv: list[str] | None = None, *, settings: Settings | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="rag-store-pki",
        description="Manage the gateway's private CA (RAG_STORE_TLS=auto).")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("init", help="Create the root and server certificate if absent.")
    renew = sub.add_parser("renew", help="Re-issue the server certificate.")
    renew.add_argument("--force", action="store_true",
                       help="Re-issue even if it is not close to expiry.")
    sub.add_parser("status", help="Show the server certificate's SAN and expiry.")
    out = sub.add_parser("ca-out", help="Print the root certificate path, to "
                                        "install on client machines.")
    out.add_argument("--copy-to", default="",
                     help="Write a copy of ca.crt to this path instead.")

    args = parser.parse_args(argv)
    settings = settings or load_settings()
    paths = pki.paths_for(settings.tls_directory)
    hosts = settings.tls_host_list

    if args.command == "init":
        existed = paths.ca_cert.exists()
        pki.ensure(paths, hosts)
        print(f"{'kept' if existed else 'created'} root {paths.ca_cert}")
        print(f"server certificate {paths.server_cert} "
              f"(expires in {pki.days_left(paths)} days)")
        return 0

    if args.command == "renew":
        if not paths.ca_cert.exists():
            print(f"no root at {paths.directory}; run `rag-store-pki init` first",
                  file=sys.stderr)
            return 2
        if not args.force and not pki.needs_renewal(paths):
            print(f"server certificate still has {pki.days_left(paths)} days; "
                  "pass --force to re-issue anyway")
            return 0
        # Only the server cert is re-signed. The root is untouched on purpose:
        # clients that installed `ca.crt` must not have to install it again.
        cert, san = pki.issue_server(paths, hosts)
        print(f"renewed {paths.server_cert} for {', '.join(san)}; "
              f"expires in {pki.days_left(paths)} days")
        return 0

    if args.command == "status":
        if not paths.server_cert.exists():
            print(f"no certificate at {paths.directory}", file=sys.stderr)
            return 2
        from cryptography import x509

        cert = x509.load_pem_x509_certificate(paths.server_cert.read_bytes())
        san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName)
        print(f"directory {paths.directory}")
        print(f"names     {', '.join(str(n.value) for n in san.value)}")
        print(f"expires   {cert.not_valid_after_utc:%Y-%m-%d} "
              f"({pki.days_left(paths)} days)")
        return 0

    # ca-out
    if not paths.ca_cert.exists():
        print(f"no root at {paths.directory}; run `rag-store-pki init` first",
              file=sys.stderr)
        return 2
    if args.copy_to:
        target = Path(args.copy_to).expanduser()
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(paths.ca_cert.read_bytes())
        print(f"wrote {target}")
    else:
        print(paths.ca_cert)
    return 0


if __name__ == "__main__":  # pragma: no cover - module entry
    raise SystemExit(main())
