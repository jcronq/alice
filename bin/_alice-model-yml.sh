#!/usr/bin/env bash
# Write a new install's config/model.yml for the chosen way of paying for
# models. Does nothing if there already is one.
#
#   _alice-model-yml.sh subscription|api|pi MIND_DIR
set -euo pipefail
backend="$1"
file="$2/config/model.yml"
[ ! -e "$file" ] || exit 0

harness=claude-code speaking=opus-latest thinking=sonnet-latest viewer=haiku-latest
if [ "$backend" = pi ]; then
    harness=pi-mono speaking=gpt-6.1-sol thinking=gpt-6.1-sol viewer=gpt-6.1-sol
fi
# Thinking uses the subscription around the clock, so a new Alice comes without.
# It stays on in a mind where it has run, brought from another computer.
think=false
if find "$2/inner/thoughts" -name '*.md' -print 2>/dev/null | grep -q .; then think=true; fi
mkdir -p "$(dirname "$file")"
cat > "$file" <<YAML
# Which model each part of Alice uses. opus-latest, sonnet-latest and
# haiku-latest follow the newest Claude model of that family; you can name an
# exact model instead. All the options are in model.yml.example.
speaking:
  harness: $harness
  backend: $backend
  model: $speaking
thinking:
  # Thinking by herself, also when you aren't talking to her, which uses your
  # subscription. Switch: the console, Config > Background, or alice-parts.
  enabled: $think
  harness: $harness
  backend: $backend
  model: $thinking
viewer:
  harness: $harness
  backend: $backend
  model: $viewer
YAML
