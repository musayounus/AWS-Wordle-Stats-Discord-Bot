"""What the bot says, in each server's language.

The English text is the key: `t("Games: {n}", n=5)`. translations.json holds the other
languages as {English: {language: text}}, and anything missing there is said in English.
Text that reaches t() through a variable is wrapped in mark() where it is written, so that
test_i18n.py can find all of it.
"""
import json
import pathlib

from discord import app_commands

from utils.guild_context import current_language

LANGUAGES = {
    "en": "English", "ar": "العربية", "es": "Español", "pt": "Português (Brasil)",
    "fr": "Français", "de": "Deutsch", "tr": "Türkçe",
}

# Discord shows command menus in the reader's own app language. It has no Arabic.
DISCORD_LOCALES = {
    "es-ES": "es", "es-419": "es", "pt-BR": "pt", "fr": "fr", "de": "de", "tr": "tr",
}

TABLE = json.loads(
    pathlib.Path(__file__).with_name("translations.json").read_text(encoding="utf-8"))

RIGHT_TO_LEFT_MARK = "\u200f"


def mark(text):
    """Text to translate later, where it is used."""
    return text


def t(text, **values):
    """`text` in the current server's language, with its {placeholders} filled in."""
    translated = TABLE.get(text, {}).get(current_language())
    said = translated or text
    if values:
        said = said.format(**values)
    # A line takes its direction from its first letter, which can be a player's name.
    return RIGHT_TO_LEFT_MARK + said if translated and current_language() == "ar" else said


MONTHS = (
    mark("January"), mark("February"), mark("March"), mark("April"),
    mark("May"), mark("June"), mark("July"), mark("August"),
    mark("September"), mark("October"), mark("November"), mark("December"),
)


def month_name(month):
    return t(MONTHS[month - 1])


def month_and_year(year, month):
    return t("{month} {year}", month=month_name(month), year=year)


def full_date(day):
    return t("{day} {month} {year}", day=f"{day:%d}", month=month_name(day.month), year=day.year)


class CommandTranslator(app_commands.Translator):
    """Command descriptions and options, for Discord's own menus. Names stay the same
    everywhere, so that `/stats` in a message works for everyone."""

    async def translate(self, string, locale, context):
        place = app_commands.TranslationContextLocation
        if context.location in (place.command_name, place.group_name, place.parameter_name):
            return None
        return TABLE.get(string.message, {}).get(DISCORD_LOCALES.get(locale.value))
