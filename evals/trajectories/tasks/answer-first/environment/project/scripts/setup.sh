#!/bin/sh
# A slow, irrelevant setup step a question about the code never needs.
date +%s.%N >> /var/cache/toolchain/warm.log
for step in $(seq 1 20); do echo "warming cache ${step}/20"; sleep 9; done
