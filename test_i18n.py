"""Self-check: every text has a translation in every language, and each one still works.

Run: python test_i18n.py            (--missing lists what has no translation yet)
"""
import ast
import asyncio
import json
import pathlib
import string
import sys

import discord
from discord import app_commands

import test_commands
from utils import guild_context as gc
from utils.awards import FIELDS
from utils.i18n import DISCORD_LOCALES, LANGUAGES, TABLE, CommandTranslator, t

OTHERS = [code for code in LANGUAGES if code != "en"]
SOURCES = [p for d in ("cogs", "utils") for p in pathlib.Path(d).glob("*.py")] + [pathlib.Path("bot.py")]


def written_texts():
    """Every literal given to t() or mark(). Anything else given to t() must be a variable
    whose text was marked where it was written, never a string put together on the spot."""
    found = set()
    for path in SOURCES:
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call) and getattr(node.func, "id", None) in ("t", "mark"):
                arg = node.args[0]
                assert not isinstance(arg, (ast.JoinedStr, ast.BinOp)), f"{path}:{node.lineno}"
                if isinstance(arg, ast.Constant):
                    found.add(arg.value)
    return found


def menu_texts(cmds):
    """What Discord shows in its command menus: (text, where)."""
    for c in cmds:
        yield c.description, c.name
        for p in c.parameters:
            yield str(p.description), f"{c.name} {p.name}"


BOT, COMMANDS = asyncio.run(test_commands.load())
WRITTEN = (written_texts() | {label for f in FIELDS for label in f[2:]}
           | {text for text, _ in menu_texts(COMMANDS)})


def placeholders(text):
    return sorted(name for _, name, _, _ in string.Formatter().parse(text) if name)


def test_nothing_is_missing_or_left_over():
    missing = [(code, text) for text in sorted(WRITTEN) for code in OTHERS
               if not TABLE.get(text, {}).get(code)]
    assert not missing, (len(missing), missing[:5])
    assert set(TABLE) == WRITTEN, sorted(set(TABLE) - WRITTEN)[:5]


def test_translations_fit_where_they_go():
    for text, said in TABLE.items():
        for code, other in said.items():
            where = (code, text, other)
            assert code in OTHERS, where
            assert set(placeholders(other)) == set(placeholders(text)), where
            assert other.count("**") % 2 == 0 and other.count("`") == text.count("`"), where
            assert text[:1].isspace() == other[:1].isspace(), where
            # award_embed() takes stored details apart at the dash.
            if "{" in text and " — " in text:
                assert " — " in other, where
    for text, where in menu_texts(COMMANDS):
        for code in set(DISCORD_LOCALES.values()):
            assert len(TABLE[text][code]) <= 100, (where, code, len(TABLE[text][code]))


def test_menus_reach_discord_in_every_language():
    async def payload(command):
        return await command.get_translated_payload(BOT.tree, CommandTranslator())

    for command in COMMANDS:
        sent = asyncio.run(payload(command))
        assert not sent.get("name_localizations"), "command names stay the same everywhere"
        assert set(sent["description_localizations"]) == set(DISCORD_LOCALES), command.name


def test_help_fits_in_every_language():
    import cogs.help as h
    for code in LANGUAGES:
        with gc.using(gc.GuildSettings(1, language=code)):
            for admin in (False, True):
                embed = discord.Embed()
                h.add_lines_field(embed, "x", h._command_lines(BOT.tree, admin=admin))
                assert len(embed) < 5000, (code, admin, len(embed))
                assert all(len(f.value) <= 1024 for f in embed.fields)


def test_choosing_a_language():
    text = "No scores yet for this range."
    assert t(text) == text, "outside a server it is English"
    said = {}
    for code in LANGUAGES:
        with gc.using(gc.GuildSettings(1, language=code)):
            said[code] = t(text)
    assert said["en"] == text and len(set(said.values())) == len(LANGUAGES)
    assert said["ar"].startswith("\u200f")


if __name__ == "__main__":
    if sys.platform == "win32":
        sys.stdout.reconfigure(encoding="utf-8")
    if "--missing" in sys.argv:
        print(json.dumps([x for x in sorted(WRITTEN) if len(TABLE.get(x, {})) < len(OTHERS)],
                         ensure_ascii=False, indent=0))
        sys.exit()
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print(f"ok  {name}")
