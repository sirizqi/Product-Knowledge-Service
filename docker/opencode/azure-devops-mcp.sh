#!/bin/sh
set -eu

[ -n "${PERSONAL_ACCESS_TOKEN:-}" ] || exit 1
exec mcp-server-azuredevops "$1" --authentication pat --domains search wiki work-items
