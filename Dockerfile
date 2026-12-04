# syntax=docker/dockerfile:1
#
# HomeOS data_broker — collecteur de données + mini-dashboard de supervision.
# Multi-arch : linux/amd64 (PC Ubuntu 22) et linux/arm64 (RPi 3 avec OS 64-bit)
#
# Build image locale :
#   docker build -t homeos-data-broker .
#
# Lancement :
#   docker run -d --name homeos-data-broker \
#     -p 8060:8060 \
#     -v $(pwd)/config.py:/app/config.py:ro \
#     -v /home/pi/homeos-data:/app/data \
#     --cap-add NET_RAW \
#     homeos-data-broker
#
# IMPORTANT : le volume /app/data doit être LE MÊME répertoire hôte que celui
# monté dans main_dashboard et extended_dashboard — c'est le seul moyen de
# partager data/cache.db entre les trois conteneurs.

FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1
ENV PYTHONDONTWRITEBYTECODE=1

WORKDIR /app

# --- Dépendances système ---
RUN apt-get update && apt-get install -y --no-install-recommends \
    # Scanner réseau (nmap -sn pour la découverte LAN)
    nmap \
    libcap2-bin \
    && rm -rf /var/lib/apt/lists/*

# Permet à nmap de faire des pings ICMP sans root via cap_net_raw
# (le flag --cap-add NET_RAW au runtime est aussi nécessaire)
RUN setcap cap_net_raw+ep /usr/bin/nmap

# --- Dépendances Python ---
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# --- Code applicatif ---
COPY . .

# --- Utilisateur non-root ---
RUN useradd --create-home appuser \
    && mkdir -p data \
    && chown -R appuser:appuser /app

USER appuser

EXPOSE 8060

# /health : convention du portail homeOS (cf. portal/README.md). Pas de curl
# dans l'image slim : la sonde passe par Python.
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8060/health', timeout=4)" || exit 1

# gunicorn, et non `python app.py` : ce dernier démarre le serveur de
# DÉVELOPPEMENT werkzeug (mono-thread, sans limite de requête, et qui
# l'annonce dans les logs au démarrage).
#
# -w 1 : un SEUL worker. Ce processus détient le thread MQTT, les boucles de
#        collecte, le planificateur Enedis et l'unique connexion en écriture à
#        SQLite. Un second worker dupliquerait tout le trafic sortant et
#        ferait écrire deux processus dans la même base.
# --threads 4 : la concurrence dont le service a besoin est ici. Le worker sync
#        par défaut traite une requête à la fois ; le mini-dashboard interroge
#        le serveur toutes les 5 s, et une lecture SQLite un peu longue
#        bloquerait alors les rafraîchissements manuels.
CMD ["gunicorn", "app:server", "-b", "0.0.0.0:8060", \
     "-w", "1", "--threads", "4", "--timeout", "300"]
