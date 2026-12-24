# syntax=docker/dockerfile:1
# Image en deux couches : le système et les dépendances (stables d'une version à l'autre), puis le code de
# l'application (moins de 1 Mo). Une mise à jour ne fait donc télécharger au Raspberry Pi que la seconde.

# Liste des dépendances seule : changer la version de l'application n'invalide pas leur installation.
FROM python:3.12-alpine AS requirements
COPY pyproject.toml /
RUN python -c "import tomllib; print(*tomllib.load(open('/pyproject.toml', 'rb'))['project']['dependencies'], sep='\n')" \
    > /requirements.txt

FROM python:3.12-alpine AS rootfs
# Versions exactes : constraints.txt, cf. README « Dépendances figées ». Paquets binaires uniquement (aucune compilation).
COPY constraints.txt /tmp/
COPY --from=requirements /requirements.txt /tmp/
RUN pip install --no-cache-dir --no-compile --only-binary=:all: -c /tmp/constraints.txt -r /tmp/requirements.txt \
 && pip uninstall -y pip \
 && adduser -D -u 10001 app && mkdir /data && chown app:app /data \
 && rm -rf /tmp/* /root/.cache
# Poids mort. pdfplumber ne se sert de Pillow et de pypdfium2 que pour dessiner des pages, et les tables de
# caractères de pdfminer ne concernent que le chinois, le japonais et le coréen : l'application lit seulement le texte.
RUN cd /usr/local/lib/python3.12/site-packages \
 && rm -rf PIL pillow* pypdfium2* pdfminer/cmap/*.gz \
 && cd .. \
 && rm -rf ensurepip idlelib lib2to3 pydoc_data tkinter turtledemo turtle.py config-3.12-* \
           lib-dynload/_test*.so lib-dynload/_xxtestfuzz*.so lib-dynload/xx*.so \
 && cd /usr/local \
 && rm -rf include share/man lib/pkgconfig bin/2to3* bin/idle* bin/pydoc* bin/python*-config \
 && find . -name __pycache__ -prune -exec rm -rf {} +

FROM scratch
COPY --from=rootfs / /
# TZ : « aujourd'hui » suit l'heure française ; à remplacer dans docker-compose.yml si besoin.
ENV PATH=/usr/local/bin:/usr/local/sbin:/usr/sbin:/usr/bin:/sbin:/bin \
    LANG=C.UTF-8 \
    TZ=Europe/Paris \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOME=/tmp \
    EXTRANALYZER_DATA_DIR=/data
COPY app /usr/local/lib/python3.12/site-packages/app
USER app
EXPOSE 8000
# wget de busybox plutôt que Python : le contrôle, répété toutes les 30 s, ne coûte presque rien au processeur.
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD ["wget", "-q", "-T", "3", "-O", "/dev/null", "http://127.0.0.1:8000/healthz"]
CMD ["uvicorn","--factory","app.main:get_app","--host","0.0.0.0","--port","8000","--workers","1","--no-access-log"]
