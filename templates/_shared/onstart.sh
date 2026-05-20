#!/bin/bash

# SSH client config for Runpod proxy
mkdir -p ~/.ssh
cat >> ~/.ssh/config << 'EOF'

Host *.runpod.io
    StrictHostKeyChecking no
    UserKnownHostsFile /dev/null
    ExitOnForwardFailure no
    ServerAliveInterval 30
    ServerAliveCountMax 5
EOF
chmod 600 ~/.ssh/config

bash /container/entrypoint.sh &
sleep infinity
