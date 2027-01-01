# What a full run consists of. Sourced by testing/run.sh, which runs the parts in parallel.

# Tests that need a database, and depend on what day it is.
DATED="test_guild_isolation.py"
# Every other test file, listed by elimination so that a new one can't be forgotten.
PLAIN=$(ls test_*.py utils/user_resolver.py | grep -vxF "$(tr ' ' '\n' <<<"$DATED")")

part plain python -m testing.suite $PLAIN

part dated python -m testing.suite $DATED
