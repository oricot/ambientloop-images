#!/usr/bin/env bash
# Start of the H3 image on Verda: ComfyUI in the background, the weights put on /data in the background, then the
# HTTP gateway (passerelle.py) in the foreground, in place of the RunPod handler of socle/serveur.sh.
#
# ComfyUI listens on 127.0.0.1:8188 only, as on RunPod: nobody but the gateway has to reach it.
# THE GATEWAY LISTENS ON 0.0.0.0:8000, on purpose: Verda calls the container from outside (its proxy, behind its own
# authentication by inference key), so 127.0.0.1 would make it unreachable. Nothing else is published by the image.
#
# Continuous deployment only (no batch mode). ComfyUI's journal is at ERROR level: its INFO lines name the nodes and files
# of every job. It cannot be proven without a card that an ERROR line never quotes a client's text.
set -u

TCMALLOC="$(ldconfig -p 2>/dev/null | grep -Po 'libtcmalloc.so.\d' | head -n 1)"
[ -n "$TCMALLOC" ] && export LD_PRELOAD="$TCMALLOC"

# Same card check as socle/serveur.sh: a clear line in the journal instead of a misleading error at the first job.
if ! python3 -c "import torch; torch.cuda.init(); print('card:', torch.cuda.get_device_name(0), torch.__version__, 'CUDA', torch.version.cuda); (torch.zeros(8, device='cuda') + 1).sum().item()"; then
    echo "serveur.sh: the card does not answer to this PyTorch (CUDA 13: driver 580 or later)" >&2
    exit 1
fi

cd /opt/ComfyUI
python3 -u main.py --listen 127.0.0.1 --port 8188 --disable-auto-launch --disable-metadata \
    --verbose "${COMFY_LOG_LEVEL:-ERROR}" --log-stdout &
echo $! > /tmp/comfyui.pid

# The weights are checked or downloaded while the gateway already answers 503 on /health. If that fails, the gateway is
# told to stop (SIGTERM, exit 0) so that Verda restarts the replica instead of keeping one that never gets ready.
GATEWAY=$$
( python3 -u /poids_h3.py || { echo "serveur.sh: weights not in place, stopping" >&2; kill -TERM "$GATEWAY"; } ) &

cd /
exec python3 -u /passerelle.py
