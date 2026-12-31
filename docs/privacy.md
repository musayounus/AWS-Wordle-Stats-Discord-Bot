---
title: Privacy policy
---

# Crownle privacy policy

Last updated: 1 January 2027

Crownle is a Discord bot that keeps score for a server's daily Wordle. This page says
what it stores, why, and how to have it deleted.

## What is stored

For each server that adds Crownle:

- **Results:** the player's Discord user ID and display name, the puzzle number, its
  date, and the number of guesses.
- **Things worked out from results:** daily first places, ranks, and monthly, quarterly
  and yearly awards.
- **Admin choices:** players excluded from the leaderboard, results marked as not
  counting (with any reason the admin typed), and the server's Crownle settings.
- **Opt-outs:** the user IDs of players who asked not to be tracked.
- **Bookkeeping:** the server ID, the channel where results are posted, and the message
  ID, channel, time and group streak of each daily summary, so that each one is counted
  once and for the right day.

## What is not stored

Crownle receives messages in the channels it can see, because that is how it finds
Wordle results. It checks each one for a result. The text of messages is not saved, and
messages without a Wordle result are ignored.

`/import` reads the history of the channel it is used in, in the same way.

## How it is used

Only to show scores, statistics and awards inside the server they came from. Each
server's data is kept separate from every other server's. Nothing is sold, used for
advertising, used to train AI models, or shared with anyone, except the hosting provider
that stores it.

## Where it is stored

On Amazon Web Services in Frankfurt, Germany. Connections to the database are encrypted,
and the database cannot be reached from the internet.

This website keeps nothing about visitors. It loads its font from Google Fonts and is hosted
by GitHub Pages, so both can see a visitor's IP address.

## How long it is kept

- **Results** are kept while Crownle is in the server.
- **When Crownle is removed** from a server, that server's data is deleted after 30 days.
  Adding it back sooner keeps everything.
- **Backups** are deleted after 14 days, so deleted data can remain in one for that long.
- **Technical logs** are deleted after about 30 days. They can include a display name or
  ID when a result could not be read.

## Your choices

- `/delete_my_data` permanently deletes your data in the server where you use it.
- `/delete_my_data stop_tracking:True` also stops Crownle recording you there.
- `/track_me` starts recording you again.
- Server admins can delete all of their server's scores with `/reset_leaderboard`, or
  everything by removing the bot.

If you can no longer use the commands, for example because you left the server, ask using
the contact below. You can also ask for a copy of your data or a correction.

## Children

Crownle is for people old enough to use Discord under its Terms of Service.

## Changes and contact

Changes will be posted on this page with a new date. For questions or requests, ask in
the [Crownle support server](https://discord.gg/RJZx569DBd). If you no longer use Discord,
[open an issue](https://github.com/musayounus/AWS-Wordle-Stats-Discord-Bot/issues).
Both are public, so please don't include personal details.
