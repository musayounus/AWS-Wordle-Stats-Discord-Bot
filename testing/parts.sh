# What a full run consists of. Sourced by testing/run.sh, which runs the parts in parallel.

# Everything that records results or runs commands, on each of the dates below.
DATED="test_guild_isolation.py test_admin.py test_lifecycle.py"
# Slow enough to deserve a part of their own. No date in it depends on today.
ALONE="test_migrations.py test_recovery.py test_startup.py test_upgrade.py test_upgrade_accidents.py test_upgrade_switch.py"
# Every other file with mandatory checks. testing/suite.py fails if a test file is not listed.
PLAIN=$(sed -nE 's/^([^ #]+).*/\1/p' testing/checks.txt | grep -vxF "$(tr ' ' '\n' <<<"$DATED $ALONE")")

part plain python -m testing.suite --complete $PLAIN
for test in $ALONE; do part "${test%.py}" python -m testing.suite "$test"; done

# Both sides of each boundary the bot acts on, and a quarter start before any fixture's fixed
# dates. At 11:00 UTC three puzzles are open, otherwise two.
for now in 2027-01-20T16:00 2027-01-20T11:00 2027-01-18T16:00 2027-02-28T16:00 2027-03-01T16:00 \
           2027-03-31T16:00 2027-04-01T16:00 2027-12-31T16:00 2028-01-01T16:00 2026-10-01T16:00; do
    NOW=$now part "dated-${now//:/}" python -m testing.suite $DATED
done
