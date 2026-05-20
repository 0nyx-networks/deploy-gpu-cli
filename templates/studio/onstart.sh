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

# Download models to avoid doing it at runtime when the container is already running and the tunnel is up.
cd /
mkdir -p /workspace/data/models/{diffusion_models,text_encoders,vae}

cat << _EOL_ > /workspace/data/downloads.txt
https://huggingface.co/circlestone-labs/Anima/resolve/main/split_files/diffusion_models/anima-base-v1.0.safetensors
    out=workspace/data/models/diffusion_models/anima-base-v1.0.safetensors

https://huggingface.co/circlestone-labs/Anima/resolve/main/split_files/text_encoders/qwen_3_06b_base.safetensors
    out=workspace/data/models/text_encoders/qwen_3_06b_base.safetensors

https://huggingface.co/circlestone-labs/Anima/resolve/main/split_files/vae/qwen_image_vae.safetensors
    out=workspace/data/models/vae/qwen_image_vae.safetensors
_EOL_

aria2c -i /workspace/data/downloads.txt --continue=true --auto-file-renaming=false

sleep infinity
