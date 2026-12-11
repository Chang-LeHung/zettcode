"""Post inert notes or choices to the local operator inbox, without starting a session."""

from __future__ import annotations

import argparse
import sys


def add_inbox_arguments(parser: argparse.ArgumentParser) -> None:
    """Declare the same interface for top-level help and direct dispatch."""
    commands = parser.add_subparsers(dest="action", required=True)
    post = commands.add_parser("post", help="post an ordinary note, optionally with choices", allow_abbrev=False)
    post.add_argument("title", help="single-line title")
    post.add_argument("body", help="text or Markdown body; use - to read it from stdin")
    post.add_argument("--markdown", action="store_true", help="display the body as Markdown")
    post.add_argument("--option", action="append", default=[], metavar="LABEL", help="choice label (repeatable)")


def inbox_program(argv: list[str]) -> int:
    """Post one item and print its local id. There is no command-line answer action."""
    import sqlite3

    from zettcode.app.operator_inbox import InboxStore

    parser = argparse.ArgumentParser(prog="zettcode inbox", description=__doc__)
    add_inbox_arguments(parser)
    args = parser.parse_args(argv)
    try:
        body = sys.stdin.read(32_001) if args.body == "-" else args.body
        item = InboxStore().post(args.title, body, markdown=args.markdown, options=tuple(args.option))
    except (OSError, sqlite3.Error, ValueError) as error:
        parser.exit(1, f"zettcode inbox: {error}\n")
    print(item)
    return 0
