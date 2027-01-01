# What a full run consists of. Sourced by testing/run.sh, which runs the parts in parallel.

# Tests that need a database, and depend on what day it is.
DATED="test_guild_isolation.py"
# Every other test file, listed by elimination so that a new one can't be forgotten.
PLAIN=$(ls test_*.py utils/user_resolver.py | grep -vxF "$(tr ' ' '\n' <<<"$DATED")")

part plain python -m testing.suite $PLAIN

# Both sides of each boundary the bot acts on. 11:00 UTC is when three puzzles are open.
for now in 2027-01-20T16:00 2027-01-20T11:00 2027-01-18T16:00 2027-02-28T16:00 2027-03-01T16:00 \
           2027-03-31T16:00 2027-04-01T16:00 2027-12-31T16:00 2028-01-01T16:00; do
    NOW=$now part "dated-${now//:/}" python -m testing.suite $DATED
done
