-- The language Crownle posts in: a key of LANGUAGES in utils/i18n.py.
ALTER TABLE guild_settings ADD COLUMN language TEXT NOT NULL DEFAULT 'en';
