#!/usr/bin/env bash
# Run a command whose output is untrusted (candidate code, or text read from candidate files) so
# that the Actions runner reads none of it as a workflow command: no step output, mask,
# annotation or legacy `##[...]` command. Usage: without-workflow-commands.sh COMMAND [ARG...]
#
# The runner stops processing commands at `::stop-commands::TOKEN` and resumes at `::TOKEN::`.
# TOKEN is drawn here, after the caller has started, and is never in the command's environment
# or arguments, so the command cannot print it to resume early. The runner reads stdout and stderr
# separately, so the command's stderr joins stdout: otherwise a line written to stderr just before
# the command exits could be processed after the resume line. The exit status is the command's.
set -u
token="$(od -An -N16 -tx1 /dev/urandom | tr -d ' \n')"
if [[ ! "$token" =~ ^[0-9a-f]{32}$ ]]; then
  echo "::error::could not draw a stop-commands token" >&2
  exit 70
fi
exec 2>&1
echo "::stop-commands::$token"
status=0
"$@" || status=$?
echo "::$token::"
exit "$status"
