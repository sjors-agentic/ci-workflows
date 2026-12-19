#!/usr/bin/env bash
# A stand-in for the repository's scripted peer over its frame corpus.
test "$(cat frames/reply.json)" = '{"jsonrpc":"2.0","id":1,"result":true}'
