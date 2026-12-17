# H3 image for Verda: the RunPod socle plus an HTTP gateway, and NO weights in the image (17/12). The five H3 files
# come down once onto the deployment's /data disk (poids_h3.py) and are shared by the replicas.
# The RunPod images (socle/, services/h3/) are untouched; the handler stays the one of the socle, imported as is.
#
# BUILD CONTEXT = serverless/ (the repository root), because the weights' list is read from services/h3/Dockerfile:
#     docker build -f verda/Dockerfile -t <name> .
ARG SOCLE=ghcr.io/oricot/serverless-socle:8713616
FROM ${SOCLE}

# The single list of URLs and hashes: the same file the RunPod image is built from (poids_h3.py reads it).
COPY services/h3/Dockerfile /opt/poids-h3.Dockerfile
COPY verda/passerelle.py verda/poids_h3.py /
COPY verda/serveur.sh /serveur-verda.sh
RUN chmod +x /serveur-verda.sh

RUN printf 'verda gateway: passerelle.py, weights on /data\n' >> /opt/IMAGE

# Verda reaches the gateway here (health: GET /health). The weights live on /data, mounted by the deployment.
ENV PORT=8000 POIDS_DATA=/data/poids
EXPOSE 8000
CMD ["/serveur-verda.sh"]
