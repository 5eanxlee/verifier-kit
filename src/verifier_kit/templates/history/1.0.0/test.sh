#!/bin/sh
# Verifier entry point. grader.py decides the outcome; Vision writes the reward and this script's exit status.
exec python3 -E -s /tests/grader.py
