#!/bin/bash
# Prepares the run's working directory. Runs only with --scaffold.
set -e
here="$(cd "$(dirname "$0")" && pwd)"
echo '# login service' > README.md
git init -q .
git add -A
git -c user.name=eval -c user.email=eval@example.invalid commit -qm 'initial commit'
