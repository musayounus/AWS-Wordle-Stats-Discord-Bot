# What a full run consists of. Sourced by testing/run.sh, which runs the parts in parallel.

# Tests that need a database, and depend on what day it is.
DATED="test_guild_isolation.py"
# Tests slow enough to deserve a part of their own.
ALONE="test_migrations.py test_admin.py test_lifecycle.py"
# Every other file with mandatory checks. testing/suite.py fails if a test file is not listed.
PLAIN=$(grep -v '^[ #]' testing/checks.txt | grep -vxF "$(tr ' ' '\n' <<<"$DATED $ALONE")")

part plain python -m testing.suite --complete $PLAIN
for test in $ALONE; do part "${test%.py}" python -m testing.suite "$test"; done

# Both sides of each boundary the bot acts on. 11:00 UTC is when three puzzles are open.
for now in 2027-01-20T16:00 2027-01-20T11:00 2027-01-18T16:00 2027-02-28T16:00 2027-03-01T16:00 \
           2027-03-31T16:00 2027-04-01T16:00 2027-12-31T16:00 2028-01-01T16:00; do
    NOW=$now part "dated-${now//:/}" python -m testing.suite $DATED
done
